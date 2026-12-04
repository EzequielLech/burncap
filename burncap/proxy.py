"""Zero-dependency HTTP/SSE reverse proxy and live local dashboard for BurnCap."""
from __future__ import annotations

import html
import http.client
import json
import ssl
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .alerts import AlertDispatcher, CloudRelayClient
from .detector import LoopDetector
from .pricing import extract_usage_from_payload


def resolve_upstream_url(path: str, headers: dict[str, str], explicit_upstream: str = "") -> str:
    """Auto-detect upstream API base URL by request path and auth header when --upstream is omitted."""
    if explicit_upstream:
        return explicit_upstream.rstrip("/")

    lower_headers = {k.lower(): v for k, v in headers.items()}
    if path.startswith("/v1/messages") or "x-api-key" in lower_headers or "anthropic-version" in lower_headers:
        return "https://api.anthropic.com"

    auth = lower_headers.get("authorization", "")
    if "sk-or-" in auth:
        return "https://openrouter.ai/api"

    return "https://api.openai.com"


def render_local_dashboard_html(snapshot: dict[str, Any], mobile_url: str = "") -> str:
    status = snapshot.get("status", "ARMED")
    badge_color = "#10b981" if status == "ARMED" else ("#ef4444" if status == "KILLED" else "#f59e0b")
    mobile_banner = (
        f'<div class="mobile-pill">Mobile Kill-Switch Live: <a href="{html.escape(mobile_url)}" target="_blank">{html.escape(mobile_url)}</a></div>'
        if mobile_url
        else '<div class="mobile-pill muted">Local mode &middot; pass <code>--relay</code> for remote mobile kill-switch</div>'
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>BurnCap · Live Agent Circuit Breaker</title>
<style>
  :root {{ --bg:#0b0f17; --card:#121826; --border:#1f2937; --text:#e5e7eb; --muted:#9ca3af; --green:#10b981; --red:#ef4444; --amber:#f59e0b; --cyan:#38bdf8; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; background:var(--bg); color:var(--text); padding:24px; }}
  .wrap {{ max-width:980px; margin:0 auto; }}
  header {{ display:flex; justify-content:space-between; align-items:center; gap:16px; flex-wrap:wrap; margin-bottom:18px; }}
  h1 {{ margin:0; font-size:22px; letter-spacing:-0.02em; }}
  .badge {{ padding:6px 12px; border-radius:999px; font-weight:700; font-size:12px; background:{badge_color}22; color:{badge_color}; border:1px solid {badge_color}66; }}
  .mobile-pill {{ background:#111c2d; border:1px solid #1e3a5f; border-radius:8px; padding:10px 14px; font-size:12px; margin-bottom:18px; color:#bae6fd; word-break:break-all; }}
  .mobile-pill.muted {{ background:#121826; border-color:var(--border); color:var(--muted); }}
  .mobile-pill a {{ color:#38bdf8; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(190px,1fr)); gap:12px; margin-bottom:18px; }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:16px; }}
  .label {{ color:var(--muted); font-size:11px; text-transform:uppercase; letter-spacing:0.06em; }}
  .val {{ font-size:24px; font-weight:700; margin-top:6px; }}
  .actions {{ display:flex; gap:10px; flex-wrap:wrap; margin-bottom:18px; }}
  button {{ cursor:pointer; border:none; border-radius:8px; padding:10px 16px; font-family:inherit; font-weight:700; font-size:13px; }}
  .btn-kill {{ background:var(--red); color:#fff; }}
  .btn-resume {{ background:var(--green); color:#042f2e; }}
  .btn-bump {{ background:#1e293b; color:var(--cyan); border:1px solid #334155; }}
  .trip-box {{ background:#2a1215; border:1px solid #7f1d1d; color:#fecaca; padding:12px 14px; border-radius:8px; margin-bottom:16px; display:none; }}
  table {{ width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--border); border-radius:10px; overflow:hidden; font-size:12px; }}
  th, td {{ padding:10px 12px; border-bottom:1px solid var(--border); text-align:left; }}
  th {{ color:var(--muted); font-weight:600; background:#0f1522; }}
  .tag-PASS {{ color:var(--green); }}
  .tag-TRIPPED, .tag-KILLED {{ color:var(--red); font-weight:700; }}
  .tag-RESUMED, .tag-BUDGET {{ color:var(--cyan); }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>BurnCap &middot; Agent Circuit Breaker</h1>
      <div style="color:var(--muted);font-size:12px;margin-top:4px;">Zero-dependency local loop guard &amp; hard spend ceiling</div>
    </div>
    <span id="statusBadge" class="badge">{status}</span>
  </header>
  {mobile_banner}
  <div id="tripBox" class="trip-box"></div>
  <div class="grid">
    <div class="card"><div class="label">Session Spend</div><div class="val" id="spentVal">${snapshot.get("spent_usd", 0.0):.4f}</div></div>
    <div class="card"><div class="label">Hard Budget Cap</div><div class="val" id="maxVal">${snapshot.get("max_usd", 0.0):.2f}</div></div>
    <div class="card"><div class="label">Loops Stopped</div><div class="val" id="loopsVal">{snapshot.get("loops_stopped", 0)}</div></div>
    <div class="card"><div class="label">Est. Burn Prevented</div><div class="val" style="color:var(--green);" id="savedVal">${snapshot.get("estimated_saved_usd", 0.0):.2f}</div></div>
  </div>
  <div class="actions">
    <button class="btn-kill" onclick="sendAction('/_burncap/api/kill')">KILL SESSION</button>
    <button class="btn-resume" onclick="sendAction('/_burncap/api/resume')">RE-ARM CIRCUIT</button>
    <button class="btn-bump" onclick="sendAction('/_burncap/api/bump?delta=2')">+$2.00 BUDGET</button>
  </div>
  <table>
    <thead><tr><th>Event</th><th>Model</th><th>Cost</th><th>Detail</th></tr></thead>
    <tbody id="eventsBody"></tbody>
  </table>
</div>
<script>
async function sendAction(url) {{
  await fetch(url, {{ method: 'POST' }});
  refresh();
}}
async function refresh() {{
  try {{
    const res = await fetch('/_burncap/api/status');
    const s = await res.json();
    const badge = document.getElementById('statusBadge');
    badge.textContent = s.status;
    const color = s.status === 'ARMED' ? '#10b981' : (s.status === 'KILLED' ? '#ef4444' : '#f59e0b');
    badge.style.color = color;
    badge.style.background = color + '22';
    badge.style.borderColor = color + '66';
    document.getElementById('spentVal').textContent = '$' + Number(s.spent_usd || 0).toFixed(4);
    document.getElementById('maxVal').textContent = '$' + Number(s.max_usd || 0).toFixed(2);
    document.getElementById('loopsVal').textContent = s.loops_stopped || 0;
    document.getElementById('savedVal').textContent = '$' + Number(s.estimated_saved_usd || 0).toFixed(2);
    const tb = document.getElementById('tripBox');
    if (s.trip_reason) {{ tb.style.display = 'block'; tb.textContent = 'Circuit Notice: ' + s.trip_reason; }}
    else {{ tb.style.display = 'none'; }}
    const body = document.getElementById('eventsBody');
    body.innerHTML = (s.events || []).map(ev =>
      `<tr><td class="tag-${{ev.kind}}">${{ev.kind}}</td><td>${{ev.model || '-'}}</td><td>$${{Number(ev.cost_usd || 0).toFixed(5)}}</td><td>${{ev.detail || ''}}</td></tr>`
    ).join('');
  }} catch (e) {{}}
}}
refresh();
setInterval(refresh, 1000);
</script>
</body>
</html>"""


class BurnCapProxyServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        detector: LoopDetector,
        explicit_upstream: str = "",
        alerts: AlertDispatcher | None = None,
        relay: CloudRelayClient | None = None,
    ) -> None:
        self.detector = detector
        self.explicit_upstream = explicit_upstream
        self.alerts = alerts or AlertDispatcher()
        self.relay = relay
        super().__init__(server_address, BurnCapHandler)


class BurnCapHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, code: int, html_text: str) -> None:
        raw = html_text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        srv: BurnCapProxyServer = self.server  # type: ignore[assignment]
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/_burncap", "/_burncap/"):
            m_url = srv.relay.mobile_url if srv.relay else ""
            self._send_html(200, render_local_dashboard_html(srv.detector.snapshot(), mobile_url=m_url))
            return
        if parsed.path == "/_burncap/api/status":
            self._send_json(200, srv.detector.snapshot())
            return
        if parsed.path == "/health":
            self._send_json(200, {"ok": True, "service": "burncap-proxy"})
            return
        self._forward_request("GET")

    def do_POST(self) -> None:
        srv: BurnCapProxyServer = self.server  # type: ignore[assignment]
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/_burncap/api/kill":
            srv.detector.kill("Manual kill from local dashboard")
            self._send_json(200, srv.detector.snapshot())
            return
        if parsed.path == "/_burncap/api/resume":
            srv.detector.resume()
            self._send_json(200, srv.detector.snapshot())
            return
        if parsed.path == "/_burncap/api/bump":
            qs = urllib.parse.parse_qs(parsed.query)
            delta = float((qs.get("delta") or ["2.0"])[0])
            srv.detector.bump_budget(delta)
            self._send_json(200, srv.detector.snapshot())
            return
        self._forward_request("POST")

    def _forward_request(self, method: str) -> None:
        srv: BurnCapProxyServer = self.server  # type: ignore[assignment]
        length = int(self.headers.get("Content-Length") or 0)
        raw_body = self.rfile.read(length) if length > 0 else b""
        body_json: dict[str, Any] | None = None
        if raw_body:
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
                if isinstance(parsed, dict):
                    body_json = parsed
            except Exception:
                body_json = None

        if method == "POST" and body_json is not None:
            decision = srv.detector.evaluate_request(body_json)
            if not decision.allowed:
                srv.alerts.notify_trip(decision.message, srv.detector.snapshot())
                self._send_json(
                    decision.http_status,
                    {
                        "error": {
                            "type": "burncap_circuit_open",
                            "code": decision.reason_code,
                            "message": decision.message,
                        }
                    },
                )
                return

        headers_dict = {k: v for k, v in self.headers.items()}
        upstream_base = resolve_upstream_url(self.path, headers_dict, srv.explicit_upstream)
        parsed_up = urllib.parse.urlparse(upstream_base)
        base_prefix = parsed_up.path.rstrip("/")
        target_path = f"{base_prefix}{self.path}" if base_prefix and not self.path.startswith(base_prefix) else self.path

        port = parsed_up.port or (443 if parsed_up.scheme == "https" else 80)
        conn: http.client.HTTPConnection
        if parsed_up.scheme == "https":
            conn = http.client.HTTPSConnection(parsed_up.hostname, port, timeout=120, context=ssl.create_default_context())
        else:
            conn = http.client.HTTPConnection(parsed_up.hostname, port, timeout=120)

        fwd_headers = {}
        hop_by_hop = {"host", "content-length", "transfer-encoding", "connection", "accept-encoding"}
        for k, v in headers_dict.items():
            if k.lower() not in hop_by_hop:
                fwd_headers[k] = v
        fwd_headers["Accept-Encoding"] = "identity"
        if raw_body:
            fwd_headers["Content-Length"] = str(len(raw_body))

        try:
            conn.request(method, target_path, body=raw_body if raw_body else None, headers=fwd_headers)
            resp = conn.getresponse()
        except Exception as exc:
            conn.close()
            self._send_json(502, {"error": {"type": "burncap_upstream_error", "message": str(exc)}})
            return

        content_type = resp.getheader("Content-Type", "")
        is_sse = "text/event-stream" in content_type.lower()

        if is_sse:
            self.send_response(resp.status)
            for hk, hv in resp.getheaders():
                if hk.lower() not in {"transfer-encoding", "connection", "content-length"}:
                    self.send_header(hk, hv)
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            model_seen = str((body_json or {}).get("model") or "")
            max_in, max_out, max_cache = 0, 0, 0
            buffer = b""
            try:
                while True:
                    chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(512)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    buffer += chunk
                    while b"\n" in buffer:
                        line_b, buffer = buffer.split(b"\n", 1)
                        line = line_b.decode("utf-8", errors="replace").strip()
                        if line.startswith("data:") and line != "data: [DONE]":
                            raw_ev = line[5:].strip()
                            try:
                                ev_json = json.loads(raw_ev)
                                m, i_t, o_t, c_t = extract_usage_from_payload(ev_json)
                                if m:
                                    model_seen = m
                                max_in = max(max_in, i_t)
                                max_out = max(max_out, o_t)
                                max_cache = max(max_cache, c_t)
                            except Exception:
                                pass
            finally:
                conn.close()
            srv.detector.record_usage(
                model_seen,
                input_tokens=max_in,
                output_tokens=max_out,
                cached_tokens=max_cache,
                streamed=True,
            )
            return

        resp_bytes = resp.read()
        status = resp.status
        resp_headers = resp.getheaders()
        conn.close()

        if 200 <= status < 300:
            try:
                resp_json = json.loads(resp_bytes.decode("utf-8"))
                m, i_t, o_t, c_t = extract_usage_from_payload(resp_json)
                if not m and body_json:
                    m = str(body_json.get("model") or "")
                srv.detector.record_usage(
                    m,
                    input_tokens=i_t,
                    output_tokens=o_t,
                    cached_tokens=c_t,
                    streamed=False,
                )
            except Exception:
                pass

        self.send_response(status)
        for hk, hv in resp_headers:
            if hk.lower() not in {"transfer-encoding", "connection", "content-length"}:
                self.send_header(hk, hv)
        self.send_header("Content-Length", str(len(resp_bytes)))
        self.end_headers()
        self.wfile.write(resp_bytes)
