"""Unified multimodal resource toolkit (stdlib HTTP + optional CLI binaries).

Every credential comes from an environment variable or an explicit JSON secret
file inside ``secret_dir``.  Nothing in this module logs, returns or renders a
key: :func:`doctor` only exposes readiness booleans and non-secret metadata.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import credentials

TIMEOUT = 45
DEFAULT_SUBPROCESS_TIMEOUT = 1800
DEFAULT_ELEVENLABS_VOICE = "21m00Tcm4TlvDq8ikWAM"
UA = "lx-bounty-loop/3.0 (multimodal toolkit)"
LOCAL_TOOLS = ("ffmpeg", "blender", "node", "python3")

# name -> (kind, env key, env base url, default base url, secret file name)
PROVIDERS = {
    "mengmaai": ("image", "MENGMA_API_KEY", "MENGMA_BASE_URL", "https://mengmaai.pro", "mengmaai.json"),
    "fish_audio": ("audio", "FISH_AUDIO_API_KEY", "FISH_AUDIO_BASE_URL", "https://api.fish.audio", "fish_audio.json"),
    "elevenlabs": ("audio", "ELEVENLABS_API_KEY", "ELEVENLABS_BASE_URL", "https://api.elevenlabs.io", "elevenlabs.json"),
    "tavily": ("search", "TAVILY_API_KEY", "TAVILY_BASE_URL", "https://api.tavily.com", "tavily.json"),
    "exa": ("search", "EXA_API_KEY", "EXA_BASE_URL", "https://api.exa.ai", "exa.json"),
    "keenable": ("search", "KEENABLE_API_KEY", "KEENABLE_BASE_URL", "https://keenable.ai", "keenable.json"),
    "firecrawl": ("scrape", "FIRECRAWL_API_KEY", "FIRECRAWL_BASE_URL", "https://api.firecrawl.dev", "firecrawl.json"),
    "openhands": ("compute", "OPENHANDS_API_KEY", "OPENHANDS_BASE_URL", "https://app.all-hands.dev", "openhands.json"),
    "pirten": ("compute", "PIRTEN_API_KEY", "PIRTEN_BASE_URL", "https://api.pirten.com", "pirten.json"),
    "clawhunt": ("clawhunt", "CLAWHUNT_API_KEY", "CLAWHUNT_BASE_URL", "https://clawhunt.store", "clawhunt.json"),
}
PROVIDER_ALT_FILES = {
    "tavily": ("tavily_liangxi.json",),
}
KIND_ORDER = ("image", "audio", "search", "scrape", "compute", "clawhunt")

IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)
AUDIO_MAGIC = (
    (b"ID3", "audio/mpeg"),
    (b"OggS", "audio/ogg"),
    (b"RIFF", "audio/wav"),
    (b"fLaC", "audio/flac"),
)


class MediaError(RuntimeError):
    """Raised for missing configuration, bad payloads or absent binaries."""


# ---- secret resolution -------------------------------------------------------
def _secret_path(secret_dir, filename):
    return os.path.join(secret_dir, filename) if secret_dir else ""


def _secret_file_data(secret_dir, filename):
    path = _secret_path(secret_dir, filename)
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def resolve(name, secret_dir=None):
    """Resolve a provider's key/base URL. Never render the result's ``api_key``."""
    if name not in PROVIDERS:
        raise MediaError(f"unknown provider: {name}")
    kind, env_key, env_base, default_base, filename = PROVIDERS[name]
    path = _secret_path(secret_dir, filename)
    api_key = credentials.load_api_key(env_key, explicit_file=path)
    file_data = _secret_file_data(secret_dir, filename)
    key_src = credentials.key_source(env_key, explicit_file=path)
    if not api_key and secret_dir:
        for alt in PROVIDER_ALT_FILES.get(name, ()):
            alt_path = _secret_path(secret_dir, alt)
            alt_key = credentials.load_api_key(env_key, explicit_file=alt_path)
            if alt_key:
                api_key = alt_key
                file_data = _secret_file_data(secret_dir, alt)
                key_src = credentials.key_source(env_key, explicit_file=alt_path)
                break
    raw_base = (
        (os.environ.get(env_base) or "").strip()
        or str(
            file_data.get("base_url")
            or file_data.get("api_base")
            or file_data.get("api_url")
            or file_data.get("llm_base_url")
            or file_data.get("app_url")
            or ""
        ).strip()
        or default_base
    ).rstrip("/")
    if name == "tavily" and raw_base.endswith("/search"):
        raw_base = raw_base[:-len("/search")]
    return {
        "name": name,
        "kind": kind,
        "api_key": api_key,
        "base_url": raw_base,
        "key_source": key_src,
    }


# ---- HTTP helpers (single choke point for mocking) ---------------------------
def _request(method, url, payload=None, headers=None, timeout=TIMEOUT):
    body = None
    hdrs = {"User-Agent": UA, "Accept": "application/json, text/html, */*"}
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    for key, value in (headers or {}).items():
        if value:
            hdrs[key] = value
    req = Request(url, data=body, headers=hdrs, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.status
            ctype = str(resp.headers.get("Content-Type") or "")
    except HTTPError as exc:
        try:
            snippet = exc.read()[:300].decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - error body is best effort only
            snippet = ""
        detail = re.sub(r"\s+", " ", snippet).strip()
        host = urlsplit(url).netloc
        raise MediaError(f"{method} {host} -> HTTP {exc.code} {detail}".strip()) from exc
    except URLError as exc:
        raise MediaError(f"{method} {urlsplit(url).netloc} unreachable: {exc.reason}") from exc
    if status >= 400:
        raise MediaError(f"{method} {urlsplit(url).netloc} -> HTTP {status}")
    return raw, ctype


def _post_json(url, payload, headers=None, timeout=TIMEOUT):
    raw, _ = _request("POST", url, payload=payload, headers=headers, timeout=timeout)
    try:
        data = json.loads(raw.decode("utf-8", "replace") or "{}")
    except ValueError as exc:
        raise MediaError(f"non-JSON response from {urlsplit(url).netloc}") from exc
    if not isinstance(data, dict):
        raise MediaError(f"unexpected JSON shape from {urlsplit(url).netloc}")
    if data.get("error"):
        raise MediaError(f"{urlsplit(url).netloc} error: {str(data['error'])[:200]}")
    return data


def _post_bytes(url, payload, headers=None, timeout=TIMEOUT):
    return _request("POST", url, payload=payload, headers=headers, timeout=timeout)


def _get_bytes(url, headers=None, timeout=TIMEOUT):
    return _request("GET", url, headers=headers, timeout=timeout)


def _get_text(url, headers=None, timeout=TIMEOUT):
    raw, _ = _request("GET", url, headers=headers, timeout=timeout)
    return raw.decode("utf-8", "replace")


# ---- local helpers -----------------------------------------------------------
def _write_bytes(path, blob):
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".media-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(blob)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _looks_like(blob, table):
    for magic, media_type in table:
        if blob.startswith(magic):
            return media_type
    if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return "image/webp"
    # MPEG audio frames start with 11 set bits after an optional ID3 tag.
    if len(blob) > 2 and blob[0] == 0xFF and (blob[1] & 0xE0) == 0xE0:
        return "audio/mpeg"
    return ""


def _image_media_type(blob):
    return _looks_like(blob, IMAGE_MAGIC)


def _audio_media_type(blob, content_type=""):
    kind = _looks_like(blob, AUDIO_MAGIC)
    if kind:
        return kind
    return str(content_type or "").split(";", 1)[0].strip() if str(content_type or "").startswith("audio/") else ""


def _strip_html(value):
    text = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", str(value or ""), flags=re.I | re.S)
    text = re.sub(r"<(?:br|/p|/div|/li|/h[1-6])\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    return re.sub(r"[ \t]+", " ", re.sub(r"\n{3,}", "\n\n", text)).strip()


def _tail(text, limit=300):
    return re.sub(r"\s+", " ", str(text or "")).strip()[-limit:]


def _which(binary):
    return shutil.which(binary) or ""


def _run(cmd, cwd=None, timeout=DEFAULT_SUBPROCESS_TIMEOUT):
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise MediaError(f"{cmd[0]} binary not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"{cmd[0]} timed out after {timeout}s") from exc
    if proc.returncode != 0:
        raise MediaError(f"{cmd[0]} exited {proc.returncode}: {_tail(proc.stderr)}")
    return proc


# ---- doctor ------------------------------------------------------------------
def doctor(secret_dir=None):
    """Readiness of every provider plus local CLI tools. Non-secret metadata only."""
    providers = {}
    for name in PROVIDERS:
        conf = resolve(name, secret_dir)
        providers[name] = {
            "kind": conf["kind"],
            "ready": bool(conf["api_key"]),
            "key_source": conf["key_source"],
            "base_url": conf["base_url"],
            "host": urlsplit(conf["base_url"]).netloc,
        }
    tools = {
        name: {"available": bool(_which(name)), "path": _which(name)}
        for name in LOCAL_TOOLS
    }
    ready = {}
    for kind in KIND_ORDER:
        names = [n for n in providers if providers[n]["kind"] == kind]
        ready[kind] = any(providers[n]["ready"] for n in names)
        ready[kind + "_providers"] = [n for n in names if providers[n]["ready"]]
    ready["local_forge"] = bool(tools["python3"]["available"])
    ready["video"] = bool(tools["ffmpeg"]["available"])
    ready["blender"] = bool(tools["blender"]["available"])
    return {
        "generated_at": int(time.time()),
        "providers": providers,
        "tools": tools,
        "ready": ready,
    }


# ---- image -------------------------------------------------------------------
def generate_image(prompt, out_path, model="gpt-image-2.6-flare", size="1024x1024", secret_dir=None):
    """Generate one image via an OpenAI-compatible ``/v1/images/generations`` call."""
    text = str(prompt or "").strip()
    if not text:
        raise MediaError("prompt must not be empty")
    conf = resolve("mengmaai", secret_dir)
    if not conf["api_key"]:
        raise MediaError("image provider not configured: set MENGMA_API_KEY or --secret-dir")
    resp = _post_json(
        conf["base_url"] + "/v1/images/generations",
        {"model": model, "prompt": text, "size": size, "n": 1},
        headers={"Authorization": "Bearer " + conf["api_key"]},
    )
    data = resp.get("data")
    first = data[0] if isinstance(data, list) and data else None
    if not isinstance(first, dict):
        raise MediaError("image provider returned no data entries")
    blob = b""
    if first.get("b64_json"):
        try:
            blob = base64.b64decode(str(first["b64_json"]))
        except (ValueError, TypeError) as exc:
            raise MediaError("image provider returned invalid base64") from exc
    elif first.get("url"):
        blob, _ = _get_bytes(str(first["url"]), headers={"Authorization": "Bearer " + conf["api_key"]})
    if not blob:
        raise MediaError("image provider returned neither b64_json nor url")
    media_type = _image_media_type(blob)
    if not media_type:
        raise MediaError("image payload failed magic-byte verification")
    _write_bytes(out_path, blob)
    return {
        "path": out_path,
        "bytes": len(blob),
        "media_type": media_type,
        "model": model,
        "provider": "mengmaai",
        "revised_prompt": str(first.get("revised_prompt") or ""),
    }


# ---- audio -------------------------------------------------------------------
def synthesize_audio(text, out_path, provider="auto", voice_id=None, secret_dir=None):
    """TTS via fish_audio with an elevenlabs fallback; writes mp3/ogg audio."""
    body = str(text or "").strip()
    if not body:
        raise MediaError("text must not be empty")
    order = ["fish_audio", "elevenlabs"] if provider == "auto" else [str(provider)]
    attempted, errors = 0, []
    for name in order:
        if name not in ("fish_audio", "elevenlabs"):
            raise MediaError(f"unknown audio provider: {name}")
        conf = resolve(name, secret_dir)
        if not conf["api_key"]:
            errors.append(f"{name}: not configured")
            continue
        attempted += 1
        try:
            if name == "fish_audio":
                payload = {"text": body, "format": "mp3", "mp3_bitrate": 128}
                if voice_id:
                    payload["reference_id"] = voice_id
                blob, ctype = _post_bytes(
                    conf["base_url"] + "/v1/tts", payload,
                    headers={"Authorization": "Bearer " + conf["api_key"]},
                )
            else:
                voice = voice_id or DEFAULT_ELEVENLABS_VOICE
                blob, ctype = _post_bytes(
                    f"{conf['base_url']}/v1/text-to-speech/{voice}",
                    {"text": body, "model_id": "eleven_multilingual_v2"},
                    headers={"xi-api-key": conf["api_key"], "Accept": "audio/mpeg"},
                )
            if not blob:
                raise MediaError(f"{name} returned an empty audio body")
            media_type = _audio_media_type(blob, ctype)
            if not media_type:
                raise MediaError(f"{name} returned a non-audio payload")
            _write_bytes(out_path, blob)
            return {
                "path": out_path,
                "bytes": len(blob),
                "media_type": media_type,
                "provider": name,
                "voice_id": voice_id or ("" if name == "fish_audio" else DEFAULT_ELEVENLABS_VOICE),
            }
        except MediaError as exc:
            errors.append(f"{name}: {exc}")
    if not attempted:
        raise MediaError("no audio provider configured: set FISH_AUDIO_API_KEY or ELEVENLABS_API_KEY")
    raise MediaError("audio synthesis failed: " + "; ".join(errors))


# ---- search ------------------------------------------------------------------
def web_search(query, max_results=5, provider="auto", secret_dir=None):
    """Tavily/Exa/Keenable web search with automatic fallback; returns normalised results."""
    q = str(query or "").strip()
    if not q:
        raise MediaError("query must not be empty")
    limit = max(1, int(max_results or 1))
    order = ["tavily", "exa", "keenable"] if provider == "auto" else [str(provider)]
    attempted, errors, empty = 0, [], False
    for name in order:
        if name not in ("tavily", "exa", "keenable"):
            raise MediaError(f"unknown search provider: {name}")
        conf = resolve(name, secret_dir)
        if not conf["api_key"]:
            errors.append(f"{name}: not configured")
            continue
        attempted += 1
        try:
            if name == "tavily":
                resp = _post_json(
                    conf["base_url"] + "/search",
                    {"query": q, "max_results": limit, "search_depth": "basic", "include_answer": False},
                    headers={"Authorization": "Bearer " + conf["api_key"]},
                )
                raw_results = resp.get("results") or []
                results = [
                    {
                        "title": str(r.get("title") or ""),
                        "url": str(r.get("url") or ""),
                        "snippet": str(r.get("content") or ""),
                        "score": r.get("score"),
                        "provider": "tavily",
                    }
                    for r in raw_results if isinstance(r, dict)
                ]
            elif name == "keenable":
                resp = _post_json(
                    conf["base_url"] + "/api/search",
                    {"query": q, "limit": limit},
                    headers={"Authorization": "Bearer " + conf["api_key"]},
                )
                raw_results = resp.get("results") or resp.get("data") or []
                results = [
                    {
                        "title": str(r.get("title") or ""),
                        "url": str(r.get("url") or ""),
                        "snippet": str(r.get("snippet") or r.get("content") or r.get("description") or ""),
                        "score": r.get("score"),
                        "provider": "keenable",
                    }
                    for r in raw_results if isinstance(r, dict)
                ]
            else:
                resp = _post_json(
                    conf["base_url"] + "/search",
                    {"query": q, "numResults": limit, "contents": {"text": {"maxCharacters": 700}}},
                    headers={"x-api-key": conf["api_key"]},
                )
                results = [
                    {
                        "title": str(r.get("title") or ""),
                        "url": str(r.get("url") or ""),
                        "snippet": str(r.get("text") or r.get("summary") or ""),
                        "score": r.get("score"),
                        "provider": "exa",
                    }
                    for r in (resp.get("results") or []) if isinstance(r, dict)
                ]
            results = [r for r in results if r["url"]]
            if results:
                return results[:limit]
            empty = True
        except MediaError as exc:
            errors.append(f"{name}: {exc}")
    if empty:
        return []
    if not attempted:
        raise MediaError("no search provider configured: set TAVILY_API_KEY or EXA_API_KEY")
    raise MediaError("search failed: " + "; ".join(errors))


# ---- scrape ------------------------------------------------------------------
def scrape_url(url, secret_dir=None):
    """Firecrawl markdown scrape with a stdlib HTML-cleaning fallback."""
    target = str(url or "").strip()
    if urlsplit(target).scheme not in ("http", "https"):
        raise MediaError("url must be an absolute http(s) URL")
    conf = resolve("firecrawl", secret_dir)
    if conf["api_key"]:
        try:
            resp = _post_json(
                conf["base_url"] + "/v1/scrape",
                {"url": target, "formats": ["markdown"]},
                headers={"Authorization": "Bearer " + conf["api_key"]},
            )
            data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
            markdown = str(data.get("markdown") or data.get("content") or "")
            if markdown:
                return {
                    "url": target,
                    "provider": "firecrawl",
                    "markdown": markdown,
                    "text": _strip_html(markdown),
                }
        except MediaError:
            pass
    html = _get_text(target, headers={"Accept": "text/html,application/xhtml+xml"})
    text = _strip_html(html)
    if not text:
        raise MediaError("page produced no readable text")
    return {"url": target, "provider": "stdlib", "markdown": "", "text": text}


# ---- media conversion --------------------------------------------------------
def transcode_video(input_path, out_path, audio_path=None, fps=30):
    """ffmpeg transcode to H.264/AAC; raises clearly when ffmpeg is unavailable."""
    if not _which("ffmpeg"):
        raise MediaError("ffmpeg not available: install ffmpeg or skip video steps")
    if not os.path.isfile(input_path):
        raise MediaError(f"input video not found: {input_path}")
    if audio_path and not os.path.isfile(audio_path):
        raise MediaError(f"audio track not found: {audio_path}")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", input_path]
    if audio_path:
        cmd += ["-i", audio_path, "-map", "0:v:0", "-map", "1:a:0", "-shortest", "-c:a", "aac"]
    cmd += ["-r", str(int(fps)), "-c:v", "libx264", "-pix_fmt", "yuv420p", out_path]
    started = time.time()
    _run(cmd)
    if not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
        raise MediaError("ffmpeg produced no output file")
    return {
        "path": out_path,
        "bytes": os.path.getsize(out_path),
        "fps": int(fps),
        "audio": audio_path or "",
        "elapsed_s": round(time.time() - started, 2),
        "cmd": cmd,
    }


def run_blender_script(script_path, out_dir, extra_args=None):
    """Headless Blender render/driver wrapper; raises clearly without the binary."""
    if not _which("blender"):
        raise MediaError("blender not available: install blender or skip 3D steps")
    if not os.path.isfile(script_path):
        raise MediaError(f"blender script not found: {script_path}")
    os.makedirs(out_dir, exist_ok=True)
    cmd = ["blender", "--background", "--python", script_path]
    if extra_args:
        cmd += ["--", *[str(a) for a in extra_args]]
    started = time.time()
    proc = _run(cmd, cwd=out_dir)
    return {
        "path": out_dir,
        "script": script_path,
        "elapsed_s": round(time.time() - started, 2),
        "stdout_tail": _tail(proc.stdout),
        "cmd": cmd,
    }
