"""PreToolUse hook for Claude Code, Cursor, and autonomous shell/file agents."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DANGEROUS_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "destructive_root_rm",
        re.compile(r"\brm\s+-[a-zA-Z]*[rf][a-zA-Z]*\s+(?:/(?:\s|$|\*)|~/?(?:\s|$)|\$HOME\b|C:\\\\)", re.IGNORECASE),
    ),
    (
        "remote_pipe_shell",
        re.compile(r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:ba)?sh\b", re.IGNORECASE),
    ),
    (
        "force_push_default_branch",
        re.compile(r"\bgit\s+push\b[^\n]*(?:--force|-f)\b[^\n]*\b(?:main|master)\b", re.IGNORECASE),
    ),
    (
        "disk_wipe_dd_mkfs",
        re.compile(r"\b(?:mkfs(?:\.[a-z0-9]+)?|dd\s+if=[^\n]+\s+of=/dev/)", re.IGNORECASE),
    ),
    (
        "credential_exfiltration",
        re.compile(
            r"\b(?:curl|wget|nc|ncat|scp|Invoke-RestMethod)\b[^\n]*(?:\.env\b|\.ssh/|id_rsa|\.aws/credentials|seed|private_key)",
            re.IGNORECASE,
        ),
    ),
    (
        "fork_bomb",
        re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"),
    ),
]


@dataclass
class HookDecision:
    allowed: bool
    reason: str = ""
    code: str = "ok"


def _default_state_path() -> Path:
    custom = os.getenv("BURNCAP_HOOK_STATE", "").strip()
    if custom:
        return Path(custom)
    return Path.home() / ".burncap" / "hook_state.json"


def _extract_command_text(payload: dict[str, Any]) -> str:
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, dict):
        parts = [
            str(tool_input.get(k) or "")
            for k in ("command", "CommandLine", "cmd", "script", "file_path", "path", "url", "content")
            if tool_input.get(k)
        ]
        if parts:
            return " ".join(parts)
        return json.dumps(tool_input, sort_keys=True)
    return str(payload.get("command") or payload.get("tool_input") or "")


def evaluate_tool_payload(
    payload: dict[str, Any],
    max_repeats: int = 4,
    state_path: Path | None = None,
    window_sec: int = 300,
) -> HookDecision:
    """Validate a tool invocation for destructive shadow execution or consecutive retry thrashing."""
    tool_name = str(payload.get("tool_name") or payload.get("tool") or "unknown")
    session_id = str(payload.get("session_id") or "default")
    cmd_text = _extract_command_text(payload)

    for rule_name, pattern in DANGEROUS_PATTERNS:
        if pattern.search(cmd_text):
            return HookDecision(
                allowed=False,
                code=rule_name,
                reason=f"BurnCap blocked shadow execution ({rule_name}): risky operation requires explicit human approval.",
            )

    # Anti-thrashing repeat tracker across consecutive hook invocations.
    path = state_path or _default_state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except Exception:
        raw = {}

    now = time.time()
    # Prune stale sessions
    state = {
        k: v
        for k, v in raw.items()
        if isinstance(v, dict) and (now - float(v.get("updated_at") or 0)) < window_sec
    }

    norm_cmd = re.sub(r"\s+", " ", cmd_text).strip()[:500]
    sig_src = f"{tool_name}:{norm_cmd}"
    sig = hashlib.sha256(sig_src.encode("utf-8")).hexdigest()[:16]
    sess = state.get(session_id) or {"last_sig": "", "count": 0, "updated_at": now}
    if sess.get("last_sig") == sig:
        count = int(sess.get("count") or 0) + 1
    else:
        count = 1
    state[session_id] = {"last_sig": sig, "count": count, "updated_at": now}

    try:
        path.write_text(json.dumps(state), encoding="utf-8")
    except Exception:
        pass

    if count >= max(2, int(max_repeats)):
        return HookDecision(
            allowed=False,
            code="tool_thrash_loop",
            reason=f"BurnCap blocked repeated tool loop: '{tool_name}' called with identical input {count}x consecutively.",
        )

    return HookDecision(allowed=True)


def run_hook_cli(max_repeats: int = 4) -> int:
    """Entrypoint for `burncap hook`: reads stdin JSON, prints error to stderr and exits 2 if blocked."""
    raw = sys.stdin.read().strip() if not sys.stdin.isatty() else ""
    if not raw:
        return 0
    try:
        payload = json.loads(raw)
    except Exception:
        payload = {"tool_name": "stdin", "tool_input": {"command": raw}}
    if not isinstance(payload, dict):
        return 0

    decision = evaluate_tool_payload(payload, max_repeats=max_repeats)
    if not decision.allowed:
        print(f"[BurnCap Hook BLOCKED · {decision.code}] {decision.reason}", file=sys.stderr)
        return 2
    return 0
