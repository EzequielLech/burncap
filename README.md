# BurnCap

[![CI](https://github.com/EzequielLech/burncap/actions/workflows/ci.yml/badge.svg)](https://github.com/EzequielLech/burncap/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB.svg)](https://python.org)

**Zero-dependency local circuit breaker, runaway loop detector, two-phase spending envelope, and `PreToolUse` safety hook for autonomous AI agents.**

Works out of the box with **Claude Code**, **Cursor**, **OpenClaw**, **LangGraph**, **CrewAI**, **OpenAI SDK**, **Anthropic SDK**, **OpenRouter**, and **Ollama** using pure Python 3.10+ (`stdlib` only — no Redis, no Docker, no heavy runtime required).

![BurnCap Live Circuit Breaker Demo](assets/burncap-demo.gif)

## The Production Problem

Autonomous coding and payment agents fail in three predictable ways when run unattended:

1. **Silent infinite loops ("token bill shock"):** An agent retries the same failing call or oscillates (`A -> B -> A -> B`) overnight. Account-wide monthly caps do not stop a per-run loop.
2. **Premature budget commitment:** If a spend hook commits budget before payload enrichment or upstream submission finishes, a downstream error leaves budget deducted for a call that never settled.
3. **Destructive or unguarded tool execution:** Unconstrained `PreToolUse` commands run `rm -rf`, force-push `main`, or leak `.env` / SSH keys.

**BurnCap** sits locally on `127.0.0.1:8787`, enforces deterministic two-phase budget envelopes in Python (`burncap.envelope`), and hooks into `PreToolUse` to halt runaway calls before funds or state are damaged.

## Two-Phase Spending Envelope (`burncap/envelope.py`)

Uses exact `Decimal` arithmetic, thread-safe locking (`RLock`), idempotency keys with payload hashing, and automatic rollback if an upstream call fails before `commit()`:

```python
from burncap.envelope import SpendingEnvelope

envelope = SpendingEnvelope(
    c_tx="0.50",          # Per-transaction cap
    c_cum="2.00",         # Cumulative cap (committed + active reserved)
    allowed_payees=["0xAbCdEf0123456789aBcDeF0123456789AbCdEf01"],
    valid_from=1797600000,
    valid_until=1797686400,
    theta="1.00",         # Amounts above theta require human_approved=True
)

with envelope.guard("0.40", "0xabcdef0123456789abcdef0123456789abcdef01", idempotency_key="req-1") as res:
    # Run enrichment, signing, or upstream API call.
    # Any exception (or exiting without commit) rolls back the hold automatically.
    envelope.commit(res.reservation_id)
```

## Conformance Scorecard (Local, Python 3.10.6)

| Suite | Checks | Status |
|---|---|---|
| `tests/test_burncap.py` | Pricing, loop/oscillation detection, `PreToolUse` hook, upstream routing, JSON & SSE proxy | `5/5 passed` |
| `tests/test_envelope_conformance.py` | `c_tx`, `c_cum`, payee allowlist (EVM case-normalized), time window, `theta`, invalid decimals, rollback-on-error, idempotency conflict, 16-thread race | `19/19 passed` |
| **Total** | `pytest -v` (zero external dependencies) | **`24/24 passed` (1.31s)** |

---

## Quickstart (30 Seconds)

### Option A — Try the zero-cost simulated loop demo first
```bash
pip install git+https://github.com/EzequielLech/burncap
burncap demo
```
Runs a local mock upstream and simulates a stuck agent loop so you can inspect the circuit breaker and live dashboard (`http://127.0.0.1:8787/_burncap`) without spending a cent on real API calls.

### Option B — Protect real Anthropic / OpenAI / OpenRouter / Ollama sessions
```bash
# Terminal 1: arm the proxy ($5 hard ceiling, trip after 3 identical loops)
burncap proxy --max-usd 5.00 --max-loops 3

# Terminal 2: route your agent through localhost:8787
export ANTHROPIC_BASE_URL=http://127.0.0.1:8787
export OPENAI_BASE_URL=http://127.0.0.1:8787/v1
```
Open **`http://127.0.0.1:8787/_burncap`** for the live HUD (spend tracker, prevented burn estimate, event log, `KILL`, `RE-ARM`, and `+$2 BUDGET`).

### Option C — Install the `PreToolUse` Hook + `SKILL.md`
```bash
burncap install-skill --target claude   # or: cursor | openclaw | all
```
Then add to `~/.claude/settings.json`:
```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash|Write|Edit",
        "hooks": [{ "type": "command", "command": "burncap hook" }]
      }
    ]
  }
}
```
Exits `2` on stderr to stop the agent when a command matches destructive/exfiltration rules (`rm -rf /`, `curl | bash`, `git push --force main`, `.env`/SSH exfiltration) or repeats the exact same tool payload 4 times consecutively.

---

## How Detection Works

1. **Exact Consecutive Repeat (`exact_repeat_loop`):** Normalizes volatile timestamps/UUIDs and trips (`HTTP 429 burncap_circuit_open`) after `--max-loops` (default `3`) identical tail requests.
2. **A ↔ B Oscillation (`oscillation_loop`):** Catches 2-step ping-pong loops (`A -> B -> A -> B`) common in multi-agent critic/worker setups.
3. **Tool & Error Thrashing (`tool_call_loop` / `tool_error_loop`):** Inspects `tool_use` / `tool_calls` and error outputs across sliding turns to break retry spirals where the agent ignores the same stderr.
4. **Hard Session Budget & Velocity Fuse (`budget_exceeded` / `burn_velocity`):** Tracks JSON and streamed SSE (`stream: true`) token usage across Anthropic, OpenAI, DeepSeek, Gemini, and local free Ollama models, tripping when cumulative spend hits `--max-usd` or per-minute burn hits `--max-usd-per-min`.

---

## Privacy & Remote Mobile Kill-Switch (`--relay`)

If you run agents on a remote VPS or leave your laptop running overnight, you can arm an outbound HTTPS control URL with **zero ngrok, zero open ports, and zero BotFather setup**:

```bash
burncap proxy --max-usd 5.00 --relay
# Output: Cloud Mobile Kill-Switch ready: https://<relay-host>/burncap/session/...
```

- **Privacy Guarantee:** `--relay` ONLY transmits numeric telemetry (`spent_usd`, `max_usd`, `status`, `loops_stopped`, `last_model`). **Prompts, source code, tool inputs, and API keys never leave localhost.**
- **Relay Key Mode:** Supports optional `--relay-key` configuration for long-lived outbound remote telemetry sessions without exposing local ports.
- **Self-Hosted Webhook / Telegram:** Prefer 100% self-hosted? Pass `--webhook-url https://...` or set `BURNCAP_TG_BOT_TOKEN` + `BURNCAP_TG_CHAT_ID` for direct alerts (free in MIT core).

---

## Development & Tests

```bash
git clone https://github.com/EzequielLech/burncap.git
cd burncap
pip install -e .
pytest -v
```

MIT License — built by [Ezequiel Lech](https://github.com/EzequielLech).
