---
name: burncap
description: Circuit breaker, runaway loop detector, hard USD budget cap, and PreToolUse safety hook for Claude Code, Cursor, OpenClaw, and autonomous LLM agents.
---

# BurnCap — Runtime Guard for Autonomous Agents

Use BurnCap whenever running multi-step coding agents, overnight loops (`agent-autoloop`, `OpenClaw`, `Claude Code`), or multi-agent graphs (`LangGraph`, `CrewAI`) to prevent runaway token bills and destructive tool loops.

## Quick Setup

1. Point your agent or terminal at the zero-dependency local proxy:
   ```bash
   burncap proxy --max-usd 5.00 --max-loops 3
   export ANTHROPIC_BASE_URL=http://127.0.0.1:8787
   export OPENAI_BASE_URL=http://127.0.0.1:8787/v1
   ```
2. Add the `PreToolUse` safety hook in Claude Code (`~/.claude/settings.json`):
   ```json
   {
     "hooks": {
       "PreToolUse": [
         {"matcher": "Bash|Write|Edit", "hooks": [{"type": "command", "command": "burncap hook"}]}
       ]
     }
   }
   ```

## Recovery Protocol When BurnCap Trips

- If an API request receives `HTTP 429` with `type: "burncap_circuit_open"`, **stop retrying automatically**.
- Report the exact `message` and `code` (`exact_repeat_loop`, `oscillation_loop`, `tool_error_loop`, `budget_exceeded`) to the human operator.
- Wait for the human to re-arm or raise the session cap via `http://127.0.0.1:8787/_burncap` or their mobile relay link.
