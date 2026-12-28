"""SAMIX AI tool broker — restructured for deep investigation.

Six read-only tools, all from SAMIX's own tables. The new
``investigate_host_deep`` gathers everything about a host in one call
for fast, single-round investigation.
"""

from __future__ import annotations

import concurrent.futures
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import or_, select, and_, func
from sqlalchemy.orm import Session, defer

from app.config import Settings
from app.db import SessionLocal
from app.models import PLATFORM_ORDER, Alert, CapacityForecast, Host, LIVE_PLATFORMS
from app.sitescope import dedup_key

logger = logging.getLogger("ai.tools")


class UnknownToolError(ValueError):
    pass


class ToolArgumentError(ValueError):
    pass


def _iso(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") if value else None


# --- Hostname resolution ----------------------------------------------------


@dataclass
class Resolution:
    query: str
    status: str
    hosts: list[Host] = field(default_factory=list)
    candidates: list[str] = field(default_factory=list)

    @property
    def keys(self) -> set[str]:
        return {dedup_key(h.hostname) for h in self.hosts if h.hostname}

    @property
    def ips(self) -> set[str]:
        out: set[str] = set()
        for h in self.hosts:
            for ip in (h.ip, *(h.ip_all or "").split(",")):
                if ip and ip.strip():
                    out.add(ip.strip())
        return out


MAX_CANDIDATES = 5


def resolve_hostname(db: Session, name: str) -> Resolution:
    query = (name or "").strip()
    norm = dedup_key(query)
    if not norm:
        return Resolution(query, "none")

    like = f"%{query}%"
    rows = db.scalars(
        select(Host)
        .options(defer(Host.raw_payload), defer(Host.metrics))
        .where(or_(Host.hostname.ilike(like), Host.ip == query, Host.ip_all.ilike(like)))
        .order_by(Host.hostname)
        .limit(400)
    ).all()
    if not rows:
        return Resolution(query, "none")

    exact = [
        h for h in rows
        if dedup_key(h.hostname) == norm
        or h.ip == query
        or (h.ip_all and query in h.ip_all.split(","))
    ]
    if exact:
        return Resolution(query, "exact", exact)

    by_device: dict[str, list[Host]] = {}
    for h in rows:
        by_device.setdefault(dedup_key(h.hostname) or (h.ip or ""), []).append(h)
    if len(by_device) == 1:
        return Resolution(query, "fuzzy", rows)
    names = sorted(by_device)
    return Resolution(query, "ambiguous", [], names[:MAX_CANDIDATES] + (["..."] if len(names) > MAX_CANDIDATES else []))


def _resolution_rows(res: Resolution) -> list[dict[str, Any]]:
    return [
        {
            "record_id": f"host:{h.id}",
            "hostname": h.hostname,
            "ip": h.ip,
            "source_platform": h.source_platform.value,
            "source_instance": h.source_instance,
            "status": h.status.value,
            "group": h.group_name,
            "last_seen": _iso(h.last_seen),
            "updated_at": _iso(h.updated_at),
            "monitoring_agent_deployed": h.agent_deployed,
            "live_platform": h.source_platform.value in LIVE_PLATFORMS,
        }
        for h in res.hosts
    ]


def _unresolved(res: Resolution) -> dict[str, Any]:
    if res.status == "none":
        return {"rows": [], "meta": {"resolution": "none", "query": res.query,
                                     "message": f"No host matching '{res.query}' in SAMIX."}}
    return {"rows": [], "meta": {"resolution": "ambiguous", "query": res.query,
                                 "candidates": res.candidates,
                                 "message": f"'{res.query}' matches several hosts; ask the user which one."}}


# --- Tool inputs -----------------------------------------------------------


class HostAlertsIn(BaseModel):
    hostname: str = Field(min_length=1, max_length=255)
    platform: str | None = Field(default=None, max_length=50)
    active_only: bool = Field(default=True)


class HostStatusIn(BaseModel):
    hostname: str = Field(min_length=1, max_length=255)


class AlertsSummaryIn(BaseModel):
    severity_min: int | None = Field(default=None, ge=1, le=5)
    platform: str | None = Field(default=None, max_length=50)
    service: str | None = Field(default=None, max_length=255)
    limit: int = Field(default=20, ge=1, le=50)


class CapacityRiskIn(BaseModel):
    hostname: str | None = Field(default=None, max_length=255)
    classification: str | None = Field(default=None)


class InvestigateRCAIn(BaseModel):
    problem_id: str | None = Field(default=None, max_length=256)
    hostname: str | None = Field(default=None, max_length=255)
    alert_id: int | None = Field(default=None)


class DeepInvestigateIn(BaseModel):
    hostname: str = Field(min_length=1, max_length=255)


# --- Tool implementations ----------------------------------------------------


def _alert_row(a: Alert) -> dict[str, Any]:
    return {
        "record_id": f"alert:{a.id}",
        "source_platform": a.source_platform.value,
        "source_instance": a.source_instance,
        "host": a.host_hostname,
        "host_ip": a.host_ip,
        "severity": a.severity_int,
        "severity_label": a.severity_label,
        "title": a.title,
        "state": "resolved" if a.resolved else "active",
        "started_at": _iso(a.started_at),
        "last_seen": _iso(a.last_seen or a.updated_at),
        "resolved_at": _iso(a.resolved_at),
        "problem_type": a.problem_type,
        "service": a.host_group or a.business_service,
    }


def _host_alerts_query(db: Session, res: Resolution, platform: str | None = None,
                        active_only: bool = True, limit: int = 300) -> list[dict]:
    """Shared alert lookup used by both get_host_alerts and deep investigate."""
    keys, ips = res.keys, res.ips
    ext = {(h.source_platform, h.source_instance, h.external_id) for h in res.hosts}
    norm = dedup_key(res.query)

    conditions = [Alert.host_hostname.ilike(f"%{norm}%")]
    if ips:
        conditions.append(Alert.host_ip.in_(sorted(ips)))
    if ext:
        conditions.append(Alert.host_external_id.in_(sorted({e[2] for e in ext})))
    if keys:
        conditions.append(Alert.dedup_key.in_(sorted(keys)))
    stmt = select(Alert).options(defer(Alert.raw_payload)).where(or_(*conditions))
    if platform:
        stmt = stmt.where(Alert.source_platform == platform.strip().lower())
    if active_only:
        stmt = stmt.where(Alert.resolved.is_(False))
    stmt = stmt.order_by(Alert.resolved.asc(), Alert.severity_int.desc(),
                         Alert.started_at.desc().nullslast()).limit(limit)

    rows = []
    for a in db.scalars(stmt).all():
        same_host = (
            dedup_key(a.host_hostname) in keys
            or (a.host_ip and a.host_ip in ips)
            or (a.dedup_key and a.dedup_key in keys)
            or (a.host_external_id and (a.source_platform, a.source_instance, a.host_external_id) in ext)
        )
        if same_host:
            rows.append(_alert_row(a))
    return rows


def get_host_alerts(db: Session, args: HostAlertsIn) -> dict[str, Any]:
    res = resolve_hostname(db, args.hostname)
    if res.status in ("none", "ambiguous"):
        return _unresolved(res)
    rows = _host_alerts_query(db, res, args.platform, args.active_only)
    platforms_with_alerts = sorted({r["source_platform"] for r in rows})
    monitored_by = sorted({h.source_platform.value for h in res.hosts})
    return {
        "rows": rows,
        "meta": {
            "resolution": res.status, "query": args.hostname,
            "resolved_hosts": sorted({h.hostname for h in res.hosts}),
            "monitored_by": monitored_by,
            "platforms_with_alerts": platforms_with_alerts,
            "active_only": args.active_only,
        },
    }


def get_host_status(db: Session, args: HostStatusIn) -> dict[str, Any]:
    res = resolve_hostname(db, args.hostname)
    if res.status in ("none", "ambiguous"):
        return _unresolved(res)
    monitored_by = sorted({h.source_platform.value for h in res.hosts})
    not_monitored_by = [p for p in PLATFORM_ORDER if p not in monitored_by and p in LIVE_PLATFORMS]
    return {
        "rows": _resolution_rows(res),
        "meta": {
            "resolution": res.status, "query": args.hostname,
            "resolved_hosts": sorted({h.hostname for h in res.hosts}),
            "monitored_by": monitored_by,
            "not_monitored_by": not_monitored_by,
        },
    }


def get_active_alerts_summary(db: Session, args: AlertsSummaryIn) -> dict[str, Any]:
    stmt = select(Alert).options(defer(Alert.raw_payload)).where(Alert.resolved.is_(False))
    if args.severity_min is not None:
        stmt = stmt.where(Alert.severity_int >= args.severity_min)
    if args.platform:
        stmt = stmt.where(Alert.source_platform == args.platform.strip().lower())
    if args.service:
        like = f"%{args.service.strip()}%"
        stmt = stmt.where(or_(Alert.host_group.ilike(like), Alert.business_service.ilike(like),
                              Alert.service_name.ilike(like), Alert.application_name.ilike(like)))
    stmt = stmt.order_by(Alert.severity_int.desc(), Alert.started_at.desc().nullslast()).limit(args.limit)
    rows = [_alert_row(a) for a in db.scalars(stmt).all()]
    by_platform: dict[str, int] = {}
    by_severity: dict[str, int] = {}
    for r in rows:
        by_platform[r["source_platform"]] = by_platform.get(r["source_platform"], 0) + 1
        by_severity[str(r["severity"])] = by_severity.get(str(r["severity"]), 0) + 1
    return {"rows": rows, "meta": {"returned": len(rows), "limit": args.limit,
                                   "by_platform": by_platform, "by_severity": by_severity,
                                   "severity_min": args.severity_min, "platform": args.platform,
                                   "service": args.service}}


def get_capacity_risk(db: Session, args: CapacityRiskIn) -> dict[str, Any]:
    stmt = select(CapacityForecast, Host).join(Host, Host.id == CapacityForecast.host_id)
    meta: dict[str, Any] = {}
    if args.hostname:
        res = resolve_hostname(db, args.hostname)
        if res.status in ("none", "ambiguous"):
            return _unresolved(res)
        stmt = stmt.where(Host.id.in_([h.id for h in res.hosts]))
        meta.update(resolution=res.status, query=args.hostname,
                    resolved_hosts=sorted({h.hostname for h in res.hosts}))
    if args.classification:
        stmt = stmt.where(CapacityForecast.classification == args.classification.strip().lower())
    elif not args.hostname:
        stmt = stmt.where(CapacityForecast.classification.in_(["critical", "warning", "watch"]))
    stmt = stmt.order_by(CapacityForecast.days_to_threshold_90.asc().nullslast(), Host.hostname).limit(60)
    rows = []
    for fc, host in db.execute(stmt):
        rows.append({
            "record_id": f"forecast:{fc.id}",
            "source_platform": fc.platform or host.source_platform.value,
            "source_instance": host.source_instance,
            "hostname": host.hostname,
            "resource": fc.metric_kind,
            "subject": fc.subject,
            "current_pct": fc.current_pct,
            "trend_pct_per_day": fc.slope_pct_per_day,
            "days_to_90pct": fc.days_to_threshold_90,
            "days_to_full": fc.days_to_full,
            "classification": fc.classification,
            "confidence_r2": fc.r_squared,
            "reason": fc.reason,
            "computed_at": _iso(fc.computed_at),
        })
    meta.update(classification=args.classification, returned=len(rows))
    return {"rows": rows, "meta": meta}


def investigate_rca(db: Session, args: InvestigateRCAIn) -> dict[str, Any]:
    """Look up or fetch Dynatrace Root Cause Analysis."""
    from app.models import RootCauseAnalysis, RCAEvidence

    rca_row = None

    if args.problem_id:
        rca_row = db.query(RootCauseAnalysis).filter(
            RootCauseAnalysis.problem_id == args.problem_id
        ).first()
        if not rca_row:
            try:
                from app.rca import fetch_and_store_rca_by_problem_id
                rca_row = fetch_and_store_rca_by_problem_id(db, args.problem_id)
            except Exception:
                logger.exception("Live RCA fetch failed for %s", args.problem_id)

    elif args.alert_id:
        rca_row = db.query(RootCauseAnalysis).filter(
            RootCauseAnalysis.alert_id == args.alert_id
        ).first()
        if not rca_row:
            alert = db.query(Alert).filter(Alert.id == args.alert_id).first()
            if alert and alert.source_platform.value == "dynatrace" and alert.external_id:
                try:
                    from app.rca import fetch_and_store_rca_by_problem_id
                    rca_row = fetch_and_store_rca_by_problem_id(db, alert.external_id)
                except Exception:
                    logger.exception("Live RCA fetch failed for alert %s", args.alert_id)

    elif args.hostname:
        res = resolve_hostname(db, args.hostname)
        if res.status in ("none", "ambiguous"):
            return _unresolved(res)
        keys = res.keys
        ips = res.ips
        dt_alert = db.query(Alert).filter(
            Alert.source_platform == "dynatrace",
            Alert.resolved.is_(False),
        ).filter(
            or_(
                Alert.host_hostname.ilike(f"%{dedup_key(args.hostname)}%"),
                Alert.host_ip.in_(sorted(ips)) if ips else False,
            )
        ).order_by(Alert.severity_int.desc(), Alert.started_at.desc()).first()

        if dt_alert and dt_alert.external_id:
            rca_row = db.query(RootCauseAnalysis).filter(
                RootCauseAnalysis.problem_id == dt_alert.external_id
            ).first()
            if not rca_row:
                try:
                    from app.rca import fetch_and_store_rca_by_problem_id
                    rca_row = fetch_and_store_rca_by_problem_id(db, dt_alert.external_id)
                except Exception:
                    logger.exception("Live RCA fetch failed for host %s", args.hostname)
        else:
            return {"rows": [], "meta": {"message": f"No active Dynatrace problem found for host '{args.hostname}'."}}
    else:
        return {"rows": [], "meta": {"message": "Provide problem_id, alert_id, or hostname."}}

    if not rca_row:
        return {"rows": [], "meta": {"message": "Could not retrieve RCA data from Dynatrace."}}

    evidence = db.query(RCAEvidence).filter(RCAEvidence.rca_id == rca_row.id).all()

    rows = []
    for e in evidence:
        rows.append({
            "record_id": f"evidence:{e.id}",
            "source_platform": "dynatrace",
            "source_instance": rca_row.source_instance or "",
            "evidence_type": e.evidence_type,
            "display_name": e.display_name,
            "entity_id": e.entity_id,
            "entity_name": e.entity_name,
            "is_root_cause_relevant": e.is_root_cause_relevant,
            "start_time": _iso(e.start_time),
        })

    return {
        "rows": rows,
        "meta": {
            "problem_id": rca_row.problem_id,
            "root_cause_entity": rca_row.root_cause_entity_name,
            "root_cause_entity_type": rca_row.root_cause_entity_type,
            "root_cause_entity_id": rca_row.root_cause_entity_id,
            "summary": rca_row.summary,
            "status": rca_row.status,
            "evidence_count": len(rows),
            "root_cause_relevant_count": sum(1 for e in evidence if e.is_root_cause_relevant),
            "impact": rca_row.impact_json if rca_row.impact_json else {},
        },
    }


def investigate_host_deep(db: Session, args: DeepInvestigateIn) -> dict[str, Any]:
    """Deep investigation: gather ALL data about a host in one call.

    Returns host status + active alerts (all platforms) + recent resolved
    alerts + capacity forecasts + Dynatrace RCA if available. This is the
    single tool the smart router calls for investigation questions.
    """
    res = resolve_hostname(db, args.hostname)
    if res.status in ("none", "ambiguous"):
        return _unresolved(res)

    keys, ips = res.keys, res.ips
    monitored_by = sorted({h.source_platform.value for h in res.hosts})

    # 1. Host status rows
    status_rows = _resolution_rows(res)

    # 2. Active alerts (all platforms)
    active_alerts = _host_alerts_query(db, res, platform=None, active_only=True, limit=100)

    # 3. Recently resolved alerts (last 48h) for timeline
    recent_resolved = []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=48)
    ext = {(h.source_platform, h.source_instance, h.external_id) for h in res.hosts}
    norm = dedup_key(args.hostname)
    conditions = [Alert.host_hostname.ilike(f"%{norm}%")]
    if ips:
        conditions.append(Alert.host_ip.in_(sorted(ips)))
    if ext:
        conditions.append(Alert.host_external_id.in_(sorted({e[2] for e in ext})))
    if keys:
        conditions.append(Alert.dedup_key.in_(sorted(keys)))
    stmt = (select(Alert).options(defer(Alert.raw_payload))
            .where(or_(*conditions))
            .where(Alert.resolved.is_(True))
            .where(Alert.resolved_at >= cutoff)
            .order_by(Alert.resolved_at.desc())
            .limit(50))
    for a in db.scalars(stmt).all():
        same_host = (
            dedup_key(a.host_hostname) in keys
            or (a.host_ip and a.host_ip in ips)
            or (a.dedup_key and a.dedup_key in keys)
            or (a.host_external_id and (a.source_platform, a.source_instance, a.host_external_id) in ext)
        )
        if same_host:
            recent_resolved.append(_alert_row(a))

    # 4. Capacity forecasts
    cap_stmt = (select(CapacityForecast, Host)
                .join(Host, Host.id == CapacityForecast.host_id)
                .where(Host.id.in_([h.id for h in res.hosts]))
                .order_by(CapacityForecast.days_to_threshold_90.asc().nullslast())
                .limit(20))
    capacity_rows = []
    for fc, host in db.execute(cap_stmt):
        capacity_rows.append({
            "record_id": f"forecast:{fc.id}",
            "source_platform": fc.platform or host.source_platform.value,
            "source_instance": host.source_instance,
            "hostname": host.hostname,
            "resource": fc.metric_kind,
            "subject": fc.subject,
            "current_pct": fc.current_pct,
            "trend_pct_per_day": fc.slope_pct_per_day,
            "days_to_90pct": fc.days_to_threshold_90,
            "classification": fc.classification,
            "computed_at": _iso(fc.computed_at),
        })

    # 5. Dynatrace RCA if available
    rca_data: dict[str, Any] = {}
    try:
        from app.models import RootCauseAnalysis, RCAEvidence
        dt_alert = db.query(Alert).filter(
            Alert.source_platform == "dynatrace",
            Alert.resolved.is_(False),
        ).filter(
            or_(
                Alert.host_hostname.ilike(f"%{norm}%"),
                Alert.host_ip.in_(sorted(ips)) if ips else False,
            )
        ).order_by(Alert.severity_int.desc(), Alert.started_at.desc()).first()

        if dt_alert and dt_alert.external_id:
            rca_row = db.query(RootCauseAnalysis).filter(
                RootCauseAnalysis.problem_id == dt_alert.external_id
            ).first()
            if not rca_row:
                try:
                    from app.rca import fetch_and_store_rca_by_problem_id
                    rca_row = fetch_and_store_rca_by_problem_id(db, dt_alert.external_id)
                except Exception:
                    logger.debug("Live RCA fetch failed for host %s", args.hostname)
                    rca_row = None
            if rca_row:
                evidence = db.query(RCAEvidence).filter(RCAEvidence.rca_id == rca_row.id).all()
                rca_data = {
                    "problem_id": rca_row.problem_id,
                    "root_cause_entity": rca_row.root_cause_entity_name,
                    "root_cause_entity_type": rca_row.root_cause_entity_type,
                    "summary": rca_row.summary,
                    "status": rca_row.status,
                    "impact": rca_row.impact_json or {},
                    "evidence_chain": [
                        {
                            "type": e.evidence_type,
                            "name": e.display_name,
                            "entity": e.entity_name,
                            "is_root_cause": e.is_root_cause_relevant,
                            "start_time": _iso(e.start_time),
                        }
                        for e in evidence
                    ],
                }
    except Exception:
        logger.debug("RCA lookup skipped for %s", args.hostname, exc_info=True)

    # 6. Cross-platform alert correlation
    alert_platforms = sorted({a["source_platform"] for a in active_alerts})
    severity_summary = {}
    for a in active_alerts:
        sev = a.get("severity_label") or str(a.get("severity", ""))
        severity_summary[sev] = severity_summary.get(sev, 0) + 1

    all_rows = status_rows + active_alerts + recent_resolved + capacity_rows
    return {
        "rows": all_rows,
        "meta": {
            "resolution": res.status,
            "query": args.hostname,
            "resolved_hosts": sorted({h.hostname for h in res.hosts}),
            "monitored_by": monitored_by,
            "investigation_summary": {
                "active_alert_count": len(active_alerts),
                "recent_resolved_count": len(recent_resolved),
                "capacity_risk_count": len(capacity_rows),
                "alert_platforms": alert_platforms,
                "severity_breakdown": severity_summary,
                "has_dynatrace_rca": bool(rca_data),
                "cross_platform_issue": len(alert_platforms) > 1,
            },
            "dynatrace_rca": rca_data,
            "sections": {
                "status": len(status_rows),
                "active_alerts": len(active_alerts),
                "recent_resolved": len(recent_resolved),
                "capacity": len(capacity_rows),
            },
        },
    }


# --- Registry ---------------------------------------------------------------


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    schema: type[BaseModel]
    fn: Callable[[Session, Any], dict[str, Any]]


TOOLS: dict[str, ToolSpec] = {
    spec.name: spec for spec in (
        ToolSpec(
            "get_host_alerts",
            "Alerts for one host. Optional platform filter.",
            HostAlertsIn, get_host_alerts,
        ),
        ToolSpec(
            "get_host_status",
            "Host rows from every platform: status, last seen, group/service.",
            HostStatusIn, get_host_status,
        ),
        ToolSpec(
            "get_active_alerts_summary",
            "Top current alerts across the estate, most severe first.",
            AlertsSummaryIn, get_active_alerts_summary,
        ),
        ToolSpec(
            "get_capacity_risk",
            "Capacity forecast: which disks/memory are filling up.",
            CapacityRiskIn, get_capacity_risk,
        ),
        ToolSpec(
            "investigate_rca",
            "Dynatrace Davis AI Root Cause Analysis.",
            InvestigateRCAIn, investigate_rca,
        ),
        ToolSpec(
            "investigate_host_deep",
            "Deep investigation: gathers ALL data about a host — status, alerts "
            "(all platforms), recent resolved, capacity, Dynatrace RCA.",
            DeepInvestigateIn, investigate_host_deep,
        ),
    )
}


def ollama_tool_definitions() -> list[dict[str, Any]]:
    out = []
    for spec in TOOLS.values():
        schema = spec.schema.model_json_schema()
        schema.pop("title", None)
        for prop in schema.get("properties", {}).values():
            prop.pop("title", None)
        out.append({"type": "function", "function": {
            "name": spec.name, "description": spec.description, "parameters": schema,
        }})
    return out


@dataclass
class ToolResult:
    name: str
    args: dict[str, Any]
    ok: bool
    rows: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    truncated: bool = False
    total_rows: int = 0
    error: str | None = None
    elapsed_ms: int = 0

    def for_model(self) -> dict[str, Any]:
        return {"tool": self.name, "ok": self.ok, "error": self.error,
                "row_count": len(self.rows), "truncated": self.truncated,
                "meta": self.meta, "rows": self.rows}


class ToolBroker:
    def __init__(self, settings: Settings, session_factory: Callable[[], Session] = SessionLocal) -> None:
        self.timeout = float(getattr(settings, "ai_tool_timeout_seconds", 10))
        self.max_rows = int(getattr(settings, "ai_tool_max_rows", 80))
        self._session_factory = session_factory
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="ai-tool")

    def allowed(self, name: str) -> bool:
        return name in TOOLS

    def execute(self, name: str, args: dict[str, Any] | None) -> ToolResult:
        started = time.monotonic()
        spec = TOOLS.get(name)
        if spec is None:
            raise UnknownToolError(f"tool '{name}' is not on the allow-list")
        try:
            parsed = spec.schema.model_validate(args or {})
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
            raise ToolArgumentError(f"{name}: invalid arguments ({problems})") from exc

        def _run() -> dict[str, Any]:
            db = self._session_factory()
            try:
                return spec.fn(db, parsed)
            finally:
                db.close()

        future = self._pool.submit(_run)
        try:
            result = future.result(timeout=self.timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            return ToolResult(name, parsed.model_dump(), False, error=f"{name} timed out after {self.timeout:g}s",
                              elapsed_ms=int((time.monotonic() - started) * 1000))
        except Exception as exc:
            logger.exception("ai tool %s failed", name)
            return ToolResult(name, parsed.model_dump(), False, error=f"{name} failed: {exc.__class__.__name__}",
                              elapsed_ms=int((time.monotonic() - started) * 1000))

        rows = list(result.get("rows") or [])
        total = len(rows)
        truncated = total > self.max_rows
        return ToolResult(
            name, parsed.model_dump(), True, rows[: self.max_rows], dict(result.get("meta") or {}),
            truncated, total, None, int((time.monotonic() - started) * 1000),
        )
