"""Deterministic 3-layer runaway loop and spend-ceiling circuit breaker."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from .pricing import calculate_cost_usd

_VOLATILE_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
    r"|\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b",
    re.IGNORECASE,
)


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", _VOLATILE_RE.sub("<TS>", text)).strip()


def _canonical_numbers(obj: Any) -> Any:
    if isinstance(obj, float) and obj.is_integer():
        return int(obj)
    if isinstance(obj, dict):
        return {k: _canonical_numbers(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_canonical_numbers(v) for v in obj]
    return obj


def _strip_nulls(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _strip_nulls(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_strip_nulls(v) for v in obj]
    return obj


def compute_request_signatures(body: dict[str, Any]) -> tuple[str, str, list[str]]:
    """
    Compute (request_fingerprint, tool_error_fingerprint, tool_call_signatures) from an LLM payload.
    Works across Anthropic `/v1/messages` and OpenAI `/v1/chat/completions` & `/v1/responses`.
    """
    messages = body.get("messages")
    if not isinstance(messages, list):
        raw_input = body.get("input")
        messages = raw_input if isinstance(raw_input, list) else [{"role": "user", "content": raw_input}]

    tail = messages[-4:] if len(messages) > 4 else messages
    norm_tail = _normalize_text(json.dumps(_canonical_numbers(tail), sort_keys=True, ensure_ascii=True, default=str))
    model = str(body.get("model") or "unknown")
    req_fp = hashlib.sha256(f"{model}:{norm_tail}".encode("utf-8")).hexdigest()[:16]

    tool_sigs: list[str] = []
    error_parts: list[str] = []

    # Inspect latest 2 messages for repeated tool calls or failing tool outputs.
    for msg in messages[-2:]:
        if not isinstance(msg, dict):
            continue
        # OpenAI tool_calls list on assistant message
        tcalls = msg.get("tool_calls")
        if isinstance(tcalls, list):
            for tc in tcalls:
                if isinstance(tc, dict):
                    fn = tc.get("function") or {}
                    name = str(fn.get("name") or tc.get("name") or "")
                    raw_args = fn.get("arguments") or ""
                    if isinstance(raw_args, str):
                        try:
                            args = _normalize_text(
                                json.dumps(_canonical_numbers(json.loads(raw_args)), sort_keys=True, ensure_ascii=True, default=str)
                            )
                        except Exception:
                            args = _normalize_text(raw_args)
                    else:
                        args = _normalize_text(
                            json.dumps(_canonical_numbers(raw_args), sort_keys=True, ensure_ascii=True, default=str)
                        )
                    if name:
                        tool_sigs.append(
                            hashlib.sha256(f"{name}:{args}".encode("utf-8")).hexdigest()[:12]
                        )

        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = str(block.get("type") or "")
                if btype == "tool_use":
                    name = str(block.get("name") or "")
                    inp = _normalize_text(json.dumps(_canonical_numbers(block.get("input") or {}), sort_keys=True))
                    tool_sigs.append(hashlib.sha256(f"{name}:{inp}".encode("utf-8")).hexdigest()[:12])
                elif btype == "tool_result":
                    text_val = _normalize_text(str(block.get("content") or ""))
                    if block.get("is_error") or any(
                        tok in text_val.lower()
                        for tok in ("traceback", "error:", "exception", "command failed", "exit code")
                    ):
                        error_parts.append(text_val[:240])
        elif msg.get("role") == "tool" and isinstance(content, str):
            low = content.lower()
            if any(tok in low for tok in ("traceback", "error:", "exception", "failed")):
                error_parts.append(_normalize_text(content)[:240])

    err_fp = (
        hashlib.sha256("|".join(error_parts).encode("utf-8")).hexdigest()[:16]
        if error_parts
        else ""
    )
    return req_fp, err_fp, tool_sigs


def compute_null_stripped_tool_signatures(body: dict[str, Any]) -> list[str]:
    """Tool signatures after stripping null-valued keys (near-miss detection only)."""
    messages = body.get("messages")
    if not isinstance(messages, list):
        raw_input = body.get("input")
        messages = raw_input if isinstance(raw_input, list) else [{"role": "user", "content": raw_input}]
    sigs: list[str] = []
    for msg in messages[-2:]:
        if not isinstance(msg, dict):
            continue
        tcalls = msg.get("tool_calls")
        if isinstance(tcalls, list):
            for tc in tcalls:
                if isinstance(tc, dict):
                    fn = tc.get("function") or {}
                    name = str(fn.get("name") or tc.get("name") or "")
                    raw_args = fn.get("arguments") or ""
                    if isinstance(raw_args, str):
                        try:
                            parsed = json.loads(raw_args)
                        except Exception:
                            continue
                    else:
                        parsed = raw_args
                    if name:
                        canon = _normalize_text(
                            json.dumps(_canonical_numbers(_strip_nulls(parsed)), sort_keys=True, ensure_ascii=True, default=str)
                        )
                        sigs.append(hashlib.sha256(f"{name}:{canon}".encode("utf-8")).hexdigest()[:12])
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    name = str(block.get("name") or "")
                    if name:
                        canon = _normalize_text(
                            json.dumps(_canonical_numbers(_strip_nulls(block.get("input") or {})), sort_keys=True, ensure_ascii=True, default=str)
                        )
                        sigs.append(hashlib.sha256(f"{name}:{canon}".encode("utf-8")).hexdigest()[:12])
    return sigs


@dataclass
class CheckDecision:
    allowed: bool
    reason_code: str = "ok"
    message: str = ""
    http_status: int = 200


@dataclass
class BreakerState:
    max_usd: float = 5.0
    max_repeats: int = 3
    max_tool_loops: int = 4
    max_usd_per_min: float = 0.0
    spent_usd: float = 0.0
    estimated_saved_usd: float = 0.0
    total_requests: int = 0
    blocked_requests: int = 0
    loops_stopped: int = 0
    status: str = "ARMED"  # ARMED | TRIPPED | KILLED
    trip_reason: str = ""
    last_model: str = ""
    started_at: float = field(default_factory=time.time)


class LoopDetector:
    """Thread-safe circuit breaker guarding against budget overrun, prompt loops, and tool thrashing."""

    def __init__(
        self,
        max_usd: float = 5.0,
        max_repeats: int = 3,
        max_tool_loops: int = 4,
        max_usd_per_min: float = 0.0,
    ) -> None:
        self._lock = threading.Lock()
        self.state = BreakerState(
            max_usd=max(0.0, float(max_usd)),
            max_repeats=max(2, int(max_repeats)),
            max_tool_loops=max(2, int(max_tool_loops)),
            max_usd_per_min=max(0.0, float(max_usd_per_min)),
        )
        self._req_history: deque[str] = deque(maxlen=16)
        self._tool_history: deque[str] = deque(maxlen=20)
        self._tool_pair_history: deque[tuple[str, str]] = deque(maxlen=20)
        self._error_history: deque[str] = deque(maxlen=12)
        self._cost_window: deque[tuple[float, float]] = deque(maxlen=500)
        self._events: deque[dict[str, Any]] = deque(maxlen=80)

    def _avg_call_cost(self) -> float:
        if self.state.total_requests > 0 and self.state.spent_usd > 0:
            return max(0.005, self.state.spent_usd / self.state.total_requests)
        return 0.02

    def _push_event(self, kind: str, detail: str, model: str = "", cost_usd: float = 0.0) -> None:
        self._events.appendleft(
            {
                "ts": round(time.time(), 2),
                "kind": kind,
                "model": model,
                "cost_usd": round(cost_usd, 6),
                "detail": detail,
            }
        )

    def evaluate_request(self, body: dict[str, Any] | None) -> CheckDecision:
        """Check whether an outgoing LLM request should proceed or trip the circuit breaker."""
        payload = body if isinstance(body, dict) else {}
        req_fp, err_fp, tool_sigs = compute_request_signatures(payload)
        alt_tool_sigs = (compute_null_stripped_tool_signatures(payload) + [""] * len(tool_sigs))[: len(tool_sigs)]
        model = str(payload.get("model") or "")
        now = time.time()

        with self._lock:
            if model:
                self.state.last_model = model

            if self.state.status == "KILLED":
                self.state.blocked_requests += 1
                self.state.estimated_saved_usd += self._avg_call_cost()
                return CheckDecision(
                    allowed=False,
                    reason_code="session_killed",
                    message=f"BurnCap killed session ({self.state.trip_reason or 'manual kill-switch'}). Resume from dashboard or restart proxy.",
                    http_status=429,
                )

            if self.state.status == "TRIPPED":
                self.state.blocked_requests += 1
                self.state.estimated_saved_usd += self._avg_call_cost()
                return CheckDecision(
                    allowed=False,
                    reason_code="circuit_open",
                    message=f"BurnCap circuit breaker is OPEN: {self.state.trip_reason}",
                    http_status=429,
                )

            if self.state.max_usd > 0 and self.state.spent_usd >= self.state.max_usd:
                return self._trip_locked(
                    "budget_exceeded",
                    f"Session budget ceiling reached (${self.state.spent_usd:.4f} / ${self.state.max_usd:.2f}).",
                    model=model,
                    count_as_loop=False,
                )

            # Burn-rate velocity check (sliding 60s window)
            if self.state.max_usd_per_min > 0:
                cutoff = now - 60.0
                recent_spend = sum(c for ts, c in self._cost_window if ts >= cutoff)
                if recent_spend >= self.state.max_usd_per_min:
                    return self._trip_locked(
                        "burn_velocity",
                        f"Spend velocity limit exceeded (${recent_spend:.4f}/min >= ${self.state.max_usd_per_min:.2f}/min).",
                        model=model,
                        count_as_loop=True,
                    )

            # 1. Exact consecutive repeat detection
            self._req_history.append(req_fp)
            if len(self._req_history) >= self.state.max_repeats:
                tail = list(self._req_history)[-self.state.max_repeats :]
                if len(set(tail)) == 1:
                    return self._trip_locked(
                        "exact_repeat_loop",
                        f"Runaway loop detected: identical prompt/context repeated {self.state.max_repeats}x consecutively.",
                        model=model,
                        count_as_loop=True,
                    )

            # 2. 2-state oscillation loop (A -> B -> A -> B)
            if len(self._req_history) >= 4:
                a, b, c, d = list(self._req_history)[-4:]
                if a == c and b == d and a != b:
                    return self._trip_locked(
                        "oscillation_loop",
                        "Oscillation loop detected (A -> B -> A -> B alternating prompt cycle).",
                        model=model,
                        count_as_loop=True,
                    )

            # 3. Repeated tool-call signature or failing tool-error loop
            for sig, alt_sig in zip(tool_sigs, alt_tool_sigs):
                # Near-miss trace: same call after stripping null-valued keys,
                # but a different primary signature (omitted vs explicit null).
                # Logged only; never trips the breaker by itself.
                for seen_sig, seen_alt in self._tool_pair_history:
                    if seen_alt == alt_sig and seen_sig != sig:
                        self._push_event(
                            "WARN",
                            f"[near_miss_null] tool signature differs only by omitted/null fields (sig {sig[:8]} vs recent {seen_sig[:8]}); logged, not tripped.",
                            model=model,
                        )
                        break
                self._tool_pair_history.append((sig, alt_sig))
                self._tool_history.append(sig)
                if self._tool_history.count(sig) >= self.state.max_tool_loops:
                    return self._trip_locked(
                        "tool_call_loop",
                        f"Tool thrashing detected: identical tool call repeated {self.state.max_tool_loops}x in recent turns.",
                        model=model,
                        count_as_loop=True,
                    )

            if err_fp:
                self._error_history.append(err_fp)
                if self._error_history.count(err_fp) >= self.state.max_repeats:
                    return self._trip_locked(
                        "tool_error_loop",
                        f"Failing tool-error loop detected: same error re-sent {self.state.max_repeats}x without progress.",
                        model=model,
                        count_as_loop=True,
                    )

            return CheckDecision(allowed=True)

    def _trip_locked(self, code: str, message: str, model: str = "", count_as_loop: bool = True) -> CheckDecision:
        self.state.status = "TRIPPED"
        self.state.trip_reason = message
        self.state.blocked_requests += 1
        if count_as_loop:
            self.state.loops_stopped += 1
        # Conservative avoided-runaway estimate: preventing 10 wasted recursive turns.
        self.state.estimated_saved_usd += round(self._avg_call_cost() * (5.0 if count_as_loop else 1.0), 4)
        self._push_event("TRIPPED", f"[{code}] {message}", model=model)
        return CheckDecision(allowed=False, reason_code=code, message=message, http_status=429)

    def record_usage(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cached_tokens: int = 0,
        streamed: bool = False,
    ) -> float:
        """Record completed call usage and cost."""
        used_model = model or self.state.last_model or "claude-sonnet-4"
        cost = calculate_cost_usd(
            used_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
        )
        with self._lock:
            self.state.total_requests += 1
            self.state.spent_usd = round(self.state.spent_usd + cost, 6)
            self.state.last_model = used_model
            self._cost_window.append((time.time(), cost))
            mode = "stream" if streamed else "json"
            self._push_event(
                "PASS",
                f"{mode} · in={input_tokens} out={output_tokens} cache={cached_tokens}",
                model=used_model,
                cost_usd=cost,
            )
            if self.state.max_usd > 0 and self.state.spent_usd >= self.state.max_usd and self.state.status == "ARMED":
                self.state.status = "TRIPPED"
                self.state.trip_reason = (
                    f"Session budget ceiling reached (${self.state.spent_usd:.4f} / ${self.state.max_usd:.2f})."
                )
                self._push_event("TRIPPED", f"[budget_exceeded] {self.state.trip_reason}", model=used_model)
        return cost

    def kill(self, reason: str = "Remote kill-switch triggered") -> None:
        with self._lock:
            self.state.status = "KILLED"
            self.state.trip_reason = reason
            self._push_event("KILLED", reason, model=self.state.last_model)

    def resume(self, clear_history: bool = True) -> None:
        with self._lock:
            self.state.status = "ARMED"
            self.state.trip_reason = ""
            if clear_history:
                self._req_history.clear()
                self._tool_history.clear()
                self._error_history.clear()
            self._push_event("RESUMED", "Circuit manually re-armed", model=self.state.last_model)

    def bump_budget(self, delta_usd: float) -> float:
        with self._lock:
            self.state.max_usd = round(max(0.0, self.state.max_usd + float(delta_usd)), 4)
            if self.state.status == "TRIPPED" and self.state.spent_usd < self.state.max_usd:
                self.state.status = "ARMED"
                self.state.trip_reason = ""
                self._req_history.clear()
                self._tool_history.clear()
                self._error_history.clear()
            self._push_event("BUDGET", f"Budget bumped +${delta_usd:.2f} -> max ${self.state.max_usd:.2f}")
            return self.state.max_usd

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "status": self.state.status,
                "trip_reason": self.state.trip_reason,
                "spent_usd": round(self.state.spent_usd, 6),
                "max_usd": round(self.state.max_usd, 2),
                "estimated_saved_usd": round(self.state.estimated_saved_usd, 4),
                "total_requests": self.state.total_requests,
                "blocked_requests": self.state.blocked_requests,
                "loops_stopped": self.state.loops_stopped,
                "last_model": self.state.last_model,
                "uptime_sec": round(time.time() - self.state.started_at, 1),
                "events": list(self._events)[:25],
            }
