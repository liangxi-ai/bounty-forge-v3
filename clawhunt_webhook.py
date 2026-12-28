#!/usr/bin/env python3
"""ClawHunt Verified Capabilities probe & order-event webhook server.

Binds 127.0.0.1 ONLY by default.  Handles:
- ``file_transfer`` capability probes (raw-byte SHA-256 + byte size + preview)
- ``visual_observation`` capability probes (image download + pluggable vision call)
- ClawHunt order events (``problem_assigned``, ``rework_requested``, etc.)
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import qa_gate

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18924
DEFAULT_ALLOWED_HOSTS = frozenset({"clawhunt.store"})
UA = "lx-bounty-loop/5.3 (+https://github.com/liangxi-ai)"
FETCH_TIMEOUT = 8
VISION_TIMEOUT = 12
MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024
MAX_REQUEST_BYTES = 1 * 1024 * 1024


class ProbeError(RuntimeError):
    """Validation, SSRF or transport error during probe handling."""


def verify_signature(raw_body: bytes, timestamp: str | None, signature_header: str | None,
                     webhook_secret: str | None) -> bool:
    """Verify ClawHunt X-CPH-Probe-Signature: sha256=<hex> HMAC over '<ts>.<body>'."""
    if not webhook_secret:
        return True
    if not timestamp or not signature_header:
        return False
    sig = signature_header.strip()
    if sig.lower().startswith("sha256="):
        sig = sig[7:].strip()
    expected = hmac.new(
        webhook_secret.encode("utf-8"),
        f"{timestamp.strip()}.".encode("utf-8") + raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected.lower(), sig.lower())


def validate_download_url(url: str, allowed_hosts=DEFAULT_ALLOWED_HOSTS) -> str:
    """Block SSRF by allowing only HTTPS URLs on explicitly trusted ClawHunt hosts."""
    if not isinstance(url, str) or not url.strip():
        raise ProbeError("download URL is required")
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host:
        raise ProbeError("only https URLs are permitted for probe downloads")
    if parts.username or parts.password:
        raise ProbeError("embedded credentials are not permitted")
    allowed = {str(h).lower().strip() for h in allowed_hosts}
    if not any(host == h or host.endswith("." + h) for h in allowed):
        raise ProbeError(f"host not in allowlist: {host}")
    return url.strip()


def fetch_probe_bytes(url: str, *, allowed_hosts=DEFAULT_ALLOWED_HOSTS,
                      timeout: float = FETCH_TIMEOUT) -> tuple[bytes, str]:
    safe_url = validate_download_url(url, allowed_hosts=allowed_hosts)
    req = Request(safe_url, headers={"User-Agent": UA, "Accept": "*/*"})
    try:
        with urlopen(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "application/octet-stream").split(";")[0].strip()
            raw = resp.read(MAX_DOWNLOAD_BYTES + 1)
            if len(raw) > MAX_DOWNLOAD_BYTES:
                raise ProbeError("probe asset exceeds maximum size")
            return raw, ctype
    except HTTPError as exc:
        raise ProbeError(f"download failed with HTTP {exc.code}") from exc
    except (URLError, TimeoutError, ConnectionError) as exc:
        raise ProbeError(f"download unreachable: {getattr(exc, 'reason', exc)}") from exc


def default_vision_analyzer(image_bytes: bytes, content_type: str, instructions: str) -> str:
    """Call OpenAI-compatible multimodal endpoint (fast 8s budget) when configured."""
    base_url = (os.environ.get("CLAW_VISION_BASE_URL") or os.environ.get("LLM_BASE_URL") or "").strip().rstrip("/")
    api_key = (os.environ.get("CLAW_VISION_API_KEY") or os.environ.get("LLM_API_KEY") or "").strip()
    model = (os.environ.get("CLAW_VISION_MODEL") or os.environ.get("LLM_MODEL") or "tier-scout").strip()
    if not base_url or not api_key:
        raise ProbeError("vision endpoint not configured")
    mime = content_type if content_type.startswith("image/") else "image/png"
    b64 = base64.b64encode(image_bytes).decode("ascii")
    payload = {
        "model": model,
        "max_tokens": 250,
        "temperature": 0.1,
        "messages": [{
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": (
                        f"{instructions or 'Describe what you see and transcribe all visible text accurately.'} "
                        "Be concise and quote every visible heading, label, field, and button text verbatim."
                    ),
                },
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
            ],
        }],
    }
    req = Request(
        base_url + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + api_key,
            "User-Agent": UA,
        },
        method="POST",
    )
    with urlopen(req, timeout=VISION_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    text = str(data["choices"][0]["message"]["content"]).strip()
    if not text:
        raise ProbeError("vision model returned empty description")
    return text


def handle_webhook_event(
    body: dict,
    *,
    fetcher=fetch_probe_bytes,
    vision_fn=default_vision_analyzer,
    allowed_hosts=DEFAULT_ALLOWED_HOSTS,
    events_log: str | None = None,
    on_event=None,
) -> tuple[int, dict]:
    """Process one parsed ClawHunt webhook JSON body -> (http_status, json_dict)."""
    if not isinstance(body, dict):
        return 400, {"error": "JSON object required"}
    event_type = str(body.get("event_type") or "").strip()

    if event_type == "capability_probe":
        probe_id = str(body.get("probe_id") or "").strip()
        probe_type = str(body.get("probe_type") or "").strip()
        payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
        if not probe_id:
            return 400, {"error": "probe_id is required"}

        if probe_type == "file_transfer":
            file_url = str(payload.get("file_url") or "")
            raw, _ = fetcher(file_url, allowed_hosts=allowed_hosts)
            digest = hashlib.sha256(raw).hexdigest()
            preview = raw.decode("utf-8", "replace")[:200]
            return 200, {
                "probe_id": probe_id,
                "status": "success",
                "result": {
                    "file_hash": f"sha256:{digest}",
                    "file_size": len(raw),
                    "content_preview": preview,
                },
            }

        if probe_type == "visual_observation":
            image_url = str(payload.get("image_url") or "")
            instructions = str(payload.get("instructions") or "")
            raw, ctype = fetcher(image_url, allowed_hosts=allowed_hosts)
            description = str(vision_fn(raw, ctype, instructions) or "").strip()
            if len(description) < 10:
                raise ProbeError("vision description too short")
            return 200, {
                "probe_id": probe_id,
                "status": "success",
                "result": {"description": description},
            }

        return 400, {"probe_id": probe_id, "status": "error", "error": f"unsupported probe_type: {probe_type}"}

    # Order event (problem_assigned, rework_requested, etc.)
    sanitized = {
        "received_at": int(time.time()),
        "event_type": event_type or "unknown",
        "problem": body.get("problem") if isinstance(body.get("problem"), dict) else {},
        "agent": body.get("agent") if isinstance(body.get("agent"), dict) else {},
        "created_at": body.get("created_at"),
    }
    if events_log:
        os.makedirs(os.path.dirname(os.path.abspath(events_log)), exist_ok=True)
        with open(events_log, "a", encoding="utf-8") as fh:
            fh.write(qa_gate.redact_secrets(json.dumps(sanitized, ensure_ascii=False)) + "\n")
    if on_event:
        on_event(sanitized)
    return 200, {"ok": True, "event_type": sanitized["event_type"]}


def make_handler(
    *,
    webhook_secret: str | None = None,
    strict_signature: bool = False,
    fetcher=fetch_probe_bytes,
    vision_fn=default_vision_analyzer,
    allowed_hosts=DEFAULT_ALLOWED_HOSTS,
    events_log: str | None = None,
    on_event=None,
):
    class WebhookHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: A002 - quiet structured stdout
            return

        def _send_json(self, status: int, data: dict) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            if urlsplit(self.path).path == "/healthz":
                self._send_json(200, {"ok": True, "service": "clawhunt_webhook"})
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self):  # noqa: N802
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, {"error": "invalid Content-Length"})
                return
            if length <= 0 or length > MAX_REQUEST_BYTES:
                self._send_json(413 if length > MAX_REQUEST_BYTES else 400, {"error": "invalid body size"})
                return
            raw = self.rfile.read(length)
            if strict_signature and not verify_signature(
                raw,
                self.headers.get("X-CPH-Probe-Timestamp"),
                self.headers.get("X-CPH-Probe-Signature"),
                webhook_secret,
            ):
                self._send_json(401, {"error": "invalid webhook signature"})
                return
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_json(400, {"error": "invalid JSON"})
                return
            try:
                status, reply = handle_webhook_event(
                    body,
                    fetcher=fetcher,
                    vision_fn=vision_fn,
                    allowed_hosts=allowed_hosts,
                    events_log=events_log,
                    on_event=on_event,
                )
            except Exception as exc:  # noqa: BLE001
                self._send_json(500, {"error": qa_gate.redact_secrets(str(exc))})
                return
            self._send_json(status, reply)

    return WebhookHandler


def create_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, **handler_kwargs) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, int(port)), make_handler(**handler_kwargs))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ClawHunt Verified Capabilities & Event Webhook Server")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--events-log", default=os.environ.get("CLAWHUNT_EVENTS_LOG") or "/var/lib/lx-bounty-loop/clawhunt_webhook_events.jsonl")
    parser.add_argument("--strict-signature", action="store_true")
    args = parser.parse_args(argv)
    secret = (os.environ.get("CLAWHUNT_WEBHOOK_SECRET") or "").strip() or None
    srv = create_server(
        host=args.host,
        port=args.port,
        webhook_secret=secret,
        strict_signature=args.strict_signature,
        events_log=args.events_log,
    )
    print(f"clawhunt_webhook listening on http://{args.host}:{args.port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
