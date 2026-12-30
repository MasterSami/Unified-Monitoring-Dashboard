"""HTML pages (Jinja2) and HTMX partial fragments."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, Form, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import Select, distinct, func, or_, select
from sqlalchemy.orm import Session, defer

from app.capacity_history import sample_count
from app.config import Settings, get_settings
from app.db import get_db
from app.forecast import AT_RISK, describe, forecast_for_host, risk_counts
from app.models import (
    LIVE_PLATFORMS,
    PLATFORM_ORDER,
    Alert,
    BusinessService,
    CanonicalEntity,
    CapacityForecast,
    Host,
    HostStatus,
    ManualIncident,
    ManualIncidentStatus,
    SourcePlatform,
    TopologyEdge,
    TopologyNode,
)
from app.correlation_v2 import correlate_alerts, investigate_system
from app.normalizer import severity_label
from app.auth import (
    COOKIE_NAME as AUTH_COOKIE,
    cookie_max_age as auth_cookie_max_age,
    is_configured as auth_is_configured,
    issue_token as auth_issue_token,
    verify_credentials as auth_verify_credentials,
)
from app.runbook_auth import COOKIE_NAME as RUNBOOK_COOKIE_NAME
from app.runbook_auth import read_token
from app.scheduler import get_collector_statuses, get_service
from app.schemas import PlatformHostCount, SeverityBucket
from app.servers import load_servers
from app.topology import (
    dynatrace_app_rows,
    dynatrace_service_rows,
    dynatrace_unified_rows,
    load_topology,
    nnmi_connection_rows,
)

router = APIRouter(tags=["pages"])

#: Rows per page in the hosts / alerts tables (from config).
PAGE_SIZE = get_settings().page_size


def _paginate(page: int | None, total: int) -> tuple[int, int, int]:
    """Return (page, pages, offset) clamped to a valid range."""
    pages = max(1, -(-total // PAGE_SIZE))  # ceil division
    page = max(1, min(page or 1, pages))
    return page, pages, (page - 1) * PAGE_SIZE


def parse_dt(value: str | None) -> datetime | None:
    """Parse an HTML datetime-local / ISO string into UTC-aware datetime.

    Accepts ``YYYY-MM-DDTHH:MM`` (and with seconds). Returns None for empty or
    unparseable input so callers can treat "no bound" uniformly.
    """
    if not value:
        return None
    v = value.strip().replace(" ", "T")
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(v, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None

_TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"
_STATIC_DIR = _TEMPLATE_DIR.parent / "static"
templates = Jinja2Templates(directory=str(_TEMPLATE_DIR))
# See Settings.template_auto_reload — this saves a stat() per template per
# include on every render, and the partials re-render on a 60s timer.
templates.env.auto_reload = get_settings().template_auto_reload


def _asset_version() -> str:
    """A cache-busting token derived from the newest static asset mtime.

    Appended to CSS/JS URLs so browsers refetch them after a redeploy instead of
    serving a stale cached copy.
    """
    try:
        newest = max(
            p.stat().st_mtime
            for p in _STATIC_DIR.glob("*")
            if p.is_file()
        )
        return str(int(newest))
    except (OSError, ValueError):
        return "1"


# Exposed to every template as {{ asset_version }}.
templates.env.globals["asset_version"] = _asset_version()
# Feature flag for the (in-progress) Topology / Service-Map / App-Map views.
templates.env.globals["enable_topology"] = get_settings().enable_topology
# Feature flag for the CSV export buttons.
templates.env.globals["enable_export"] = get_settings().enable_export
# Feature flag for the Topology export buttons (NNMi CSV / Dynatrace XLSX).
templates.env.globals["enable_topology_export"] = get_settings().enable_topology_export
# Feature flag for the Runbook (admin script library).
templates.env.globals["enable_runbook"] = get_settings().enable_runbook
# Feature flag for the Dependency Graph view (Correlation Phase 3).
templates.env.globals["enable_dependency_graph"] = get_settings().enable_dependency_graph
# Feature flag for the Incidents view (Correlation Phase 6).
templates.env.globals["enable_incidents"] = get_settings().enable_incidents
# Feature flag for SAMIX AI (app/ai).
templates.env.globals["enable_ai"] = get_settings().enable_ai
templates.env.globals["enable_auth"] = get_settings().enable_auth
# Platforms that report live availability. Anything outside this set is an
# inventory source and is labelled as such wherever hosts are counted.
templates.env.globals["live_platforms"] = LIVE_PLATFORMS


# --- Login / Logout ---------------------------------------------------------


@router.get("/login", response_class=HTMLResponse, include_in_schema=False)
def login_page(request: Request, settings: Settings = Depends(get_settings)):
    return templates.TemplateResponse(
        request, "login.html",
        {"configured": auth_is_configured(settings), "error": None},
    )


@router.post("/login", response_class=HTMLResponse, include_in_schema=False)
def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    settings: Settings = Depends(get_settings),
):
    user = auth_verify_credentials(settings, username, password)
    if not user:
        return templates.TemplateResponse(
            request, "login.html",
            {"configured": True, "error": "Invalid username or password."},
        )
    resp = RedirectResponse("/", status_code=302)
    resp.set_cookie(
        AUTH_COOKIE,
        auth_issue_token(settings, user),
        max_age=auth_cookie_max_age(settings),
        httponly=True,
        samesite="lax",
        path="/",
    )
    return resp


@router.get("/logout", include_in_schema=False)
def logout():
    resp = RedirectResponse("/login", status_code=302)
    resp.delete_cookie(AUTH_COOKIE, path="/")
    return resp


# --- Template helpers -------------------------------------------------------


def _relative_time(value: datetime | None) -> str:
    """Render a datetime as a compact 'x ago' string."""
    if value is None:
        return "never"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - value
    seconds = int(delta.total_seconds())
    if seconds < 0:
        return "just now"
    if seconds < 60:
        return f"{seconds}s ago"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"
    days = hours // 24
    return f"{days}d ago"


templates.env.filters["relative_time"] = _relative_time


#: How each platform is written in the UI. Anything absent is title-cased, so a
#: new platform reads correctly without an entry here — this exists only for
#: names that title-casing would get wrong.
PLATFORM_LABELS: dict[str, str] = {
    "all": "All",
    "nnmi": "NNMi",
    "sitescope": "SiteScope",
    "digitalview": "DigitalView",
    "zabbix": "Zabbix",
    "dynatrace": "Dynatrace",
}


def _platform_label(value: str | None) -> str:
    """Render a platform name the way the product spells it."""
    key = _enum_value(value or "").lower()
    return PLATFORM_LABELS.get(key, key.title())


templates.env.filters["platform_label"] = _platform_label


def _num(value: object, dp: int = 3) -> str:
    """Render a number without inventing or discarding precision.

    The capacity columns used to floor to a whole number, so Zabbix's
    ``65.135 %`` reached the page as ``65%``. Trailing zeros are still dropped,
    because ``80.000%`` claims a measurement nobody made: ``65.135`` prints in
    full, ``80.0`` prints as ``80``.
    """
    if value is None or value == "":
        return "-"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number == int(number):
        return str(int(number))
    return f"{number:.{dp}f}".rstrip("0").rstrip(".")


templates.env.filters["num"] = _num
# Every platform, so the filter tabs follow the model instead of repeating a
# hardcoded list that silently goes stale when a platform is added.
templates.env.globals["platform_order"] = PLATFORM_ORDER


# --- Shared query helpers ---------------------------------------------------


def _count_of(db: Session, stmt: Select) -> int:
    """COUNT the rows a filtered SELECT would return, without projecting them.

    Wrapping the entity SELECT in a subquery makes the database materialize
    every column — including the large JSON payloads — just to count. Swapping
    the column list for ``count()`` lets it answer from an index instead.

    ``maintain_column_froms`` is required: without it SQLAlchemy rebuilds the
    FROM list from the new column list, and ``count()`` names no table — an
    unfiltered statement would then emit a bare ``SELECT count(*)`` and answer 1.
    """
    counted = stmt.with_only_columns(func.count(), maintain_column_froms=True)
    return db.scalar(counted.order_by(None)) or 0


def _severity_buckets(db: Session) -> list[SeverityBucket]:
    rows = db.execute(
        select(Alert.severity_int, func.count(Alert.id))
        .where(Alert.resolved.is_(False))
        .group_by(Alert.severity_int)
    ).all()
    counts = {int(s): int(c) for s, c in rows}
    return [
        SeverityBucket(
            severity_int=level, label=severity_label(level), count=counts.get(level, 0)
        )
        for level in (5, 4, 3, 2, 1)
    ]


def _host_rollup(db: Session) -> list[tuple]:
    """``(instance, platform, status, agent_deployed, count)`` in ONE query.

    The Overview needs the same numbers sliced several ways — per instance, per
    platform, per status, and in total. They all come out of this single GROUP
    BY, so the page no longer issues five separate aggregate queries (and three
    full table scans) on every 60s refresh.
    """
    return db.execute(
        select(
            Host.source_instance,
            Host.source_platform,
            Host.status,
            Host.agent_deployed,
            func.count(Host.id),
        ).group_by(
            Host.source_instance,
            Host.source_platform,
            Host.status,
            Host.agent_deployed,
        )
    ).all()


def _enum_value(value: object) -> str:
    return getattr(value, "value", str(value))


#: IPs that identify no particular machine. A host whose interface is recorded
#: as 127.0.0.1 is extremely common in Zabbix (active agents, hosts behind a
#: proxy, templates cloned from a default), and treating that as a device
#: identity collapses every one of them into a single "device".
PLACEHOLDER_IPS = ("", "127.0.0.1", "0.0.0.0", "::1", "localhost")


def _device_key():
    """Identity of a physical device across tools: its IP, else its name.

    Only a *real* IP identifies a device. Anything in :data:`PLACEHOLDER_IPS`
    falls back to the hostname, which is unique per tool and therefore counts
    those hosts individually instead of merging them all together.
    """
    ip = Host.ip
    for placeholder in PLACEHOLDER_IPS:
        ip = func.nullif(ip, placeholder)
    return func.coalesce(ip, func.lower(Host.hostname))


def _monitored_only():
    """Rows that represent a host something is actually monitoring.

    Dynatrace also returns hosts it merely discovered as network peers, with no
    OneAgent on them. They are not monitored, so they must be excluded here for
    the same reason they are excluded from the per-platform bars — otherwise the
    headline tile and the platform card answer different questions and stop
    reconciling.
    """
    return or_(
        Host.source_platform != SourcePlatform.dynatrace,
        Host.agent_deployed.is_(True),
    )


def _distinct_active_hosts(db: Session, settings: Settings) -> int:
    """How many DISTINCT servers are up, counted once across every tool.

    A server watched by both Zabbix and Dynatrace is one server. Summing the
    per-tool totals double-counts every one of them, which is what made the
    headline figure so much larger than the estate actually is.

    By default this is the whole estate: every host any tool reports as up,
    including the ones Dynatrace has discovered without a OneAgent — they are
    still real servers that are running. Set
    ``ACTIVE_SERVERS_MONITORED_ONLY=true`` to narrow it to hosts something is
    actually monitoring, which then matches the per-platform card exactly.
    """
    stmt = select(func.count(distinct(_device_key()))).where(
        Host.status == HostStatus.up
    )
    if settings.active_servers_monitored_only:
        stmt = stmt.where(_monitored_only())
    return db.scalar(stmt) or 0


def _critical_alert_count(db: Session, settings: Settings) -> int:
    """Active alerts each tool itself calls most severe (Disaster / Critical).

    Counting the unified 1-5 scale pulled in every platform's top tier at once,
    which produced a number nobody could act on. Matching each tool's own label
    keeps the tile to what a person would recognise as critical.
    """
    labels = settings.critical_alert_label_set
    stmt = select(func.count(Alert.id)).where(Alert.resolved.is_(False))
    if labels:
        stmt = stmt.where(func.lower(Alert.severity_label).in_(labels))
    else:  # no labels configured -> fall back to the unified top severity
        stmt = stmt.where(Alert.severity_int == 5)
    return db.scalar(stmt) or 0


def _native_severity_breakdown(db: Session) -> list[dict]:
    """Active alerts grouped by platform and by each tool's OWN severity label.

    The unified 1-5 scale is right for sorting one mixed list, but it hides what
    each tool actually said: 'Disaster', 'Availability' and 'Major' all collapse
    into the same bucket. This returns them as the tools name them, one group
    per platform, most severe first.
    """
    rows = db.execute(
        select(
            Alert.source_platform,
            Alert.severity_label,
            Alert.severity_int,
            func.count(Alert.id),
        )
        .where(Alert.resolved.is_(False))
        .group_by(Alert.source_platform, Alert.severity_label, Alert.severity_int)
    ).all()

    grouped: dict[str, dict] = {}
    for platform, label, sev, count in rows:
        key = _enum_value(platform)
        entry = grouped.setdefault(key, {"platform": key, "total": 0, "levels": []})
        entry["total"] += int(count)
        entry["levels"].append(
            {
                "label": label or severity_label(int(sev or 1)),
                "severity_int": int(sev or 1),
                "count": int(count),
            }
        )
    for entry in grouped.values():
        entry["levels"].sort(key=lambda lv: (-lv["severity_int"], lv["label"]))
    return sorted(grouped.values(), key=lambda e: -e["total"])


def _per_platform(rows: list[tuple]) -> list[PlatformHostCount]:
    """Hosts per platform (total + down), rolled up from :func:`_host_rollup`.

    Dynatrace is counted differently on purpose: its entity API returns every
    host it has *discovered*, including ones with no OneAgent on them, so a raw
    count does not match the figure on Dynatrace's own deployment page. Only
    hosts with an agent are counted here. Every other platform reports what it
    monitors, so their totals are unchanged.
    """
    by_status: dict[str, dict[str, int]] = {}
    discovered: dict[str, int] = {}
    for _instance, platform, status, agent, count in rows:
        key = _enum_value(platform)
        n = int(count)
        discovered[key] = discovered.get(key, 0) + n
        if key == "dynatrace" and agent is not True:
            continue  # discovered, but no OneAgent — not a monitored host
        bucket = by_status.setdefault(key, {})
        state = _enum_value(status)
        bucket[state] = bucket.get(state, 0) + n
    return [
        PlatformHostCount(
            platform=p,
            total=sum(by_status.get(p, {}).values()),
            up=by_status.get(p, {}).get("up", 0),
            down=by_status.get(p, {}).get("down", 0),
            unknown=by_status.get(p, {}).get("unknown", 0),
            disabled=by_status.get(p, {}).get("disabled", 0),
            discovered=discovered.get(p, 0),
        )
        for p in PLATFORM_ORDER
    ]


def _agent_stats(rows: list[tuple]) -> list[dict]:
    """Per-instance monitoring-agent health, derived from host status.

    Each host's status reflects whether its monitoring agent is reporting
    (Zabbix agent / Dynatrace OneAgent / NNMi SNMP). A "problem" agent is one
    that is down or unknown (disabled hosts are excluded — intentionally off).
    Returns one dict per instance, most-problematic first.
    """
    agg: dict[str, dict] = {}
    for instance, platform, status, _agent, count in rows:
        entry = agg.setdefault(
            instance or "—",
            {
                "instance": instance or "—",
                "platform": getattr(platform, "value", str(platform)),
                "up": 0,
                "down": 0,
                "unknown": 0,
                "disabled": 0,
            },
        )
        key = status.value if hasattr(status, "value") else str(status)
        entry[key] = entry.get(key, 0) + int(count)

    out: list[dict] = []
    for entry in agg.values():
        entry["total"] = (
            entry["up"] + entry["down"] + entry["unknown"] + entry["disabled"]
        )
        entry["problems"] = entry["down"] + entry["unknown"]
        entry["has_problem"] = entry["problems"] > 0
        out.append(entry)
    out.sort(key=lambda e: (-e["problems"], e["instance"]))
    return out


def _annotate_agent_alerts(db: Session, hosts: list[Host]) -> None:
    """Attach ``alert_count`` and ``max_sev`` (active alerts) to each host.

    Alerts are matched to a host by (source_instance, host_hostname). Only the
    hosts on the current page are looked up, so this stays cheap.
    """
    for h in hosts:
        h.alert_count = 0  # type: ignore[attr-defined]
        h.max_sev = 0  # type: ignore[attr-defined]
    if not hosts:
        return
    hostnames = list({h.hostname for h in hosts})
    rows = db.execute(
        select(
            Alert.source_instance,
            Alert.host_hostname,
            func.count(Alert.id),
            func.max(Alert.severity_int),
        )
        .where(Alert.resolved.is_(False), Alert.host_hostname.in_(hostnames))
        .group_by(Alert.source_instance, Alert.host_hostname)
    ).all()
    counts = {
        (inst, hn): (int(cnt), int(sev or 0)) for inst, hn, cnt, sev in rows
    }
    for h in hosts:
        cnt, sev = counts.get((h.source_instance, h.hostname), (0, 0))
        h.alert_count = cnt  # type: ignore[attr-defined]
        h.max_sev = sev  # type: ignore[attr-defined]


def _annotate_sibling_ips(db: Session, hosts: list[Host]) -> None:
    """Attach ``ip_coverage`` — the OTHER IPs of the same physical server.

    For each host, we gather every IP that belongs to the same physical
    server (from its own ip_all + entity_id siblings' ip/ip_all), exclude
    the host's own primary IP, then look up which platforms/instances
    monitor each of those other IPs.

    Example result on a Zabbix-68 host whose primary is 10.190.0.238:
        Other IPs: 10.19.69.160 (Dynatrace-IT)
    meaning the same server also has 10.19.69.160, monitored on Dynatrace.
    """
    for h in hosts:
        h.ip_coverage = []  # type: ignore[attr-defined]
    if not hosts:
        return

    # --- Step 1: collect ALL IPs for each host's physical server ----------
    # From the host's own ip_all …
    server_ips: dict[int, set[str]] = {}  # host.id -> set of all server IPs
    eids: set[int] = set()
    for h in hosts:
        ips: set[str] = set()
        if h.ip:
            ips.add(h.ip.strip())
        if h.ip_all:
            for a in h.ip_all.split(","):
                a = a.strip()
                if a:
                    ips.add(a)
        server_ips[h.id] = ips
        if h.entity_id is not None:
            eids.add(h.entity_id)

    # … and from entity_id siblings (same physical server on other tools).
    if eids:
        siblings = db.execute(
            select(Host.entity_id, Host.ip, Host.ip_all)
            .where(Host.entity_id.in_(eids))
        ).all()
        eid_ips: dict[int, set[str]] = {}
        for eid, sip, sip_all in siblings:
            bag = eid_ips.setdefault(eid, set())
            if sip:
                bag.add(sip.strip())
            if sip_all:
                for a in sip_all.split(","):
                    a = a.strip()
                    if a:
                        bag.add(a)
        for h in hosts:
            if h.entity_id is not None and h.entity_id in eid_ips:
                server_ips[h.id] |= eid_ips[h.entity_id]

    # --- Step 2: find who monitors each "other" IP -----------------------
    other_ips: set[str] = set()
    for h in hosts:
        primary = (h.ip or "").strip()
        for ip in server_ips.get(h.id, set()):
            if ip != primary:
                other_ips.add(ip)
    if not other_ips:
        return

    # Query: which Host rows have one of these IPs as their primary?
    rows = db.execute(
        select(Host.ip, Host.source_platform, Host.source_instance)
        .where(Host.ip.in_(other_ips))
    ).all()
    ip_monitors: dict[str, list[dict]] = {}
    for ip, plat, inst in rows:
        pv = plat.value if hasattr(plat, "value") else str(plat)
        ip_monitors.setdefault(ip.strip(), []).append(
            {"platform": pv, "instance": inst or ""}
        )
    # Also check ip_all for hosts that list these IPs as secondary.
    for ip_addr in list(other_ips):
        extra = db.execute(
            select(Host.source_platform, Host.source_instance)
            .where(
                Host.ip_all.isnot(None),
                Host.ip_all.contains(ip_addr),
                Host.ip != ip_addr,
            )
        ).all()
        for plat, inst in extra:
            pv = plat.value if hasattr(plat, "value") else str(plat)
            key = f"{pv}:{inst}"
            existing = ip_monitors.get(ip_addr, [])
            if not any(f"{e['platform']}:{e['instance']}" == key for e in existing):
                ip_monitors.setdefault(ip_addr, []).append(
                    {"platform": pv, "instance": inst or ""}
                )

    # --- Step 3: attach to each host -------------------------------------
    for h in hosts:
        primary = (h.ip or "").strip()
        coverage = []
        for ip_addr in sorted(server_ips.get(h.id, set())):
            if ip_addr == primary:
                continue
            monitors = ip_monitors.get(ip_addr, [])
            coverage.append({"ip": ip_addr, "monitors": monitors})
        h.ip_coverage = coverage  # type: ignore[attr-defined]


def _agent_alerts(db: Session, instance: str, hostname: str) -> list[Alert]:
    """Active alerts for one agent (host), most severe first."""
    stmt = (
        select(Alert)
        .options(defer(Alert.raw_payload))
        .where(
            Alert.resolved.is_(False),
            Alert.source_instance == instance,
            Alert.host_hostname == hostname,
        )
        .order_by(Alert.severity_int.desc(), Alert.started_at.desc().nullslast())
    )
    return list(db.scalars(stmt).all())


def _donut_gradient(buckets: list[SeverityBucket]) -> str:
    """Build a CSS conic-gradient stop list for the severity donut."""
    total = sum(b.count for b in buckets)
    if total == 0:
        return "var(--surface-3) 0 100%"
    stops: list[str] = []
    acc = 0.0
    for b in buckets:
        if b.count == 0:
            continue
        start = acc / total * 100
        acc += b.count
        end = acc / total * 100
        stops.append(f"var(--sev{b.severity_int}) {start:.3f}% {end:.3f}%")
    return ", ".join(stops)


def _host_status_counts(rows: list[tuple]) -> dict[str, int]:
    """Host counts keyed by normalized status, from :func:`_host_rollup`."""
    counts: dict[str, int] = {}
    for _instance, _platform, status, _agent, count in rows:
        key = _enum_value(status)
        counts[key] = counts.get(key, 0) + int(count)
    return {
        "up": counts.get("up", 0),
        "down": counts.get("down", 0),
        "unknown": counts.get("unknown", 0),
        "disabled": counts.get("disabled", 0),
    }


def _shared_ips_stmt():
    """SELECT of IPs monitored by 2+ distinct instances (device overlap)."""
    return (
        select(Host.ip)
        .where(Host.ip.isnot(None), Host.ip != "")
        .group_by(Host.ip)
        .having(func.count(distinct(Host.source_instance)) > 1)
    )


def _shared_hosts_count(db: Session) -> int:
    """Number of devices monitored by more than one instance (SQL, cheap)."""
    return db.scalar(select(func.count()).select_from(_shared_ips_stmt().subquery())) or 0


def _shared_ranked_stmt():
    """Shared IPs ranked by share count desc, hostname asc — all in SQL.

    ``cnt`` = number of distinct instances the device is monitored by. Ordered so
    the most-shared devices come first (tie-break alphabetically). Paginated with
    LIMIT/OFFSET so only one page of IPs is ever materialized.
    """
    cnt = func.count(distinct(Host.source_instance))
    return (
        select(Host.ip.label("ip"), cnt.label("cnt"))
        .where(Host.ip.isnot(None), Host.ip != "")
        .group_by(Host.ip)
        .having(cnt > 1)
        .order_by(cnt.desc(), func.min(Host.hostname).asc())
    )


def _shared_host_groups(
    db: Session, page: int = 1
) -> tuple[list[dict], int, int, int]:
    """Return (groups, total, page, pages) for the shared-devices page.

    Ranking and pagination happen entirely in SQL; only the current page's hosts
    are loaded into Python. Group order follows the SQL rank (share count desc,
    hostname asc).
    """
    total = _shared_hosts_count(db)
    page, pages, offset = _paginate(page, total)

    ranked = db.execute(
        _shared_ranked_stmt().limit(PAGE_SIZE).offset(offset)
    ).all()
    ips = [r.ip for r in ranked]
    if not ips:
        return [], total, page, pages

    # Only the five columns the shared table renders — these rows exist purely
    # to be grouped and displayed, so loading whole Host entities (payload JSON
    # included) for every instance sharing each IP was pure waste.
    hosts = list(
        db.scalars(
            select(Host)
            .options(defer(Host.raw_payload), defer(Host.metrics))
            .where(Host.ip.in_(ips))
        ).all()
    )
    by_ip: dict[str, list[Host]] = {}
    for h in hosts:
        by_ip.setdefault(str(h.ip), []).append(h)

    groups: list[dict] = []
    for r in ranked:  # preserve the SQL rank order
        members = by_ip.get(str(r.ip), [])
        instances = {m.source_instance for m in members}
        if len(instances) < 2:
            continue
        members = sorted(
            members, key=lambda m: (m.source_platform.value, m.source_instance)
        )
        groups.append(
            {
                "ip": r.ip,
                "hostname": members[0].hostname,
                "members": members,
                "instance_count": len(instances),
                "platforms": sorted({m.source_platform.value for m in members}),
            }
        )
    return groups, total, page, pages


def _recent_critical(db: Session, limit: int = 6) -> list[Alert]:
    stmt = (
        select(Alert)
        .options(defer(Alert.raw_payload))
        .where(Alert.resolved.is_(False))
        .order_by(Alert.severity_int.desc(), Alert.started_at.desc().nullslast())
        .limit(limit)
    )
    return list(db.scalars(stmt).all())


def _overview_context(db: Session, settings: Settings) -> dict:
    # One host rollup and one alert rollup feed every tile on this page. The
    # totals below used to be five more aggregate queries; they are all just
    # sums of what these two already returned.
    rows = _host_rollup(db)
    buckets = _severity_buckets(db)

    status_counts = _host_status_counts(rows)
    per_platform = _per_platform(rows)
    agent_stats = _agent_stats(rows)
    max_total = max((p.total for p in per_platform), default=0) or 1
    # The same population the headline tile counts, but WITHOUT deduplication.
    # Showing both makes the gap between them read as duplicates rather than as
    # two numbers that disagree.
    active_rows = sum(p.up for p in per_platform)
    if not settings.active_servers_monitored_only:
        # The tile counts every running host, so its companion figure has to
        # include the discovered-but-unmonitored ones too.
        active_rows += sum(
            int(count)
            for _inst, platform, status, agent, count in rows
            if _enum_value(platform) == "dynatrace"
            and agent is not True
            and _enum_value(status) == HostStatus.up.value
        )
    total_hosts = sum(status_counts.values())
    active_alerts = sum(b.count for b in buckets)
    return {
        "total_hosts": total_hosts,
        # The headline tile: distinct devices that are up and monitored, counted
        # once even when several tools watch the same server.
        "active_hosts": _distinct_active_hosts(db, settings),
        "active_rows": active_rows,
        "status_counts": status_counts,
        "hosts_up": status_counts["up"],
        "hosts_down": status_counts["down"],
        "active_alerts": active_alerts,
        "critical_alerts": _critical_alert_count(db, settings),
        "critical_labels": sorted(settings.critical_alert_label_set),
        "severity_by_platform": _native_severity_breakdown(db),
        "show_host_status_row": settings.show_host_status_row,
        "per_platform": per_platform,
        "platform_max": max_total,
        "severity_buckets": buckets,
        "donut_gradient": _donut_gradient(buckets),
        "recent_critical": _recent_critical(db),
        "shared_count": _shared_hosts_count(db),
        "agent_stats": agent_stats,
        "agent_problem_total": sum(a["problems"] for a in agent_stats),
        "agent_problem_instances": sum(1 for a in agent_stats if a["has_problem"]),
        "capacity_risks": risk_counts(db),
        "collectors": get_collector_statuses(db, settings),
    }


def _service_wanted(value: str | None) -> str | None:
    """Normalise a service / group filter value; ``None`` means "no filter"."""
    if value is None:
        return None
    value = value.strip()
    return value if value and value.lower() != "all" else None


def _service_clause(value: str):
    """Case-insensitive substring match on the host's service / group name.

    Substring rather than equality: a Zabbix host carries every group it is in
    as one comma-joined string, so equality would only match a host whose
    *entire* group list is the one name typed. Substring finds "Billing"
    inside "Billing, Linux servers", which is what the operator means.

    ``%`` and ``_`` are escaped so a group named ``CRM_Prod`` matches itself
    and not ``CRM-Prod`` as well.
    """
    needle = value.strip().lower()
    for ch in ("\\", "%", "_"):
        needle = needle.replace(ch, "\\" + ch)
    return func.lower(func.coalesce(Host.group_name, "")).like(
        f"%{needle}%", escape="\\"
    )


def _split_groups(value: object) -> list[str]:
    """Individual group names out of one stored ``group_name``.

    Zabbix stores every group a host belongs to as one comma-joined string, so
    a raw value is a combination ("Billing, Linux servers"), not a service.
    """
    return [p.strip() for p in str(value).split(",") if p.strip()]


def _service_catalog(db: Session) -> dict[str, dict]:
    """Service / group names per source instance, for the filter's menu.

    ``{instance: {"platform": "zabbix", "names": ["Billing", ...]}}`` — shaped
    so the browser can narrow the list to whatever platform tab and instance
    the user has picked without another request: a Dynatrace operator should
    be offered Dynatrace host groups, not Zabbix ones.

    One indexed DISTINCT over (platform, instance, group_name), split back into
    individual names and de-duplicated case-insensitively within an instance.
    Runs on full page loads only, never on the HTMX partial refreshes.
    """
    catalog: dict[str, dict] = {}
    seen: dict[str, dict[str, str]] = {}
    for platform, instance, value in db.execute(
        select(Host.source_platform, Host.source_instance, Host.group_name)
        .where(Host.group_name.is_not(None))
        .distinct()
    ):
        inst = instance or ""
        entry = catalog.setdefault(
            inst, {"platform": _enum_value(platform), "names": []}
        )
        names = seen.setdefault(inst, {})
        for name in _split_groups(value):
            if name.lower() not in names:
                names[name.lower()] = name
                entry["names"].append(name)
    for entry in catalog.values():
        entry["names"].sort(key=str.lower)
    return dict(sorted(catalog.items(), key=lambda kv: kv[0].lower()))


def _service_names(db: Session) -> list[str]:
    """Every distinct service / group name across all sources, sorted."""
    seen: dict[str, str] = {}
    for entry in _service_catalog(db).values():
        for name in entry["names"]:
            seen.setdefault(name.lower(), name)
    return sorted(seen.values(), key=str.lower)


def _hosts_stmt(
    q: str | None,
    platform: str | None,
    status: str | None,
    instance: str | None,
    group: str | None = "all",
    date_from: datetime | None = None,
    date_to: datetime | None = None,
):
    """Build the filtered (unordered, unlimited) host SELECT.

    ``group`` is the service / group filter — see :func:`_service_clause`.

    ``raw_payload`` holds the entire source record (for Zabbix, the full
    host.get response including interfaces, tags and inventory) and nothing
    downstream reads it — not a template, not a schema, not an export. Deferring
    it saves loading and JSON-decoding it 300 times per page render.
    """
    stmt = select(Host).options(defer(Host.raw_payload))
    if platform and platform != "all":
        stmt = stmt.where(Host.source_platform == platform)
    if instance and instance != "all":
        stmt = stmt.where(Host.source_instance == instance)
    service = _service_wanted(group)
    if service:
        stmt = stmt.where(_service_clause(service))
    if date_from is not None:
        stmt = stmt.where(Host.last_seen >= date_from)
    if date_to is not None:
        stmt = stmt.where(Host.last_seen <= date_to)
    if status == "issues":
        # A problem agent: down or unknown (disabled hosts are intentional).
        stmt = stmt.where(
            Host.status.in_([HostStatus.down, HostStatus.unknown])
        )
    elif status and status != "all":
        stmt = stmt.where(Host.status == status)
    if q:
        terms = [t.strip().lower() for t in q.split(",") if t.strip()]
        if not terms:
            pass
        elif len(terms) == 1:
            like = f"%{terms[0]}%"
            stmt = stmt.where(
                func.lower(Host.hostname).like(like)
                | func.lower(func.coalesce(Host.ip, "")).like(like)
                | func.lower(func.coalesce(Host.ip_all, "")).like(like)
                | func.lower(func.coalesce(Host.group_name, "")).like(like)
                | func.lower(func.coalesce(Host.source_instance, "")).like(like)
            )
        else:
            from sqlalchemy import or_
            clauses = []
            for t in terms:
                like = f"%{t}%"
                clauses.append(
                    func.lower(Host.hostname).like(like)
                    | func.lower(func.coalesce(Host.ip, "")).like(like)
                    | func.lower(func.coalesce(Host.ip_all, "")).like(like)
                    | func.lower(func.coalesce(Host.group_name, "")).like(like)
                    | func.lower(func.coalesce(Host.source_instance, "")).like(like)
                )
            stmt = stmt.where(or_(*clauses))
    return stmt


def _hosts_query(
    db: Session,
    q: str | None,
    platform: str | None,
    status: str | None,
    sort: str,
    order: str,
    instance: str | None = "all",
    page: int | None = 1,
    group: str | None = "all",
    date_from: datetime | None = None,
    date_to: datetime | None = None,
) -> tuple[list[Host], int, int, int]:
    """Return (rows, total, page, pages) — one page of the filtered hosts."""
    stmt = _hosts_stmt(q, platform, status, instance, group, date_from, date_to)
    total = _count_of(db, stmt)
    page, pages, offset = _paginate(page, total)
    sort_cols = {
        "hostname": Host.hostname,
        "ip": Host.ip,
        "platform": Host.source_platform,
        "instance": Host.source_instance,
        "status": Host.status,
        "group": Host.group_name,
        "last_seen": Host.last_seen,
        "cpu": Host.cpu_pct,
        "mem": Host.mem_pct,
        "disk": Host.disk_pct,
    }
    col = sort_cols.get(sort, Host.hostname)
    stmt = (
        stmt.order_by(col.desc() if order == "desc" else col.asc())
        .offset(offset)
        .limit(PAGE_SIZE)
    )
    return list(db.scalars(stmt).all()), total, page, pages


def _alerts_filtered_stmt(
    q: str | None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    state: str = "active",
    group: str | None = None,
    platform: str = "all",
    instance: str = "all",
):
    """Alerts SELECT with search + optional started_at range (all in SQL).

    ``state`` selects the lifecycle bucket: ``active`` (unresolved, the default),
    ``resolved`` (history), or ``all`` (both — useful for historical exports).

    ``group`` narrows to alerts on hosts in a service / group. An alert carries
    no group of its own, so it is matched to its host — by the host's external
    id first (Dynatrace problems name a service, not the host) and by hostname
    otherwise — on the same platform and instance, then the host's group is
    tested with :func:`_service_clause`.

    ``raw_payload`` is deferred for the same reason as on hosts: it is written
    by the collectors and read by nothing.
    """
    stmt = select(Alert).options(defer(Alert.raw_payload))
    if state == "active":
        stmt = stmt.where(Alert.resolved.is_(False))
    elif state == "resolved":
        stmt = stmt.where(Alert.resolved.is_(True))
    # state == "all" -> no lifecycle filter
    service = _service_wanted(group)
    if service:
        on_host_in_service = (
            select(Host.id)
            .where(
                Host.source_platform == Alert.source_platform,
                Host.source_instance == Alert.source_instance,
                (Host.external_id == Alert.host_external_id)
                | (Host.hostname == Alert.host_hostname),
                _service_clause(service),
            )
            .exists()
        )
        stmt = stmt.where(on_host_in_service)
    if q:
        like = f"%{q.lower()}%"
        stmt = stmt.where(
            func.lower(Alert.title).like(like)
            | func.lower(func.coalesce(Alert.host_hostname, "")).like(like)
            | func.lower(func.coalesce(Alert.source_instance, "")).like(like)
            | func.lower(Alert.source_platform).like(like)
            | func.lower(Alert.severity_label).like(like)
        )
    if platform and platform != "all":
        stmt = stmt.where(Alert.source_platform == platform)
    if instance and instance != "all":
        stmt = stmt.where(Alert.source_instance == instance)
    if date_from is not None:
        stmt = stmt.where(Alert.started_at >= date_from)
    if date_to is not None:
        stmt = stmt.where(Alert.started_at <= date_to)
    return stmt


def _active_alerts(
    db: Session,
    q: str | None = None,
    page: int | None = 1,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    state: str = "active",
    group: str | None = None,
    platform: str = "all",
    instance: str = "all",
) -> tuple[list[Alert], int, int, int]:
    """Return (rows, total, page, pages) — one page of alerts for ``state``."""
    stmt = _alerts_filtered_stmt(q, date_from, date_to, state, group, platform, instance)
    total = _count_of(db, stmt)
    page, pages, offset = _paginate(page, total)
    stmt = (
        stmt.order_by(Alert.severity_int.desc(), Alert.started_at.desc().nullslast())
        .offset(offset)
        .limit(PAGE_SIZE)
    )
    rows = list(db.scalars(stmt).all())
    _attach_escalation(db, rows)
    return rows, total, page, pages


def _attach_escalation(db: Session, alerts: list[Alert]) -> None:
    """Annotate each alert with its host owner + a ready-to-send mail link.

    Sets transient (non-persisted) attributes used by the Alerts template:
    ``owner``, ``owner_email`` and ``escalate_href`` (a ``mailto:`` that opens
    Outlook with a pre-filled FYA mail to the owner). A link is produced only
    when the alert is ACTIVE, comes from Zabbix/Dynatrace (NNMi has no host
    owners), and an owner was resolved for its host.
    """
    from urllib.parse import quote

    #: Platforms whose alerts can be escalated to a server owner.
    escalatable = {SourcePlatform.zabbix, SourcePlatform.dynatrace}

    for a in alerts:  # safe defaults so the template never hits an Undefined
        a.owner = None
        a.owner_email = None
        a.escalate_href = None

    # Resolve owners by the HOST external id first (reliable — Dynatrace problems
    # name a service, not the host), then by hostname as a fallback.
    by_ext_id: dict[str, tuple[str | None, str | None]] = {}
    ext_ids = {a.host_external_id for a in alerts if a.host_external_id}
    if ext_ids:
        for ext, owner, email in db.execute(
            select(Host.external_id, Host.owner, Host.owner_email).where(
                Host.external_id.in_(ext_ids)
            )
        ):
            if ext not in by_ext_id or (owner or email):
                by_ext_id[ext] = (owner, email)

    by_name: dict[str, tuple[str | None, str | None]] = {}

    def _record(hostname: str | None, owner, email) -> None:
        key = (hostname or "").strip().lower()
        if key and (key not in by_name or (owner or email)):
            by_name[key] = (owner, email)

    owner_cols = select(Host.hostname, Host.owner, Host.owner_email)
    exact = {a.host_hostname.strip() for a in alerts if a.host_hostname}
    if exact:
        # Match on the raw column so ix_hosts_hostname is usable. Wrapping it in
        # lower() disqualifies the index and turns this into a full scan of
        # hosts — on a page that re-renders every 60s per open tab.
        for hn, owner, email in db.execute(
            owner_cols.where(Host.hostname.in_(exact))
        ):
            _record(hn, owner, email)

    # Only if some alert's hostname didn't match exactly do we pay for the
    # case-insensitive scan, and then only for the names still unresolved.
    missing = {n.lower() for n in exact} - set(by_name)
    if missing:
        for hn, owner, email in db.execute(
            owner_cols.where(func.lower(Host.hostname).in_(missing))
        ):
            _record(hn, owner, email)

    settings = get_settings()
    for a in alerts:
        owner = email = None
        if a.host_external_id and a.host_external_id in by_ext_id:
            owner, email = by_ext_id[a.host_external_id]
        if not (owner or email) and a.host_hostname:
            owner, email = by_name.get(a.host_hostname.strip().lower(), (None, None))
        a.owner, a.owner_email = owner, email
        # Only active Zabbix/Dynatrace alerts with a resolved owner get a link.
        if (
            not a.resolved
            and a.source_platform in escalatable
            and (a.owner or a.owner_email)
        ):
            a.escalate_href = _escalate_mailto(a, quote, settings)


def _escalate_mailto(alert: Alert, quote, settings: Settings) -> str:
    """Build a ``mailto:`` that drafts an FYA escalation to the host owner."""
    host = alert.host_hostname or "the affected server"
    platform = getattr(alert.source_platform, "value", str(alert.source_platform))
    started = (
        alert.started_at.strftime("%Y-%m-%d %H:%M UTC") if alert.started_at else "—"
    )
    subject = f"[Escalation] {alert.title} — {host}"
    owner_line = f"Dears ({alert.owner})," if alert.owner else "Dears,"
    body = (
        f"{owner_line}\n\n"
        "FYA — the following alert is currently active and requires your "
        "attention:\n\n"
        f"Server:   {host}\n"
        f"Problem:  {alert.title}\n"
        f"Severity: {alert.severity_label}\n"
        f"Started:  {started}\n"
        f"Source:   {platform}"
        f"{f' ({alert.source_instance})' if alert.source_instance else ''}\n\n"
        "Kindly investigate and resolve at your earliest convenience.\n\n"
        "Best regards,"
    )
    params = f"subject={quote(subject)}&body={quote(body)}"
    cc = getattr(settings, "escalation_cc", "") or ""
    if cc:
        params += f"&cc={quote(cc)}"
    return f"mailto:{quote(alert.owner_email or '')}?{params}"


# --- Full pages -------------------------------------------------------------


@router.get("/", response_class=HTMLResponse)
def overview(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    """Overview dashboard with KPI cards."""
    ctx = _overview_context(db, settings)
    ctx.update({"request": request, "active_page": "overview"})
    return templates.TemplateResponse(request, "overview.html", ctx)


def _instance_names(settings: Settings, db: Session | None = None) -> list[dict]:
    """Instances (name + platform) for filter dropdowns.

    Configured pull instances (servers.yaml) plus push instances that only exist
    in the data (e.g. SiteScope forwarders), so SiteScope shows up in the filter
    even though it isn't in the server inventory.
    """
    out = [{"name": s.name, "platform": s.platform} for s in load_servers(settings)]
    if db is not None:
        seen = {i["name"] for i in out}
        rows = db.execute(
            select(Host.source_instance, Host.source_platform)
            .where(Host.source_platform == SourcePlatform.sitescope)
            .group_by(Host.source_instance, Host.source_platform)
            .order_by(Host.source_instance)
        ).all()
        for name, platform in rows:
            if name and name not in seen:
                seen.add(name)
                out.append({"name": name, "platform": getattr(platform, "value", str(platform))})
    return out


@router.get("/hosts")
def hosts_page() -> RedirectResponse:
    """Legacy path — the Hosts view is now the Capacity view."""
    return RedirectResponse(url="/capacity", status_code=307)


# --- Favicon ----------------------------------------------------------------

#: name -> (mtime, svg) — regenerated when the logo file changes.
_FAVICON_CACHE: dict[str, tuple[float, str]] = {}

_FAVICON_FALLBACK = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="14" fill="#ffffff"/>'
    '<text x="32" y="44" font-size="34" text-anchor="middle">📊</text></svg>'
)


@router.get("/favicon.svg", include_in_schema=False)
def favicon_svg() -> Response:
    """Browser-tab icon: the logo on a white rounded card.

    Dark browser tab bars swallow logos with dark/transparent backgrounds, so
    the raw file is wrapped in a white rounded rect. The logo is inlined as a
    data URI (external references don't load in SVG favicons) and picked up
    from app/static/logo.svg or logo.png — drop a new file there and the icon
    updates on its own; no code change needed.
    """
    import base64

    static = Path(__file__).resolve().parent.parent / "static"
    for name, mime in (("logo.svg", "image/svg+xml"), ("logo.png", "image/png")):
        path = static / name
        if not path.is_file():
            continue
        mtime = path.stat().st_mtime
        cached = _FAVICON_CACHE.get(name)
        if cached is None or cached[0] != mtime:
            b64 = base64.b64encode(path.read_bytes()).decode()
            svg = (
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
                '<rect width="64" height="64" rx="14" fill="#ffffff"/>'
                f'<image x="5" y="5" width="54" height="54" '
                f'href="data:{mime};base64,{b64}" '
                'preserveAspectRatio="xMidYMid meet"/></svg>'
            )
            _FAVICON_CACHE[name] = (mtime, svg)
        return Response(
            _FAVICON_CACHE[name][1],
            media_type="image/svg+xml",
            headers={"Cache-Control": "max-age=300"},
        )
    return Response(
        _FAVICON_FALLBACK,
        media_type="image/svg+xml",
        headers={"Cache-Control": "max-age=300"},
    )


_CAPACITY_CURRENT_DEFAULT = {
    "q": "",
    "platform": "all",
    "instance": "all",
    "status": "all",
    "group": "all",
    "sort": "hostname",
    "order": "asc",
}


@router.get("/capacity", response_class=HTMLResponse)
def capacity_page(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    """Capacity view — server resource utilization for the capacity team.

    Filter to a server, instance, or group and read CPU / memory / disk
    utilization plus an aggregate rollup (averages, peaks, hottest host).
    """
    hosts, total, page, pages = _hosts_query(
        db, None, "all", "all", "hostname", "asc", "all", 1, "all"
    )
    return templates.TemplateResponse(
        request,
        "capacity.html",
        {
            "request": request,
            "active_page": "capacity",
            "subpage": "capacity",
            # Puts the at-risk count on the Forecasting tab, so a volume that is
            # filling is visible from here without switching views.
            "planning_risks": risk_counts(db).get("at_risk", 0),
            "hosts": hosts,
            "total": total,
            "page": page,
            "pages": pages,
            "page_size": PAGE_SIZE,
            "instances": _instance_names(settings, db),
            "services": _service_catalog(db),
            "collectors": get_collector_statuses(db, settings),
            "current": dict(_CAPACITY_CURRENT_DEFAULT),
        },
    )


@router.get("/partials/capacity", response_class=HTMLResponse)
def capacity_partial(
    request: Request,
    q: str | None = None,
    platform: str = "all",
    instance: str = "all",
    status: str = "all",
    group: str = "all",
    sort: str = "hostname",
    order: str = "asc",
    page: int = 1,
    date_from: str | None = None,
    date_to: str | None = None,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Capacity table fragment (search / filter / group / sort / paginate).

    The date range is intentionally NOT applied to the live table: capacity is a
    current snapshot, and filtering hosts by ``last_seen`` would silently hide
    every server the moment the window didn't line up (which made the table
    "vanish" when switching platform tabs). The range drives the Excel export's
    trend window only — see ``exportCapacity()`` and ``/api/v1/capacity_report``.
    """
    hosts, total, page, pages = _hosts_query(
        db, q, platform, status, sort, order, instance, page, group
    )
    return templates.TemplateResponse(
        request,
        "partials/capacity_table.html",
        {
            "request": request,
            "hosts": hosts,
            "total": total,
            "page": page,
            "pages": pages,
            "current": {
                "q": q or "",
                "platform": platform,
                "instance": instance,
                "status": status,
                "group": group,
                "sort": sort,
                "order": order,
                "date_from": date_from or "",
                "date_to": date_to or "",
            },
        },
    )


@router.get("/partials/capacity/zabbix-detail", response_class=HTMLResponse)
def capacity_zabbix_detail_partial(
    request: Request,
    instance: str,
    hostid: str,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    """Lazily-loaded Zabbix capacity detail for one host (cached per interval).

    Loaded via HTMX only when a Zabbix server is opened, so the detail is never
    computed for rows the user never clicks.
    """
    ctx: dict = {
        "request": request, "instance": instance, "detail": None,
        "error": None, "forecasts": {},
    }
    collector = get_service().get(instance)
    if collector is None or getattr(collector, "name", "") != "zabbix":
        ctx["error"] = f"No Zabbix collector configured for '{instance}'."
    elif settings.mock_mode:
        ctx["error"] = "Detailed report needs a live Zabbix connection (MOCK_MODE is on)."
    else:
        try:
            from app.zabbix_report import host_capacity_detail

            ctx["detail"] = host_capacity_detail(collector, hostid)
        except Exception as exc:  # noqa: BLE001 — surface, never 500 the panel
            ctx["error"] = f"Could not load detail: {exc}"

    ctx["forecasts"] = _detail_forecasts(db, instance, hostid, ctx["detail"])
    return templates.TemplateResponse(request, "partials/capacity_zabbix_detail.html", ctx)


def _detail_forecasts(
    db: Session, instance: str, hostid: str, detail: dict | None
) -> dict[str, dict]:
    """Forecast lines for the Capacity detail panel, keyed as the panel renders.

    Keys are ``"memory"``, ``"cpu"`` and the filesystem *labels the panel is
    already showing* — matched through the same normalization the sampler used,
    so ``FS [/var]`` in the live detail finds the ``/var`` series in the table.
    Never raises: the panel is a convenience and must not 500 over a forecast.
    """
    from app.capacity_history import normalize_subject

    try:
        host = db.scalars(
            select(Host).where(
                Host.source_platform == SourcePlatform.zabbix,
                Host.source_instance == instance,
                Host.external_id == str(hostid),
            )
        ).first()
        if host is None:
            return {}
        rows = forecast_for_host(db, host.id)
    except Exception:  # noqa: BLE001 — decoration only
        return {}

    def line(row) -> dict:
        return {
            "text": describe(row),
            "classification": row.classification,
            "r_squared": row.r_squared,
        }

    out: dict[str, dict] = {}
    for kind in ("memory", "cpu"):
        row = rows.get(f"{kind}:")
        if row is not None:
            out[kind] = line(row)

    for fs in (detail or {}).get("filesystems", []) or []:
        label = fs.get("label") or ""
        row = rows.get(f"disk:{normalize_subject(label)}")
        if row is not None:
            out[label] = line(row)
    if "disk:" in rows:
        out["__disk_total__"] = line(rows["disk:"])
    return out


# --- Capacity forecasting ---------------------------------------------------

#: Order classifications by urgency, so "critical" leads however the SQL sorts.
_CLASS_RANK = {
    "critical": 0, "warning": 1, "watch": 2, "noisy": 3, "ok": 4,
    "insufficient_data": 5,
}

_FORECAST_CURRENT_DEFAULT = {
    "q": "", "platform": "all", "instance": "all", "group": "all",
    "classification": "at_risk", "kind": "all", "date_from": "", "date_to": "",
}


def _forecast_rows(
    db: Session,
    q: str | None,
    platform: str,
    instance: str,
    group: str,
    classification: str,
    kind: str,
    page: int,
) -> tuple[list[dict], int, int, int]:
    """Forecast rows joined to their hosts, filtered and paginated.

    One query: :class:`CapacityForecast` carries no host detail of its own, and
    the page needs the hostname, platform and service beside every line. Sorted
    by time-to-threshold ascending so whatever fills first is read first, with
    series that have no ETA after the ones that do.
    """
    stmt = (
        select(CapacityForecast, Host)
        .join(Host, Host.id == CapacityForecast.host_id)
    )

    if classification == "at_risk":
        stmt = stmt.where(CapacityForecast.classification.in_(AT_RISK))
    elif classification and classification != "all":
        stmt = stmt.where(CapacityForecast.classification == classification)

    if kind and kind != "all":
        stmt = stmt.where(CapacityForecast.metric_kind == kind)
    if platform and platform != "all":
        stmt = stmt.where(Host.source_platform == SourcePlatform(platform))
    if instance and instance != "all":
        stmt = stmt.where(Host.source_instance == instance)

    service = _service_wanted(group)
    if service is not None:
        stmt = stmt.where(_service_clause(service))

    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Host.hostname.ilike(like),
                Host.ip.ilike(like),
                Host.ip_all.ilike(like),
                Host.source_instance.ilike(like),
                CapacityForecast.subject.ilike(like),
            )
        )

    total = _count_of(db, stmt)
    page, pages, offset = _paginate(page, total)

    # NULL ETAs last: a series with no crossing date is not more urgent than
    # one with a date, and SQLite and PostgreSQL disagree on where NULLs sort.
    eta = CapacityForecast.days_to_threshold_90
    rows = db.execute(
        stmt.order_by(
            (eta.is_(None)).asc(), eta.asc(), CapacityForecast.current_pct.desc()
        )
        .offset(offset)
        .limit(PAGE_SIZE)
    ).all()

    out = [
        {
            "f": forecast,
            "host": host,
            "rank": _CLASS_RANK.get(forecast.classification, 9),
            "summary": describe(forecast),
            "spark": _sparkline(forecast.points),
        }
        for forecast, host in rows
    ]
    return out, total, page, pages


def _sparkline(points: list, width: int = 74, height: int = 20) -> str:
    """Inline SVG path for a series' daily points, or "" when there is nothing.

    Drawn here rather than by a chart library: the row needs a shape, not a
    chart, and shipping a plotting library for 74 pixels of trend would cost
    more than every other asset on the page combined.
    """
    values = [p[1] for p in (points or []) if isinstance(p, (list, tuple)) and len(p) > 1]
    if len(values) < 2:
        return ""
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1.0
    step = width / (len(values) - 1)
    coords = [
        f"{i * step:.1f},{height - (v - lo) / span * (height - 2) - 1:.1f}"
        for i, v in enumerate(values)
    ]
    return "M" + " L".join(coords)


@router.get("/forecast", include_in_schema=False)
@router.get("/capacity/planning", include_in_schema=False)
def forecast_redirect(classification: str = "at_risk") -> RedirectResponse:
    """Earlier addresses for this view. Both still work.

    It shipped at /forecast, moved under Capacity as /capacity/planning, and
    the tab was then renamed to Forecasting. Bookmarks from either stage
    should not break over a change of wording.
    """
    return RedirectResponse(
        f"/capacity/forecasting?classification={classification}", status_code=301
    )


@router.get("/capacity/forecasting", response_class=HTMLResponse)
def capacity_forecasting_page(
    request: Request,
    classification: str = "at_risk",
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    """Capacity planning — which volumes fill up, and roughly when.

    The second view of the Capacity section: same servers and same resources
    as the utilization table, read forward instead of now.
    """
    current = dict(_FORECAST_CURRENT_DEFAULT)
    current["classification"] = classification
    rows, total, page, pages = _forecast_rows(
        db, None, "all", "all", "all", classification, "all", 1
    )
    counts = risk_counts(db)
    return templates.TemplateResponse(
        request,
        "forecast.html",
        {
            "request": request,
            "active_page": "capacity",
            "subpage": "forecasting",
            "planning_risks": counts.get("at_risk", 0),
            "rows": rows,
            "total": total,
            "page": page,
            "pages": pages,
            "counts": counts,
            "samples": sample_count(db),
            "window_days": settings.forecast_window_days,
            "min_span_days": settings.forecast_min_span_days,
            "last_computed": db.scalar(
                select(func.max(CapacityForecast.computed_at))
            ),
            "instances": _instance_names(settings, db),
            "services": _service_catalog(db),
            "collectors": get_collector_statuses(db, settings),
            "enable_export": settings.enable_export,
            "current": current,
        },
    )


@router.get("/whatif", include_in_schema=False)
def whatif_redirect(request: Request) -> RedirectResponse:
    """The What-If view first shipped as its own sidebar tab at /whatif. It
    is the third Capacity view now; old links keep working."""
    query = request.url.query
    return RedirectResponse(
        "/capacity/whatif" + (f"?{query}" if query else ""), status_code=301
    )


@router.get("/capacity/whatif", response_class=HTMLResponse)
def capacity_whatif_page(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    """Capacity what-if - the third view of the Capacity section.

    Analysis says what a server uses now, Forecasting says where that trend
    lands, and this page says where it would land instead after a change
    (extend, free, slow the growth, move a workload). The data it needs is
    the same forecast table the Forecasting tab reads; the page itself talks
    to /api/v1/whatif/* and never fits anything on load.
    """
    counts = risk_counts(db)
    last_computed = db.scalar(select(func.max(CapacityForecast.computed_at)))
    return templates.TemplateResponse(
        request,
        "capacity_whatif.html",
        {
            "request": request,
            "active_page": "capacity",
            "subpage": "whatif",
            "planning_risks": counts.get("at_risk", 0),
            "forecast_ready": counts.get("total_series", 0) > 0,
            "samples": sample_count(db),
            "last_computed": last_computed,
            "min_span_days": settings.forecast_min_span_days,
            "instances": _instance_names(settings, db),
            "collectors": get_collector_statuses(db, settings),
        },
    )


@router.get("/partials/forecast", response_class=HTMLResponse)
def forecast_partial(
    request: Request,
    q: str | None = None,
    platform: str = "all",
    instance: str = "all",
    group: str = "all",
    classification: str = "at_risk",
    kind: str = "all",
    page: int = 1,
    date_from: str | None = None,
    date_to: str | None = None,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Forecast table fragment (search / filter / paginate)."""
    rows, total, page, pages = _forecast_rows(
        db, q, platform, instance, group, classification, kind, page
    )
    return templates.TemplateResponse(
        request,
        "partials/forecast_table.html",
        {
            "request": request,
            "rows": rows,
            "total": total,
            "page": page,
            "pages": pages,
            "current": {
                "q": q or "",
                "platform": platform,
                "instance": instance,
                "group": group,
                "classification": classification,
                "kind": kind,
                "date_from": date_from or "",
                "date_to": date_to or "",
            },
        },
    )


@router.get("/shared", response_class=HTMLResponse)
def shared_page(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    """Devices monitored by more than one instance (by shared IP)."""
    groups, total, page, pages = _shared_host_groups(db, 1)
    return templates.TemplateResponse(
        request,
        "shared.html",
        {
            "request": request,
            "active_page": "shared",
            "groups": groups,
            "total": total,
            "page": page,
            "pages": pages,
            "page_size": PAGE_SIZE,
            "collectors": get_collector_statuses(db, settings),
        },
    )


@router.get("/partials/shared", response_class=HTMLResponse)
def shared_partial(
    request: Request,
    page: int = 1,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Shared-devices list fragment (server-side paginated)."""
    groups, total, page, pages = _shared_host_groups(db, page)
    return templates.TemplateResponse(
        request,
        "partials/shared_table.html",
        {
            "request": request,
            "groups": groups,
            "total": total,
            "page": page,
            "pages": pages,
        },
    )


@router.get("/agents", response_class=HTMLResponse)
def agents_page(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    """Agents (monitored hosts) with their status and the alerts on each."""
    hosts, total, page, pages = _hosts_query(
        db, None, "all", "all", "hostname", "asc", "all", 1
    )
    _annotate_agent_alerts(db, hosts)
    _annotate_sibling_ips(db, hosts)
    return templates.TemplateResponse(
        request,
        "agents.html",
        {
            "request": request,
            "active_page": "agents",
            "hosts": hosts,
            "total": total,
            "page": page,
            "pages": pages,
            "page_size": PAGE_SIZE,
            "instances": _instance_names(settings, db),
            "services": _service_catalog(db),
            "collectors": get_collector_statuses(db, settings),
            "current": {
                "q": "",
                "platform": "all",
                "instance": "all",
                "status": "all",
                "group": "all",
                "sort": "hostname",
                "order": "asc",
            },
        },
    )


@router.get("/partials/agents", response_class=HTMLResponse)
def agents_partial(
    request: Request,
    q: str | None = None,
    platform: str = "all",
    instance: str = "all",
    status: str = "all",
    group: str = "all",
    sort: str = "hostname",
    order: str = "asc",
    page: int = 1,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Agents table fragment (search / filter / service / sort / paginate)."""
    hosts, total, page, pages = _hosts_query(
        db, q, platform, status, sort, order, instance, page, group
    )
    _annotate_agent_alerts(db, hosts)
    _annotate_sibling_ips(db, hosts)
    return templates.TemplateResponse(
        request,
        "partials/agents_table.html",
        {
            "request": request,
            "hosts": hosts,
            "total": total,
            "page": page,
            "pages": pages,
            "current": {
                "q": q or "",
                "platform": platform,
                "instance": instance,
                "status": status,
                "group": group,
                "sort": sort,
                "order": order,
            },
        },
    )


@router.get("/partials/agent-detail", response_class=HTMLResponse)
def agent_detail_partial(
    request: Request,
    instance: str,
    hostname: str,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Full detail for one agent: its host record + the active alerts on it."""
    host = db.scalar(
        select(Host).where(
            Host.source_instance == instance, Host.hostname == hostname
        )
    )
    if host:
        _annotate_sibling_ips(db, [host])
    return templates.TemplateResponse(
        request,
        "partials/agent_detail.html",
        {
            "request": request,
            "host": host,
            "instance": instance,
            "hostname": hostname,
            "alerts": _agent_alerts(db, instance, hostname),
        },
    )


#: UI "view" -> the platform that owns that kind of topology graph.
_TOPO_VIEWS = {
    "network": {
        "platform": SourcePlatform.nnmi,
        "label": "Network topology",
        "source": "NNMi",
        "node_word": "Devices",
        "edge_word": "L2 connections",
    },
    "service": {
        "platform": SourcePlatform.dynatrace,
        "label": "Service map",
        "source": "Dynatrace",
        "node_word": "Services",
        "edge_word": "Dependencies",
    },
}


def _topology_instances(db: Session, platform: SourcePlatform) -> list[dict]:
    """Instances (with node counts) that currently have topology for a platform."""
    rows = db.execute(
        select(
            TopologyNode.source_instance, func.count(TopologyNode.id)
        )
        .where(TopologyNode.source_platform == platform)
        .group_by(TopologyNode.source_instance)
        .order_by(TopologyNode.source_instance)
    ).all()
    return [{"name": inst, "nodes": int(cnt)} for inst, cnt in rows]


@router.get("/topology", response_class=HTMLResponse)
def topology_page(
    request: Request,
    view: str = "network",
    instance: str | None = None,
    # Table first, deliberately. The graph renders every node and edge through
    # Cytoscape's force layout, which pins a CPU core for as long as it takes to
    # settle — on a large NNMi map that hangs a laptop. The table shows the same
    # data instantly; the graph is one click away for anyone who wants it.
    mode: str = "table",
    sub: str = "unified",
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    """Topology views: NNMi network map + Dynatrace unified service map.

    Two view types (network / service), each viewable as a **table** or an
    interactive **graph**. The service table has sub-views matching the export
    sheets (unified / app→app / service→service). Gated behind
    ``ENABLE_TOPOLOGY`` (default off) so the user turns it on themselves.
    """
    if not settings.enable_topology:
        return templates.TemplateResponse(
            request,
            "topology.html",
            {"request": request, "active_page": "topology", "enabled": False},
        )

    if view not in _TOPO_VIEWS:
        view = "network"
    if mode not in ("graph", "table"):
        mode = "table"
    if sub not in ("unified", "app", "service"):
        sub = "unified"
    meta = _TOPO_VIEWS[view]
    platform = meta["platform"]

    instances = _topology_instances(db, platform)
    names = [i["name"] for i in instances]
    if instance not in names:
        instance = names[0] if names else None

    nodes: list[TopologyNode] = []
    edges: list[TopologyEdge] = []
    if instance:
        nodes, edges = load_topology(db, platform, instance)

    ctx = {
        "request": request,
        "active_page": "topology",
        "enabled": True,
        "view": view,
        "mode": mode,
        "sub": sub,
        "meta": meta,
        "views": _TOPO_VIEWS,
        "instance": instance,
        "instances": instances,
        "nodes": nodes,
        "node_count": len(nodes),
    }

    if view == "network":
        connections = nnmi_connection_rows(edges)
        ctx.update({"connections": connections, "edge_count": len(connections)})
    else:
        unified = dynatrace_unified_rows(edges)
        ctx.update(
            {
                "unified": unified,
                "app2app": dynatrace_app_rows(unified),
                "svc2svc": dynatrace_service_rows(unified),
                "edge_count": len(unified),
            }
        )

    return templates.TemplateResponse(request, "topology.html", ctx)


@router.get("/dependency-graph", response_class=HTMLResponse)
def dependency_graph_page(
    request: Request,
    entity_id: int | None = None,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    """Correlation Phase 3: the resolved-entity dependency/impact graph.

    Deliberately a thin shell — the actual dependencies/impact fetch and
    Cytoscape render happen client-side against /api/v1/topology/*, same
    pattern as the Topology page's graph mode. Gated behind
    ``ENABLE_DEPENDENCY_GRAPH`` (default off), same convention as every
    other optional nav tab.
    """
    if not settings.enable_dependency_graph:
        return templates.TemplateResponse(
            request,
            "dependency_graph.html",
            {"request": request, "active_page": "dependency_graph", "enabled": False},
        )

    root: CanonicalEntity | None = db.get(CanonicalEntity, entity_id) if entity_id else None
    has_any_entity = db.scalar(select(CanonicalEntity.id).limit(1)) is not None

    return templates.TemplateResponse(
        request,
        "dependency_graph.html",
        {
            "request": request,
            "active_page": "dependency_graph",
            "enabled": True,
            "root": root,
            "has_any_entity": has_any_entity,
        },
    )


@router.get("/incidents", response_class=HTMLResponse)
def incidents_page(
    request: Request, settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    """Legacy incidents route — redirect to the new Correlation page."""
    return RedirectResponse("/correlation", status_code=301)


@router.get("/correlation", response_class=HTMLResponse)
def correlation_page(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    """Correlation v2: cross-platform root cause analysis."""
    if not settings.enable_incidents:
        return templates.TemplateResponse(
            request, "correlation.html",
            {"request": request, "active_page": "correlation", "enabled": False,
             "groups": [], "uncorrelated": [], "instances": [],
             "current": {"state": "active", "platform": "all", "instance": "all"}},
        )
    from app.correlation_v2 import correlate_alerts
    import logging, traceback, math
    corr_error = None
    try:
        all_groups, uncorrelated = correlate_alerts(db, state="active")
    except Exception as exc:
        logging.getLogger(__name__).exception("correlation_v2 failed")
        all_groups, uncorrelated = [], []
        corr_error = f"{type(exc).__name__}: {exc}"
    try:
        instances = _instance_names(settings, db)
    except Exception:
        instances = []
    manual_incidents = db.execute(
        select(ManualIncident)
        .where(ManualIncident.status == ManualIncidentStatus.open)
        .order_by(ManualIncident.start_time.desc())
    ).scalars().all()
    business_services = db.execute(
        select(BusinessService).where(BusinessService.enabled == True)
        .order_by(BusinessService.name)
    ).scalars().all()
    per_page = 50
    total_groups = len(all_groups)
    total_pages = max(1, math.ceil(total_groups / per_page))
    groups = all_groups[:per_page]
    return templates.TemplateResponse(
        request, "correlation.html",
        {
            "request": request,
            "active_page": "correlation",
            "enabled": True,
            "groups": groups,
            "uncorrelated": uncorrelated,
            "instances": instances,
            "corr_error": corr_error,
            "manual_incidents": manual_incidents,
            "business_services": business_services,
            "page": 1,
            "per_page": per_page,
            "total_groups": total_groups,
            "total_pages": total_pages,
            "current": {"state": "active", "platform": "all", "instance": "all",
                        "severity_min": "", "q": ""},
        },
    )


@router.get("/alerts", response_class=HTMLResponse)
def alerts_page(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    """Alerts table page (defaults to the active/unresolved bucket)."""
    alerts, total, page, pages = _active_alerts(db, None, 1, state="active")
    return templates.TemplateResponse(
        request,
        "alerts.html",
        {
            "request": request,
            "active_page": "alerts",
            "alerts": alerts,
            "total": total,
            "page": page,
            "pages": pages,
            "page_size": PAGE_SIZE,
            "current": {
                "date_from": "",
                "date_to": "",
                "state": "active",
                "group": "",
                "platform": "all",
                "instance": "all",
            },
            "instances": _instance_names(settings, db),
            "services": _service_catalog(db),
            "collectors": get_collector_statuses(db, settings),
        },
    )


# --- HTMX partials ----------------------------------------------------------


@router.get("/partials/overview", response_class=HTMLResponse)
def overview_partial(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    """KPI cards fragment (polled every 60s)."""
    ctx = _overview_context(db, settings)
    ctx["request"] = request
    return templates.TemplateResponse(request, "partials/overview_cards.html", ctx)


@router.get("/partials/hosts", response_class=HTMLResponse)
def hosts_partial(
    request: Request,
    q: str | None = None,
    platform: str = "all",
    instance: str = "all",
    status: str = "all",
    sort: str = "hostname",
    order: str = "asc",
    page: int = 1,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Hosts table fragment (live search / filter / sort / paginate)."""
    hosts, total, page, pages = _hosts_query(
        db, q, platform, status, sort, order, instance, page
    )
    return templates.TemplateResponse(
        request,
        "partials/hosts_table.html",
        {
            "request": request,
            "hosts": hosts,
            "total": total,
            "page": page,
            "pages": pages,
            "page_size": PAGE_SIZE,
            "current": {
                "q": q or "",
                "platform": platform,
                "instance": instance,
                "status": status,
                "sort": sort,
                "order": order,
            },
        },
    )


@router.get("/partials/alerts", response_class=HTMLResponse)
def alerts_partial(
    request: Request,
    q: str | None = None,
    page: int = 1,
    date_from: str | None = None,
    date_to: str | None = None,
    state: str = "active",
    group: str | None = None,
    platform: str = "all",
    instance: str = "all",
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Alerts table fragment (search + state + service + date range + paginate)."""
    df, dt = parse_dt(date_from), parse_dt(date_to)
    alerts, total, page, pages = _active_alerts(
        db, q, page, df, dt, state, group, platform, instance,
    )
    return templates.TemplateResponse(
        request,
        "partials/alerts_table.html",
        {
            "request": request,
            "alerts": alerts,
            "total": total,
            "page": page,
            "pages": pages,
            "page_size": PAGE_SIZE,
            "current": {
                "date_from": date_from or "",
                "date_to": date_to or "",
                "state": state,
                "group": group or "",
                "platform": platform or "all",
                "instance": instance or "all",
            },
        },
    )


@router.get("/partials/correlation", response_class=HTMLResponse)
def correlation_partial(
    request: Request,
    q: str | None = None,
    state: str = "active",
    platform: str = "all",
    instance: str = "all",
    severity: str | None = None,
    page: int = 1,
    per_page: int = 20,
    refresh: str | None = None,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Correlation groups fragment (HTMX partial)."""
    import logging, math
    corr_error = None
    min_sev = int(severity) if severity and severity.isdigit() else 1
    force = refresh == "1"
    try:
        all_groups, uncorrelated = correlate_alerts(
            db, state=state, platform=platform, instance=instance,
            min_severity=min_sev, force_refresh=force,
        )
    except Exception as exc:
        logging.getLogger(__name__).exception("correlation_v2 partial failed")
        all_groups, uncorrelated = [], []
        corr_error = f"{type(exc).__name__}: {exc}"
    if q:
        ql = q.lower()
        all_groups = [
            g for g in all_groups
            if ql in g.title.lower()
            or any(ql in a["host"].lower() or ql in a["title"].lower() or ql in a["platform"].lower() for a in g.alerts)
        ]
        uncorrelated = [
            a for a in uncorrelated
            if ql in a["host"].lower() or ql in a["title"].lower() or ql in a["platform"].lower()
        ]
    manual_incidents = db.execute(
        select(ManualIncident)
        .where(ManualIncident.status == ManualIncidentStatus.open)
        .order_by(ManualIncident.start_time.desc())
    ).scalars().all()
    if q:
        ql_lower = q.lower()
        manual_incidents = [
            mi for mi in manual_incidents
            if ql_lower in mi.system_name.lower() or ql_lower in mi.problem.lower()
        ]
    total_groups = len(all_groups)
    total_pages = max(1, math.ceil(total_groups / per_page))
    page = max(1, min(page, total_pages))
    start = (page - 1) * per_page
    groups = all_groups[start:start + per_page]
    show_uncorrelated = (page == 1)
    return templates.TemplateResponse(
        request,
        "partials/correlation_groups.html",
        {
            "request": request,
            "groups": groups,
            "uncorrelated": uncorrelated if show_uncorrelated else [],
            "manual_incidents": manual_incidents if show_uncorrelated else [],
            "corr_error": corr_error,
            "page": page,
            "per_page": per_page,
            "total_groups": total_groups,
            "total_pages": total_pages,
            "current": {"state": state, "platform": platform, "instance": instance,
                        "severity_min": severity or "", "q": q or ""},
        },
    )


@router.get("/api/v1/correlation/{group_id}/export")
def correlation_export(
    group_id: str,
    state: str = "active",
    db: Session = Depends(get_db),
) -> Response:
    """Export a single correlation group as a plain-text incident report."""
    from fastapi.responses import PlainTextResponse
    try:
        all_groups, _ = correlate_alerts(db, state=state)
    except Exception:
        all_groups, _ = correlate_alerts(db, state="active")

    group = next((g for g in all_groups if g.group_id == group_id), None)
    if not group:
        for s in ("active", "resolved", "all"):
            try:
                all_groups, _ = correlate_alerts(db, state=s)
                group = next((g for g in all_groups if g.group_id == group_id), None)
                if group:
                    break
            except Exception:
                continue
    if not group:
        return PlainTextResponse("Group not found", status_code=404)

    lines: list[str] = []
    lines.append("=" * 72)
    lines.append("CORRELATION REPORT")
    lines.append("=" * 72)
    lines.append("")
    lines.append(f"Group ID   : {group.group_id}")
    lines.append(f"Title      : {group.title}")
    lines.append(f"Severity   : {group.severity_int} ({group.severity_label})")
    lines.append(f"Status     : {group.status}")
    if group.impact_level:
        lines.append(f"Impact     : {group.impact_level}")
    if group.incident_type:
        lines.append(f"Type       : {group.incident_type}")
    if group.suggested_team:
        lines.append(f"Team       : {group.suggested_team}")
    if group.started_at:
        lines.append(f"Started    : {group.started_at.strftime('%Y-%m-%d %H:%M:%S')}")
    if group.duration_seconds and group.duration_seconds > 0:
        h, rem = divmod(group.duration_seconds, 3600)
        m = rem // 60
        lines.append(f"Duration   : {h}h {m}m")
    if group.confidence_score:
        lines.append(f"Confidence : {int(group.confidence_score * 100)}%")
    lines.append(f"Platforms  : {', '.join(group.platforms)}")
    lines.append(f"Alerts     : {len(group.alert_ids)}")
    lines.append("")

    if group.root_cause:
        rc = group.root_cause
        lines.append("-" * 40)
        lines.append("ROOT CAUSE")
        lines.append("-" * 40)
        lines.append(f"  Host     : {rc.host}")
        lines.append(f"  Platform : {rc.platform}")
        lines.append(f"  Title    : {rc.title}")
        lines.append(f"  Severity : {rc.severity_int}")
        if rc.reasons:
            lines.append(f"  Reasons  : {', '.join(rc.reasons)}")
        lines.append("")

    if group.reasons:
        lines.append("-" * 40)
        lines.append("CORRELATION SIGNALS")
        lines.append("-" * 40)
        for r in group.reasons:
            lines.append(f"  [{r.confidence:6s}] {r.signal}: {r.detail}")
        lines.append("")

    if group.rfo_hints:
        lines.append("-" * 40)
        lines.append("RFO HINTS")
        lines.append("-" * 40)
        for h in group.rfo_hints:
            lines.append(f"  - {h}")
        lines.append("")

    if group.affected_services:
        lines.append("-" * 40)
        lines.append("AFFECTED SERVICES")
        lines.append("-" * 40)
        lines.append(f"  {', '.join(group.affected_services)}")
        lines.append("")

    if group.alerts:
        lines.append("-" * 40)
        lines.append("ALERT TABLE")
        lines.append("-" * 40)
        header = f"  {'Sev':<5} {'Platform':<12} {'Host':<28} {'Title':<42} {'Started':<20} {'State'}"
        lines.append(header)
        lines.append("  " + "-" * len(header.strip()))
        for a in group.alerts:
            sev = str(a.get("severity_int", "?"))
            plat = a.get("platform", "?")
            host = (a.get("host") or "—")[:27]
            title = (a.get("title") or "—")[:41]
            started = a.get("started_at")
            started_str = started.strftime("%Y-%m-%d %H:%M") if started else "—"
            st = "resolved" if a.get("resolved") else "active"
            lines.append(f"  {sev:<5} {plat:<12} {host:<28} {title:<42} {started_str:<20} {st}")
        lines.append("")

    lines.append("=" * 72)
    lines.append(f"Generated by SAMIX Unified Monitoring Dashboard")
    lines.append("=" * 72)

    report = "\n".join(lines)
    safe_title = group.title[:40].replace(" ", "_").replace("/", "-")
    filename = f"correlation_{group.group_id}_{safe_title}.txt"
    return Response(
        content=report,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/api/v1/rca/investigate/{problem_id}", response_class=HTMLResponse)
def rca_investigate_html(
    request: Request,
    problem_id: str,
    instance: str = "all",
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Trigger RCA fetch and return HTML partial for the correlation card."""
    try:
        from app.rca import fetch_and_store_rca_by_problem_id
        from app.models import RootCauseAnalysis, RCAEvidence
        rca = db.query(RootCauseAnalysis).filter(
            RootCauseAnalysis.problem_id == problem_id
        ).first()
        if not rca:
            rca = fetch_and_store_rca_by_problem_id(db, problem_id, instance=instance)
        if not rca:
            return templates.TemplateResponse(request, "partials/rca_result.html",
                                              {"rca": None, "evidence": [], "impact": {}, "error": None, "root_cause_count": 0})
        evidence = db.query(RCAEvidence).filter(RCAEvidence.rca_id == rca.id).all()
        evidence_list = [
            {"evidence_type": e.evidence_type, "display_name": e.display_name,
             "entity_id": e.entity_id, "entity_name": e.entity_name,
             "is_root_cause_relevant": e.is_root_cause_relevant,
             "start_time": e.start_time.strftime("%H:%M:%S") if e.start_time else None}
            for e in evidence
        ]
        root_cause_count = sum(1 for e in evidence if e.is_root_cause_relevant)
        return templates.TemplateResponse(request, "partials/rca_result.html", {
            "rca": rca, "evidence": evidence_list,
            "impact": rca.impact_json or {},
            "root_cause_count": root_cause_count, "error": None,
        })
    except Exception as exc:
        import logging
        logging.getLogger(__name__).exception("RCA investigation failed for %s", problem_id)
        return templates.TemplateResponse(request, "partials/rca_result.html",
                                          {"rca": None, "evidence": [], "impact": {}, "error": str(exc), "root_cause_count": 0})


@router.get("/service-catalog", response_class=HTMLResponse)
def service_catalog_page(
    request: Request,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Business Service Catalog management page."""
    services = db.execute(
        select(BusinessService).order_by(BusinessService.name)
    ).scalars().all()
    incidents = db.execute(
        select(ManualIncident).order_by(ManualIncident.created_at.desc())
    ).scalars().all()
    return templates.TemplateResponse(
        request, "service_catalog.html",
        {
            "request": request,
            "active_page": "service_catalog",
            "services": services,
            "incidents": incidents,
        },
    )


@router.get("/partials/investigate", response_class=HTMLResponse)
def investigate_partial(
    request: Request,
    q: str = "",
    state: str = "all",
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Investigate a system: search all alerts and show root cause analysis."""
    import logging
    result = None
    inv_error = None
    if q.strip():
        try:
            result = investigate_system(db, q, state=state)
        except Exception as exc:
            logging.getLogger(__name__).exception("investigate failed")
            inv_error = f"{type(exc).__name__}: {exc}"
    return templates.TemplateResponse(
        request,
        "partials/investigate_results.html",
        {"request": request, "result": result, "inv_error": inv_error, "inv_query": q},
    )


@router.get("/partials/health", response_class=HTMLResponse)
def health_partial(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    """Collector health strip fragment (sidebar)."""
    return templates.TemplateResponse(
        request,
        "partials/health_strip.html",
        {"request": request, "collectors": get_collector_statuses(db, settings)},
    )
