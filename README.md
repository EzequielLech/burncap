# BurnCap

**Zero-dependency local circuit breaker, runaway loop detector, hard USD ceiling, and `PreToolUse` safety hook for autonomous AI agents.**

Works out of the box with **Claude Code**, **Cursor**, **OpenClaw**, **LangGraph**, **CrewAI**, **OpenAI SDK**, **Anthropic SDK**, **OpenRouter**, and **Ollama** using pure Python 3.10+ (`stdlib` only — no Redis, no Docker, no heavy runtime required).

![BurnCap Live Circuit Breaker Demo](assets/burncap-demo.gif)

> **Need remote mobile KILL switch & cloud spend telemetry when away from your desk?**
> - **Live BurnCap Cloud Relay:** [https://burncap-production.up.railway.app](https://burncap-production.up.railway.app)
> - **1-Click Instant Relay Key Unlock (MetaMask / Phantom / QR — Zero Signup):** [30-Day Pro Relay ($9)](https://burncap-production.up.railway.app/paygate/pay?merchant=0x4Ed4D0750453C027FA8398067d5af980Bcc9B6eD&amount=9&network=base&title=BurnCap+Pro+Cloud+Relay+30d&issue_pass=1&billing_days=30) · [Lifetime Relay ($19 — 1,000 Sessions)](https://burncap-production.up.railway.app/paygate/pay?merchant=0x4Ed4D0750453C027FA8398067d5af980Bcc9B6eD&amount=19&network=base&title=BurnCap+Pro+Cloud+Relay+Lifetime&issue_pass=1&billing_days=3650)

## Why I Built This

Running coding agents or multi-step workflows unattended fails in two predictable ways:

1. **Silent infinite loops ("token bill shock"):** An agent gets stuck retrying the same failing command or bouncing between two tool calls (`A -> B -> A -> B`) overnight and burns $50–$400 before you wake up. Provider billing caps are account-wide monthly limits, not per-run loop breakers.
2. **Shadow / destructive shell execution:** An autonomous tool call runs `rm -rf`, force-pushes `main`, pipes `curl | bash`, or reads `.env` / SSH keys.

**BurnCap** sits locally on `127.0.0.1:8787` (and optionally hooks into Claude Code `PreToolUse`) to halt runaway loops deterministically before they drain your balance.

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
# Output: Cloud Mobile Kill-Switch ready: https://burncap-production.up.railway.app/burncap/session/...
```

- **Privacy Guarantee:** `--relay` ONLY transmits numeric telemetry (`spent_usd`, `max_usd`, `status`, `loops_stopped`, `last_model`). **Prompts, source code, tool inputs, and API keys never leave localhost.**
- **Free Trial vs Pro:** Includes a free 60-minute remote trial URL out of the box. For unattended 24/7 workflows and 1,000 long-lived remote sessions, [Pro Cloud Relay ($19 one-time · USDC/USDT/SOL/BTC)](https://burncap-production.up.railway.app) issues an instant `--relay-key` on-chain.
- **Self-Hosted Webhook / Telegram:** Prefer 100% self-hosted? Pass `--webhook-url https://...` or set `BURNCAP_TG_BOT_TOKEN` + `BURNCAP_TG_CHAT_ID` for direct alerts (free in MIT core).

---

## Development & Tests

```bash
git clone https://github.com/EzequielLech/burncap.git
cd burncap
pip install -e .
pytest tests/test_burncap.py -v
```

MIT License — built by [Ezequiel Lech](https://github.com/EzequielLech).
