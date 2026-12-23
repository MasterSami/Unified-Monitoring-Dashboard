"""Data-direct answer formatters — no LLM, 100% accurate.

For simple queries (alerts, status, capacity, summary), we format the
tool results directly into a readable answer. This is:
  - Instant (no 15-60s LLM wait)
  - 100% accurate (data straight from DB, nothing invented)
  - In the team's style: Egyptian Arabic with English technical terms

The LLM is reserved for investigation/RCA where real analysis is needed.
"""

from __future__ import annotations

from typing import Any

from .tools import ToolResult


def _sev_emoji(sev: int | str | None) -> str:
    s = str(sev or "").lower()
    if s in ("5", "disaster"):
        return "DISASTER"
    if s in ("4", "critical", "high"):
        return "CRITICAL"
    if s in ("3", "average", "warning"):
        return "WARNING"
    if s in ("2", "information", "info"):
        return "INFO"
    return str(sev or "?").upper()


def _time_short(iso: str | None) -> str:
    if not iso:
        return "-"
    return iso[11:16] if len(iso) > 16 else iso


def _platform_short(p: str | None) -> str:
    return (p or "-").capitalize()


# ---------------------------------------------------------------------------
# Alert formatters
# ---------------------------------------------------------------------------


def format_host_alerts(results: list[ToolResult], hostname: str | None) -> str | None:
    if not results or not results[0].ok:
        return None

    r = results[0]
    meta = r.meta or {}

    if meta.get("resolution") == "none":
        return f"مفيش host اسمه '{meta.get('query', hostname)}' في SAMIX."
    if meta.get("resolution") == "ambiguous":
        candidates = meta.get("candidates", [])
        return (
            f"'{meta.get('query', hostname)}' مش واضح — ممكن يكون واحد من:\n"
            + "\n".join(f"  - {c}" for c in candidates)
            + "\n\nحدد اسم الـ host بالظبط."
        )

    rows = r.rows
    resolved_hosts = meta.get("resolved_hosts", [hostname])
    host_label = ", ".join(resolved_hosts) if resolved_hosts else hostname or "?"
    monitored_by = meta.get("monitored_by", [])

    if not rows:
        platforms_str = ", ".join(_platform_short(p) for p in monitored_by) if monitored_by else "unknown platforms"
        return (
            f"**{host_label}** مفيش عليه alerts active.\n\n"
            f"Monitored by: {platforms_str}"
        )

    lines = [f"**{host_label}** عليه **{len(rows)} alert(s)** active:\n"]
    for a in rows:
        sev = _sev_emoji(a.get("severity_label") or a.get("severity"))
        title = a.get("title") or "-"
        platform = _platform_short(a.get("source_platform"))
        since = _time_short(a.get("started_at"))
        state = a.get("state", "active")
        line = f"- **[{sev}]** {title} ({platform}, since {since})"
        if state == "resolved":
            line += " [RESOLVED]"
        lines.append(line)

    if monitored_by:
        lines.append(f"\nMonitored by: {', '.join(_platform_short(p) for p in monitored_by)}")

    return "\n".join(lines)


def format_alerts_summary(results: list[ToolResult]) -> str | None:
    if not results or not results[0].ok:
        return None

    r = results[0]
    rows = r.rows
    meta = r.meta or {}

    if not rows:
        platform_filter = meta.get("platform")
        if platform_filter:
            return f"مفيش alerts active على {_platform_short(platform_filter)} دلوقتي."
        return "مفيش alerts active دلوقتي في SAMIX."

    by_platform = meta.get("by_platform", {})
    by_severity = meta.get("by_severity", {})
    total = meta.get("returned", len(rows))

    lines = [f"**{total} alert(s) active** دلوقتي:\n"]

    if by_severity:
        sev_parts = []
        for sev_key in sorted(by_severity, reverse=True):
            sev_parts.append(f"{_sev_emoji(sev_key)}: {by_severity[sev_key]}")
        lines.append("Severity breakdown: " + " | ".join(sev_parts))

    if by_platform:
        plat_parts = [f"{_platform_short(p)}: {c}" for p, c in sorted(by_platform.items())]
        lines.append("By platform: " + " | ".join(plat_parts))

    lines.append("")

    for a in rows:
        sev = _sev_emoji(a.get("severity_label") or a.get("severity"))
        host = a.get("host") or "-"
        title = a.get("title") or "-"
        platform = _platform_short(a.get("source_platform"))
        since = _time_short(a.get("started_at"))
        lines.append(f"- **[{sev}]** {host}: {title} ({platform}, {since})")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Status formatter
# ---------------------------------------------------------------------------


def format_host_status(results: list[ToolResult], hostname: str | None) -> str | None:
    if not results or not results[0].ok:
        return None

    r = results[0]
    meta = r.meta or {}

    if meta.get("resolution") == "none":
        return f"مفيش host اسمه '{meta.get('query', hostname)}' في SAMIX."
    if meta.get("resolution") == "ambiguous":
        candidates = meta.get("candidates", [])
        return (
            f"'{meta.get('query', hostname)}' مش واضح — ممكن يكون واحد من:\n"
            + "\n".join(f"  - {c}" for c in candidates)
            + "\n\nحدد اسم الـ host بالظبط."
        )

    rows = r.rows
    resolved_hosts = meta.get("resolved_hosts", [hostname])
    host_label = ", ".join(resolved_hosts) if resolved_hosts else hostname or "?"
    monitored_by = meta.get("monitored_by", [])
    not_monitored = meta.get("not_monitored_by", [])

    lines = [f"**{host_label}** status:\n"]

    for row in rows:
        platform = _platform_short(row.get("source_platform"))
        status = (row.get("status") or "?").upper()
        last_seen = _time_short(row.get("last_seen"))
        group = row.get("group") or "-"
        ip = row.get("ip") or ""
        ip_part = f" ({ip})" if ip else ""
        lines.append(f"- **{platform}**: {status}{ip_part} — group: {group}, last seen: {last_seen}")

    if not_monitored:
        lines.append(f"\nNot monitored by: {', '.join(_platform_short(p) for p in not_monitored)}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Capacity formatter
# ---------------------------------------------------------------------------


def format_capacity(results: list[ToolResult], hostname: str | None) -> str | None:
    if not results or not results[0].ok:
        return None

    r = results[0]
    meta = r.meta or {}

    if meta.get("resolution") == "none":
        return f"مفيش host اسمه '{meta.get('query', hostname)}' في SAMIX."
    if meta.get("resolution") == "ambiguous":
        candidates = meta.get("candidates", [])
        return (
            f"'{meta.get('query', hostname)}' مش واضح — ممكن يكون واحد من:\n"
            + "\n".join(f"  - {c}" for c in candidates)
            + "\n\nحدد اسم الـ host بالظبط."
        )

    rows = r.rows
    if not rows:
        if hostname:
            return f"**{hostname}** مفيش capacity risks عليه."
        return "مفيش capacity risks في SAMIX دلوقتي."

    if hostname:
        resolved_hosts = meta.get("resolved_hosts", [hostname])
        host_label = ", ".join(resolved_hosts) if resolved_hosts else hostname
        lines = [f"**{host_label}** capacity:\n"]
    else:
        lines = [f"**{len(rows)} capacity risk(s)**:\n"]

    for row in rows:
        host = row.get("hostname") or "-"
        resource = row.get("resource") or "-"
        subject = row.get("subject") or ""
        current = row.get("current_pct")
        classification = (row.get("classification") or "?").upper()
        days_90 = row.get("days_to_90pct")

        subject_part = f" ({subject})" if subject else ""
        current_part = f"{current:.0f}%" if isinstance(current, (int, float)) else "?"
        eta_part = f" — reaches 90% in **{days_90:.0f} days**" if isinstance(days_90, (int, float)) else ""

        if hostname:
            lines.append(f"- **{resource}{subject_part}**: {current_part} [{classification}]{eta_part}")
        else:
            lines.append(f"- **{host}** {resource}{subject_part}: {current_part} [{classification}]{eta_part}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# No-data / unresolved
# ---------------------------------------------------------------------------


NO_DATA_ANSWER = (
    "مقدرتش أجمع بيانات للسؤال ده.\n\n"
    "جرب تسأل بشكل أوضح، مثلاً:\n"
    "- \"ايه المشاكل على MW10\"\n"
    "- \"حالة CC-IVRLB3\"\n"
    "- \"investigate P-12345\"\n"
    "- \"أخطر 10 alerts\""
)

GREETING_ANSWER = (
    "أهلاً! أنا SAMIX AI — بحقق في المشاكل وبدور على الـ Root Cause.\n\n"
    "اسألني عن أي host أو alert أو مشكلة وهعملك تحليل كامل.\n"
    "ممكن تسأل بالعربي أو English."
)
