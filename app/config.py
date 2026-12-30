"""Application configuration via pydantic-settings.

All runtime configuration is read from environment variables (optionally
sourced from a local ``.env`` file). No credentials are ever hardcoded.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed application settings loaded from the environment / ``.env``."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Core ---------------------------------------------------------------
    database_url: str = "sqlite:///./dashboard.db"
    poll_interval_minutes: int = 5
    enabled_collectors: str = "zabbix,dynatrace,nnmi"
    mock_mode: bool = True
    tls_verify: bool = False

    # Path to the YAML file listing all monitored servers (one entry per
    # instance, grouped by platform). See servers.example.yaml.
    servers_config: str = "servers.yaml"

    # How far back Dynatrace's /entities API looks when listing hosts, in days.
    # Entities is a time-windowed API: a HOST entity that has not reported
    # within the requested window is simply absent from the response, with no
    # error and no hint that anything was excluded. Left unset, the call falls
    # back to Dynatrace's own default window, which is short enough that a
    # host reporting only intermittently — or one that stopped reporting a
    # while ago but was never decommissioned in Dynatrace — silently vanishes
    # from the dashboard instead of showing up as "down". A wide default here
    # trades a slightly larger response for hosts never going missing quietly.
    dynatrace_entity_lookback_days: int = 370

    # Default recipient for the Zabbix "send test mail" action.
    test_mail_to: str = ""

    # How the Zabbix test mail is sent:
    #   ui    - drive the frontend's Test button, so the ZABBIX SERVER sends it
    #   smtp  - connect to the relay directly from wherever this app runs
    #   auto  - try ui first, fall back to smtp (default)
    # "ui" is the mode that works over a VPN: the relay is usually unreachable
    # from a laptop on port 25, but the Zabbix server always has a route to it.
    # It needs a real username/password in servers.yaml (an API token cannot log
    # into the frontend) and a Super admin role.
    test_mail_mode: str = "auto"

    # Optional CC added to every alert "Escalate" mail (comma-separated).
    escalation_cc: str = ""

    # Rows per page in the hosts / alerts tables.
    page_size: int = 300

    # --- Overview presentation ----------------------------------------------
    # The "Hosts by status" strip on the Overview. Hidden by default: it repeats
    # numbers the Agent Health section already carries, and the large "unknown"
    # and "disabled" counts read as failures to anyone who does not know that
    # both are normal states. Set to true to bring it back.
    show_host_status_row: bool = False

    # Should the "Total Active Servers" tile count only hosts something is
    # actively monitoring? Default false: the tile answers "how many servers do
    # we have that are running", so it includes hosts Dynatrace discovered
    # without a OneAgent. Set true to narrow it to monitored hosts, which then
    # matches the per-platform card exactly.
    active_servers_monitored_only: bool = False

    # Which alerts the "Critical Alerts" tile counts, matched against each
    # tool's OWN severity label (case-insensitive, comma-separated). Counting
    # the unified 1-5 scale swept in every platform's top tier and produced a
    # number too large to act on; this counts only what each tool itself calls
    # its most severe. Leave empty to fall back to unified severity 5.
    critical_alert_labels: str = "disaster,critical"

    @property
    def critical_alert_label_set(self) -> set[str]:
        """Normalized set of native severity labels counted as critical."""
        return {
            part.strip().lower()
            for part in self.critical_alert_labels.split(",")
            if part.strip()
        }

    # Re-stat every template on every render so edits show without a restart.
    # Off by default: the sidebar health strip re-renders on a 60s timer on
    # every open tab, and each render stats the page template plus every
    # {% extends %} / {% include %} it pulls in. Running under `uvicorn
    # --reload` restarts the process on a template edit anyway; turn this on
    # only if you edit templates against a server you are not restarting.
    template_auto_reload: bool = False

    # --- Dashboard authentication ---------------------------------------------
    # Global login gate. When ENABLE_AUTH is True, every route (except /login,
    # /static, /healthz, /favicon.*) requires a signed session cookie.
    # Credentials follow the same pattern as RUNBOOK_USERS.
    enable_auth: bool = False
    # ";"-separated "user=sha256hex" entries — same format as RUNBOOK_USERS.
    auth_users: str = ""
    # Quick single-admin fallback (plaintext).
    auth_user: str = ""
    auth_password: str = ""
    # HMAC key for the session cookie. Random per process when empty.
    auth_secret: str = ""
    auth_session_minutes: int = 480

    # Cap on rows the raw JSON endpoints (/api/v1/hosts, /api/v1/alerts) return
    # when no explicit limit is given, so a bare GET can never serialize the
    # whole alert history.
    api_default_limit: int = 500
    api_max_limit: int = 5000

    # How far back (days) collectors backfill RESOLVED alerts from the source
    # tools (Zabbix event history, Dynatrace closed problems) so the Alerts
    # "Resolved" view is real history, not just what resolved since deploy.
    alert_history_days: int = 30

    # Minimum minutes between resolved-alert history backfills per instance.
    # History changes slowly, so backfilling every poll cycle is wasteful and
    # write-heavy; default once per hour. Set 0 to run every cycle.
    alert_history_refresh_minutes: int = 60

    # Show the CSV "Export" buttons (and enable the .csv endpoints).
    # Set to false to hide/disable export across the whole UI and API.
    enable_export: bool = True

    # Feature flag for the Topology views (NNMi network map + Dynatrace unified
    # service/app map). Kept OFF by default; enable it yourself. See TOPOLOGY.md.
    enable_topology: bool = False

    # Show the Topology export buttons (NNMi L2 CSV, Dynatrace map XLSX) and
    # enable the topology export endpoints. Separate switch so you can turn the
    # exports on independently. Enable it yourself from .env.
    enable_topology_export: bool = False

    # Feature flag for the Dependency Graph view (Correlation Phase 3) — the
    # resolved-entity dependency/impact graph, separate from the raw Topology
    # view above. Kept OFF by default like every other optional nav tab;
    # enable it yourself from .env. The underlying /api/v1/topology/* graph
    # endpoints are always on regardless — this flag only gates the page.
    enable_dependency_graph: bool = False

    # Feature flag for the Incidents view (Correlation Phase 6) — the
    # operational UI over Phase 4/5's correlations and incidents. Kept OFF
    # by default like every other optional nav tab; enable it yourself from
    # .env. The underlying /api/v1/incidents* and /api/v1/traces endpoints
    # are always on regardless — this flag only gates the page.
    enable_incidents: bool = False

    # Show a fixed set of realistic demo incidents on the Incidents tab
    # instead of the real Correlation/Incident tables — independent of
    # MOCK_MODE, which controls the collectors (and therefore every OTHER
    # tab: Agents, Alerts, Capacity, Topology). Nothing is written to the
    # database and no other tab is touched; see app.mock_incidents. Handy
    # for a walkthrough where the rest of the estate should show live data
    # but Incidents needs a clean, presentable set every time.
    enable_mock_mode_incident: bool = False

    # --- Runbook (admin script library) -------------------------------------
    # Feature flag for the Runbook tab — the team's library of operational
    # scripts, browsable and runnable from the UI. OFF by default; enable it
    # from .env exactly like ENABLE_TOPOLOGY. See RUNBOOK.md.
    enable_runbook: bool = False

    # --- SAMIX AI (read-only assistant over SAMIX's own data) ---------------
    # Ships dormant. When on, /ai answers operational questions through a
    # LOCAL Ollama model and four read-only tools that query this process's
    # tables - the only outbound call the assistant makes is to OLLAMA_URL.
    # See app/ai/__init__.py for the module roles and README "SAMIX AI".
    enable_ai: bool = Field(
        default=False, validation_alias=AliasChoices("AI_ENABLED", "ENABLE_AI")
    )
    ollama_url: str = "http://localhost:11434"
    ai_model: str = "qwen2.5:7b-instruct"
    #: Tool-call rounds before the model is forced to answer.
    ai_max_tool_rounds: int = 3
    ai_rate_limit_per_min: int = 10
    #: One model call; a 7B model on CPU can take a while.
    ai_timeout_seconds: int = 300
    ai_tool_timeout_seconds: int = 10
    ai_tool_max_rows: int = 50
    #: Questions are audited per user, so by default the Runbook sign-in is
    #: required. False allows anonymous use (rate-limited per client address)
    #: for a local demo with no accounts configured.
    ai_require_login: bool = True

    # Who may open the Runbook. Preferred form is a ';'-separated list of
    # "user=<sha256-hex-of-password>" entries, so no plaintext password is ever
    # stored:
    #   RUNBOOK_USERS=ahmed=9f86d0...;sami=6b86b2...
    # Generate a digest with:  python -m app.runbook_auth hash
    runbook_users: str = ""
    # Single-admin convenience fallback (plaintext, compared in constant time).
    # Prefer RUNBOOK_USERS in anything shared.
    runbook_user: str = ""
    runbook_password: str = ""

    # HMAC key signing the Runbook session cookie. Leave empty and a random key
    # is generated per process (sessions then end on restart, which is fine for
    # a single instance). Set it to keep sessions valid across restarts.
    runbook_secret: str = ""
    # How long a Runbook login stays valid.
    runbook_session_minutes: int = 60

    # Hard cap on rows a single Runbook script may return, so one broad query
    # can never exhaust memory or freeze the browser.
    runbook_max_rows: int = 20000

    # Scripts that WRITE to the monitoring tools (create hosts/users, disable
    # monitoring) are documented in the Runbook but never runnable from the web
    # UI while this is false. Leave it off unless you have a strong reason.
    runbook_allow_write: bool = False

    # --- Capacity forecasting ----------------------------------------------
    # How many days of history the trend is fitted over. Longer is steadier but
    # slower to notice a change in behaviour; 30 days is the usual compromise.
    forecast_window_days: int = 30

    # Minimum gap between stored capacity samples for one host. The collectors
    # poll every POLL_INTERVAL_MINUTES (5 by default), which would append ~288
    # rows per series per day for a forecast that only ever resamples to one
    # point per day. Hourly keeps a full day's shape at 1/12th the rows.
    capacity_history_min_minutes: int = 60

    # Samples older than this are deleted by the nightly forecast job. Must be
    # comfortably larger than FORECAST_WINDOW_DAYS.
    capacity_history_retention_days: int = 120

    # Below this R², the trend line does not describe the data well enough for
    # its ETA to be worth showing: the series is reported as "noisy" and the
    # day counts are withheld. A confidently wrong date is worse than none.
    forecast_min_r_squared: float = 0.3

    # A disk that grew or shrank by more than this fraction mid-window was
    # resized; only the samples after the change describe the current volume.
    forecast_resize_tolerance: float = 0.05

    # Gates a series must clear to be fitted at all.
    forecast_min_points: int = 10
    forecast_min_span_days: int = 7

    # A host whose last_seen is older than this is treated as no longer
    # reporting and its series are skipped. Kept forgiving on purpose:
    # last_seen only advances while the app runs, so a dashboard left off over
    # a weekend would otherwise gate out the entire estate on Monday and look
    # like it had lost its data.
    forecast_stale_after_days: int = 10

    # Try to backfill Dynatrace history too. Off by default: the Metrics v2 API
    # needs the `metrics.read` scope, which the dashboard's token usually lacks
    # (the same 403 the capacity collector already degrades around).
    forecast_dynatrace_backfill: bool = False

    # Pull Zabbix trend history automatically, once, when the app finds it has
    # too little to forecast from. Without this the Planning tab is empty for
    # its first FORECAST_MIN_SPAN_DAYS on a new install unless somebody
    # remembers to run the backfill command by hand.
    capacity_auto_backfill: bool = True

    # How far back that automatic pull goes.
    capacity_auto_backfill_days: int = 90

    # --- Digital View (Huawei i2000) asset inventory ------------------------
    # Huawei keeps the API port closed to us, so the inventory arrives as an
    # exported workbook (BaseAssetImportTemplate_En.xlsx) instead. Point this at
    # the file and its assets are loaded on startup and re-read whenever the
    # file changes on disk — drop in a fresh export and the dashboard follows.
    #
    # This is INVENTORY, not monitoring: it says what exists and how big it is,
    # never whether it is up. Its hosts are stored with `unknown` status so they
    # never inflate the availability figures.
    #
    # HUAWEI_ASSET_FILE is accepted as well: the setting shipped under that name
    # first, and silently ignoring it would look exactly like a broken import.
    digitalview_asset_file: str = Field(
        default="",
        validation_alias=AliasChoices(
            "digitalview_asset_file", "huawei_asset_file"
        ),
    )
    digitalview_instance: str = Field(
        default="DigitalView",
        validation_alias=AliasChoices("digitalview_instance", "huawei_instance"),
    )

    # --- SiteScope push ingest ---------------------------------------------
    # Bearer token the SiteScope forwarder must present to POST events. Empty
    # (default) disables the ingest endpoint entirely (returns 503). Set it in
    # the environment, never in code.
    sitescope_ingest_token: str = ""
    # Hard caps on an ingest request (matches the forwarder's batch size of 500).
    ingest_max_events: int = 500
    ingest_max_bytes: int = 5_000_000

    # --- SiteScope LOCAL auto-load (env-only, no code changes needed) -------
    # Point UMD at REDACTED SiteScope .tsv file(s) on disk and it auto-loads them
    # on startup and re-reads them every poll interval — SiteScope shows up as a
    # full platform (hosts + alerts). If the file is kept fresh (a scheduled
    # redact-export on the SiteScope box regenerating it), the data stays LIVE.
    #
    # Single file (legacy):
    sitescope_demo_file: str = ""
    sitescope_demo_instance: str = "SiteScope-141"
    #
    # Multiple SiteScope servers at once — a ';'-separated list of
    # "Instance=Path" entries (Windows paths keep their drive colon):
    #   SITESCOPE_DEMO_FILES=SiteScope-141=D:\umd\sis141.tsv;SiteScope-140=D:\umd\sis140.tsv;SiteScope-34=D:\umd\sis34.tsv
    sitescope_demo_files: str = ""

    @property
    def sitescope_demo_map(self) -> list[tuple[str, str]]:
        """Parse the demo config into ``[(instance, path), ...]`` (deduped)."""
        return self._sitescope_demo_parse()[0]

    @property
    def sitescope_demo_shadowed(self) -> list[tuple[str, str]]:
        """Entries dropped because an earlier one claimed the same instance.

        The first path wins per instance name, which is fine until the list has
        grown several stale copies of the same server — then the one actually in
        use is decided by ordering, silently. The scheduler logs these at
        startup so a dead path is visible instead of merely inactive.
        """
        return self._sitescope_demo_parse()[1]

    def _sitescope_demo_parse(
        self,
    ) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        """Return ``(used, shadowed)`` for the configured SiteScope files."""
        pairs: list[tuple[str, str]] = []
        shadowed: list[tuple[str, str]] = []
        seen: set[str] = set()

        def _add(instance: str, path: str) -> None:
            instance, path = instance.strip(), path.strip()
            if not path:
                return
            key = instance or path
            if key in seen:
                shadowed.append((instance or "SiteScope", path))
                return
            seen.add(key)
            pairs.append((instance or "SiteScope", path))

        if self.sitescope_demo_file:
            _add(self.sitescope_demo_instance or "SiteScope-141", self.sitescope_demo_file)
        for entry in self.sitescope_demo_files.split(";"):
            entry = entry.strip()
            if not entry:
                continue
            instance, sep, path = entry.partition("=")
            _add(instance, path) if sep else _add("SiteScope", instance)
        return pairs, shadowed

    @property
    def enabled_collectors_list(self) -> list[str]:
        """Return the enabled collector names as a normalized list."""
        return [
            name.strip().lower()
            for name in self.enabled_collectors.split(",")
            if name.strip()
        ]


@lru_cache
def get_settings() -> Settings:
    """Return a cached :class:`Settings` instance."""
    return Settings()
