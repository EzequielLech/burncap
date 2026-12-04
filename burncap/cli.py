"""CLI entrypoint for BurnCap (`proxy`, `hook`, `install-skill`, `demo`)."""
from __future__ import annotations

import argparse
import http.server
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from . import __version__
from .alerts import AlertDispatcher, CloudRelayClient
from .detector import LoopDetector
from .hook import run_hook_cli
from .proxy import BurnCapProxyServer

SKILL_TEXT = """---
name: burncap
description: Guard long-running autonomous coding loops with hard USD spend limits, runaway loop circuit-breaking, and PreToolUse shell/file safety checks.
---

# BurnCap Runtime Safety & Cost Guard

When executing multi-step or autonomous coding tasks:

1. **Wrap LLM traffic through BurnCap local proxy** when running unattended loops:
   - Start proxy: `burncap proxy --max-usd 5.00 --max-loops 3`
   - Point Anthropic SDK / Claude Code: `ANTHROPIC_BASE_URL=http://127.0.0.1:8787`
   - Point OpenAI / OpenRouter / CrewAI: `OPENAI_BASE_URL=http://127.0.0.1:8787/v1`
2. **Never retry an identical failing command more than 2 times.** If BurnCap returns `429 burncap_circuit_open` or exits `2` from `burncap hook`, stop retrying the same call, summarize the exact blocker to the user, and wait for guidance or budget approval (`/_burncap`).
3. **Install as Claude Code `PreToolUse` hook** to block destructive commands (`rm -rf`, `curl | bash`, `.env` exfiltration, `git push --force main`) and tool thrashing before execution.
"""


def _cmd_proxy(args: argparse.Namespace) -> int:
    detector = LoopDetector(
        max_usd=args.max_usd,
        max_repeats=args.max_loops,
        max_tool_loops=args.max_tool_loops,
        max_usd_per_min=args.max_usd_per_min,
    )
    alerts = AlertDispatcher(webhook_url=args.webhook_url)
    relay: CloudRelayClient | None = None
    if args.relay or args.relay_key:
        relay = CloudRelayClient(
            detector=detector,
            relay_url=args.relay_url,
            relay_key=args.relay_key,
            label=args.label,
        )
        ok, info = relay.register()
        if ok:
            relay.start()
            print(f"[BurnCap] Cloud Mobile Kill-Switch ready: {info}")
        else:
            print(f"[BurnCap] Cloud Relay unavailable ({info}) - continuing in local-only mode.", file=sys.stderr)
            relay = None

    server = BurnCapProxyServer(
        (args.host, args.port),
        detector=detector,
        explicit_upstream=args.upstream,
        alerts=alerts,
        relay=relay,
    )
    print(f"BurnCap v{__version__} listening on http://{args.host}:{args.port}")
    print(f"  Dashboard : http://{args.host}:{args.port}/_burncap")
    print(f"  Anthropic : export ANTHROPIC_BASE_URL=http://{args.host}:{args.port}")
    print(f"  OpenAI    : export OPENAI_BASE_URL=http://{args.host}:{args.port}/v1")
    print(f"  Ceiling   : ${args.max_usd:.2f} | Repeat Trip: {args.max_loops}x | Tool Trip: {args.max_tool_loops}x")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[BurnCap] Shutting down.")
    finally:
        if relay:
            relay.stop()
        server.server_close()
    return 0


def _cmd_install_skill(args: argparse.Namespace) -> int:
    targets: list[Path] = []
    home = Path.home()
    if args.target in ("claude", "all"):
        targets.append(home / ".claude" / "skills" / "burncap" / "SKILL.md")
    if args.target in ("cursor", "all"):
        targets.append(Path.cwd() / ".cursor" / "rules" / "burncap.mdc")
    if args.target in ("openclaw", "all"):
        targets.append(home / ".openclaw" / "skills" / "burncap" / "SKILL.md")

    for dst in targets:
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(SKILL_TEXT, encoding="utf-8")
        print(f"Installed skill -> {dst}")

    print("\nOptional Claude Code PreToolUse hook snippet (~/.claude/settings.json):")
    print(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"matcher": "Bash|Write|Edit", "hooks": [{"type": "command", "command": "burncap hook"}]}
                    ]
                }
            },
            indent=2,
        )
    )
    return 0


def _cmd_demo(args: argparse.Namespace) -> int:
    """Self-contained zero-cost demo: spins up mock upstream + BurnCap proxy and simulates a runaway agent loop."""

    class _MockUpstream(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            body = json.dumps(
                {
                    "id": "msg_demo",
                    "type": "message",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": "Retrying failed unit test without fixing cause..."}],
                    "usage": {"input_tokens": 12000, "output_tokens": 2200, "cache_read_input_tokens": 0},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockUpstream)
    up_port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    detector = LoopDetector(max_usd=args.max_usd, max_repeats=3, max_tool_loops=4)
    proxy = BurnCapProxyServer(
        ("127.0.0.1", args.port),
        detector=detector,
        explicit_upstream=f"http://127.0.0.1:{up_port}",
    )
    actual_port = proxy.server_address[1]
    threading.Thread(target=proxy.serve_forever, daemon=True).start()

    print(f"[BurnCap Demo] Proxy live on http://127.0.0.1:{actual_port}/_burncap (simulated mock upstream, $0 real spend)")
    for step in range(1, 7):
        prompt = "Fix failing auth middleware test" if step <= 2 else "Run pytest tests/test_auth.py again (stuck retry loop)"
        req = urllib.request.Request(
            f"http://127.0.0.1:{actual_port}/v1/messages",
            data=json.dumps({"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": prompt}]}).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-api-key": "demo-key"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                snap = detector.snapshot()
                print(f"  Step {step}: HTTP {resp.status} PASSED | Spent ${snap['spent_usd']:.4f} | Status={snap['status']}")
        except urllib.error.HTTPError as exc:
            err = json.loads(exc.read().decode("utf-8"))
            snap = detector.snapshot()
            print(f"  Step {step}: HTTP {exc.code} BLOCKED -> {err['error']['message']}")
            print(f"  Saved est. ${snap['estimated_saved_usd']:.2f} | Loops stopped: {snap['loops_stopped']}")
            break
        time.sleep(0.3)

    if args.hold_seconds > 0:
        print(f"Holding dashboard open at http://127.0.0.1:{actual_port}/_burncap for {args.hold_seconds}s...")
        time.sleep(args.hold_seconds)
    proxy.shutdown()
    proxy.server_close()
    upstream.shutdown()
    upstream.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="burncap", description="BurnCap — Agent loop circuit breaker & spend ceiling")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_proxy = sub.add_parser("proxy", help="Start local Anthropic/OpenAI circuit-breaker proxy")
    p_proxy.add_argument("--host", default="127.0.0.1")
    p_proxy.add_argument("--port", type=int, default=8787)
    p_proxy.add_argument("--max-usd", type=float, default=5.0, help="Hard USD cap per session (0 disables)")
    p_proxy.add_argument("--max-loops", type=int, default=3, help="Consecutive repeat threshold to trip breaker")
    p_proxy.add_argument("--max-tool-loops", type=int, default=4, help="Identical tool call threshold in sliding window")
    p_proxy.add_argument("--max-usd-per-min", type=float, default=0.0, help="Burn velocity fuse ($/min)")
    p_proxy.add_argument("--upstream", default="", help="Override upstream base URL (e.g. http://127.0.0.1:11434)")
    p_proxy.add_argument("--webhook-url", default="", help="Optional webhook URL on breaker trip")
    p_proxy.add_argument("--relay", action="store_true", help="Enable mobile remote kill-switch relay")
    p_proxy.add_argument("--relay-key", default="", help="Pro Cloud Relay API key (cg_live_...)")
    p_proxy.add_argument("--relay-url", default="", help="Custom relay base URL")
    p_proxy.add_argument("--label", default="local-agent", help="Session label on mobile relay")
    p_proxy.set_defaults(func=_cmd_proxy)

    p_hook = sub.add_parser("hook", help="Run as Claude Code PreToolUse safety & anti-thrashing hook (reads stdin)")
    p_hook.add_argument("--max-repeats", type=int, default=4)
    p_hook.set_defaults(func=lambda a: run_hook_cli(max_repeats=a.max_repeats))

    p_skill = sub.add_parser("install-skill", help="Install SKILL.md for Claude Code / Cursor / OpenClaw")
    p_skill.add_argument("--target", choices=["claude", "cursor", "openclaw", "all"], default="claude")
    p_skill.set_defaults(func=_cmd_install_skill)

    p_demo = sub.add_parser("demo", help="Run zero-cost local runaway-loop demonstration")
    p_demo.add_argument("--port", type=int, default=8787)
    p_demo.add_argument("--max-usd", type=float, default=5.0)
    p_demo.add_argument("--hold-seconds", type=int, default=0)
    p_demo.set_defaults(func=_cmd_demo)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
