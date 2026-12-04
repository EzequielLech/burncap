"""Non-blocking alert sinks (Webhook, Telegram) and privacy-first Cloud Relay client."""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from .detector import LoopDetector


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None, timeout: float = 5.0) -> tuple[int, dict[str, Any]]:
    req_headers = {"Content-Type": "application/json", "User-Agent": "BurnCap/0.1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=req_headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(body)
        except Exception:
            return exc.code, {"detail": body}
    except Exception as exc:
        return 0, {"error": str(exc)}


class AlertDispatcher:
    """Fire-and-forget webhook and Telegram notifications when circuit breaker trips."""

    def __init__(
        self,
        webhook_url: str = "",
        tg_bot_token: str = "",
        tg_chat_id: str = "",
    ) -> None:
        self.webhook_url = (webhook_url or os.getenv("BURNCAP_WEBHOOK_URL", "")).strip()
        self.tg_bot_token = (tg_bot_token or os.getenv("BURNCAP_TG_BOT_TOKEN", "")).strip()
        self.tg_chat_id = (tg_chat_id or os.getenv("BURNCAP_TG_CHAT_ID", "")).strip()

    def notify_trip(self, reason: str, snapshot: dict[str, Any]) -> None:
        if not (self.webhook_url or (self.tg_bot_token and self.tg_chat_id)):
            return
        threading.Thread(
            target=self._send_sync,
            args=(reason, snapshot),
            daemon=True,
        ).start()

    def _send_sync(self, reason: str, snapshot: dict[str, Any]) -> None:
        if self.webhook_url:
            _post_json(
                self.webhook_url,
                {
                    "event": "burncap.circuit_tripped",
                    "reason": reason,
                    "spent_usd": snapshot.get("spent_usd", 0.0),
                    "max_usd": snapshot.get("max_usd", 0.0),
                    "loops_stopped": snapshot.get("loops_stopped", 0),
                },
            )
        if self.tg_bot_token and self.tg_chat_id:
            text = (
                f"🛑 BurnCap Circuit Breaker TRIPPED\n"
                f"Reason: {reason}\n"
                f"Spent: ${snapshot.get('spent_usd', 0.0):.4f} / ${snapshot.get('max_usd', 0.0):.2f}\n"
                f"Loops stopped: {snapshot.get('loops_stopped', 0)}"
            )
            _post_json(
                f"https://api.telegram.org/bot{self.tg_bot_token}/sendMessage",
                {"chat_id": self.tg_chat_id, "text": text},
            )


class CloudRelayClient:
    """
    Privacy-first outbound Cloud Relay for Mobile Kill-Switch control.
    Transmits ONLY numeric usage telemetry & status — NEVER prompts, code, or LLM API keys.
    """

    DEFAULT_RELAY_URL = "https://chainguard-studio-production.up.railway.app"

    def __init__(
        self,
        detector: LoopDetector,
        relay_url: str = "",
        relay_key: str = "",
        label: str = "local-agent",
    ) -> None:
        self.detector = detector
        self.relay_url = (relay_url or os.getenv("BURNCAP_RELAY_URL") or self.DEFAULT_RELAY_URL).rstrip("/")
        self.relay_key = (relay_key or os.getenv("BURNCAP_RELAY_KEY") or "").strip()
        self.label = label
        self.session_id = ""
        self.control_token = ""
        self.mobile_url = ""
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def register(self) -> tuple[bool, str]:
        snap = self.detector.snapshot()
        headers = {"X-API-Key": self.relay_key} if self.relay_key else {}
        code, data = _post_json(
            f"{self.relay_url}/api/v1/burncap/sessions",
            {
                "label": self.label,
                "max_usd": snap["max_usd"],
                "relay_key": self.relay_key,
            },
            headers=headers,
            timeout=8.0,
        )
        if code in (200, 201) and data.get("ok"):
            self.session_id = str(data["session_id"])
            self.control_token = str(data["control_token"])
            self.mobile_url = str(data.get("mobile_url") or f"{self.relay_url}/burncap/session/{self.session_id}?token={self.control_token}")
            return True, self.mobile_url
        err = data.get("detail") or data.get("error") or f"HTTP {code}"
        return False, str(err)

    def start(self) -> None:
        if not self.session_id:
            return
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(2.5):
            self.sync_once()

    def sync_once(self) -> None:
        if not self.session_id:
            return
        snap = self.detector.snapshot()
        code, data = _post_json(
            f"{self.relay_url}/api/v1/burncap/sessions/{self.session_id}/heartbeat",
            {
                "control_token": self.control_token,
                "status": snap["status"],
                "trip_reason": snap["trip_reason"],
                "spent_usd": snap["spent_usd"],
                "max_usd": snap["max_usd"],
                "estimated_saved_usd": snap["estimated_saved_usd"],
                "total_requests": snap["total_requests"],
                "blocked_requests": snap["blocked_requests"],
                "loops_stopped": snap["loops_stopped"],
                "last_model": snap["last_model"],
            },
            timeout=5.0,
        )
        if code == 200 and data.get("ok"):
            cmd = str(data.get("pending_command") or "").strip().lower()
            if cmd == "kill":
                self.detector.kill("Remote Kill-Switch triggered from mobile relay")
            elif cmd == "resume":
                self.detector.resume()
            elif cmd.startswith("bump:"):
                try:
                    delta = float(cmd.split(":", 1)[1])
                    if delta > 0:
                        self.detector.bump_budget(delta)
                except ValueError:
                    pass
