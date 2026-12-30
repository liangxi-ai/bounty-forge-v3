"""Offline orchestration and staging helpers for web_queue browser submissions."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

import qa_gate

DEFAULT_UPLOAD_DIR = os.environ.get("LX_WEB_UPLOAD_DIR", "/var/lib/lx-web-uploads")
MAX_UPLOAD_BYTES = 500 * 1024 * 1024
SCRIPT_PATH = Path(__file__).with_name("web_submit_cdp.mjs")

# Phrase-oriented patterns intentionally avoid positive AI references like
# "AI-assisted and non-AI entries are welcome" and "use AI tools".
_AI_BAN_PATTERNS = tuple(re.compile(p, re.I) for p in (
    r"\bno\s+generative\s+AI\b",
    r"\bdon['’]t\s+use\s+(?:generative\s+)?AI\b",
    r"\bdo\s+not\s+use\s+(?:generative\s+)?AI\b",
    r"\bentirely\s+human-created\b",
    r"\bAI(?:-generated)?\s+(?:art|content|submissions?)\s+(?:is|are)\s+not\s+(?:allowed|permitted)\b",
    r"\bno\s+AI(?:-generated)?\s+(?:art|code|assets|entries)\b",
    r"\bforbids?\s+(?:generative\s+)?AI\b",
    r"\bAI-generated\s+content\s+is\s+not\s+permitted\b",
))


def check_ai_policy_text(text: str) -> str:
    """Return the first deterministic AI prohibition match, otherwise ``""``."""
    body = str(text or "")
    for pattern in _AI_BAN_PATTERNS:
        match = pattern.search(body)
        if match:
            return match.group(0)
    return ""


def _safe_slug(slug: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", str(slug or "")).strip(".-_")[:100]
    return safe or "submission"


def stage_upload_zip(zip_path: str, slug: str, upload_dir: str = DEFAULT_UPLOAD_DIR) -> str:
    """Validate and copy a submission archive into a safe, mode-0644 staging path."""
    source = Path(zip_path)
    if not source.is_file():
        raise FileNotFoundError("submission zip does not exist")
    if source.stat().st_size > MAX_UPLOAD_BYTES:
        raise ValueError("submission zip exceeds 500 MiB")
    with zipfile.ZipFile(source, "r") as archive:
        for info in archive.infolist():
            name = info.filename.replace("\\", "/")
            parts = name.split("/")
            if name.startswith("/") or re.match(r"^[A-Za-z]:", name) or ".." in parts:
                raise ValueError("submission zip contains a path traversal entry")
    dest_dir = Path(upload_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{_safe_slug(slug)}-submission.zip"
    shutil.copyfile(source, dest)
    os.chmod(dest, 0o644)
    return str(dest)


def cleanup_staged_zip(path: str) -> None:
    """Remove a staged zip if it exists; never remove a directory."""
    if not path:
        return
    try:
        p = Path(path)
        if p.is_file() or p.is_symlink():
            p.unlink()
    except FileNotFoundError:
        pass


def find_ready_manifests(db, limit: int = 10) -> list[dict]:
    """Return web_queue pending-review rows whose workspace has a live manifest."""
    rows = db.list_pending_reviews("web_queue", limit=max(0, int(limit)))
    ready: list[dict] = []
    for row in rows:
        uid = row.get("opp_uid") or row.get("external_id")
        opportunity = db.get_opportunity(uid) if uid else None
        if not opportunity:
            continue
        workspace = opportunity.get("workspace_dir") or ""
        manifest_path = Path(workspace) / "READY_TO_SUBMIT.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        ready.append({**opportunity, "manifest": manifest, "manifest_path": str(manifest_path),
                      "delivery": row})
    return ready


def _clean_node_env() -> dict[str, str]:
    """Keep only non-secret runtime variables explicitly needed by Node."""
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG") if k in os.environ}
    if os.environ.get("LX_BROWSER_CDP_URL"):
        env["LX_BROWSER_CDP_URL"] = os.environ["LX_BROWSER_CDP_URL"]
    return env


def _run_node(manifest_path: str, action: str, *, zip_path: str = "", confirm: bool = False,
              cdp_url: str | None = None, runner=None) -> dict:
    cmd = ["node", str(SCRIPT_PATH), "--action", action, "--manifest", manifest_path]
    if zip_path:
        cmd.extend(("--zip", zip_path))
    if cdp_url:
        cmd.extend(("--cdp-url", str(cdp_url)))
    if confirm:
        cmd.append("--confirm")
    run = runner or subprocess.run
    result = run(cmd, capture_output=True, text=True, env=_clean_node_env(), check=False)
    if isinstance(result, dict):
        return result
    if result.returncode != 0:
        raise RuntimeError(f"web submit runner exited {result.returncode}: {qa_gate.redact_secrets(result.stderr or '')}")
    try:
        payload = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("web submit runner returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("web submit runner returned non-object JSON")
    return payload


def submit_web_queue(db, max_tasks: int = 3, confirm: bool = False, notify_fn=None,
                     cdp_url: str | None = None, upload_dir: str | None = None,
                     runner=None, now_ts: int | None = None) -> dict:
    """Process eligible live manifests, dry-running unless ``confirm=True``."""
    now = int(time.time() if now_ts is None else now_ts)
    out: dict[str, Any] = {"rail": "web_queue", "dry_run": not confirm,
                           "attempted": [], "skipped": []}
    for item in find_ready_manifests(db, limit=max(0, int(max_tasks)) * 4):
        if len(out["attempted"]) >= max(0, int(max_tasks)):
            break
        uid = item["uid"]
        if db.has_delivery("web_submit", uid):
            out["skipped"].append({"id": uid, "reason": "already_submitted"})
            continue
        cooldown_key = f"web_submit_cooldown:{uid}"
        try:
            until = int(db.get_meta(cooldown_key) or 0)
        except (TypeError, ValueError):
            until = 0
        if until > now:
            out["skipped"].append({"id": uid, "reason": "cooldown", "until": until})
            continue

        manifest_path = item["manifest_path"]
        manifest = item["manifest"]
        staged = ""
        try:
            if manifest.get("platform") == "itch_jam" and manifest.get("zip_path"):
                staged = stage_upload_zip(manifest["zip_path"], uid,
                                          upload_dir or DEFAULT_UPLOAD_DIR)
            action = "check-devpost" if manifest.get("platform") == "devpost" else "submit-itch"
            payload = _run_node(manifest_path, action, zip_path=staged, confirm=confirm,
                                cdp_url=cdp_url, runner=runner)
        except Exception as exc:
            clean_error = qa_gate.redact_secrets(str(exc))
            out["attempted"].append({"id": uid, "status": "failed", "error": clean_error})
            # Staging errors / runner failures are recorded as safe failed attempts.
            try:
                db.record_delivery("web_submit", uid, "failed", dry_run=not confirm,
                                   opp_uid=uid, error=clean_error)
            except Exception:
                pass
            continue
        finally:
            cleanup_staged_zip(staged)

        status = str(payload.get("status") or "failed")
        reason = str(payload.get("reason") or "")
        clean_reason = qa_gate.redact_secrets(reason)
        entry = {"id": uid, "status": status}
        if clean_reason:
            entry["reason"] = clean_reason
        if payload.get("game_url"):
            entry["game_url"] = payload["game_url"]
        if payload.get("submission_url"):
            entry["submission_url"] = payload["submission_url"]
        out["attempted"].append(entry)

        if not confirm:
            continue
        if status == "submitted":
            db.record_delivery("web_submit", uid, "submitted", dry_run=False, opp_uid=uid,
                               submission_url=payload.get("submission_url") or payload.get("game_url"),
                               error="")
            db.set_status(uid, "submitted", "Web submission completed", now_ts=now)
            if notify_fn:
                notify_fn(qa_gate.redact_secrets(
                    f"Web submission completed: {item.get('title', uid)} — {payload.get('submission_url') or payload.get('game_url', '')}"))
        elif status == "skipped" and reason in {"jam_bans_ai", "jam_closed"}:
            db.set_status(uid, "skipped", clean_reason, now_ts=now)
        elif status == "deferred":
            db.set_meta(cooldown_key, now + 6 * 3600)
        elif status == "needs_human":
            db.set_meta(cooldown_key, now + 24 * 3600)
            if notify_fn:
                notify_fn(qa_gate.redact_secrets(
                    f"Web submission needs human attention: {item.get('title', uid)} — {clean_reason}"))
        elif status == "failed":
            try:
                db.record_delivery("web_submit", uid, "failed", dry_run=not confirm,
                                   opp_uid=uid, error=qa_gate.redact_secrets(str(payload.get("error") or reason)))
            except Exception:
                pass
    return out


def web_submit_status(db) -> dict:
    """Summarize live deliveries, pending manifests and active cooldowns."""
    deliveries = db.list_deliveries("web_submit", limit=500)
    now = int(time.time())
    return {
        "rail": "web_submit",
        "submitted": sum(1 for d in deliveries if d.get("status") == "submitted" and not d.get("dry_run")),
        "needs_human": sum(1 for d in deliveries if d.get("status") == "submitting"),
        "ready": len(find_ready_manifests(db, limit=500)),
        "cooldowns": sum(1 for d in find_ready_manifests(db, limit=500)
                         if int(db.get_meta(f"web_submit_cooldown:{d['uid']}") or 0) > now),
    }
