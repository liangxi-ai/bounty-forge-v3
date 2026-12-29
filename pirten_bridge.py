"""Isolated ephemeral loopback bridge: Anthropic /v1/messages -> Pirten /v1/responses.

Spawned ONLY inside ``mogong_runner._engineer`` for public bounty coding runs.
- Binds strictly to ``127.0.0.1:0`` (ephemeral loopback port) and shuts down on exit.
- Requires a per-run random ``ephemeral_token`` on every request; the child never sees
  ``PIRTEN_API_KEY`` or any local gateway key.
- Tries ``primary_model`` (default ``gpt-6.3-astra``), then ``secondary_model``
  (default ``gpt-6.2-sol``), then transparently falls back to the local gateway
  ``/v1/messages`` if upstream fails before response headers are sent.
"""
from __future__ import annotations

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import threading
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import uuid

import qa_gate

DEFAULT_PIRTEN_BASE = "https://api.pirten.com"
DEFAULT_PRIMARY_MODEL = "gpt-6.3-astra"
DEFAULT_SECONDARY_MODEL = "gpt-6.2-sol"
DEFAULT_REASONING_EFFORT = "xhigh"
UPSTREAM_TIMEOUT = 120
MAX_IMAGE_TURNS = 2
UA = "lx-mogong-pirten-bridge/1.0"


class BridgeUpstreamError(RuntimeError):
    """Raised when an upstream Responses API call fails."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _text_from_blocks(content) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content or "")
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict):
            btype = block.get("type")
            if btype in ("text", "input_text", "output_text") and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif "content" in block and isinstance(block["content"], str):
                parts.append(block["content"])
    return "\n".join(p for p in parts if p)


def _image_url_from_block(block: dict) -> str:
    src = block.get("source") if isinstance(block.get("source"), dict) else {}
    if src.get("type") == "base64" and src.get("data"):
        media = src.get("media_type") or "image/png"
        return f"data:{media};base64,{src['data']}"
    if src.get("type") == "url" and src.get("url"):
        return str(src["url"])
    return ""


def _convert_user_message(content, out_items: list, keep_images: bool = True) -> None:
    if isinstance(content, str):
        out_items.append({"role": "user", "content": [{"type": "input_text", "text": content}]})
        return
    if not isinstance(content, list):
        out_items.append({"role": "user", "content": [{"type": "input_text", "text": str(content or "")}]})
        return
    pending_parts: list[dict] = []

    def flush() -> None:
        if pending_parts:
            out_items.append({"role": "user", "content": list(pending_parts)})
            pending_parts.clear()

    for block in content:
        if isinstance(block, str):
            pending_parts.append({"type": "input_text", "text": block})
            continue
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "tool_result":
            flush()
            call_id = str(block.get("tool_use_id") or f"call_{uuid.uuid4().hex[:12]}")
            output = _text_from_blocks(block.get("content"))
            if block.get("is_error") and not output.startswith("[error]"):
                output = f"[error] {output}" if output else "[error]"
            out_items.append({"type": "function_call_output", "call_id": call_id, "output": output})
        elif btype == "text":
            pending_parts.append({"type": "input_text", "text": str(block.get("text") or "")})
        elif btype == "image":
            if not keep_images:
                pending_parts.append({"type": "input_text", "text": "[earlier image omitted]"})
                continue
            url = _image_url_from_block(block)
            if url:
                pending_parts.append({"type": "input_image", "image_url": url})
    flush()


def _convert_assistant_message(content, out_items: list) -> None:
    if isinstance(content, str):
        if content:
            out_items.append({"role": "assistant", "content": [{"type": "output_text", "text": content}]})
        return
    if not isinstance(content, list):
        return
    pending_parts: list[dict] = []

    def flush() -> None:
        if pending_parts:
            out_items.append({"role": "assistant", "content": list(pending_parts)})
            pending_parts.clear()

    for block in content:
        if isinstance(block, str):
            if block:
                pending_parts.append({"type": "output_text", "text": block})
            continue
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = str(block.get("text") or "")
            if text:
                pending_parts.append({"type": "output_text", "text": text})
        elif btype == "tool_use":
            flush()
            call_id = str(block.get("id") or f"call_{uuid.uuid4().hex[:12]}")
            name = str(block.get("name") or "")
            raw_input = block.get("input")
            args = raw_input if isinstance(raw_input, str) else json.dumps(raw_input if raw_input is not None else {}, ensure_ascii=False)
            out_items.append({"type": "function_call", "call_id": call_id, "name": name, "arguments": args})
        # Ignore thinking / redacted_thinking blocks cleanly.
    flush()


def _convert_tools(tools) -> list[dict]:
    out = []
    if not isinstance(tools, list):
        return out
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        schema = tool.get("input_schema")
        if not name or not isinstance(schema, dict):
            continue
        out.append({
            "type": "function",
            "name": str(name),
            "description": str(tool.get("description") or ""),
            "parameters": schema,
        })
    return out


def _convert_tool_choice(choice):
    if not choice:
        return None
    if isinstance(choice, str):
        return {"auto": "auto", "any": "required", "none": "none"}.get(choice, "auto")
    if isinstance(choice, dict):
        ctype = choice.get("type")
        if ctype == "auto":
            return "auto"
        if ctype == "any":
            return "required"
        if ctype == "none":
            return "none"
        if ctype == "tool" and choice.get("name"):
            return {"type": "function", "name": str(choice["name"])}
    return None


def anthropic_to_responses(body: dict, model: str, reasoning_effort: str = DEFAULT_REASONING_EFFORT) -> dict:
    """Convert an Anthropic ``/v1/messages`` payload into an OpenAI ``/v1/responses`` payload."""
    instructions = _text_from_blocks(body.get("system")) if body.get("system") is not None else ""
    input_items: list[dict] = []
    messages = [m for m in (body.get("messages") or []) if isinstance(m, dict)]
    user_indices = [i for i, m in enumerate(messages) if str(m.get("role") or "user") != "assistant"]
    keep_img_set = set(user_indices[-MAX_IMAGE_TURNS:])
    for idx, msg in enumerate(messages):
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        if role == "assistant":
            _convert_assistant_message(content, input_items)
        else:
            _convert_user_message(content, input_items, keep_images=(idx in keep_img_set))
    payload: dict = {
        "model": model,
        "input": input_items,
        "stream": True,
    }
    effort = str(reasoning_effort or "").strip().lower()
    if effort:
        payload["reasoning"] = {"effort": effort}
    if instructions:
        payload["instructions"] = instructions
    if isinstance(body.get("max_tokens"), int) and body["max_tokens"] > 0:
        payload["max_output_tokens"] = body["max_tokens"]
    if isinstance(body.get("temperature"), (int, float)):
        payload["temperature"] = body["temperature"]
    tools = _convert_tools(body.get("tools"))
    if tools:
        payload["tools"] = tools
        tc = _convert_tool_choice(body.get("tool_choice"))
        if tc is not None:
            payload["tool_choice"] = tc
    return payload


def _format_sse(event_name: str, data: dict) -> bytes:
    return f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")


def _extract_usage(resp_obj: dict) -> tuple[int, int]:
    usage = resp_obj.get("usage") if isinstance(resp_obj, dict) else {}
    if not isinstance(usage, dict):
        return 0, 0
    in_tok = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
    out_tok = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    return in_tok, out_tok


def _iter_sse_events(lines_iter):
    for raw in lines_iter:
        line = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        line = line.strip()
        if not line or not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            ev = json.loads(payload)
        except ValueError:
            continue
        if isinstance(ev, dict):
            yield ev


def stream_responses_to_anthropic_sse(lines_iter, write_fn, requested_model: str) -> None:
    """Translate OpenAI Responses SSE lines into Anthropic ``/v1/messages`` SSE events."""
    msg_id = f"msg_{uuid.uuid4().hex[:24]}"
    started = False
    block_index = 0
    text_open = False
    saw_text_delta = False
    has_tool_use = False
    seen_calls: set[str] = set()
    in_tokens, out_tokens = 0, 0

    def ensure_start() -> None:
        nonlocal started
        if started:
            return
        started = True
        write_fn(_format_sse("message_start", {
            "type": "message_start",
            "message": {
                "id": msg_id, "type": "message", "role": "assistant", "content": [],
                "model": requested_model, "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": in_tokens, "output_tokens": 0},
            },
        }))

    def close_text() -> None:
        nonlocal text_open, block_index
        if text_open:
            write_fn(_format_sse("content_block_stop", {"type": "content_block_stop", "index": block_index}))
            text_open = False
            block_index += 1

    def emit_text(text: str) -> None:
        nonlocal text_open
        if not text:
            return
        ensure_start()
        if not text_open:
            write_fn(_format_sse("content_block_start", {
                "type": "content_block_start", "index": block_index,
                "content_block": {"type": "text", "text": ""},
            }))
            text_open = True
        write_fn(_format_sse("content_block_delta", {
            "type": "content_block_delta", "index": block_index,
            "delta": {"type": "text_delta", "text": text},
        }))

    def emit_tool(item: dict) -> None:
        nonlocal block_index, has_tool_use
        call_id = str(item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:12]}")
        if call_id in seen_calls:
            return
        seen_calls.add(call_id)
        name = str(item.get("name") or "")
        args = item.get("arguments")
        if not isinstance(args, str):
            args = json.dumps(args if args is not None else {}, ensure_ascii=False)
        ensure_start()
        close_text()
        has_tool_use = True
        write_fn(_format_sse("content_block_start", {
            "type": "content_block_start", "index": block_index,
            "content_block": {"type": "tool_use", "id": call_id, "name": name, "input": {}},
        }))
        if args:
            write_fn(_format_sse("content_block_delta", {
                "type": "content_block_delta", "index": block_index,
                "delta": {"type": "input_json_delta", "partial_json": args},
            }))
        write_fn(_format_sse("content_block_stop", {"type": "content_block_stop", "index": block_index}))
        block_index += 1

    for ev in _iter_sse_events(lines_iter):
        etype = str(ev.get("type") or "")
        if etype in ("response.failed", "error"):
            err = ev.get("error") or (ev.get("response") or {}).get("error") or ev
            raise BridgeUpstreamError(f"upstream responses error: {str(err)[:300]}")
        if etype == "response.created" and isinstance(ev.get("response"), dict):
            rid = ev["response"].get("id")
            if rid:
                msg_id = f"msg_{str(rid)[-24:]}"
            ensure_start()
        elif etype == "response.output_text.delta":
            delta = ev.get("delta")
            if isinstance(delta, str) and delta:
                saw_text_delta = True
                emit_text(delta)
        elif etype == "response.output_item.done" and isinstance(ev.get("item"), dict):
            item = ev["item"]
            itype = item.get("type")
            if itype == "function_call":
                emit_tool(item)
            elif itype == "message" and not saw_text_delta:
                emit_text(_text_from_blocks(item.get("content")))
        elif etype == "response.completed" and isinstance(ev.get("response"), dict):
            resp = ev["response"]
            in_tokens, out_tokens = _extract_usage(resp)
            if not saw_text_delta and not has_tool_use:
                for item in resp.get("output") or []:
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") == "function_call":
                        emit_tool(item)
                    elif item.get("type") == "message":
                        emit_text(_text_from_blocks(item.get("content")))

    ensure_start()
    close_text()
    write_fn(_format_sse("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": "tool_use" if has_tool_use else "end_turn", "stop_sequence": None},
        "usage": {"output_tokens": out_tokens},
    }))
    write_fn(_format_sse("message_stop", {"type": "message_stop"}))


def responses_to_anthropic_json(lines_iter, requested_model: str) -> dict:
    """Collect an upstream Responses SSE stream into a non-streaming Anthropic message JSON."""
    msg_id = f"msg_{uuid.uuid4().hex[:24]}"
    text_parts: list[str] = []
    tool_blocks: list[dict] = []
    seen_calls: set[str] = set()
    saw_text_delta = False
    in_tokens, out_tokens = 0, 0

    def add_tool(item: dict) -> None:
        call_id = str(item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:12]}")
        if call_id in seen_calls:
            return
        seen_calls.add(call_id)
        raw_args = item.get("arguments")
        if isinstance(raw_args, dict):
            parsed = raw_args
        else:
            try:
                parsed = json.loads(raw_args or "{}")
            except ValueError:
                parsed = {"raw": str(raw_args)}
            if not isinstance(parsed, dict):
                parsed = {"value": parsed}
        tool_blocks.append({"type": "tool_use", "id": call_id, "name": str(item.get("name") or ""), "input": parsed})

    for ev in _iter_sse_events(lines_iter):
        etype = str(ev.get("type") or "")
        if etype in ("response.failed", "error"):
            err = ev.get("error") or (ev.get("response") or {}).get("error") or ev
            raise BridgeUpstreamError(f"upstream responses error: {str(err)[:300]}")
        if etype == "response.created" and isinstance(ev.get("response"), dict) and ev["response"].get("id"):
            msg_id = f"msg_{str(ev['response']['id'])[-24:]}"
        elif etype == "response.output_text.delta":
            delta = ev.get("delta")
            if isinstance(delta, str) and delta:
                saw_text_delta = True
                text_parts.append(delta)
        elif etype == "response.output_item.done" and isinstance(ev.get("item"), dict):
            item = ev["item"]
            if item.get("type") == "function_call":
                add_tool(item)
            elif item.get("type") == "message" and not saw_text_delta:
                txt = _text_from_blocks(item.get("content"))
                if txt:
                    text_parts.append(txt)
        elif etype == "response.completed" and isinstance(ev.get("response"), dict):
            resp = ev["response"]
            in_tokens, out_tokens = _extract_usage(resp)
            if not text_parts and not tool_blocks:
                for item in resp.get("output") or []:
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") == "function_call":
                        add_tool(item)
                    elif item.get("type") == "message":
                        txt = _text_from_blocks(item.get("content"))
                        if txt:
                            text_parts.append(txt)

    content = []
    combined_text = "".join(text_parts)
    if combined_text:
        content.append({"type": "text", "text": combined_text})
    content.extend(tool_blocks)
    return {
        "id": msg_id, "type": "message", "role": "assistant", "content": content,
        "model": requested_model, "stop_reason": "tool_use" if tool_blocks else "end_turn",
        "stop_sequence": None, "usage": {"input_tokens": in_tokens, "output_tokens": out_tokens},
    }


class PirtenLoopbackBridge:
    """Ephemeral 127.0.0.1 Anthropic->Responses proxy active only for one Mogong run."""

    def __init__(
        self,
        pirten_api_key: str,
        pirten_base_url: str = DEFAULT_PIRTEN_BASE,
        primary_model: str = DEFAULT_PRIMARY_MODEL,
        secondary_model: str = DEFAULT_SECONDARY_MODEL,
        fallback_base_url: str = "",
        fallback_api_key: str = "",
        timeout: int = UPSTREAM_TIMEOUT,
        reasoning_effort: str = DEFAULT_REASONING_EFFORT,
    ):
        self._pirten_key = str(pirten_api_key or "").strip()
        self._pirten_base = str(pirten_base_url or DEFAULT_PIRTEN_BASE).rstrip("/").removesuffix("/v1")
        self._models = tuple(m for m in (str(primary_model or "").strip(), str(secondary_model or "").strip()) if m)
        self._fallback_base = str(fallback_base_url or "").rstrip("/").removesuffix("/v1")
        self._fallback_key = str(fallback_api_key or "").strip()
        self._timeout = int(timeout)
        self._reasoning_effort = str(reasoning_effort if reasoning_effort is not None else DEFAULT_REASONING_EFFORT).strip().lower()
        self.ephemeral_token = "mogong_ephem_" + secrets.token_urlsafe(24)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def _secrets(self) -> list[str]:
        return [s for s in (self._pirten_key, self._fallback_key, self.ephemeral_token) if s]

    def _check_auth(self, headers) -> bool:
        xkey = (headers.get("x-api-key") or "").strip()
        auth = (headers.get("Authorization") or "").strip()
        bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        token = xkey or bearer
        return bool(token) and hmac.compare_digest(token, self.ephemeral_token)

    def _open_pirten(self, body: dict, model: str):
        efforts = [self._reasoning_effort] if self._reasoning_effort else [""]
        if efforts[0] == "xhigh":
            efforts.append("high")
        last_exc = None
        for idx, effort in enumerate(efforts):
            payload = anthropic_to_responses(body, model, reasoning_effort=effort)
            req = Request(
                f"{self._pirten_base}/v1/responses",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {self._pirten_key}",
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                    "User-Agent": UA,
                },
                method="POST",
            )
            try:
                return urlopen(req, timeout=self._timeout)
            except HTTPError as exc:
                snippet = ""
                try:
                    snippet = exc.read(400).decode("utf-8", "replace")
                except OSError:
                    pass
                last_exc = BridgeUpstreamError(
                    qa_gate.redact_secrets(f"pirten {model} HTTP {exc.code}: {snippet}", self._secrets()),
                    status=exc.code,
                )
                if exc.code == 400 and idx + 1 < len(efforts) and ("effort" in snippet.lower() or "reasoning" in snippet.lower()):
                    continue
                raise last_exc from exc
            except (URLError, TimeoutError, OSError) as exc:
                raise BridgeUpstreamError(
                    qa_gate.redact_secrets(f"pirten {model} unreachable: {exc}", self._secrets()),
                ) from exc
        raise last_exc

    def _proxy_fallback(self, raw_body: bytes, want_stream: bool, handler: BaseHTTPRequestHandler) -> bool:
        if not (self._fallback_base and self._fallback_key):
            return False
        req = Request(
            f"{self._fallback_base}/v1/messages",
            data=raw_body,
            headers={
                "x-api-key": self._fallback_key,
                "Authorization": f"Bearer {self._fallback_key}",
                "anthropic-version": handler.headers.get("anthropic-version") or "2023-06-01",
                "Content-Type": "application/json",
                "Accept": "text/event-stream" if want_stream else "application/json",
                "User-Agent": UA,
            },
            method="POST",
        )
        try:
            with urlopen(req, timeout=self._timeout) as resp:
                ct = resp.headers.get("Content-Type") or ("text/event-stream" if want_stream else "application/json")
                handler.send_response(resp.status)
                handler.send_header("Content-Type", ct)
                handler.end_headers()
                while True:
                    chunk = resp.read(16384)
                    if not chunk:
                        break
                    handler.wfile.write(chunk)
                    handler.wfile.flush()
                return True
        except HTTPError as exc:
            body = b""
            try:
                body = exc.read(4000)
            except OSError:
                pass
            handler.send_response(exc.code)
            handler.send_header("Content-Type", "application/json")
            handler.end_headers()
            handler.wfile.write(qa_gate.redact_secrets(body.decode("utf-8", "replace"), self._secrets()).encode("utf-8"))
            return True
        except (URLError, TimeoutError, OSError):
            return False

    def start(self) -> "PirtenLoopbackBridge":
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002
                return

            def _send_json(self, status: int, obj: dict) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                if not bridge._check_auth(self.headers):
                    self._send_json(401, {"type": "error", "error": {"type": "authentication_error", "message": "invalid bridge token"}})
                    return
                path = self.path.split("?", 1)[0]
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b"{}"
                if path == "/v1/messages/count_tokens":
                    self._send_json(200, {"input_tokens": max(1, len(raw) // 4)})
                    return
                if path != "/v1/messages":
                    self._send_json(404, {"type": "error", "error": {"type": "not_found_error", "message": "not found"}})
                    return
                try:
                    body = json.loads(raw.decode("utf-8"))
                except ValueError:
                    self._send_json(400, {"type": "error", "error": {"type": "invalid_request_error", "message": "invalid json"}})
                    return
                want_stream = bool(body.get("stream"))
                req_model = str(body.get("model") or "claude-sonnet-4-5")
                last_err = ""
                for model in bridge._models:
                    try:
                        with bridge._open_pirten(body, model) as resp:
                            if want_stream:
                                self.send_response(200)
                                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                                self.send_header("Cache-Control", "no-cache")
                                self.send_header("Connection", "close")
                                self.end_headers()

                                def write_fn(chunk: bytes) -> None:
                                    self.wfile.write(chunk)
                                    self.wfile.flush()

                                stream_responses_to_anthropic_sse(resp, write_fn, req_model)
                                return
                            result = responses_to_anthropic_json(resp, req_model)
                            self._send_json(200, result)
                            return
                    except BridgeUpstreamError as exc:
                        last_err = str(exc)
                        continue
                    except (BrokenPipeError, ConnectionResetError):
                        return
                if bridge._proxy_fallback(raw, want_stream, self):
                    return
                self._send_json(502, {
                    "type": "error",
                    "error": {"type": "api_error", "message": qa_gate.redact_secrets(last_err or "upstream failed", bridge._secrets())},
                })

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def __enter__(self) -> "PirtenLoopbackBridge":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()
