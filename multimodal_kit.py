"""Unified multimodal resource toolkit (stdlib HTTP + optional CLI binaries).

Every credential comes from an environment variable or an explicit JSON secret
file inside ``secret_dir``.  Nothing in this module logs, returns or renders a
key: :func:`doctor` only exposes readiness booleans and non-secret metadata.
"""
from __future__ import annotations

import base64
import collections
import io
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen

import credentials

TIMEOUT = 150
VIDEO_TIMEOUT = 240
DEFAULT_SUBPROCESS_TIMEOUT = 1800
DEFAULT_ELEVENLABS_VOICE = "21m00Tcm4TlvDq8ikWAM"
UA = "lx-bounty-loop/3.0 (multimodal toolkit)"
LOCAL_TOOLS = ("ffmpeg", "blender", "node", "python3")
DEFAULT_GW_BASE = "http://127.0.0.1:8787"
POLL_INTERVAL = 3.0
MAX_POLL_ERRORS = 3
GATEWAY_IMAGE_MODELS = ("z-image-turbo", "flux-1-schnell")
AGNES_IMAGE_MODEL = "agnes-image-2.5-flash"
GATEWAY_TTS_MODELS = ("seed-tts-2.0", "tts-1")
AUDIO_PROVIDERS = ("local_voice", "fish_audio", "elevenlabs")
JOB_DONE = frozenset({"completed", "complete", "succeeded", "success", "done", "ready", "finished"})
JOB_FAILED = frozenset({"failed", "error", "cancelled", "canceled", "expired", "rejected"})

# name -> (kind, env key, env base url, default base url, secret file name)
PROVIDERS = {
    "mengmaai": ("image", "MENGMA_API_KEY", "MENGMA_BASE_URL", "https://mengmaai.pro", "mengmaai.json"),
    "agnes_ai": ("image", "AGNES_API_KEY", "AGNES_BASE_URL", "https://apihub.agnes-ai.com", "agnes_ai.json"),
    "fish_audio": ("audio", "FISH_AUDIO_API_KEY", "FISH_AUDIO_BASE_URL", "https://api.fish.audio", "fish_audio.json"),
    "elevenlabs": ("audio", "ELEVENLABS_API_KEY", "ELEVENLABS_BASE_URL", "https://api.elevenlabs.io", "elevenlabs.json"),
    "tavily": ("search", "TAVILY_API_KEY", "TAVILY_BASE_URL", "https://api.tavily.com", "tavily.json"),
    "exa": ("search", "EXA_API_KEY", "EXA_BASE_URL", "https://api.exa.ai", "exa.json"),
    "keenable": ("search", "KEENABLE_API_KEY", "KEENABLE_BASE_URL", "https://keenable.ai", "keenable.json"),
    "firecrawl": ("scrape", "FIRECRAWL_API_KEY", "FIRECRAWL_BASE_URL", "https://api.firecrawl.dev", "firecrawl.json"),
    "openhands": ("compute", "OPENHANDS_API_KEY", "OPENHANDS_BASE_URL", "https://app.all-hands.dev", "openhands.json"),
    "pirten": ("compute", "PIRTEN_API_KEY", "PIRTEN_BASE_URL", "https://api.pirten.com", "pirten.json"),
    "clawhunt": ("clawhunt", "CLAWHUNT_API_KEY", "CLAWHUNT_BASE_URL", "https://clawhunt.store", "clawhunt.json"),
    "sculta-3d": ("model3d", "LX_BOUNTY_3D_KEY", "LX_BOUNTY_GW_BASE", DEFAULT_GW_BASE, "sculta_3d.json"),
    "gateway_image": ("image", "LX_BOUNTY_MEDIA_KEY", "LX_BOUNTY_GW_BASE", DEFAULT_GW_BASE, "gateway_media.json"),
    "gateway_video": ("video_gen", "LX_BOUNTY_VIDEO_KEY", "LX_BOUNTY_GW_BASE", DEFAULT_GW_BASE, "gateway_media.json"),
    "local_voice": ("audio", "LX_BOUNTY_VOICE_KEY", "LX_BOUNTY_GW_BASE", DEFAULT_GW_BASE, "gateway_voice.json"),
}
PROVIDER_ALT_ENVS = {
    "sculta-3d": ("GATEWAY_3D_SECRET",),
    "gateway_image": ("LLM_API_KEY",),
    "gateway_video": ("LLM_API_KEY",),
}
# Environment variables that outrank the provider's secret file when its own key is unset.
PROVIDER_PREFERRED_ENVS = {
    "gateway_video": ("LX_BOUNTY_VIDEO_KEY", "LX_BOUNTY_MEDIA_KEY"),
}
PROVIDER_ALT_FILES = {
    "tavily": ("tavily_liangxi.json",),
}
KIND_ORDER = ("image", "audio", "search", "scrape", "compute", "clawhunt", "model3d", "video_gen")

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

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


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
    env_key = next((e for e in PROVIDER_PREFERRED_ENVS.get(name, ()) if (os.environ.get(e) or "").strip()), env_key)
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
    if not api_key:
        for alt_env in PROVIDER_ALT_ENVS.get(name, ()):
            api_key = credentials.load_api_key(alt_env)
            if api_key:
                key_src = credentials.key_source(alt_env)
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
    if (env_base == "LX_BOUNTY_GW_BASE" or name == "agnes_ai") and raw_base.endswith("/v1"):
        raw_base = raw_base[:-len("/v1")]
    return {
        "name": name,
        "kind": kind,
        "api_key": api_key,
        "base_url": raw_base,
        "key_source": key_src,
    }


# ---- HTTP helpers (single choke point for mocking) ---------------------------
def _request(method, url, payload=None, headers=None, timeout=TIMEOUT, body=None):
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
        raise MediaError(f"{method} {host} -> HTTP {exc.code} {detail}".strip(), exc.code) from exc
    except (URLError, TimeoutError, ConnectionError) as exc:
        reason = getattr(exc, "reason", exc)
        raise MediaError(f"{method} {urlsplit(url).netloc} unreachable: {reason}") from exc
    if status >= 400:
        raise MediaError(f"{method} {urlsplit(url).netloc} -> HTTP {status}", status)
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


def _get_json(url, headers=None, timeout=TIMEOUT):
    raw, _ = _request("GET", url, headers=headers, timeout=timeout)
    try:
        data = json.loads(raw.decode("utf-8", "replace") or "{}")
    except ValueError as exc:
        raise MediaError(f"non-JSON response from {urlsplit(url).netloc}") from exc
    return data if isinstance(data, dict) else {"items": data}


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
    ready["local_voice"] = providers["local_voice"]["ready"]
    return {
        "generated_at": int(time.time()),
        "providers": providers,
        "tools": tools,
        "ready": ready,
    }


# ---- gateway helpers ---------------------------------------------------------
def _bearer(conf):
    return {"Authorization": "Bearer " + conf["api_key"]}


def _download(conf, url):
    """Fetch a generated file; the key is only sent back to the provider's own origin."""
    target = urljoin(conf["base_url"] + "/", str(url))
    ours, theirs = urlsplit(conf["base_url"]), urlsplit(target)
    if theirs.scheme not in ("http", "https"):
        raise MediaError("provider returned a non-http download url")
    same_origin = (ours.scheme, ours.netloc) == (theirs.scheme, theirs.netloc)
    blob, _ = _get_bytes(target, headers=_bearer(conf) if same_origin else None)
    if not blob:
        raise MediaError(f"empty download from {theirs.netloc}")
    return blob


def _job_view(payload):
    """Flatten ``{"job": {...}}`` style envelopes around an asynchronous job."""
    view = dict(payload)
    for key in ("data", "job", "result", "asset"):
        if isinstance(payload.get(key), dict):
            view.update(payload[key])
    view["job_id"] = str(view.get("job_id") or payload.get("id") or view.get("id") or "")
    view["status"] = str(view.get("status") or view.get("state") or "").lower()
    return view


def _await_job(conf, jobs_path, view, poll_timeout):
    """Poll until the job settles. An absent status means the response was final."""
    deadline = time.monotonic() + float(poll_timeout)
    job_id, errors = view["job_id"], 0
    while True:
        if view["status"] in JOB_FAILED:
            raise MediaError(f"job {job_id} {view['status']}: {_tail(view.get('error') or view.get('message'))}")
        if view["status"] in JOB_DONE or not view["status"]:
            return view
        if not job_id:
            raise MediaError(f"gateway returned status {view['status']} without a job id")
        if time.monotonic() >= deadline:
            raise MediaError(f"job {job_id} still {view['status']} after {poll_timeout:g}s")
        time.sleep(POLL_INTERVAL)
        try:
            view = _job_view(_get_json(f"{conf['base_url']}{jobs_path}/{quote(job_id, safe='')}",
                                       headers=_bearer(conf)))
            view["job_id"] = view["job_id"] or job_id
            errors = 0
        except MediaError as exc:
            errors += 1
            if exc.status == 403 or errors >= MAX_POLL_ERRORS:
                raise


def _file_links(value, name=""):
    """``(name, url)`` pairs from the string, list and dict shapes a gateway may use."""
    if isinstance(value, str):
        return [(name, value)] if value.startswith(("http://", "https://", "/")) else []
    if isinstance(value, list):
        return [link for entry in value for link in _file_links(entry)]
    if isinstance(value, dict):
        url = value.get("url") or value.get("download_url")
        if isinstance(url, str):
            return _file_links(url, str(value.get("name") or value.get("filename") or name))
        return [link for key, entry in value.items() for link in _file_links(entry, str(key))]
    return []


def _safe_filename(name, url, index):
    from_url = os.path.basename(unquote(urlsplit(url).path))
    base = os.path.basename(str(name or "").replace("\\", "/"))
    if not os.path.splitext(base)[1]:
        base = from_url if os.path.splitext(from_url)[1] else base or from_url
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).lstrip(".")
    return base or f"asset_{index}"


# ---- 3d models ---------------------------------------------------------------
def generate_3d_model(prompt, out_dir=None, category=None, wait=True, poll_timeout=180, secret_dir=None):
    """Create a 3D asset through the local ``sculta-3d`` gateway."""
    text = str(prompt or "").strip()[:200].strip()
    if len(text) < 2:
        raise MediaError("3d prompt must be 2..200 characters")
    conf = resolve("sculta-3d", secret_dir)
    if not conf["api_key"]:
        raise MediaError("3d provider not configured: set LX_BOUNTY_3D_KEY or GATEWAY_3D_SECRET")
    payload = {"prompt": text, "wait": bool(wait)}
    if category:
        payload["category"] = str(category)
    view = _job_view(_post_json(conf["base_url"] + "/v1/3d/generations", payload, headers=_bearer(conf),
                                timeout=float(poll_timeout) + 15 if wait else TIMEOUT))
    if wait:
        view = _await_job(conf, "/v1/3d/jobs", view, poll_timeout)
    links = {}
    for key in ("download_urls", "files", "model_url", "preview_url"):
        for name, url in _file_links(view.get(key), key if key.endswith("_url") else ""):
            links.setdefault(urljoin(conf["base_url"] + "/", url), name)
    files = []
    if out_dir and links and (wait or view["status"] in JOB_DONE):
        used = set()
        for index, (url, name) in enumerate(links.items(), 1):
            filename = _safe_filename(name, url, index)
            if filename in used:
                filename = f"{index}_{filename}"
            used.add(filename)
            path, blob = os.path.join(out_dir, filename), _download(conf, url)
            _write_bytes(path, blob)
            files.append({"name": filename, "path": path, "bytes": len(blob)})
    if wait and not links:
        raise MediaError("3d gateway finished without any downloadable file")
    return {
        "job_id": view["job_id"],
        "status": view["status"] or "completed",
        "asset_id": str(view.get("asset_id") or ""),
        "files": files,
        "download_urls": list(links),
        "provider": "sculta-3d",
    }


def search_3d_assets(query="", category="", limit=10, secret_dir=None):
    """List existing assets on the local 3D gateway."""
    conf = resolve("sculta-3d", secret_dir)
    if not conf["api_key"]:
        raise MediaError("3d provider not configured: set LX_BOUNTY_3D_KEY or GATEWAY_3D_SECRET")
    params = {"q": str(query or "").strip(), "category": str(category or "").strip(),
              "limit": max(1, int(limit or 1))}
    resp = _get_json(conf["base_url"] + "/v1/3d/assets?" + urlencode({k: v for k, v in params.items() if v}),
                     headers=_bearer(conf))
    items = resp.get("assets") or resp.get("items") or resp.get("data") or []
    if isinstance(items, dict):
        items = items.get("assets") or items.get("items") or []
    return [
        {
            "asset_id": str(a.get("asset_id") or a.get("id") or ""),
            "title": str(a.get("title") or a.get("name") or a.get("prompt") or ""),
            "category": str(a.get("category") or ""),
            "download_urls": [urljoin(conf["base_url"] + "/", url)
                              for key in ("download_urls", "files", "model_url", "url")
                              for _, url in _file_links(a.get(key))],
        }
        for a in items if isinstance(a, dict)
    ][:params["limit"]]


# ---- video generation --------------------------------------------------------
def generate_video(prompt, out_path=None, model="wan2.2-ti2v-5b", image_url=None, poll_timeout=VIDEO_TIMEOUT,
                   secret_dir=None):
    """Text/image-to-video through the local gateway; saved only when ``out_path`` is set."""
    text = str(prompt or "").strip()
    if not text:
        raise MediaError("prompt must not be empty")
    conf = resolve("gateway_video", secret_dir)
    if not conf["api_key"]:
        raise MediaError("video provider not configured: set LX_BOUNTY_VIDEO_KEY, LX_BOUNTY_MEDIA_KEY or LLM_API_KEY")
    payload = {"model": model, "prompt": text}
    if image_url:
        payload["image_url"] = str(image_url)
    try:
        view = _job_view(_post_json(conf["base_url"] + "/v1/videos/generations", payload, headers=_bearer(conf),
                                    timeout=VIDEO_TIMEOUT))
        view = _await_job(conf, "/v1/videos/jobs", view, poll_timeout)
    except MediaError as exc:
        if exc.status != 403:
            raise
        raise MediaError(
            f"video permission denied (HTTP 403): the key from {conf['key_source']} may not use model {model}. "
            f"Grant it video access on the gateway or set LX_BOUNTY_VIDEO_KEY to a key that has it. Detail: {exc}",
            403) from exc
    links = [url for key in ("video_url", "url", "download_url", "video", "data", "output", "files", "download_urls")
             for _, url in _file_links(view.get(key))]
    if not links:
        raise MediaError("video gateway finished without a video url")
    result = {
        "job_id": view["job_id"], "status": view["status"] or "completed", "model": model,
        "provider": "gateway_video", "url": urljoin(conf["base_url"] + "/", links[0]),
        "path": "", "bytes": 0, "media_type": "",
    }
    if out_path:
        blob = _download(conf, links[0])
        media_type = "video/mp4" if blob[4:8] == b"ftyp" else \
            "video/webm" if blob.startswith(b"\x1aE\xdf\xa3") else ""
        if not media_type:
            raise MediaError("video payload failed magic-byte verification")
        _write_bytes(out_path, blob)
        result.update(path=out_path, bytes=len(blob), media_type=media_type)
    return result


# ---- image -------------------------------------------------------------------
def _image_from(conf, model, prompt, size):
    resp = _post_json(
        conf["base_url"] + "/v1/images/generations",
        {"model": model, "prompt": prompt, "size": size, "n": 1},
        headers=_bearer(conf),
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
        blob = _download(conf, first["url"])
    if not blob:
        raise MediaError("image provider returned neither b64_json nor url")
    media_type = _image_media_type(blob)
    if not media_type:
        raise MediaError("image payload failed magic-byte verification")
    return blob, media_type, str(first.get("revised_prompt") or "")


def _cutout_border_bg(im, tol=48, feather=42):
    """Border-connected flood-fill alpha cutout with anti-aliased fringe decontamination."""
    from PIL import Image

    rgba = im.convert("RGBA")
    w, h = rgba.size
    if w < 8 or h < 8:
        return rgba
    pix = rgba.load()
    samples = []
    for cx, cy in ((2, 2), (w - 3, 2), (2, h - 3), (w - 3, h - 3)):
        for dx in range(-2, 3):
            for dy in range(-2, 3):
                px = max(0, min(w - 1, cx + dx))
                py = max(0, min(h - 1, cy + dy))
                r, g, b, _ = pix[px, py]
                samples.append((r, g, b))
    br = sum(s[0] for s in samples) // len(samples)
    bg = sum(s[1] for s in samples) // len(samples)
    bb = sum(s[2] for s in samples) // len(samples)

    tol2 = tol * tol
    visited = bytearray(w * h)
    bg_mask = bytearray(w * h)
    q = collections.deque()

    def try_push(x, y):
        idx = y * w + x
        if visited[idx]:
            return
        r, g, b, _ = pix[x, y]
        d2 = (r - br) * (r - br) + (g - bg) * (g - bg) + (b - bb) * (b - bb)
        if d2 <= tol2:
            visited[idx] = 1
            bg_mask[idx] = 1
            q.append((x, y))

    for x in range(w):
        try_push(x, 0)
        try_push(x, h - 1)
    for y in range(h):
        try_push(0, y)
        try_push(w - 1, y)

    while q:
        x, y = q.popleft()
        if x > 0:
            try_push(x - 1, y)
        if x + 1 < w:
            try_push(x + 1, y)
        if y > 0:
            try_push(x, y - 1)
        if y + 1 < w:
            try_push(x, y + 1)

    for y in range(h):
        row_off = y * w
        for x in range(w):
            if bg_mask[row_off + x]:
                pix[x, y] = (0, 0, 0, 0)

    max_d = tol + feather
    edge_band = []
    for y in range(1, h - 1):
        row_off = y * w
        for x in range(1, w - 1):
            if bg_mask[row_off + x]:
                continue
            if (bg_mask[row_off + x - 1] or bg_mask[row_off + x + 1]
                    or bg_mask[row_off - w + x] or bg_mask[row_off + w + x]):
                edge_band.append((x, y))

    for x, y in edge_band:
        r, g, b, a = pix[x, y]
        dist = math.sqrt((r - br) * (r - br) + (g - bg) * (g - bg) + (b - bb) * (b - bb))
        if dist < max_d:
            frac = max(0.0, min(1.0, (dist - tol * 0.78) / max(1.0, max_d - tol * 0.78)))
            na = int(round(a * frac))
            if na <= 8:
                pix[x, y] = (0, 0, 0, 0)
            else:
                inv = max(0.28, frac)
                nr = max(0, min(255, int(round((r - br * (1.0 - frac)) / inv))))
                ng = max(0, min(255, int(round((g - bg * (1.0 - frac)) / inv))))
                nb = max(0, min(255, int(round((b - bb * (1.0 - frac)) / inv))))
                pix[x, y] = (nr, ng, nb, na)

    bbox = rgba.getbbox()
    if bbox:
        x0, y0, x1, y1 = bbox
        if (x1 - x0) >= 24 and (y1 - y0) >= 24:
            pad = 6
            crop = rgba.crop((x0, y0, x1, y1))
            canvas = Image.new("RGBA", (crop.width + pad * 2, crop.height + pad * 2), (0, 0, 0, 0))
            canvas.paste(crop, (pad, pad))
            rgba = canvas
    return rgba


def _parse_resize(spec):
    m = re.fullmatch(r"\s*(\d+)\s*[xX]\s*(\d+)\s*", str(spec or ""))
    if not m:
        raise MediaError(f"invalid resize spec {spec!r}: expected WxH like 512x512")
    w = max(16, min(4096, int(m.group(1))))
    h = max(16, min(4096, int(m.group(2))))
    return w, h


def postprocess_image(blob, out_path="", cutout=False, resize="", out_format=""):
    """Optional transparent sprite cutout, resize and WebP/PNG/JPEG transcoding."""
    ext = os.path.splitext(str(out_path or ""))[1].lower().lstrip(".")
    fmt = str(out_format or "").lower().strip()
    if not fmt and ext in ("png", "webp", "jpg", "jpeg"):
        fmt = "jpg" if ext == "jpeg" else ext
    if cutout and not fmt:
        fmt = "png"
    need_pil = bool(cutout or resize or (fmt in ("webp", "jpg", "png") and (cutout or resize or fmt == "webp")))
    if not need_pil:
        return blob, _image_media_type(blob)
    try:
        from PIL import Image
    except ImportError as exc:
        raise MediaError("Pillow (PIL) is required for --cutout / --resize / webp conversion") from exc

    im = Image.open(io.BytesIO(blob))
    if cutout:
        im = _cutout_border_bg(im)
    if resize:
        tw, th = _parse_resize(resize)
        if cutout:
            im.thumbnail((tw, th), Image.Resampling.LANCZOS)
        else:
            im = im.resize((tw, th), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    if fmt == "webp":
        save_im = im.convert("RGBA") if (cutout or im.mode in ("RGBA", "LA")) else im.convert("RGB")
        save_im.save(buf, format="WEBP", quality=86, method=4)
        return buf.getvalue(), "image/webp"
    if fmt == "jpg":
        im.convert("RGB").save(buf, format="JPEG", quality=88, optimize=True)
        return buf.getvalue(), "image/jpeg"
    save_im = im.convert("RGBA") if (cutout or im.mode in ("RGBA", "LA")) else im
    save_im.save(buf, format="PNG", optimize=True)
    return buf.getvalue(), "image/png"


def generate_image(prompt, out_path, model="gpt-image-2.6-flare", size="1024x1024", secret_dir=None,
                   cutout=False, resize="", out_format=""):
    """Generate one image: mengmaai, local gateway (Modal), then agnes_ai ($0 fallback)."""
    text = str(prompt or "").strip()
    if not text:
        raise MediaError("prompt must not be empty")
    gen_prompt = text
    if cutout and not re.search(r"white\s+background|solid\s+background|纯白背景|白底", gen_prompt, re.I):
        gen_prompt += ", single centered subject isolated on pure flat solid #FFFFFF white background, crisp clean edges, no cast shadow, no text"
    routes = [("gateway_image", m) for m in GATEWAY_IMAGE_MODELS] + [("agnes_ai", AGNES_IMAGE_MODEL)]
    if model in GATEWAY_IMAGE_MODELS:
        routes.sort(key=lambda r: r[1] != model)
    elif model == AGNES_IMAGE_MODEL:
        routes.sort(key=lambda r: r[0] != "agnes_ai")
    else:
        routes.insert(0, ("mengmaai", model))
    errors, attempted = [], False
    for provider, name in routes:
        conf = resolve(provider, secret_dir)
        if not conf["api_key"]:
            continue
        attempted = True
        try:
            blob, media_type, revised = _image_from(conf, name, gen_prompt, size)
        except MediaError as exc:
            errors.append(f"{provider}/{name}: {exc}")
            continue
        blob, media_type = postprocess_image(blob, out_path=out_path, cutout=cutout, resize=resize, out_format=out_format)
        _write_bytes(out_path, blob)
        return {
            "path": out_path,
            "bytes": len(blob),
            "media_type": media_type,
            "model": name,
            "provider": provider,
            "cutout": bool(cutout),
            "revised_prompt": revised,
        }
    if not attempted:
        raise MediaError("image provider not configured: set MENGMA_API_KEY, LX_BOUNTY_MEDIA_KEY, AGNES_API_KEY or --secret-dir")
    raise MediaError("image generation failed: " + "; ".join(errors))


# ---- audio -------------------------------------------------------------------
def _local_speech(conf, text, voice_id):
    errors = []
    for model in GATEWAY_TTS_MODELS:
        payload = {"model": model, "input": text, "response_format": "mp3"}
        voice = voice_id or ("alloy" if model == "tts-1" else "")
        if voice:
            payload["voice"] = voice
        try:
            blob, ctype = _post_bytes(conf["base_url"] + "/v1/audio/speech", payload, headers=_bearer(conf))
            if _audio_media_type(blob, ctype):
                return blob, ctype
            errors.append(f"{model}: non-audio payload")
        except MediaError as exc:
            errors.append(f"{model}: {exc}")
    raise MediaError("; ".join(errors))


def synthesize_audio(text, out_path, provider="auto", voice_id=None, secret_dir=None):
    """TTS via the local voice gateway, fish_audio, then elevenlabs."""
    body = str(text or "").strip()
    if not body:
        raise MediaError("text must not be empty")
    order = list(AUDIO_PROVIDERS) if provider == "auto" else [str(provider)]
    if provider == "auto" and voice_id:
        # Existing voice ids belong to the hosted providers.
        order = [*order[1:], order[0]]
    attempted, errors = 0, []
    for name in order:
        if name not in AUDIO_PROVIDERS:
            raise MediaError(f"unknown audio provider: {name}")
        conf = resolve(name, secret_dir)
        if not conf["api_key"]:
            errors.append(f"{name}: not configured")
            continue
        attempted += 1
        try:
            if name == "local_voice":
                blob, ctype = _local_speech(conf, body, voice_id)
            elif name == "fish_audio":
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
                "voice_id": voice_id or (DEFAULT_ELEVENLABS_VOICE if name == "elevenlabs" else ""),
            }
        except MediaError as exc:
            errors.append(f"{name}: {exc}")
    if not attempted:
        raise MediaError("no audio provider configured: set LX_BOUNTY_VOICE_KEY, FISH_AUDIO_API_KEY or ELEVENLABS_API_KEY")
    raise MediaError("audio synthesis failed: " + "; ".join(errors))


def transcribe_audio(audio_path, model="whisper-1", language=None, secret_dir=None):
    """Speech to text through the local voice gateway."""
    if not os.path.isfile(audio_path):
        raise MediaError(f"audio file not found: {audio_path}")
    conf = resolve("local_voice", secret_dir)
    if not conf["api_key"]:
        raise MediaError("voice provider not configured: set LX_BOUNTY_VOICE_KEY")
    with open(audio_path, "rb") as fh:
        blob = fh.read()
    boundary = uuid.uuid4().hex
    fields = {"model": model, "response_format": "json"}
    if language:
        fields["language"] = str(language)
    head = "".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'
                   for k, v in fields.items())
    filename = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(audio_path))
    head += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
             "Content-Type: application/octet-stream\r\n\r\n")
    raw, _ = _request("POST", conf["base_url"] + "/v1/audio/transcriptions",
                      headers={**_bearer(conf), "Content-Type": f"multipart/form-data; boundary={boundary}"},
                      body=head.encode("utf-8") + blob + f"\r\n--{boundary}--\r\n".encode("ascii"))
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        raise MediaError("voice gateway returned non-JSON") from exc
    text = data.get("text") if isinstance(data, dict) else None
    if not isinstance(text, str):
        raise MediaError("voice gateway returned no transcript")
    return {"text": text.strip(), "model": model, "provider": "local_voice", "path": audio_path}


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
