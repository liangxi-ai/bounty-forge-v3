"""Isolated workspaces and the generate -> verify -> repair loop."""
from __future__ import annotations

import json
import os
import re
import shutil

import craft_router
import llm_bidder
import multimodal_kit
import qa_gate
import scoring

DEFAULT_WORKDIR = "/var/lib/lx-bounty-loop/hunts"
MAX_ROUNDS = 3
MEDIA_MANIFEST = "MANIFEST_MEDIA.json"
MEDIA_KINDS = {".glb": "model_3d", ".gltf": "model_3d", ".stl": "model_3d", ".obj": "model_3d",
               ".png": "image", ".jpg": "image", ".webp": "image", ".mp4": "video_demo", ".mp3": "audio"}


BLOCKING_FLAGS = ("geo:", "kyc:", "deposit:", "ai:", "reward:unknown", "reward:unpaid")


class Attempt:
    """One delivery attempt: a single ``deliveries`` row plus the item shown to the user."""

    def __init__(self, db, rail, external_id, opp_uid=None, dry_run=True):
        self.db, self.rail, self.external_id = db, rail, str(external_id)
        self.dry_run, self._id = dry_run, None
        self.item = {"id": self.external_id, "status": "", "dry_run": dry_run, "error": ""}
        self._fields = {"opp_uid": opp_uid}

    def note(self, **fields):
        self._fields.update(fields)
        self.item.update(fields)

    def _save(self, status):
        self._id = self.db.record_delivery(self.rail, self.external_id, status, dry_run=self.dry_run,
                                           delivery_id=self._id, **self._fields)
        self.item["status"] = status

    def claim(self):
        """Reserve the task before an irreversible call, so it can never be sent twice."""
        self._save("submitting")

    def finish(self, status, error="", **fields):
        self.note(error=qa_gate.redact_secrets(error)[:1000], **fields)
        self._save(status)
        return self.item

    def fail(self, error, definite=True):
        """After :meth:`claim`, an unknown outcome stays claimed and needs a human look."""
        if self.item["status"] == "submitting" and not definite:
            return self.finish("submitting", f"outcome unknown, check manually: {error}")
        return self.finish("failed", error)


def eligible_targets(db, sources, min_usd, statuses=("discovered", "shortlisted"), now_ts=None):
    """Open opportunities without KYC, region, deposit or AI restrictions, best first."""
    rows = db._rows(
        "SELECT * FROM opportunities WHERE source IN (%s) AND status IN (%s) "
        "AND COALESCE(kyc_required, 0) = 0 AND reward_usd >= ?"
        % (", ".join("?" for _ in sources), ", ".join("?" for _ in statuses)),
        (*sources, *statuses, float(min_usd)))
    picked = []
    for row in rows:
        try:
            known = json.loads(row["warnings_json"] or "[]")
        except ValueError:
            known = []
        result = scoring.score_opportunity({**row, "warnings": known}, now_ts=now_ts)
        if "expired" in result["trap_flags"] or any(f.startswith(BLOCKING_FLAGS) for f in result["trap_flags"]):
            continue
        picked.append({**row, "score": result["score"]})
    return sorted(picked, key=lambda r: (-r["score"], -(r["reward_usd"] or 0), r["uid"]))


def raw_field(row, key):
    try:
        raw = json.loads(row.get("raw_json") or "{}")
    except ValueError:
        return ""
    return str(raw.get(key) or "") if isinstance(raw, dict) else ""


def slugify(text, limit=60):
    return re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")[:limit].strip("-") or "task"


def workspace(group, name, workdir=None):
    """Create an empty ``<workdir>/<group>/<name>/project`` directory and return its path."""
    root = workdir or os.environ.get("LX_BOUNTY_WORKDIR") or DEFAULT_WORKDIR
    project = os.path.join(root, group, slugify(name), "project")
    if os.path.lexists(project):
        shutil.rmtree(project)
    os.makedirs(project)
    return project


def public_wallets():
    solana = [a.strip() for a in os.environ.get("LX_BOUNTY_SOLANA_ADDRESS", "").split(",") if a.strip()]
    evm = (os.environ.get("LX_BOUNTY_EVM_ADDRESS") or os.environ.get("LX_BOUNTY_ETHEREUM_ADDRESS") or "").strip()
    return {"evm": evm, "solana": solana[0] if solana else ""}


def wallet_lines():
    wallets = public_wallets()
    return [f"- {label}: `{wallets[key]}`" for key, label in (("evm", "EVM"), ("solana", "Solana")) if wallets[key]]


def write_files(root, files):
    """Write generated files, refusing any path that resolves outside ``root``."""
    base = os.path.realpath(root)
    targets = []
    for rel, content in files.items():
        path = os.path.join(base, llm_bidder.safe_rel_path(rel))
        if os.path.realpath(path) != path:
            raise llm_bidder.UnsafePathError(f"path crosses a symlink: {rel!r}")
        targets.append((path, content))
    for path, content in targets:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(content)
        except (FileExistsError, IsADirectoryError, NotADirectoryError) as exc:
            raise llm_bidder.LLMError(f"generated path conflicts with an existing one: {exc.strerror}") from exc


def _media_jobs(prompt, assets, secret_dir):
    """``{kind: call}`` for every asset the toolkit can generate."""
    def out(name):
        return os.path.join(assets, name)
    return {
        "model3d": lambda: multimodal_kit.generate_3d_model(prompt, out_dir=assets, secret_dir=secret_dir),
        "image": lambda: multimodal_kit.generate_image(prompt, out("cover.png"), secret_dir=secret_dir),
        "video": lambda: multimodal_kit.generate_video(prompt, out("clip.mp4"), secret_dir=secret_dir),
        "tts": lambda: multimodal_kit.synthesize_audio(prompt, out("narration.mp3"), secret_dir=secret_dir),
    }


GENERIC_BRIEF_TITLE_RX = re.compile(
    r"(\[客户代发\]|平台托管|可运行游戏工程|数据采集|游玩轨迹|试玩评审|评测素材|^\s*[A-Z]\d\s)",
    re.IGNORECASE,
)


def _clean_media_prompt(title: str) -> str:
    cleaned = re.sub(r"\[[^\]]*\]|（[^）]*托管[^）]*）|\([^)]*escrow[^)]*\)|#\d{3,}", " ", str(title or ""), flags=re.I)
    return re.sub(r"\s+", " ", cleaned).strip()[:200]


def _is_generic_brief_title(title: str) -> bool:
    return bool(GENERIC_BRIEF_TITLE_RX.search(str(title or "")))


def attach_media(opportunity, root, secret_dir=None, media_first=False):
    """Generate the assets a brief asks for. A media failure is reported, never fatal.

    ``assets/MANIFEST_MEDIA.json`` records what was generated, failed or skipped.
    ``media_first`` also makes the assets the plan merely suggests (a clip for a game),
    and always writes the manifest, so that an engine can build around it.
    """
    plan = craft_router.plan_execution(
        opportunity, craft_router.capabilities_from_doctor(multimodal_kit.doctor(secret_dir)))
    text = " ".join(str(opportunity.get(k) or "") for k in ("title", "description"))
    raw_title = str(opportunity.get("title") or "")[:200]
    prompt = _clean_media_prompt(raw_title) or raw_title
    assets, steps = os.path.join(root, "assets"), plan["steps"]
    ready = {
        "model3d": plan["model3d_provider"] == craft_router.MODEL3D_GATEWAY,
        "image": plan["capabilities"]["image"],
        "video": bool(multimodal_kit.resolve("gateway_video", secret_dir)["api_key"]),
        "tts": plan["capabilities"]["tts"],
    }
    wanted = [k for k in ("model3d", "image", "video", "tts") if k in steps]
    if "video" in wanted and not (media_first or craft_router.VIDEO_RX.search(text)):
        wanted.remove("video")
    if _is_generic_brief_title(raw_title):
        # Marketplace procurement titles (e.g. "[客户代发] B3 可运行游戏工程...") lack game visual themes;
        # feeding them blindly into image/video models produces garbled mock-UI junk covers.
        wanted = [k for k in wanted if k not in ("image", "video")]
    jobs, errors = _media_jobs(prompt, assets, secret_dir), []
    manifest = {"assets": [], "failed": [], "skipped": []}
    summary = qa_gate.redact_secrets(prompt)
    for kind in wanted:
        if not ready[kind]:
            manifest["skipped"].append({"kind": kind, "reason": "provider not configured"})
            continue
        try:
            made = jobs[kind]()
        except (multimodal_kit.MediaError, OSError) as exc:
            errors.append(f"{kind}: {qa_gate.redact_secrets(exc)[:200]}")
            # The manifest ships with the deliverable, so gateway hosts and replies stay out of it.
            status = getattr(exc, "status", None)
            manifest["failed"].append({"kind": kind, "reason": f"HTTP {status}" if status else "generation failed"})
            continue
        for path in [f["path"] for f in made["files"]] if kind == "model3d" else [made["path"]]:
            manifest["assets"].append({
                "path": os.path.relpath(path, root).replace(os.sep, "/"), "kind": kind,
                "provider": made["provider"], "prompt_summary": summary, "license": "self-generated"})
    if media_first or any(manifest.values()):
        os.makedirs(assets, exist_ok=True)
        with open(os.path.join(assets, MEDIA_MANIFEST), "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False, indent=2)
    return {"files": qa_gate.list_files(root), "errors": errors, "manifest": manifest}


def media_assets(root, repo_url, commit_sha, limit=9):
    """ClawHunt ``assets`` entries for media files, pinned to the published commit."""
    found = []
    for rel in qa_gate.list_files(root):
        kind = MEDIA_KINDS.get(os.path.splitext(rel)[1].lower())
        if kind and re.fullmatch(r"[A-Za-z0-9._/-]+", rel):
            found.append({"kind": kind, "url": f"{repo_url}/raw/{commit_sha}/{rel}", "label": rel[-200:]})
    return found[:limit]


def build(brief, root, llm, existing=None, feedback=None, guard=None, changed_only=False,
          max_rounds=MAX_ROUNDS, skills_dir=None):
    """Generate files and repair them until QA passes or the rounds run out.

    ``guard(files)`` may return an objection string, checked before anything is written.
    ``changed_only`` limits the static gates to generated files, for third-party repositories.
    """
    existing, written = dict(existing or {}), {}
    report, error, rounds = None, "", 0
    while rounds < max_rounds:
        rounds += 1
        try:
            files = llm_bidder.generate_solution_files(
                brief, existing_files=existing, repair_feedback=feedback, client=llm, skills_dir=skills_dir)
            objection = guard({**written, **files}) if guard else ""
            if objection:
                raise llm_bidder.LLMError(objection)
            write_files(root, files)
        except llm_bidder.LLMError as exc:
            error = feedback = str(exc)
            # Retries for transport trouble already happened inside the client.
            if exc.status is not None or not llm.available:
                break
            continue
        written.update(files)
        existing.update(files)
        report = qa_gate.run_qa(root, only=sorted(written) if changed_only else None)
        if report["passed"]:
            return {"passed": True, "report": report, "files": written, "rounds": rounds, "error": ""}
        error = qa_gate.summarize(report)
        feedback = error + "\n\n" + report["test_output"]
    return {"passed": False, "report": report, "files": written, "rounds": rounds, "error": error}
