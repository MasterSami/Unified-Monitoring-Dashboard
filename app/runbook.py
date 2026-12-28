"""Runbook — the team's library of operational scripts, runnable from the UI.

Background: when an odd request comes in ("which of these 40 IPs is actually
monitored?", "give me every disabled host"), someone writes a one-off script.
Six months later nobody remembers it exists and it gets written again. The
Runbook is where those scripts live instead: each one is documented, findable,
and runnable by any admin without a shell.

Two design decisions are worth stating up front.

**Scripts are re-implemented here, not shelled out to.** The original ``.py``
files each opened their own API session, hardcoded a server list, and hardcoded
credentials. Running them as subprocesses would mean a fresh login per click,
credentials duplicated outside ``servers.yaml``, and no way to stream results
into the UI. Instead every report is a small function that borrows the
collector the scheduler already keeps authenticated — so a run is the API query
and nothing else.

**Read-only is enforced by the transport.** Every query goes through
:meth:`ZabbixCollector.read_rpc`, which refuses any method that is not a
``*.get``. Scripts that genuinely mutate the monitoring tools (creating hosts or
users, disabling monitoring) are catalogued here for discoverability but carry
``read_only=False`` and are never given a runner — the UI shows their
documentation and points at the CLI.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Sequence

from sqlalchemy import or_, select

from app.config import Settings
from app.db import SessionLocal
from app.models import Host, SourcePlatform
from app.servers import load_servers

logger = logging.getLogger("runbook")

#: Platform tabs offered by the Runbook filter.
PLATFORMS = ("zabbix", "dynatrace", "nnmi")


class RunbookError(Exception):
    """A script could not run (bad input, no instance, upstream failure)."""


# --- Registry types ---------------------------------------------------------


@dataclass(frozen=True)
class Param:
    """One user-supplied input rendered as a form field on the script page."""

    name: str
    label: str
    kind: str = "text"  # text | textarea | datetime
    placeholder: str = ""
    required: bool = False
    help: str = ""


@dataclass(frozen=True)
class Script:
    """A catalogued operational script: what it does, and how to run it."""

    slug: str
    title: str
    platform: str
    #: One line shown in the script list.
    tagline: str
    #: Full prose description, one paragraph per entry.
    purpose: tuple[str, ...]
    #: Ordered "what happens when you press Run" steps.
    steps: tuple[str, ...]
    #: Column headers of the result table (also the export headers).
    columns: tuple[str, ...]
    #: API methods this script calls, shown so reviewers can audit it.
    api_calls: tuple[str, ...]
    read_only: bool = True
    params: tuple[Param, ...] = ()
    #: ``(collectors, params) -> rows``. None for documented-only scripts.
    runner: Callable[[list, dict[str, str]], list[list]] | None = None
    #: Extra caveats worth surfacing (version drift, cost, etc.).
    notes: tuple[str, ...] = ()


# --- Small helpers ----------------------------------------------------------


def _iface_ip(interfaces: Sequence[dict]) -> str:
    """Pick the display IP: the main interface, else the first one.

    A DNS-configured interface (``useip == "0"``) shows its name instead, which
    is what an operator actually needs to see.
    """
    if not interfaces:
        return ""
    main = next((i for i in interfaces if str(i.get("main")) == "1"), interfaces[0])
    if str(main.get("useip", "1")) == "0" and main.get("dns"):
        return str(main["dns"])
    return str(main.get("ip") or main.get("dns") or "")


def _names(items: Sequence[dict], key: str = "name") -> str:
    """Comma-join a list of ``{name: ...}`` dicts, sorted and deduped."""
    return ", ".join(sorted({str(i.get(key, "")).strip() for i in items if i.get(key)}))


def _groups(host: dict) -> str:
    """Host groups, tolerating both the 6.0+ and legacy response keys."""
    return _names(host.get("hostgroups") or host.get("groups") or [])


def _status(host: dict) -> str:
    return "Disabled" if str(host.get("status")) == "1" else "Enabled"


def _split_list(raw: str) -> list[str]:
    """Split a free-text box of IPs/names on commas, semicolons or whitespace."""
    return [tok for tok in re.split(r"[\s,;]+", (raw or "").strip()) if tok]


def _parse_when(raw: str, fallback: datetime) -> datetime:
    """Parse a datetime-local / ISO string as UTC, falling back on failure."""
    v = (raw or "").strip().replace(" ", "T")
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(v, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return fallback


def _require_zabbix(collectors: list) -> list:
    """Narrow the given collectors to live Zabbix ones, or explain why not."""
    zbx = [c for c in collectors if getattr(c, "name", "") == "zabbix"]
    if not zbx:
        raise RunbookError(
            "No Zabbix instance selected. Pick one from the instance list, or "
            "add a Zabbix server to servers.yaml."
        )
    if getattr(zbx[0].settings, "mock_mode", False):
        raise RunbookError(
            "MOCK_MODE is on, so there is no real Zabbix to query. "
            "Set MOCK_MODE=false and configure servers.yaml to use the Runbook."
        )
    return zbx


def _require_dynatrace(collectors: list) -> list:
    """Narrow the given collectors to live Dynatrace ones, or explain why not."""
    dt = [c for c in collectors if getattr(c, "name", "") == "dynatrace"]
    if not dt:
        raise RunbookError(
            "No Dynatrace instance selected. Pick one from the instance list, or "
            "add a Dynatrace tenant to servers.yaml."
        )
    if getattr(dt[0].settings, "mock_mode", False):
        raise RunbookError(
            "MOCK_MODE is on, so there is no real Dynatrace to query. "
            "Set MOCK_MODE=false and configure servers.yaml to use the Runbook."
        )
    return dt


def _require_nnmi(collectors: list) -> list:
    """Narrow the given collectors to live NNMi ones, or explain why not."""
    nnmi = [c for c in collectors if getattr(c, "name", "") == "nnmi"]
    if not nnmi:
        raise RunbookError(
            "No NNMi instance selected. Pick one from the instance list, or "
            "add an NNMi server to servers.yaml."
        )
    if getattr(nnmi[0].settings, "mock_mode", False):
        raise RunbookError(
            "MOCK_MODE is on, so there is no real NNMi to query. "
            "Set MOCK_MODE=false and configure servers.yaml to use the Runbook."
        )
    return nnmi


def _live(collectors: list, platform: str) -> list:
    """Live (non-mock) collectors for one platform - never raises, unlike
    the ``_require_*`` helpers, because the cross-platform scripts treat a
    platform with nothing configured as "skip it", not "fail the whole run".
    """
    return [
        c for c in collectors
        if getattr(c, "name", "") == platform and not getattr(c.settings, "mock_mode", False)
    ]


def _host_query(collector, params: dict) -> list[dict]:
    """``host.get`` with the fields every host-shaped report needs."""
    base = {
        "output": ["hostid", "host", "name", "status"],
        "selectInterfaces": ["ip", "dns", "useip", "main", "available", "error"],
        "selectHostGroups": ["name"],
        "selectParentTemplates": ["name"],
    }
    base.update(params)
    return list(collector.read_rpc("host.get", base) or [])


# --- Runners ----------------------------------------------------------------


def run_unavailable_hosts(collectors: list, params: dict[str, str]) -> list[list]:
    """Hosts Zabbix currently cannot reach, read from the INTERFACE."""
    rows: list[list] = []
    for c in _require_zabbix(collectors):
        for h in _host_query(c, {"filter": {"status": "0"}}):
            # Zabbix 6.0 moved availability from the host onto each interface,
            # which is why the original scripts' host-level `available: 2`
            # filter quietly returned nothing on newer servers. Checking the
            # interfaces works on every version.
            bad = [i for i in h.get("interfaces", []) if str(i.get("available")) == "2"]
            if not bad:
                continue
            rows.append([
                c.instance,
                h.get("host", ""),
                h.get("name", ""),
                _iface_ip(h.get("interfaces", [])),
                _groups(h),
                _names(h.get("parentTemplates") or []),
                (bad[0].get("error") or "").strip()[:200],
            ])
    rows.sort(key=lambda r: (r[0], r[1].lower()))
    return rows


def run_disabled_hosts(collectors: list, params: dict[str, str]) -> list[list]:
    """Every host with monitoring switched off (``status = 1``)."""
    rows: list[list] = []
    for c in _require_zabbix(collectors):
        for h in _host_query(c, {"filter": {"status": "1"}}):
            rows.append([
                c.instance,
                h.get("hostid", ""),
                h.get("host", ""),
                h.get("name", ""),
                _iface_ip(h.get("interfaces", [])),
                _groups(h),
                _names(h.get("parentTemplates") or []),
                "Disabled",
            ])
    rows.sort(key=lambda r: (r[0], r[2].lower()))
    return rows


def run_host_backup(collectors: list, params: dict[str, str]) -> list[list]:
    """Full host inventory snapshot — the 'backup before you change anything' report."""
    rows: list[list] = []
    for c in _require_zabbix(collectors):
        hosts = c.read_rpc("host.get", {
            "output": ["hostid", "host", "name", "status", "inventory_mode"],
            "selectInterfaces": ["ip", "dns", "useip", "main"],
            "selectHostGroups": ["name"],
            "selectParentTemplates": ["name"],
            "selectTags": "extend",
        }) or []
        for h in hosts:
            tags = "; ".join(
                f"{t.get('tag')}={t['value']}" if t.get("value") else str(t.get("tag", ""))
                for t in h.get("tags", [])
            )
            mode = {"-1": "Disabled", "0": "Manual", "1": "Automatic"}.get(
                str(h.get("inventory_mode")), str(h.get("inventory_mode", ""))
            )
            rows.append([
                c.instance,
                h.get("hostid", ""),
                h.get("host", ""),
                h.get("name", ""),
                _status(h),
                _iface_ip(h.get("interfaces", [])),
                _groups(h),
                _names(h.get("parentTemplates") or []),
                tags,
                mode,
            ])
    rows.sort(key=lambda r: (r[0], r[2].lower()))
    return rows


def run_ip_lookup(collectors: list, params: dict[str, str]) -> list[list]:
    """Answer 'where is this IP monitored?' across every selected instance."""
    ips = _split_list(params.get("ips", ""))
    if not ips:
        raise RunbookError("Enter at least one IP address.")
    rows: list[list] = []
    for c in _require_zabbix(collectors):
        # Filter server-side. The original scripts downloaded every host and
        # matched in Python, which is the single slowest thing they did.
        for h in _host_query(c, {"filter": {"ip": ips}}):
            matched = sorted({
                str(i.get("ip")) for i in h.get("interfaces", []) if i.get("ip") in ips
            })
            rows.append([
                ", ".join(matched),
                c.instance,
                h.get("hostid", ""),
                h.get("host", ""),
                h.get("name", ""),
                _status(h),
                _groups(h),
                _names(h.get("parentTemplates") or []),
            ])
    found = {ip for r in rows for ip in _split_list(r[0])}
    for ip in ips:
        if ip not in found:
            rows.append([ip, "—", "", "", "", "NOT FOUND", "", ""])
    rows.sort(key=lambda r: (r[0], r[1]))
    return rows


#: SiteScope and Digital View are never in ``collectors`` (they are not
#: pull-based: SiteScope arrives by push through a forwarder, Digital View
#: is loaded from an uploaded inventory workbook) but both already sit in
#: the Host table, so the cross-platform lookup reads them straight from
#: there rather than requiring either integration to be live first.
_INVENTORY_PLATFORMS = (
    (SourcePlatform.sitescope, "SiteScope"),
    (SourcePlatform.digitalview, "Digital View"),
)


def _inventory_hosts(wanted: set[str]) -> list[list]:
    """SiteScope + Digital View hosts whose IP is in ``wanted``, straight
    from the Host table - whatever inventory already exists, live feed or
    not. Never raises: an empty or not-yet-loaded inventory is just no rows.
    """
    db = SessionLocal()
    try:
        stored = db.scalars(
            select(Host).where(Host.source_platform.in_(
                [platform for platform, _label in _INVENTORY_PLATFORMS]
            ))
        ).all()
    finally:
        db.close()

    labels = dict(_INVENTORY_PLATFORMS)
    rows: list[list] = []
    for h in stored:
        matched_ips: list[str] = []
        if h.ip and h.ip in wanted:
            matched_ips.append(h.ip)
        if h.ip_all:
            for addr in h.ip_all.split(","):
                addr = addr.strip()
                if addr and addr in wanted and addr not in matched_ips:
                    matched_ips.append(addr)
        if not matched_ips:
            continue
        rows.append([
            ", ".join(matched_ips), labels[h.source_platform],
            h.source_instance or "",
            h.hostname, h.status.value.title(), h.group_name or "",
        ])
    return rows


def run_cross_platform_ip_lookup(collectors: list, params: dict[str, str]) -> list[list]:
    """Answer 'where is this IP monitored?' across EVERY tool at once -
    Zabbix, Dynatrace, NNMi, SiteScope and Digital View - instead of just
    Zabbix. One search tells you which platform(s) know about an address
    (and as what), rather than checking each tool by hand.

    SiteScope and Digital View are read from whatever is already stored for
    them (see :func:`_inventory_hosts`) rather than queried live - useful
    even before either integration is fully wired up, since the inventory
    that already exists still answers "is this IP anywhere in our records".
    """
    ips = _split_list(params.get("ips", ""))
    if not ips:
        raise RunbookError("Enter at least one IP address.")
    wanted = set(ips)

    live = {p: _live(collectors, p) for p in ("zabbix", "dynatrace", "nnmi")}
    inventory_rows = _inventory_hosts(wanted)
    if not any(live.values()) and not inventory_rows:
        raise RunbookError(
            "No live instance found on Zabbix, Dynatrace or NNMi, and no "
            "SiteScope or Digital View inventory is loaded either. Configure "
            "servers.yaml and set MOCK_MODE=false to use the Runbook."
        )

    rows: list[list] = list(inventory_rows)

    for c in live["zabbix"]:
        # Filter server-side, same as the Zabbix-only IP Lookup.
        for h in _host_query(c, {"filter": {"ip": ips}}):
            matched = sorted({
                str(i.get("ip")) for i in h.get("interfaces", []) if i.get("ip") in wanted
            })
            if not matched:
                continue
            rows.append([
                ", ".join(matched), "Zabbix", c.instance,
                h.get("name") or h.get("host", ""), _status(h), _groups(h),
            ])

    for c in live["dynatrace"]:
        # No server-side IP filter on the v2 entities API worth relying on
        # across tenants, so the host list is walked once per instance and
        # matched here - the same shape every other Dynatrace Runbook
        # script already uses (see run_dt_restart_required).
        for e in c.read_paginated(
            "/api/v2/entities",
            {"entitySelector": 'type("HOST")', "fields": "properties", "pageSize": "500"},
            "entities",
        ):
            props = e.get("properties") or {}
            raw = props.get("ipAddress")
            ip_list = raw if isinstance(raw, list) else ([raw] if raw else [])
            matched = sorted({str(v) for v in ip_list if str(v) in wanted})
            if not matched:
                continue
            state = str(props.get("state") or "").upper()
            status = "Enabled" if state in ("RUNNING", "UP") else (state or "Unknown").title()
            rows.append([
                ", ".join(matched), "Dynatrace", c.instance,
                e.get("displayName", ""), status, "",
            ])

    for c in live["nnmi"]:
        for r in c.get_nodes():
            ip = r.get("_ip")
            if ip not in wanted:
                continue
            mgmt = (r.get("managementMode") or "").upper()
            status = "Disabled" if mgmt in ("NOTMANAGED", "OUTOFSERVICE", "UNMANAGED") \
                else (r.get("status") or "Unknown").title()
            group = r.get("deviceCategory") or r.get("deviceFamily") or ""
            rows.append([
                ip, "NNMi", c.instance,
                r.get("name") or r.get("longName") or r.get("id", ""), status, group,
            ])

    # Also search ALL Host table rows where ip_all contains a wanted IP
    # (catches hosts whose secondary IP matches but primary doesn't).
    db = SessionLocal()
    try:
        for ip_addr in ips:
            db_hits = db.scalars(
                select(Host).where(
                    Host.ip_all.isnot(None),
                    Host.ip_all.contains(ip_addr),
                )
            ).all()
            for h in db_hits:
                all_addrs = [a.strip() for a in (h.ip_all or "").split(",") if a.strip()]
                if ip_addr not in all_addrs:
                    continue
                plat = h.source_platform.value if hasattr(h.source_platform, "value") else str(h.source_platform)
                inst = h.source_instance or ""
                key = f"{ip_addr}|{plat}|{inst}|{h.hostname}"
                existing_keys = {
                    f"{_split_list(r[0])[0] if _split_list(r[0]) else ''}|{r[1]}|{r[2]}|{r[3]}"
                    for r in rows
                }
                if key not in existing_keys:
                    status = h.status.value.title() if h.status else "Unknown"
                    rows.append([
                        ip_addr, plat.title(), inst,
                        h.hostname or "", status, h.group_name or "",
                    ])
    finally:
        db.close()

    found = {ip for r in rows for ip in _split_list(r[0])}
    for ip in ips:
        if ip not in found:
            rows.append([ip, "NOT FOUND", "", "", "", ""])
    rows.sort(key=lambda r: (r[0], r[1]))
    return rows


def run_hostname_lookup_all(collectors: list, params: dict[str, str]) -> list[list]:
    """Answer 'where is this hostname monitored?' across EVERY tool at once —
    Zabbix, Dynatrace, NNMi, SiteScope and Digital View.
    """
    names = _split_list(params.get("hostnames", ""))
    if not names:
        raise RunbookError("Enter at least one hostname or device name.")

    live = {p: _live(collectors, p) for p in ("zabbix", "dynatrace", "nnmi")}

    rows: list[list] = []

    # --- Zabbix: search by host (technical) or name (visible) ---
    for c in live["zabbix"]:
        for query_name in names:
            for h in _host_query(c, {"search": {"host": query_name, "name": query_name},
                                     "searchByAny": True, "searchWildcardsEnabled": True}):
                host_tech = h.get("host", "")
                host_vis = h.get("name", "")
                if not any(query_name.lower() in v.lower() for v in (host_tech, host_vis) if v):
                    continue
                ip = _iface_ip(h.get("interfaces", []))
                rows.append([
                    query_name, "Zabbix", c.instance,
                    host_tech, host_vis, ip, _status(h), _groups(h),
                ])

    # --- Dynatrace: walk HOST entities, match displayName ---
    for c in live["dynatrace"]:
        entities: list[dict] = []
        try:
            entities = list(c.read_paginated(
                "/api/v2/entities",
                {"entitySelector": 'type("HOST")', "fields": "properties", "pageSize": "500"},
                "entities",
            ))
        except Exception:
            pass
        for query_name in names:
            q_low = query_name.lower()
            for e in entities:
                display = e.get("displayName", "")
                if q_low not in display.lower():
                    continue
                props = e.get("properties") or {}
                raw = props.get("ipAddress")
                ip_list = raw if isinstance(raw, list) else ([raw] if raw else [])
                ip_str = ", ".join(str(v) for v in ip_list) if ip_list else ""
                state = str(props.get("state") or "").upper()
                status = "Enabled" if state in ("RUNNING", "UP") else (state or "Unknown").title()
                rows.append([
                    query_name, "Dynatrace", c.instance,
                    display, "", ip_str, status, "",
                ])

    # --- NNMi: walk nodes, match name/longName ---
    for c in live["nnmi"]:
        nodes: list[dict] = []
        try:
            nodes = c.get_nodes()
        except Exception:
            pass
        for query_name in names:
            q_low = query_name.lower()
            for r in nodes:
                node_name = r.get("name") or ""
                long_name = r.get("longName") or ""
                if q_low not in node_name.lower() and q_low not in long_name.lower():
                    continue
                ip = r.get("_ip") or ""
                mgmt = (r.get("managementMode") or "").upper()
                status = "Disabled" if mgmt in ("NOTMANAGED", "OUTOFSERVICE", "UNMANAGED") \
                    else (r.get("status") or "Unknown").title()
                group = r.get("deviceCategory") or r.get("deviceFamily") or ""
                rows.append([
                    query_name, "NNMi", c.instance,
                    node_name or long_name, long_name if node_name else "",
                    ip, status, group,
                ])

    # --- DB: SiteScope, Digital View, and any secondary hostname match ---
    db = SessionLocal()
    try:
        for query_name in names:
            like = f"%{query_name}%"
            db_hits = db.scalars(
                select(Host).where(
                    or_(Host.hostname.ilike(like), Host.ip == query_name,
                        Host.ip_all.ilike(like))
                )
            ).all()
            for h in db_hits:
                plat = h.source_platform.value if hasattr(h.source_platform, "value") \
                    else str(h.source_platform)
                inst = h.source_instance or ""
                key = f"{query_name}|{plat}|{inst}|{h.hostname}"
                existing = {
                    f"{r[0]}|{r[1]}|{r[2]}|{r[3]}" for r in rows
                }
                if key not in existing:
                    status = h.status.value.title() if h.status else "Unknown"
                    rows.append([
                        query_name, plat.title(), inst,
                        h.hostname or "", "", h.ip or "",
                        status, h.group_name or "",
                    ])
    finally:
        db.close()

    found_names = {r[0].lower() for r in rows}
    for n in names:
        if n.lower() not in found_names:
            rows.append([n, "NOT FOUND", "", "", "", "", "", ""])
    rows.sort(key=lambda r: (r[0].lower(), r[1]))
    return rows


def run_common_hosts(collectors: list, params: dict[str, str]) -> list[list]:
    """List hosts reported by more than one monitoring source.

    The selected Runbook instance is the anchor. Every matching source row is
    returned so the operator can compare status and details side by side.
    Stored inventory is used intentionally: this includes Dynatrace, NNMi,
    SiteScope, and DigitalView even when their collector is not being queried.
    """
    selected = {
        value.strip() for value in (params.get("instances") or params.get("instance") or "").split(",")
        if value.strip() and value.strip() != "all"
    }
    if len(selected) < 2:
        raise RunbookError("Select at least two instances to calculate their common hosts.")
    db = SessionLocal()
    try:
        hosts = list(db.scalars(
            select(Host).order_by(Host.hostname, Host.source_platform, Host.source_instance)
        ).all())
    finally:
        db.close()

    placeholders = {"", "127.0.0.1", "0.0.0.0", "::1", "localhost"}
    groups: dict[str, list[Host]] = {}
    for host in hosts:
        all_ips: list[str] = []
        primary = (host.ip or "").strip().lower()
        if primary and primary not in placeholders:
            all_ips.append(primary)
        if host.ip_all:
            for addr in host.ip_all.split(","):
                addr = addr.strip().lower()
                if addr and addr not in placeholders and addr not in all_ips:
                    all_ips.append(addr)
        if all_ips:
            for ip in all_ips:
                groups.setdefault(ip, []).append(host)
        else:
            identity = (host.hostname or "").strip().lower()
            if identity:
                groups.setdefault(identity, []).append(host)

    rows: list[list] = []
    for identity, members in groups.items():
        member_instances = {h.source_instance or "" for h in members}
        if not selected.issubset(member_instances):
            continue
        for h in members:
            if (h.source_instance or "") not in selected:
                continue
            rows.append([
                identity, h.source_platform.value, h.source_instance or "",
                h.hostname or "", h.ip or "",
                h.status.value.title() if h.status else "Unknown",
                h.last_seen.isoformat(sep=" ", timespec="seconds") if h.last_seen else "",
                h.group_name or "", h.owner or "",
                "Yes" if h.agent_deployed else "No" if h.agent_deployed is not None else "Unknown",
            ])
    rows.sort(key=lambda r: (r[0], r[1], r[2], r[3].lower()))
    return rows


def run_ip_monitoring_status(collectors: list, params: dict[str, str]) -> list[list]:
    """For a list of IPs: is it in Zabbix, is it enabled, and is it collecting?"""
    ips = _split_list(params.get("ips", ""))
    if not ips:
        raise RunbookError("Enter at least one IP address.")
    rows: list[list] = []
    seen: set[str] = set()
    for c in _require_zabbix(collectors):
        hosts = _host_query(c, {"filter": {"ip": ips}})
        if not hosts:
            continue
        # One item.get for ALL matched hosts, counted in Python. The original
        # issued a separate counting call per host.
        host_ids = [h["hostid"] for h in hosts if h.get("hostid")]
        counts: Counter[str] = Counter()
        for chunk in (host_ids[i:i + 200] for i in range(0, len(host_ids), 200)):
            for it in c.read_rpc("item.get", {
                "output": ["hostid"], "hostids": chunk, "filter": {"status": "0"},
            }) or []:
                counts[str(it.get("hostid"))] += 1

        for h in hosts:
            hid = str(h.get("hostid", ""))
            n_items = counts.get(hid, 0)
            enabled = str(h.get("status")) != "1"
            matched = sorted({
                str(i.get("ip")) for i in h.get("interfaces", []) if i.get("ip") in ips
            })
            seen.update(matched)
            rows.append([
                ", ".join(matched),
                c.instance,
                hid,
                h.get("host", ""),
                h.get("name", ""),
                _status(h),
                "MONITORED" if (enabled and n_items) else "NOT MONITORED",
                n_items,
                _names(h.get("parentTemplates") or []),
            ])
    # Keep the report one-to-one with the input list.
    for ip in ips:
        if ip not in seen:
            rows.append([ip, "—", "", "", "", "NOT FOUND", "NOT MONITORED", 0, ""])
    rows.sort(key=lambda r: (r[0], r[1]))
    return rows


def run_proxy_status(collectors: list, params: dict[str, str]) -> list[list]:
    """Proxy fleet health, tolerating the 6.4 proxy schema rename."""
    rows: list[list] = []
    now = datetime.now(timezone.utc)
    for c in _require_zabbix(collectors):
        try:
            proxies = c.read_rpc("proxy.get", {
                "output": ["proxyid", "name", "state", "address", "port",
                           "operating_mode", "lastaccess", "version"],
                "selectHosts": "count",
            }) or []
        except Exception:  # noqa: BLE001 — fall back to the pre-6.4 schema
            proxies = c.read_rpc("proxy.get", {
                "output": "extend", "selectHosts": "count",
            }) or []

        for p in proxies:
            # 6.4+: name/state/operating_mode. Older: host/status (5=active,
            # 6=passive) and no state field at all — availability is inferred
            # from how long ago the proxy last checked in.
            name = p.get("name") or p.get("host") or ""
            last = int(p.get("lastaccess") or 0)
            seen_at = datetime.fromtimestamp(last, timezone.utc) if last else None
            if "state" in p:
                state = {"1": "OFFLINE", "2": "ONLINE"}.get(str(p["state"]), "UNKNOWN")
            elif seen_at is not None:
                state = "ONLINE" if (now - seen_at).total_seconds() < 300 else "OFFLINE"
            else:
                state = "UNKNOWN"
            mode_raw = str(p.get("operating_mode", p.get("status", "")))
            mode = {"0": "ACTIVE", "1": "PASSIVE", "5": "ACTIVE", "6": "PASSIVE"}.get(
                mode_raw, "UNKNOWN"
            )
            rows.append([
                c.instance,
                p.get("proxyid", ""),
                name,
                state,
                p.get("address", ""),
                p.get("port", ""),
                mode,
                seen_at.replace(tzinfo=None) if seen_at else None,
                p.get("version", ""),
                int(p.get("hosts", 0) or 0),
            ])
    rows.sort(key=lambda r: (r[0], str(r[2]).lower()))
    return rows


def run_group_audit(collectors: list, params: dict[str, str]) -> list[list]:
    """Per-host-group audit: enabled, and actually collecting items?

    Written for the vCenter groups (``Vcenter_*``) but the pattern applies to
    any group — an enabled host with zero items looks healthy and monitors
    nothing.
    """
    pattern = (params.get("group") or "Vcenter_").strip()
    rows: list[list] = []
    for c in _require_zabbix(collectors):
        groups = c.read_rpc("hostgroup.get", {
            "output": ["groupid", "name"], "search": {"name": pattern},
        }) or []
        if not groups:
            continue
        by_id = {str(g["groupid"]): g["name"] for g in groups}
        hosts = c.read_rpc("host.get", {
            "output": ["hostid", "host", "name", "status"],
            "groupids": list(by_id),
            "selectHostGroups": ["groupid", "name"],
            "selectParentTemplates": ["name"],
        }) or []
        # One counting pass for every host in every matched group.
        host_ids = [h["hostid"] for h in hosts if h.get("hostid")]
        counts: Counter[str] = Counter()
        for chunk in (host_ids[i:i + 200] for i in range(0, len(host_ids), 200)):
            for it in c.read_rpc("item.get", {
                "output": ["hostid"], "hostids": chunk, "filter": {"status": "0"},
            }) or []:
                counts[str(it.get("hostid"))] += 1

        for h in hosts:
            hid = str(h.get("hostid", ""))
            n_items = counts.get(hid, 0)
            enabled = str(h.get("status")) != "1"
            mine = [
                g["name"]
                for g in (h.get("hostgroups") or h.get("groups") or [])
                if str(g.get("groupid")) in by_id
            ]
            rows.append([
                c.instance,
                ", ".join(sorted(mine)),
                hid,
                h.get("host", ""),
                h.get("name", ""),
                _status(h),
                "MONITORED" if (enabled and n_items) else "NOT MONITORED",
                n_items,
                _names(h.get("parentTemplates") or []),
            ])
    if not rows:
        raise RunbookError(f"No host group matched {pattern!r} on the selected instance(s).")
    rows.sort(key=lambda r: (r[0], r[1], r[3].lower()))
    return rows


def run_ip_history(collectors: list, params: dict[str, str]) -> list[list]:
    """Raw numeric metric history for one IP over a time window."""
    ips = _split_list(params.get("ips", ""))
    if len(ips) != 1:
        raise RunbookError("Enter exactly one IP address for the history report.")
    ip = ips[0]
    now = datetime.now(timezone.utc)
    start = _parse_when(params.get("date_from", ""), now.replace(hour=0, minute=0))
    end = _parse_when(params.get("date_to", ""), now)
    if end <= start:
        raise RunbookError("The 'To' time must be later than the 'From' time.")

    zbx = _require_zabbix(collectors)
    limit = int(getattr(zbx[0].settings, "runbook_max_rows", 20000))
    rows: list[list] = []
    for c in zbx:
        for h in _host_query(c, {"filter": {"ip": [ip]}}):
            items = c.read_rpc("item.get", {
                "output": ["itemid", "name", "key_", "units", "value_type"],
                "hostids": h["hostid"],
                "filter": {"status": "0"},
            }) or []
            # history.get takes ONE value_type per call, so group the items and
            # issue one call per type rather than one per item.
            by_type: dict[str, list[dict]] = {}
            for it in items:
                vt = str(it.get("value_type"))
                if vt in ("0", "3"):  # float / unsigned only
                    by_type.setdefault(vt, []).append(it)

            for vt, group in by_type.items():
                meta = {str(i["itemid"]): i for i in group}
                points = c.read_rpc("history.get", {
                    "output": "extend",
                    "history": int(vt),
                    "itemids": list(meta),
                    "time_from": int(start.timestamp()),
                    "time_till": int(end.timestamp()),
                    "sortfield": "clock",
                    "sortorder": "ASC",
                    "limit": max(0, limit - len(rows)),
                }) or []
                for p in points:
                    it = meta.get(str(p.get("itemid")), {})
                    rows.append([
                        c.instance,
                        h.get("host", ""),
                        ip,
                        p.get("itemid", ""),
                        it.get("name", ""),
                        it.get("key_", ""),
                        it.get("units", ""),
                        datetime.fromtimestamp(int(p.get("clock", 0)), timezone.utc)
                        .replace(tzinfo=None),
                        p.get("value", ""),
                    ])
                if len(rows) >= limit:
                    logger.warning("ip history truncated at %d rows", limit)
                    return rows[:limit]
    if not rows:
        raise RunbookError(
            f"No numeric history found for {ip} in that window. "
            "Check the IP is monitored and the range covers collected data."
        )
    return rows


# --- Dynatrace: processes waiting on a restart ------------------------------

#: Dynatrace treats any tag/property key that *starts with* one of these as a
#: team identifier, so "owner", "owner-1" and "dt.owner.app" all count.
_DT_OWNER_PREFIXES = ("owner", "dt.owner")

#: One entitySelector may only cover ONE entity type — mixing HOST and
#: PROCESS_GROUP ids returns 400 "ambiguous type information" — and the URL has
#: a length limit, so ids are grouped by type and batched.
_DT_ENTITY_BATCH = 50
_DT_ENTITY_FIELDS = "+tags,+managementZones,+properties,+fromRelationships,+toRelationships"


def _dt_entity_type(entity_id: str) -> str:
    """``PROCESS_GROUP_INSTANCE-6D8F…`` -> ``PROCESS_GROUP_INSTANCE``.

    Type names contain underscores but never hyphens, so splitting on the last
    hyphen is safe.
    """
    return entity_id.rsplit("-", 1)[0]


def _dt_related(entity: dict, prefix: str) -> list[str]:
    """Related entity ids whose id starts with ``prefix``.

    Picking relations by id prefix rather than by relationship name is
    deliberate: the names differ across entity types and Dynatrace versions,
    the ``HOST-`` / ``PROCESS_GROUP-`` prefix does not.
    """
    found: list[str] = []
    for bucket in ("fromRelationships", "toRelationships"):
        for rel_list in (entity.get(bucket) or {}).values():
            for rel in rel_list or []:
                rid = str(rel.get("id", ""))
                if rid.startswith(prefix):
                    found.append(rid)
    return list(dict.fromkeys(found))


def _dt_fetch_entities(collector, entity_ids) -> dict[str, dict]:
    """Look entities up in batches, grouped by type. One call per 50 ids."""
    ids = [e for e in dict.fromkeys(entity_ids) if e]
    by_type: dict[str, list[str]] = {}
    for eid in ids:
        by_type.setdefault(_dt_entity_type(eid), []).append(eid)

    out: dict[str, dict] = {}
    for etype, type_ids in by_type.items():
        for i in range(0, len(type_ids), _DT_ENTITY_BATCH):
            batch = type_ids[i : i + _DT_ENTITY_BATCH]
            selector = (
                f'type("{etype}"),entityId('
                + ",".join(f'"{e}"' for e in batch)
                + ")"
            )
            try:
                for ent in collector.read_paginated(
                    "/api/v2/entities",
                    {
                        "entitySelector": selector,
                        "fields": _DT_ENTITY_FIELDS,
                        "pageSize": _DT_ENTITY_BATCH,
                    },
                    "entities",
                ):
                    out[ent["entityId"]] = ent
            except Exception as exc:  # noqa: BLE001 — one bad batch is not fatal
                logger.warning("entity batch failed (%s, %d ids): %s", etype, len(batch), exc)
    return out


def _dt_owner_values(pairs, prefixes=_DT_OWNER_PREFIXES) -> list[str]:
    """Values of any key that names an owner."""
    teams: list[str] = []
    for key, value in pairs:
        k = str(key or "").lower()
        if not value:
            continue
        if any(k == p or k.startswith(p + "-") or k.startswith(p + ".") for p in prefixes):
            teams.append(str(value))
    return list(dict.fromkeys(teams))


def _dt_tag_pairs(entity: dict):
    return [(t.get("key", ""), t.get("value", "")) for t in (entity.get("tags") or [])]


def _dt_property_pairs(entity: dict):
    """Flatten an entity's properties into (key, value) pairs.

    Properties hold strings, nested maps (host custom properties) and lists of
    ``{key, value}`` metadata, and an owner can be recorded in any of them.
    """
    pairs: list[tuple[str, str]] = []
    for key, value in (entity.get("properties") or {}).items():
        if isinstance(value, str):
            pairs.append((key, value))
        elif isinstance(value, dict):
            pairs += [(k, v) for k, v in value.items() if isinstance(v, str)]
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict) and "key" in item:
                    pairs.append((str(item["key"]), str(item.get("value", ""))))
    return pairs


def _dt_teams(collector) -> dict[str, dict]:
    """``builtin:ownership.teams`` -> ``{identifier: {name, contacts}}``.

    Optional: a token without ``settings.read`` simply yields nothing and the
    report falls back to raw team identifiers rather than failing.
    """
    teams: dict[str, dict] = {}
    try:
        for obj in collector.read_paginated(
            "/api/v2/settings/objects",
            {
                "schemaIds": "builtin:ownership.teams",
                "fields": "value",
                "pageSize": 500,
            },
            "items",
        ):
            value = obj.get("value") or {}
            identifier = value.get("identifier")
            if not identifier:
                continue
            contacts = [
                c.get("email") or c.get("url") or c.get("integrationType", "")
                for c in (value.get("contactDetails") or [])
            ]
            entry = {
                "name": value.get("name", identifier),
                "contacts": [c for c in contacts if c],
            }
            teams[identifier] = entry
            for supp in value.get("supplementaryIdentifiers") or []:
                sid = supp.get("supplementaryIdentifier") if isinstance(supp, dict) else supp
                if sid:
                    teams[sid] = entry
    except Exception as exc:  # noqa: BLE001 — ownership names are a nicety
        logger.info("could not read ownership teams (%s); using raw team ids", exc)
    return teams


def _dt_version(value) -> str:
    if isinstance(value, dict):
        return ".".join(str(value[k]) for k in ("major", "minor", "revision") if k in value)
    return str(value or "")


def _dt_restart_candidates(collector, window: str) -> dict[str, dict]:
    """``{pgi_id: {state, severity, name}}`` for everything needing a restart.

    Tries the deprecated v1 endpoint first because it filters server-side — one
    cheap call instead of scanning every process instance on the tenant — and
    falls back to v2 when it has been removed.
    """
    found: dict[str, dict] = {}

    # v1: filters server-side, but paginates through a RESPONSE HEADER rather
    # than a body field. Missing that silently truncates at one page.
    params: dict = {
        "restartRequired": "true",
        "includeDetails": "true",
        "relativeTime": window,
        "pageSize": 2000,
    }
    try:
        for _ in range(50):
            payload, headers = collector.read_api(
                "/api/v1/entity/infrastructure/processes", params
            )
            rows = payload if isinstance(payload, list) else (payload or {}).get("values", [])
            for row in rows or []:
                state = row.get("monitoringState") or {}
                eid = row.get("entityId", "")
                if not eid:
                    continue
                found[eid] = {
                    "state": "restart_required" if state.get("restartRequired") else "",
                    "severity": (
                        f'{state.get("actualMonitoringState", "?")}'
                        f'->{state.get("expectedMonitoringState", "?")}'
                    ),
                    "name": row.get("displayName", ""),
                }
            next_key = headers.get("Next-Page-Key") or headers.get("next-page-key")
            if not next_key:
                break
            params = {"nextPageKey": next_key}
        return found
    except Exception as exc:  # noqa: BLE001 — fall through to the v2 path
        logger.info("v1 process endpoint unusable (%s); using /api/v2/monitoringstate", exc)

    # v2: no server-side filter on state, so scan and filter here. Matches both
    # "restart_required" and "restart_required_host_group_inconsistent".
    for row in collector.read_paginated(
        "/api/v2/monitoringstate",
        {"entitySelector": 'type("PROCESS_GROUP_INSTANCE")', "pageSize": 500},
        "monitoringStates",
    ):
        state = str(row.get("state") or "")
        if "restart_required" not in state.lower():
            continue
        eid = row.get("entityId") or ""
        if eid:
            found[eid] = {
                "state": state,
                "severity": str(row.get("severity") or ""),
                "name": "",
            }
    return found


def run_dt_restart_required(collectors: list, params: dict[str, str]) -> list[list]:
    """Processes Dynatrace is waiting to restart, with who owns each one."""
    host_filter = (params.get("host") or "").strip().lower()
    window = (params.get("window") or "3days").strip() or "3days"

    rows: list[list] = []
    for c in _require_dynatrace(collectors):
        candidates = _dt_restart_candidates(c, window)
        if not candidates:
            continue

        pgis = _dt_fetch_entities(c, list(candidates))
        # Second hop: the hosts and process groups those instances belong to.
        parents: list[str] = []
        for ent in pgis.values():
            parents += _dt_related(ent, "HOST-")
            parents += _dt_related(ent, "PROCESS_GROUP-")
        parent_entities = _dt_fetch_entities(c, parents)
        teams = _dt_teams(c)

        for pgi_id, found in candidates.items():
            pgi = pgis.get(pgi_id, {})
            host_ids = _dt_related(pgi, "HOST-")
            # PROCESS_GROUP_INSTANCE ids also start with "PROCESS_GROUP-", so
            # the instances have to be filtered back out to find the real group.
            pg_ids = [p for p in _dt_related(pgi, "PROCESS_GROUP-") if "INSTANCE" not in p]
            host = parent_entities.get(host_ids[0], {}) if host_ids else {}
            pg = parent_entities.get(pg_ids[0], {}) if pg_ids else {}

            host_name = host.get("displayName", "")
            if host_filter and host_filter not in host_name.lower():
                continue

            # Most specific owner wins: the process, then its group, then the
            # host it runs on. A management zone is a weak proxy, not ownership.
            owner_ids: list[str] = []
            source = "none"
            for label, pairs in (
                ("process", _dt_tag_pairs(pgi)),
                ("process group", _dt_tag_pairs(pg)),
                ("host tag", _dt_tag_pairs(host)),
                ("host property", _dt_property_pairs(host)),
            ):
                owner_ids = _dt_owner_values(pairs)
                if owner_ids:
                    source = label
                    break

            zones = "; ".join(mz.get("name", "") for mz in (pgi.get("managementZones") or []))
            if not owner_ids and zones:
                source = "management zone"

            names, contacts = [], []
            for oid in owner_ids:
                meta = teams.get(oid)
                names.append(meta["name"] if meta else oid)
                if meta:
                    contacts += meta["contacts"]

            rows.append([
                c.instance,
                host_name or "—",
                found.get("name") or pgi.get("displayName", ""),
                pg.get("displayName", ""),
                ", ".join(names) or ("—" if owner_ids else "UNOWNED"),
                ", ".join(dict.fromkeys(contacts)),
                source,
                _dt_version((pgi.get("properties") or {}).get("installerVersion")),
                _dt_version((host.get("properties") or {}).get("agentVersion")),
                found.get("state", ""),
                zones,
            ])

    if not rows and host_filter:
        raise RunbookError(
            f"No process matching host {host_filter!r} needs a restart. "
            "The host name is matched as a substring — check the spelling, or "
            "clear the box to list every host."
        )
    # Unowned first: those are the ones somebody has to chase down.
    rows.sort(key=lambda r: (r[4] != "UNOWNED", r[1].lower(), r[2].lower()))
    return rows


# --- The catalogue ----------------------------------------------------------

_IPS_PARAM = Param(
    name="ips",
    label="IP addresses",
    kind="textarea",
    placeholder="10.19.42.67\n10.19.42.82\n10.19.87.12",
    required=True,
    help="One per line, or separated by commas / spaces.",
)

SCRIPTS: tuple[Script, ...] = (
    Script(
        slug="common-hosts",
        title="Common Hosts Across Tools",
        platform="all",
        tagline="Choose an instance and compare every source that reports the same host.",
        purpose=(
            "Finds host identities reported by at least two monitoring sources, using "
            "a real IP address first and a normalized hostname as a safe fallback.",
            "Choose one instance to use it as the anchor; the result then shows every "
            "matching Zabbix, Dynatrace, NNMi, SiteScope, or DigitalView record with "
            "its status and operational details.",
        ),
        steps=(
            "Group stored host inventory by IP, ignoring placeholder addresses such "
            "as 127.0.0.1.",
            "Keep only identities reported by two different source/instance pairs "
            "and apply the selected instance as the anchor filter.",
            "Show one row per source record with status, last seen, group, owner, "
            "and whether a Dynatrace agent is deployed.",
        ),
        columns=("Common Identity", "Platform", "Instance", "Hostname", "IP",
                 "Status", "Last Seen", "Group", "Owner", "Agent Deployed"),
        api_calls=("Stored Host inventory",),
        runner=run_common_hosts,
        notes=(
            "This is read-only and does not call the monitoring APIs again; it uses "
            "the latest normalized inventory already collected by the dashboard.",
            "If the report is empty, collect hosts from at least two tools first, and "
            "make sure their IPs or hostnames resolve to the same identity.",
        ),
    ),
    Script(
        slug="unavailable-hosts",
        title="Unavailable Hosts",
        platform="zabbix",
        tagline="Enabled hosts that Zabbix currently cannot reach.",
        purpose=(
            "Lists every host that is switched on in Zabbix but whose monitoring "
            "interface is reporting as unavailable — the agent is not answering, "
            "SNMP is timing out, or the host is unreachable. These are the hosts "
            "that look monitored on paper but are silently producing nothing.",
            "Disabled hosts are deliberately excluded: a host you turned off on "
            "purpose is not a problem, and mixing the two makes the list useless.",
        ),
        steps=(
            "Query every enabled host on the selected instance, pulling its "
            "interfaces, host groups and linked templates in one call.",
            "Keep only hosts with at least one interface in the 'unavailable' state.",
            "Report the failing interface's own error text, which is usually the "
            "fastest way to tell a dead agent from a firewall block.",
        ),
        columns=("Zabbix", "Host", "Visible Name", "IP", "Host Groups",
                 "Templates", "Last Error"),
        api_calls=("host.get",),
        runner=run_unavailable_hosts,
        notes=(
            "Availability moved from the host object onto the interface in "
            "Zabbix 6.0. This reads the interface, so it works on 5.x and 6.x/7.x "
            "alike — the original per-server scripts filtered on the old host-level "
            "field and returned nothing on newer servers.",
        ),
    ),
    Script(
        slug="disabled-hosts",
        title="Disabled Hosts",
        platform="zabbix",
        tagline="Everything with monitoring switched off, and what it was linked to.",
        purpose=(
            "Returns every host whose status is Disabled, together with its IP, "
            "host groups and the templates it still has attached.",
            "The usual reason to run it is an audit: hosts get disabled during a "
            "migration or a maintenance window and are never switched back on. "
            "Because the template list comes along, you can also see at a glance "
            "what monitoring would resume if you re-enabled each one.",
        ),
        steps=(
            "Query hosts filtered on status = 1 (disabled) on each selected instance.",
            "Resolve the display IP from the main interface, falling back to DNS "
            "name for interfaces configured by name.",
            "Flatten groups and templates into sorted, comma-joined columns.",
        ),
        columns=("Zabbix", "Host ID", "Host", "Visible Name", "IP",
                 "Host Groups", "Templates", "Status"),
        api_calls=("host.get",),
        runner=run_disabled_hosts,
    ),
    Script(
        slug="host-inventory-backup",
        title="Host Inventory Backup",
        platform="zabbix",
        tagline="Full snapshot of every host — take it before you change anything.",
        purpose=(
            "Produces a complete inventory of one Zabbix server: every host with "
            "its technical and visible name, enabled/disabled status, IP, host "
            "groups, linked templates, tags and inventory mode.",
            "This is the report to export before a bulk change, a template "
            "re-link or a server upgrade. If something is wrong afterwards, the "
            "workbook tells you exactly what the configuration looked like before.",
        ),
        steps=(
            "Pull all hosts in a single call, including interfaces, groups, "
            "templates and tags.",
            "Render tags as 'tag=value' pairs joined by semicolons, and translate "
            "the numeric inventory mode into Disabled / Manual / Automatic.",
            "Emit one row per host, sorted by instance then host name.",
        ),
        columns=("Zabbix", "Host ID", "Host Name", "Visible Name", "Status",
                 "IP Address", "Host Groups", "Assigned Templates", "Tags",
                 "Inventory Mode"),
        api_calls=("host.get",),
        runner=run_host_backup,
        notes=(
            "This is the heaviest read in the Runbook — it returns every host on "
            "the instance. Pick a single instance rather than 'All' unless you "
            "really want the whole estate in one sheet.",
        ),
    ),
    Script(
        slug="ip-lookup",
        title="IP Lookup",
        platform="zabbix",
        tagline="Given an IP, find which Zabbix server monitors it — and as what.",
        purpose=(
            "Answers the question that comes up most often on a shift: somebody "
            "sends an IP and asks whether it is monitored, and if so where. The "
            "script searches every selected Zabbix instance for a host owning "
            "that IP on any interface.",
            "Each hit reports the instance it was found on, the host and visible "
            "names, whether it is enabled, its host groups and its templates. IPs "
            "that match nothing still get a row marked NOT FOUND, so the output "
            "lines up one-to-one with the list you pasted in.",
        ),
        steps=(
            "Split the input box into individual IPs (commas, spaces or newlines).",
            "Ask each instance for hosts filtered on those IPs server-side.",
            "Report every match, then add a NOT FOUND row for any IP nothing matched.",
        ),
        columns=("IP", "Zabbix", "Host ID", "Host", "Visible Name", "Status",
                 "Host Groups", "Templates"),
        api_calls=("host.get",),
        params=(_IPS_PARAM,),
        runner=run_ip_lookup,
        notes=(
            "The filtering happens on the Zabbix server, not here. The original "
            "scripts downloaded the full host list and matched in Python, which "
            "is why they took so long on the larger instances.",
        ),
    ),
    Script(
        slug="ip-lookup-all",
        title="IP Lookup (All Tools)",
        platform="all",
        tagline="Given an IP, find it across every tool we have - live or inventory-only.",
        purpose=(
            "The same question as 'IP Lookup', but without picking a tool first: "
            "somebody sends an IP and the honest answer is often 'it's in more "
            "than one of our systems' - a host in Zabbix, its service in "
            "Dynatrace, the switch port in NNMi, an inventory row in SiteScope "
            "or Digital View. This searches all five in one pass instead of "
            "checking each console by hand.",
            "Zabbix, Dynatrace and NNMi are queried live. SiteScope and Digital "
            "View are not pull-integrated yet - SiteScope arrives by push, "
            "Digital View is loaded from an uploaded inventory workbook - so "
            "those two are read from whatever is already stored for them "
            "instead of queried live. Either way, if the inventory exists, it "
            "shows up here even before an integration is fully wired up.",
            "Each hit reports which platform it was found on, the instance, its "
            "name, status, and group - so a glance at the Platform column tells "
            "you it's '2 on Zabbix, 1 on NNMi', not just a bare host list. IPs "
            "that match nothing anywhere still get a NOT FOUND row, so the "
            "output lines up one-to-one with the list you pasted in.",
        ),
        steps=(
            "Split the input box into individual IPs (commas, spaces or newlines).",
            "Query every live Zabbix instance, filtered server-side on those IPs.",
            "Walk every live Dynatrace tenant's HOST entities and match their IPs.",
            "Walk every live NNMi instance's nodes and match their resolved IPs.",
            "Read whatever SiteScope and Digital View hosts are already stored "
            "and match their IPs too - no live query for either.",
            "Report every match with which platform it came from, then add a "
            "NOT FOUND row for any IP nothing matched anywhere.",
        ),
        columns=("IP", "Platform", "Instance", "Name", "Status", "Group"),
        api_calls=("host.get", "GET /api/v2/entities", "NodeBean.getNodes",
                    "Host table (SiteScope + Digital View, no live call)"),
        params=(_IPS_PARAM,),
        runner=run_cross_platform_ip_lookup,
        notes=(
            "Dynatrace has no reliable server-side IP filter across tenants, so "
            "that platform's host list is walked once per instance and matched "
            "here - same shape the other Dynatrace scripts already use. Zabbix "
            "still filters server-side, same as the single-tool IP Lookup.",
            "SiteScope and Digital View rows reflect whatever has already been "
            "ingested (via the SiteScope forwarder, or the last Digital View "
            "workbook upload) - not a live check. An IP missing from those two "
            "may simply not have been loaded yet, not necessarily unmonitored.",
            "Pick 'All' as the instance to search every configured platform at "
            "once, or narrow to one specific instance from the picker.",
        ),
    ),
    Script(
        slug="hostname-lookup-all",
        title="Hostname Lookup (All Tools)",
        platform="all",
        tagline="Given a hostname or device name, find it across every tool we have.",
        purpose=(
            "The same idea as 'IP Lookup (All Tools)', but you search by hostname "
            "or device name instead of IP. Somebody sends a server name and you "
            "need to know which platforms monitor it — Zabbix, Dynatrace, NNMi, "
            "SiteScope, Digital View — without checking each console by hand.",
            "Zabbix is searched by both the technical host name and the visible "
            "name. Dynatrace matches the display name. NNMi matches the node "
            "name and long name. SiteScope and Digital View are read from the "
            "Host table inventory.",
            "Each hit reports which platform it was found on, the instance, its "
            "names, IP, status, and group. Hostnames that match nothing anywhere "
            "get a NOT FOUND row.",
        ),
        steps=(
            "Split the input box into individual hostnames (commas, spaces or newlines).",
            "Search every live Zabbix instance by host and visible name (wildcard).",
            "Walk every live Dynatrace tenant's HOST entities and match displayName.",
            "Walk every live NNMi instance's nodes and match name/longName.",
            "Search the Host table for SiteScope, Digital View, and any other "
            "secondary hostname matches.",
            "Report every match with which platform it came from, then add a "
            "NOT FOUND row for any name nothing matched anywhere.",
        ),
        columns=("Search", "Platform", "Instance", "Name", "Visible/Long Name",
                 "IP", "Status", "Group"),
        api_calls=("host.get", "GET /api/v2/entities", "NodeBean.getNodes",
                    "Host table (SiteScope + Digital View + secondary matches)"),
        params=(
            Param(
                name="hostnames",
                label="Hostnames / Device names",
                kind="textarea",
                placeholder="MW10\nCORE-SW-01\napp-server-prod",
                required=True,
                help="One per line, or separated by commas / spaces.",
            ),
        ),
        runner=run_hostname_lookup_all,
        notes=(
            "Zabbix uses server-side wildcard search on both technical and "
            "visible names, so partial matches work (e.g. 'MW' finds 'MW10').",
            "Dynatrace and NNMi are walked client-side, same as the IP Lookup.",
            "The Host table search also catches hosts by IP or ip_all, so you "
            "can mix hostnames and IPs in the same search if needed.",
            "Pick 'All' as the instance to search every configured platform at "
            "once, or narrow to one specific instance from the picker.",
        ),
    ),
    Script(
        slug="ip-monitoring-status",
        title="IP Monitoring Status",
        platform="zabbix",
        tagline="Bulk check: are these IPs in Zabbix, enabled, and collecting data?",
        purpose=(
            "Takes a list of IPs and produces the audit table the capacity and "
            "network teams usually ask for: for each address, is there a host, "
            "is it enabled, how many items does it have, and which templates.",
            "The key column is Monitoring. A host can be enabled and still "
            "collect nothing — no template linked, or every item disabled. This "
            "report marks that case NOT MONITORED rather than letting an enabled "
            "but empty host pass as healthy.",
        ),
        steps=(
            "Look each IP up server-side on every selected instance.",
            "Count the enabled items of all matched hosts in one batched call.",
            "Mark a host MONITORED only when it is enabled AND has at least one "
            "enabled item; everything else, including unmatched IPs, is "
            "NOT MONITORED.",
        ),
        columns=("IP", "Zabbix", "Host ID", "Host Name", "Visible Name",
                 "Status", "Monitoring", "Items", "Templates"),
        api_calls=("host.get", "item.get"),
        params=(_IPS_PARAM,),
        runner=run_ip_monitoring_status,
    ),
    Script(
        slug="proxy-status",
        title="Proxy Status",
        platform="zabbix",
        tagline="Health of every Zabbix proxy, with how many hosts each one carries.",
        purpose=(
            "Reports the whole proxy fleet across the selected instances: each "
            "proxy's online/offline state, its address and port, whether it runs "
            "in active or passive mode, when it last checked in, its version, and "
            "how many hosts depend on it.",
            "An offline proxy silently stops data for every host behind it, so "
            "the host count column matters as much as the status — it tells you "
            "how big the blind spot is.",
        ),
        steps=(
            "Call proxy.get on each selected instance, asking for a host count.",
            "Translate the numeric state and operating mode into readable "
            "ONLINE/OFFLINE and ACTIVE/PASSIVE values.",
            "Convert the last-access Unix timestamp into a real datetime.",
        ),
        columns=("Zabbix", "Proxy ID", "Proxy Name", "Status", "Proxy Address",
                 "Port", "Proxy Mode", "Last Access", "Version", "Hosts"),
        api_calls=("proxy.get",),
        runner=run_proxy_status,
        notes=(
            "Zabbix 6.4 renamed the proxy fields (host -> name, status -> "
            "operating_mode) and added a separate state field. Both schemas are "
            "handled, so this works against old and new servers in one run.",
        ),
    ),
    Script(
        slug="group-audit",
        title="Host Group Audit (vCenter)",
        platform="zabbix",
        tagline="Per-group audit: which hosts are enabled but collecting nothing.",
        purpose=(
            "Walks every host group whose name matches the search text — "
            "'Vcenter_' by default, which covers the vCenter groups — and reports "
            "each host in them with its status, item count and templates.",
            "It was written for the VMware estate, where a guest can be present "
            "and enabled but have no working template link, so it shows up as "
            "monitored while producing no data. Change the search text to audit "
            "any other family of groups the same way.",
        ),
        steps=(
            "Find every host group whose name contains the search text.",
            "List all hosts in those groups with their groups and templates.",
            "Count enabled items for all of them in one batched call, then mark "
            "each host MONITORED or NOT MONITORED.",
        ),
        columns=("Zabbix", "Host Group", "Host ID", "Host Name", "Visible Name",
                 "Status", "Monitoring", "Items", "Templates"),
        api_calls=("hostgroup.get", "host.get", "item.get"),
        params=(
            Param(
                name="group",
                label="Host group contains",
                placeholder="Vcenter_",
                help="Substring match on the group name. Leave as Vcenter_ for "
                     "the VMware audit.",
            ),
        ),
        runner=run_group_audit,
    ),
    Script(
        slug="ip-history",
        title="IP Metric History",
        platform="zabbix",
        tagline="Raw numeric history for one IP over a chosen time window.",
        purpose=(
            "Exports every numeric sample Zabbix stored for a single host, "
            "between the two timestamps you choose. Each row is one reading: the "
            "metric name, its key, its unit, the timestamp and the value.",
            "This is the report to run when someone asks what a server was doing "
            "during an incident. Only float and unsigned items are included — "
            "text and log items are not comparable and would just bloat the sheet.",
        ),
        steps=(
            "Find the host owning the IP on each selected instance.",
            "List its enabled numeric items, then fetch history one call per "
            "value type rather than one call per item.",
            "Convert Unix clock values into datetimes and sort oldest first.",
        ),
        columns=("Zabbix", "Host", "IP", "Item ID", "Metric", "Key", "Units",
                 "Timestamp", "Value"),
        api_calls=("host.get", "item.get", "history.get"),
        params=(
            Param(name="ips", label="IP address", placeholder="10.19.42.67",
                  required=True, help="Exactly one IP for this report."),
            Param(name="date_from", label="From (UTC)", kind="datetime", required=True),
            Param(name="date_to", label="To (UTC)", kind="datetime", required=True),
        ),
        runner=run_ip_history,
        notes=(
            "History is the largest table in any Zabbix database. Results are "
            "capped by RUNBOOK_MAX_ROWS; keep the window tight — a day or two "
            "of a busy host is already tens of thousands of rows.",
        ),
    ),
    Script(
        slug="dt-restart-required",
        title="Processes Requiring Restart",
        platform="dynatrace",
        tagline="Processes waiting on a restart, and who owns each one.",
        purpose=(
            "Lists every process instance Dynatrace has flagged as needing a "
            "restart — usually because a OneAgent was upgraded underneath it, so "
            "the running process is still instrumented by the old version. Until "
            "someone restarts it, that process is monitored with whatever the "
            "previous agent supported.",
            "The point of the report is the owner column. These restarts are not "
            "the monitoring team's to perform: each one belongs to whoever runs "
            "the application. Resolving the owner turns a list of hundreds into "
            "a set of short lists you can actually send to people.",
            "Leave the host box empty for the whole estate, or type part of a "
            "host name to see just that server's processes and their owners.",
        ),
        steps=(
            "Ask Dynatrace for the processes flagged restart-required. The "
            "deprecated v1 endpoint filters server-side, so it is tried first; "
            "if it has been removed, every process instance's monitoring state "
            "is scanned instead and filtered here.",
            "Look the process instances up in batches of 50, then their parent "
            "hosts and process groups in a second batched pass.",
            "Resolve the owner from the most specific place it appears: the "
            "process's own tags, then its group's, then the host's tags, then "
            "the host's properties.",
            "Translate team identifiers into names and contact addresses via "
            "the tenant's ownership settings, when the token can read them.",
        ),
        columns=("Instance", "Host", "Process", "Process Group", "Owner",
                 "Owner Contact", "Owner From", "Process Agent", "Host Agent",
                 "State", "Management Zones"),
        api_calls=("entity/infrastructure/processes", "monitoringstate",
                   "entities", "settings/objects"),
        params=(
            Param(
                name="host",
                label="Host contains",
                placeholder="dr-evcag1",
                help="Substring match on the host name. Leave empty for every host.",
            ),
            Param(
                name="window",
                label="Lookback",
                placeholder="3days",
                help="How far back to look for processes seen running. Dynatrace "
                     "caps this at 3days, which is also the default.",
            ),
        ),
        runner=run_dt_restart_required,
        notes=(
            "Rows with no owner are listed first — those are the ones somebody "
            "has to chase down before the restart can be scheduled.",
            "Ownership names and contacts come from the tenant's ownership "
            "settings, which need the settings.read scope on the token. Without "
            "it the report still works and shows the raw team identifier.",
            "The lookback is a Dynatrace limit, not ours: the v1 endpoint only "
            "covers processes seen in the last three days, so this is 'restart "
            "required among processes seen recently', not 'ever'.",
        ),
    ),
    # --- Documented, deliberately not runnable from the web -----------------
    Script(
        slug="add-hosts",
        title="Bulk Add Hosts",
        platform="zabbix",
        tagline="Creates hosts in Zabbix from a spreadsheet. CLI only.",
        purpose=(
            "Reads a spreadsheet with IP, Hostname, Group and Port columns and "
            "creates one Zabbix host per row. Port 161 produces an SNMPv2 "
            "interface using the {$SNMP_COMMUNITY} macro with bulk requests "
            "enabled; ports 9999 and 10050 produce a Zabbix Agent interface. Any "
            "other port is rejected.",
            "Rows whose host name already exists are skipped rather than "
            "duplicated, and the host group must already exist — the script "
            "resolves the name to an ID and fails the row if there is no match.",
        ),
        steps=(
            "Validate every row: IP, Hostname, Group and an allowed port are all "
            "required.",
            "Skip any host name that already exists on the target server.",
            "Create the host with a single main interface matching the port.",
        ),
        columns=("IP", "Hostname", "Group", "Port", "Result"),
        api_calls=("host.get", "hostgroup.get", "host.create"),
        read_only=False,
        notes=(
            "This script CREATES objects in Zabbix, so it has no Run button "
            "here. The Runbook is a reporting surface: everything it can run "
            "goes through a transport that refuses any non-read API method. Run "
            "this one from the CLI, where the spreadsheet and the target server "
            "are explicit and reviewable.",
        ),
    ),
    Script(
        slug="add-users",
        title="Bulk Add Users",
        platform="zabbix",
        tagline="Creates LDAP/SAML users from a spreadsheet. CLI only.",
        purpose=(
            "Reads a spreadsheet with Username, Groups and Role columns and "
            "creates one Zabbix user per row, splitting the Groups cell on "
            "semicolons for multi-group membership.",
            "No password is sent when the account is created, which is "
            "deliberate: these users authenticate against LDAP/SAML, and a "
            "locally-set password would be both unused and a liability.",
        ),
        steps=(
            "Skip any username that already exists on the target server.",
            "Resolve each user-group name to its ID and the role name to its ID.",
            "Create the user with that role and group list, and no password.",
        ),
        columns=("Username", "Groups", "Role", "Result"),
        api_calls=("user.get", "usergroup.get", "role.get", "user.create"),
        read_only=False,
        notes=(
            "This script CREATES users, so it has no Run button here. Creating "
            "accounts is an identity change and belongs in a reviewed CLI run, "
            "not behind a dashboard button.",
        ),
    ),
    Script(
        slug="disable-hosts",
        title="Bulk Disable Hosts",
        platform="zabbix",
        tagline="Switches monitoring off for a list of IPs. CLI only.",
        purpose=(
            "Takes a list of IP addresses, finds every Zabbix host owning one of "
            "them, and sets each to disabled so Zabbix stops monitoring it. IPs "
            "with no matching host are reported as Not Found and skipped.",
            "The normal use is decommissioning: a batch of servers is retired and "
            "their alerts need to stop before the hosts themselves are removed.",
        ),
        steps=(
            "Look each IP up on the target server.",
            "Set status = 1 on every matching host.",
            "Report each IP as Disabled, Failed or Not Found.",
        ),
        columns=("IP", "Host ID", "Host", "Result"),
        api_calls=("host.get", "host.update"),
        read_only=False,
        notes=(
            "This script STOPS monitoring, which means alerts stop too. It has "
            "no Run button here on purpose — a mistyped IP list silently blinds "
            "you to real servers. Use 'IP Lookup' first to confirm exactly which "
            "hosts the list resolves to, then run the change from the CLI.",
        ),
    ),
)

SCRIPTS_BY_SLUG: dict[str, Script] = {s.slug: s for s in SCRIPTS}


def scripts_for(platform: str | None) -> list[Script]:
    """Return the catalogue, optionally narrowed to one platform."""
    if not platform or platform == "all":
        return list(SCRIPTS)
    return [s for s in SCRIPTS if s.platform == platform]


def platform_counts() -> dict[str, int]:
    """``{platform: number of catalogued scripts}`` for the filter tabs."""
    counts = {p: 0 for p in PLATFORMS}
    for s in SCRIPTS:
        counts[s.platform] = counts.get(s.platform, 0) + 1
    return counts


def runbook_instances(settings: Settings, platform: str | None = None) -> list[dict]:
    """Configured instances the Runbook can target, for the instance picker."""
    return [
        {"name": s.name, "platform": s.platform}
        for s in load_servers(settings)
        if not platform or platform == "all" or s.platform == platform
    ]


def collectors_for(instance: str | None, platform: str) -> list:
    """Resolve the live collector(s) a run should use.

    Borrowing the scheduler's already-authenticated collectors is what makes a
    run cheap — there is no second login and no second connection pool.
    """
    from app.scheduler import get_service

    service = get_service()
    if instance and instance != "all":
        collector = service.get(instance)
        if collector is None:
            raise RunbookError(f"Unknown instance {instance!r}.")
        return [collector]
    if platform == "all":
        return list(service.collectors.values())
    return [c for c in service.collectors.values() if getattr(c, "name", "") == platform]


def execute(
    script: Script,
    instance: str | None,
    params: dict[str, str],
    settings: Settings,
) -> list[list]:
    """Run a catalogued script and return its rows, capped and validated."""
    if script.runner is None or not script.read_only:
        raise RunbookError(
            f"{script.title} changes the monitoring configuration and cannot be "
            "run from the Runbook. See the notes on this page."
        )
    if not settings.enable_runbook:
        raise RunbookError("The Runbook is disabled (ENABLE_RUNBOOK=false).")

    for p in script.params:
        if p.required and not (params.get(p.name) or "").strip():
            raise RunbookError(f"{p.label} is required.")

    # Common Hosts reads the normalized Host table and accepts a comma-separated
    # set of instances; it must not be passed to collectors_for(), which expects
    # one exact collector name.
    collectors = [] if script.slug == "common-hosts" else collectors_for(instance, script.platform)
    rows = script.runner(collectors, params)

    cap = max(1, int(settings.runbook_max_rows))
    if len(rows) > cap:
        logger.warning("%s returned %d rows; capped at %d", script.slug, len(rows), cap)
        rows = rows[:cap]
    return rows
