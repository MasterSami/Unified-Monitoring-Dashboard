"""SAMIX AI Gateway — restructured for speed and deep investigation.

Architecture change: **Smart Routing** replaces the old 2-call flow.

Old flow (slow):
    1. LLM call #1: model picks tools          ← 15-60s on CPU
    2. Run tools                                ← 1-5s
    3. LLM call #2: model answers from evidence ← 15-60s on CPU
    Total: 30-120s

New flow (fast):
    1. Smart router parses question → picks tools deterministically  ← <1ms
    2. Run tools in parallel                                         ← 1-5s
    3. LLM call: model analyses evidence + answers                   ← 15-60s on CPU
    Total: 15-65s  (halved)

For questions the router can't classify, falls back to letting the model
pick tools (old flow, but with max 2 rounds instead of 3).
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from fastapi import Request

from app.config import Settings, get_settings
from app.db import SessionLocal
from app.runbook_auth import COOKIE_NAME, read_token

from . import prompts
from .audit import find_corrections, record_audit
from .evidence import (EvidencePack, Validation, build_pack,
                       freshness_by_instance, freshness_line, validate_answer)
from .llm import ChatModel, LLMError, OllamaClient, tool_calls
from .tools import (ToolArgumentError, ToolBroker, ToolResult,
                    UnknownToolError, ollama_tool_definitions)

logger = logging.getLogger("ai.gateway")

MAX_QUESTION_CHARS = 2000

# --- Platform detection -------------------------------------------------------

_PLATFORM_PATTERNS: dict[str, re.Pattern[str]] = {
    "zabbix": re.compile(r"\bzabbix\b", re.I),
    "dynatrace": re.compile(r"\bdynatrace\b", re.I),
    "nnmi": re.compile(r"\bnnmi\b", re.I),
    "sitescope": re.compile(r"\bsitescope\b", re.I),
    "digitalview": re.compile(r"\b(?:digital\s*view|digitalview)\b", re.I),
}


def detect_platform(question: str) -> str | None:
    found: list[str] = []
    for name, pat in _PLATFORM_PATTERNS.items():
        if pat.search(question):
            found.append(name)
    return found[0] if len(found) == 1 else None


# --- Smart Router -------------------------------------------------------------
# Deterministic question → tool mapping. No LLM needed for this step.

_GREETING_MARKERS = (
    "اهلا", "أهلا", "مرحبا", "سلام", "هلا", "hi", "hello", "hey", "مساء", "صباح",
    "شكرا", "thanks", "ازيك", "إزيك", "عامل ايه", "كيف",
)

# Investigation / RCA patterns
_RCA_PATTERNS = re.compile(
    r"\b(why|root\s*cause|rca|investigate|تحقيق|ليه|سبب|مشكل[ةه]|واقع|down|خرب|وقع|مش شغال"
    r"|not working|offline|unreachable|problem|issue|فشل|fail)"
    r"\b", re.I
)

# Alert patterns
_ALERT_PATTERNS = re.compile(
    r"\b(alert|alarm|مشاكل|مشكل[ةه]|انذار|إنذار|warning|critical|error|خطر|اخطر"
    r"|severity|problem|incident)\b", re.I
)

# Status patterns
_STATUS_PATTERNS = re.compile(
    r"\b(status|حال[ةه]|monitored|مراقب|up|شغال|running|يراقب|تبع|belong)\b", re.I
)

# Capacity patterns
_CAPACITY_PATTERNS = re.compile(
    r"\b(capacity|disk|memory|cpu|ram|storage|مساح[ةه]|ممتلئ|full|space|forecast|risk"
    r"|90%|95%|100%)\b", re.I
)

# Top/summary patterns
_SUMMARY_PATTERNS = re.compile(
    r"\b(top\s*\d+|أخطر|اخطر|worst|overview|summary|ملخص|all\s*alerts|happening|بيحصل"
    r"|now|دلوقتي|حالي[اً]?)\b", re.I
)

# Hostname extraction: looks for a word that could be a hostname
_HOSTNAME_RE = re.compile(
    r"(?:(?:on|for|of|about|على|عن|حالة|بتاع|لـ?|حق)\s+)"
    r"([A-Za-z0-9][\w.\-]{1,60})",
    re.I
)
_BARE_HOST_RE = re.compile(r"\b([A-Za-z][\w\-]*\d[\w\-.]*)\b")
_IP_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
_PROBLEM_ID_RE = re.compile(r"\b(P-\d{5,})\b", re.I)


@dataclass
class RouteResult:
    """What the smart router decided."""
    intent: str  # greeting | investigate | alerts | status | capacity | summary | unknown
    hostname: str | None = None
    platform: str | None = None
    problem_id: str | None = None
    tools: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    is_deep: bool = False

    @property
    def needs_llm_routing(self) -> bool:
        return self.intent == "unknown"


def _extract_hostname(question: str) -> str | None:
    """Best-effort hostname extraction from the question text."""
    # Try IP first
    m = _IP_RE.search(question)
    if m:
        return m.group(1)
    # Try after prepositions
    m = _HOSTNAME_RE.search(question)
    if m:
        return m.group(1)
    # Try bare hostname pattern (letters+digits)
    m = _BARE_HOST_RE.search(question)
    if m:
        word = m.group(1)
        if word.lower() not in ("top10", "top5", "top20", "p90", "p95"):
            return word
    return None


def _extract_top_n(question: str) -> int:
    m = re.search(r"\btop\s*(\d+)\b", question, re.I)
    if m:
        return min(int(m.group(1)), 50)
    m = re.search(r"أخطر\s*(\d+)|اخطر\s*(\d+)", question)
    if m:
        return min(int(m.group(1) or m.group(2)), 50)
    return 20


def smart_route(question: str) -> RouteResult:
    """Deterministically classify the question and pick tools."""
    q = (question or "").strip()
    low = q.lower()

    # Greetings
    if any(m in low for m in _GREETING_MARKERS) and len(q) < 60:
        return RouteResult("greeting")

    platform = detect_platform(q)
    hostname = _extract_hostname(q)
    problem_id_m = _PROBLEM_ID_RE.search(q)
    problem_id = problem_id_m.group(1) if problem_id_m else None

    # RCA / Investigation — highest priority
    if _RCA_PATTERNS.search(q):
        if problem_id:
            return RouteResult("investigate", hostname, platform, problem_id,
                               [("investigate_rca", {"problem_id": problem_id})], is_deep=True)
        if hostname:
            return RouteResult("investigate", hostname, platform, None,
                               [("investigate_host_deep", {"hostname": hostname})], is_deep=True)
        # Generic "what's wrong" / "any problems"
        return RouteResult("investigate", None, platform, None,
                           [("get_active_alerts_summary", {"limit": 20, **({"platform": platform} if platform else {})})],
                           is_deep=True)

    # Alerts on a specific host
    if _ALERT_PATTERNS.search(q) and hostname:
        tools: list[tuple[str, dict]] = [
            ("get_host_alerts", {"hostname": hostname, **({"platform": platform} if platform else {})}),
        ]
        return RouteResult("alerts", hostname, platform, None, tools)

    # Summary / top alerts (no specific host)
    if _SUMMARY_PATTERNS.search(q) or (_ALERT_PATTERNS.search(q) and not hostname):
        top_n = _extract_top_n(q)
        return RouteResult("summary", None, platform, None,
                           [("get_active_alerts_summary", {"limit": top_n, **({"platform": platform} if platform else {})})])

    # Status check
    if _STATUS_PATTERNS.search(q) and hostname:
        return RouteResult("status", hostname, platform, None,
                           [("get_host_status", {"hostname": hostname})])

    # Capacity
    if _CAPACITY_PATTERNS.search(q):
        args: dict[str, Any] = {}
        if hostname:
            args["hostname"] = hostname
        return RouteResult("capacity", hostname, platform, None,
                           [("get_capacity_risk", args)])

    # Has a hostname but unclear intent → do a deep investigation
    if hostname:
        return RouteResult("investigate", hostname, platform, None,
                           [("investigate_host_deep", {"hostname": hostname})], is_deep=True)

    # Can't classify — let the model pick tools
    return RouteResult("unknown", hostname, platform)


# --- Gateway ------------------------------------------------------------------


class GatewayError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class RateLimiter:
    def __init__(self, per_minute: int) -> None:
        self.per_minute = max(1, int(per_minute))
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            q = self._hits.setdefault(key, deque())
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= self.per_minute:
                wait = int(60 - (now - q[0])) + 1
                raise GatewayError(429, f"Too many questions; try again in {wait}s (limit {self.per_minute}/min).")
            q.append(now)


@dataclass
class AskResult:
    trace_id: str
    user: str
    question: str
    answer: str
    validation: Validation
    pack: EvidencePack
    tools: list[dict[str, Any]]
    rounds: int
    model: str
    latency_ms: int
    freshness_line: str
    error: str | None = None
    steps: list[str] = field(default_factory=list)
    route_intent: str = "unknown"

    @property
    def validated(self) -> bool:
        return self.validation.passed and not self.error

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "question": self.question,
            "answer": self.answer,
            "validation": {"passed": self.validation.passed, "problems": self.validation.problems},
            "evidence": self.pack.to_dict(),
            "tools": self.tools,
            "rounds": self.rounds,
            "model": self.model,
            "latency_ms": self.latency_ms,
            "freshness": self.freshness_line,
            "error": self.error,
            "route_intent": self.route_intent,
        }


@dataclass
class Job:
    trace_id: str
    question: str
    user: str
    started: float = field(default_factory=time.monotonic)
    steps: list[str] = field(default_factory=list)
    result: AskResult | None = None
    error: GatewayError | None = None

    @property
    def done(self) -> bool:
        return self.result is not None or self.error is not None


def _deloop(text: str, max_repeats: int = 3) -> str:
    if not text or len(text) < 200:
        return text
    sentences = re.split(r'(?<=[.!?])\s+', text)
    if len(sentences) < max_repeats + 2:
        return text
    for window in (3, 2, 1):
        for i in range(len(sentences) - window):
            chunk = " ".join(sentences[i:i + window])
            if len(chunk) < 20:
                continue
            count = text.count(chunk)
            if count > max_repeats:
                idx = -1
                for _ in range(max_repeats):
                    idx = text.index(chunk, idx + 1)
                return text[:idx + len(chunk)].rstrip() + "\n\n⚠️ (تم قطع الإجابة — تكرار مُكتشف)"
    return text


_JOB_TTL_SECONDS = 600


class Gateway:
    def __init__(self, settings: Settings, llm: ChatModel | None = None, broker: ToolBroker | None = None) -> None:
        self.settings = settings
        self.llm: ChatModel = llm or OllamaClient(
            settings.ollama_url, settings.ai_model, float(settings.ai_timeout_seconds)
        )
        self.broker = broker or ToolBroker(settings)
        self.limiter = RateLimiter(settings.ai_rate_limit_per_min)
        self.max_rounds = max(1, int(settings.ai_max_tool_rounds))
        self._jobs: dict[str, Job] = {}
        self._jobs_lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.settings.enable_ai)

    def identify(self, request: Request) -> str | None:
        user = read_token(self.settings, request.cookies.get(COOKIE_NAME))
        if user:
            return user
        if self.settings.ai_require_login:
            return None
        return f"anon:{request.client.host if request.client else 'local'}"

    def require_user(self, request: Request) -> str:
        if not self.enabled:
            raise GatewayError(404, "SAMIX AI is disabled (AI_ENABLED=false).")
        user = self.identify(request)
        if user is None:
            raise GatewayError(401, "Sign in to the Runbook to use SAMIX AI.")
        return user

    def validate_question(self, question: str) -> str:
        q = " ".join((question or "").split())
        if not q:
            raise GatewayError(422, "Ask something first.")
        if len(q) > MAX_QUESTION_CHARS:
            raise GatewayError(422, f"Question is too long (max {MAX_QUESTION_CHARS} characters).")
        return q

    # --- THE ASK FLOW (restructured) ------------------------------------------

    def ask(self, question: str, user: str, trace_id: str | None = None,
            on_step: Callable[[str], None] | None = None) -> AskResult:
        trace_id = trace_id or uuid.uuid4().hex[:16]
        started = time.monotonic()
        steps: list[str] = []

        def step(text: str) -> None:
            steps.append(text)
            if on_step:
                on_step(text)

        # Step 1: Smart route — deterministic, <1ms
        route = smart_route(question)
        step(f"Route: {route.intent}" + (f" → {route.hostname}" if route.hostname else ""))

        # --- Greeting fast path ---
        if route.intent == "greeting":
            return self._handle_greeting(question, user, trace_id, started, steps, step)

        corrections = find_corrections(question)
        corrections_block = prompts.build_corrections_block(corrections)

        tool_log: list[dict[str, Any]] = []
        results: list[ToolResult] = []
        rounds = 0
        error: str | None = None
        answer = ""

        try:
            if not route.needs_llm_routing:
                # --- FAST PATH: smart router picked the tools ---
                rounds = 1
                for tool_name, tool_args in route.tools:
                    shown = ", ".join(f"{k}={v}" for k, v in tool_args.items()) or "—"
                    step(f"⚡ {tool_name}({shown})")
                    result = self._run_tool(tool_name, tool_args, trace_id)
                    results.append(result)
                    tool_log.append({"name": tool_name, "args": result.args, "ok": result.ok,
                                     "rows": len(result.rows), "truncated": result.truncated,
                                     "error": result.error, "ms": result.elapsed_ms})
                    step(f"{tool_name}: {len(result.rows)} rows" if result.ok else f"{tool_name}: {result.error}")
            else:
                # --- FALLBACK: let model pick tools (old flow) ---
                step("Model picks tools (fallback)")
                system_prompt = prompts.SYSTEM_PROMPT + corrections_block
                messages: list[dict[str, Any]] = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": question},
                ]
                tool_defs = ollama_tool_definitions()

                while rounds < self.max_rounds:
                    rounds += 1
                    step(f"Thinking (round {rounds})")
                    message = self.llm.chat(messages, tools=tool_defs)
                    calls = tool_calls(message)
                    if not calls:
                        # Model answered without tools — extract any text
                        content = (message.get("content") or "").strip()
                        if content:
                            answer = content
                        break
                    messages.append({"role": "assistant", "content": message.get("content") or "",
                                     "tool_calls": message.get("tool_calls")})
                    for name, args in calls:
                        if route.platform and name in ("get_host_alerts", "get_active_alerts_summary"):
                            if not args.get("platform"):
                                args["platform"] = route.platform
                        shown = ", ".join(f"{k}={v}" for k, v in args.items()) or "—"
                        step(f"Calling {name}({shown})")
                        result = self._run_tool(name, args, trace_id)
                        results.append(result)
                        tool_log.append({"name": name, "args": result.args, "ok": result.ok,
                                         "rows": len(result.rows), "truncated": result.truncated,
                                         "error": result.error, "ms": result.elapsed_ms})
                        step(f"{name}: {len(result.rows)} rows" if result.ok else f"{name}: {result.error}")
                        messages.append({"role": "tool", "content": json.dumps(result.for_model(), default=str, ensure_ascii=False)})

            # Build the evidence pack
            step("Building evidence")
            pack = build_pack(question, results, self._freshness())

            if route.platform:
                pack.filter_platform(route.platform)

            platform_hint = (
                f"\nIMPORTANT: The user is asking about {route.platform.upper()} specifically. "
                f"Focus on {route.platform} evidence.\n"
            ) if route.platform else ""

            if not results:
                answer = (
                    "⚠️ لم أتمكن من جمع بيانات للإجابة على هذا السؤال.\n\n"
                    "حاول تسأل بشكل أوضح، مثلاً:\n"
                    "- \"ايه المشاكل على MW10\"\n"
                    "- \"حالة CC-IVRLB3\"\n"
                    "- \"investigate P-12345\"\n"
                    "- \"أخطر 10 alerts\""
                )
                step("No data — returning guidance")
            elif not answer:
                # Single LLM call: analyse + answer
                step("Analysing evidence…")
                prompt_template = prompts.INVESTIGATE_PROMPT if route.is_deep else prompts.QUICK_ANSWER_PROMPT
                system = prompts.SYSTEM_PROMPT + corrections_block

                final = self.llm.chat([
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt_template.format(
                        pack=pack.prompt_json(), question=question,
                        platform_hint=platform_hint)},
                ])
                answer = _deloop((final.get("content") or "").strip())

        except LLMError as exc:
            error = str(exc)
            logger.warning("ai %s: %s", trace_id, error)
            pack = build_pack(question, results, self._freshness())
        except Exception as exc:
            error = f"{exc.__class__.__name__}: {exc}"
            logger.exception("ai %s failed", trace_id)
            pack = build_pack(question, results, self._freshness())

        step("Done")
        validation = validate_answer(answer, pack, strict=not route.is_deep) if not error else Validation(False, [error])
        latency_ms = int((time.monotonic() - started) * 1000)
        record_audit(
            trace_id=trace_id, user=user, question=question, tools=tool_log, rounds=rounds,
            model=self.llm.model, latency_ms=latency_ms,
            validation="error" if error else validation.label, answer_chars=len(answer), error=error,
        )
        return AskResult(
            trace_id=trace_id, user=user, question=question, answer=answer, validation=validation,
            pack=pack, tools=tool_log, rounds=rounds, model=self.llm.model, latency_ms=latency_ms,
            freshness_line=freshness_line(pack.freshness), error=error, steps=steps,
            route_intent=route.intent,
        )

    def _handle_greeting(self, question: str, user: str, trace_id: str,
                         started: float, steps: list[str],
                         step: Callable[[str], None]) -> AskResult:
        step("Greeting — answering directly")
        try:
            direct = self.llm.chat([
                {"role": "system", "content": prompts.SYSTEM_PROMPT},
                {"role": "user", "content": question},
            ])
            answer = (direct.get("content") or "").strip()
            if not answer:
                answer = "أهلاً! أنا SAMIX AI، مساعدك في التحقيق والمراقبة. اسألني عن أي host أو alert أو مشكلة وهعملك تحليل كامل."
        except LLMError:
            answer = "أهلاً! أنا SAMIX AI، مساعدك في التحقيق والمراقبة. اسألني عن أي host أو alert أو مشكلة وهعملك تحليل كامل."
        pack = build_pack(question, [], self._freshness())
        latency_ms = int((time.monotonic() - started) * 1000)
        record_audit(
            trace_id=trace_id, user=user, question=question, tools=[], rounds=0,
            model=self.llm.model, latency_ms=latency_ms,
            validation="passed", answer_chars=len(answer), error=None,
        )
        return AskResult(
            trace_id=trace_id, user=user, question=question, answer=answer,
            validation=Validation(True, []),
            pack=pack, tools=[], rounds=0, model=self.llm.model, latency_ms=latency_ms,
            freshness_line=freshness_line(pack.freshness), error=None, steps=steps,
            route_intent="greeting",
        )

    def _run_tool(self, name: str, args: dict[str, Any], trace_id: str) -> ToolResult:
        try:
            return self.broker.execute(name, args)
        except UnknownToolError as exc:
            logger.warning("ai %s: refused tool %r", trace_id, name)
            return ToolResult(name, dict(args), False, error=f"refused: {exc}")
        except ToolArgumentError as exc:
            return ToolResult(name, dict(args), False, error=str(exc))

    def _freshness(self) -> dict[str, dict[str, Any]]:
        db = SessionLocal()
        try:
            return freshness_by_instance(db)
        finally:
            db.close()

    # --- background jobs (for the step indicator) ---------------------------

    def start_job(self, question: str, user: str) -> Job:
        job = Job(trace_id=uuid.uuid4().hex[:16], question=question, user=user)
        with self._jobs_lock:
            self._prune_jobs()
            self._jobs[job.trace_id] = job

        def run() -> None:
            try:
                job.result = self.ask(question, user, trace_id=job.trace_id, on_step=job.steps.append)
            except GatewayError as exc:
                job.error = exc
            except Exception as exc:
                job.error = GatewayError(500, f"{exc.__class__.__name__}: {exc}")

        threading.Thread(target=run, name=f"ai-{job.trace_id}", daemon=True).start()
        return job

    def job(self, trace_id: str) -> Job | None:
        with self._jobs_lock:
            return self._jobs.get(trace_id)

    def _prune_jobs(self) -> None:
        cutoff = time.monotonic() - _JOB_TTL_SECONDS
        for tid in [t for t, j in self._jobs.items() if j.started < cutoff]:
            self._jobs.pop(tid, None)

    def health(self) -> dict[str, Any]:
        probe = getattr(self.llm, "health", None)
        info = probe() if callable(probe) else {"ok": True, "model_present": True, "error": None}
        info["model"] = self.llm.model
        info["url"] = getattr(self.llm, "base", "")
        return info


_gateway: Gateway | None = None
_gateway_lock = threading.Lock()


def get_gateway() -> Gateway:
    global _gateway
    with _gateway_lock:
        if _gateway is None:
            _gateway = Gateway(get_settings())
        return _gateway


def set_gateway(gateway: Gateway | None) -> None:
    global _gateway
    with _gateway_lock:
        _gateway = gateway


def utc_now_label() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M")
