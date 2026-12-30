"""One fault-isolated run over every rail, plus the hand-over queue for web-only platforms.

Dry run unless ``confirm=True``. Web platforms have no submission API, so the queue ends in a
``READY_TO_SUBMIT.json`` manifest that a browser agent fills in; it must stop at payment, 2FA,
CAPTCHA and identity checks.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import tempfile
import time
import zipfile
from urllib.parse import urlsplit

import chain_audit
import delivery_engine
import llm_bidder
import makefun_grinder
import mogong_runner
import publisher
import qa_gate
import web_submitter
import workshop

RAILS = ("makefun", "audit", "clawhunt", "github", "devto", "web_queue", "web_submit")
DAILY_CAPS = {"makefun": 3, "audit": 4, "clawhunt": 4, "github": 2, "devto": 1, "web_queue": 5, "web_submit": 5}
COOLDOWN_SECONDS = {"makefun": 3600, "audit": 6 * 3600, "clawhunt": 0, "github": 3600, "devto": 6 * 3600,
                    "web_queue": 0, "web_submit": 0}
WEB_HOSTS = {"itch_jam": "itch.io", "superteam_bounty": "superteam.fun", "devpost": "devpost.com"}
MANIFEST = "READY_TO_SUBMIT.json"
# A different name, so that nothing polling for manifests can act on a rehearsal.
PREVIEW = "READY_TO_SUBMIT.dryrun.json"
ZIP_NAME = "submission.zip"
PACKET = "SUBMISSION_PACKET.md"
STOP_ON = ("payment", "two_factor", "captcha", "identity_check", "account_creation", "wallet_signature")
WEB_ROOTS = ("", "dist", "build", "public", "web")
TEST_DIRS = frozenset({"test", "tests", "__tests__"})
TEST_FILES = ("*.test.*", "*.spec.*", "test_*.py", "*_test.py")
# itch.io's limits for a game played in the browser.
MAX_ZIP_FILES = 1000
MAX_ZIP_BYTES = 500 * 1024 * 1024
ADDRESS_RX = {"evm": re.compile(r"0x[0-9a-fA-F]{40}"), "solana": re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")}
AI_NOTE = "Built by an AI agent (lx-bounty-loop) on behalf of its operator."


# ---- web queue -----------------------------------------------------------------
def _public_wallets():
    """Configured addresses that really look like addresses, so a misplaced key is never published."""
    return {k: v for k, v in workshop.public_wallets().items() if ADDRESS_RX[k].fullmatch(v)}


def _describe(project, fallback):
    """``(title, summary)`` from the README's first heading and first plain paragraph."""
    name = next(n for n in sorted(os.listdir(project)) if n.lower().startswith("readme"))
    with open(os.path.join(project, name), encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    heading = re.search(r"^#\s+(.+)$", text, re.M)
    blocks = (re.sub(r"\s+", " ", b).strip() for b in re.split(r"\n\s*\n", re.sub(r"```[\s\S]*?```", "", text)))
    summary = next((b for b in blocks if b and b[0] not in "#![<|-*>"), "")
    return (heading.group(1).strip() if heading else fallback)[:120], f"{summary[:500]} {AI_NOTE}".strip()


def build_zip(project, dest):
    """Deterministic archive with ``index.html`` at its root; returns the archived names."""
    base = next((b for b in WEB_ROOTS if os.path.isfile(os.path.join(project, b, "index.html"))), None)
    if base is None:
        raise ValueError("no index.html to play in a browser")
    root = os.path.join(project, base) if base else project
    names = [n for n in qa_gate.list_files(root) if n != PACKET and not TEST_DIRS & set(n.split("/")[:-1])
             and not any(fnmatch.fnmatch(os.path.basename(n), p) for p in TEST_FILES)]
    if any(os.path.islink(os.path.join(root, n)) for n in names):
        raise ValueError("the project contains a symlink")
    if len(names) > MAX_ZIP_FILES or sum(os.path.getsize(os.path.join(root, n)) for n in names) > MAX_ZIP_BYTES:
        raise ValueError("the game exceeds itch.io's archive limits")
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in names:
            info = zipfile.ZipInfo(name)
            info.compress_type, info.external_attr = zipfile.ZIP_DEFLATED, 0o644 << 16
            with open(os.path.join(root, name), "rb") as fh:
                archive.writestr(info, fh.read())
    return names


def _publish(github, project, row, title):
    """Public repository of the entry, without the internal submission packet."""
    with tempfile.TemporaryDirectory(prefix="web-queue-") as scratch:
        copy = os.path.join(scratch, "project")
        shutil.copytree(project, copy, symlinks=True,
                        ignore=shutil.ignore_patterns(".git", "__pycache__", "node_modules", PACKET))
        return github.publish_repo(copy, f"{workshop.slugify(row['uid'], 80)}-entry",
                                   f"{title} ({row['uid']})"[:300], f"Entry for {row['title']}"[:100])


def _human_reason(row, wallets, repo_url, confirm):
    reasons = []
    if row["source"] == "itch_jam":
        reasons.append("confirm the jam's AI disclosure rules and how its prize is paid")
    elif not repo_url:
        reasons.append("no public repository yet" + ("" if confirm else " (published with --confirm)"))
    if row["source"] == "devpost":
        reasons.append("Devpost needs a demo video and acceptance of the event's rules")
    if row["source"] == "superteam_bounty" and not wallets.get("solana"):
        reasons.append("no valid public Solana address is configured")
    return "; ".join(reasons)


def _queue_one(attempt, row, github, confirm, now):
    out_dir = row["workspace_dir"] or ""
    project = os.path.join(out_dir, "project")
    attempt.item["workspace"] = out_dir
    if not out_dir or not os.path.isdir(project):
        return attempt.finish("failed", "the packaged project is missing")
    live = os.path.join(out_dir, MANIFEST)
    # A manifest left from an earlier run must not outlive a failed check.
    for stale in (live, os.path.join(out_dir, PREVIEW), os.path.join(out_dir, ZIP_NAME)):
        if os.path.exists(stale):
            os.unlink(stale)
    host = (urlsplit(row["url"] or "").hostname or "").lower()
    wanted = WEB_HOSTS[row["source"]]
    if qa_gate._url_error(row["url"], "target_url") or not (host == wanted or host.endswith("." + wanted)):
        return attempt.finish("failed", f"target URL is not on {wanted}")
    report = qa_gate.run_qa(project)
    if not report["passed"]:
        return attempt.finish("qa_failed", qa_gate.summarize(report), qa_passed=False)
    title, summary = _describe(project, row["title"])
    zip_path, repo = "", {"repo_url": "", "commit_sha": ""}
    if row["source"] == "itch_jam":
        zip_path = os.path.join(out_dir, ZIP_NAME)
        try:
            build_zip(project, zip_path)
        except ValueError as exc:
            return attempt.finish("qa_failed", exc, qa_passed=False)
    elif confirm and github.authenticated:
        repo = _publish(github, project, row, title)
    wallets = _public_wallets()
    manifest = {
        "schema": "lx-bounty-loop/ready-to-submit/v1", "opportunity": row["uid"], "platform": row["source"],
        "target_url": row["url"], "title": title, "summary": summary, "zip_path": zip_path,
        "repo_url": repo["repo_url"], "commit_sha": repo["commit_sha"], "wallets": wallets,
        "requires_human_reason": _human_reason(row, wallets, repo["repo_url"], confirm), "stop_on": list(STOP_ON),
        "deadline_ts": row["deadline_ts"], "created_at": now, "dry_run": not confirm,
    }
    text = json.dumps(manifest, ensure_ascii=False, indent=2)
    if qa_gate.scan_text(text):
        return attempt.finish("qa_failed", "manifest contains a secret", qa_passed=False)
    path = live if confirm else os.path.join(out_dir, PREVIEW)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    attempt.item["manifest"] = path
    return attempt.finish("pending_review" if confirm else "drafted", qa_passed=True,
                          repo_url=repo["repo_url"] or None, commit_sha=repo["commit_sha"] or None)


def run_web_queue(db, max_tasks=2, min_usd=50.0, confirm=False, notify_fn=None, github=None, now_ts=None):
    """Turn packaged entries into manifests; nothing is submitted from here."""
    result = {"rail": "web_queue", "dry_run": not confirm, "attempted": [], "skipped": []}
    github = github or publisher.GitHubPublisher()
    now = int(time.time() if now_ts is None else now_ts)
    for row in workshop.eligible_targets(db, tuple(WEB_HOSTS), min_usd, ("qa_passed",), now_ts=now):
        if len(result["attempted"]) >= max(0, int(max_tasks)):
            break
        uid = row["uid"]
        if str(row["agent_access"] or "").upper() == "HUMAN_ONLY":
            result["skipped"].append({"id": uid, "reason": "the listing accepts human entries only"})
            continue
        if db.has_pending_review("web_queue", uid) and os.path.isfile(
                os.path.join(row["workspace_dir"] or "", MANIFEST)):
            result["skipped"].append({"id": uid, "reason": "manifest is already waiting"})
            continue
        attempt = workshop.Attempt(db, "web_queue", uid, uid, dry_run=not confirm)
        try:
            item = _queue_one(attempt, row, github, confirm, now)
        except (publisher.PublishError, OSError) as exc:
            item = attempt.fail(exc)
        result["attempted"].append(item)
        if notify_fn and item["status"] == "pending_review":
            notify_fn(f"网页投稿清单已就绪：{row['title'][:60]}\n{item['manifest']}")
    return result


# ---- limits ----------------------------------------------------------------------
def used_today(db, rail, now):
    """Confirmed work on ``rail`` in the last 24 hours."""
    if rail == "audit":
        return sum(not a["dry_run"] and a["created_at"] > now - 86400 for a in db.list_audits(limit=500))
    if rail == "web_queue":
        return sum(not d["dry_run"] and d["status"] == "pending_review" and d["created_at"] > now - 86400
                   for d in db.list_deliveries(rail, limit=500))
    return db.count_daily_submissions(rail, now_ts=now)


def _allowance(db, rail, max_tasks, confirm, caps, cooldowns, now):
    """``(tasks, reason)``: how much a rail may do now. Only confirmed runs are limited."""
    if not confirm:
        return max_tasks, ""
    wait = int(db.get_meta(f"dispatch_last:{rail}") or 0) + cooldowns[rail] - now
    if wait > 0:
        return 0, f"cooling down for {wait // 60 + 1} more minutes"
    left = caps[rail] - used_today(db, rail, now)
    return (min(max_tasks, left), "") if left > 0 else (0, "daily cap reached")


# ---- orchestration -----------------------------------------------------------------
def _jobs(db, confirm, notify_fn, workdir, secret_dir, engine, remote_host, min_usd, final_review, review_fn, clients,
          allow_deposit=False):
    """``{rail: call(max_tasks)}``. Clients are created lazily, so one bad setting stops one rail."""
    def github():
        return clients.get("github") or publisher.GitHubPublisher()

    def shared():
        return {"confirm": confirm, "notify_fn": notify_fn, "workdir": workdir, "secret_dir": secret_dir,
                "engine": engine, "github": github(),
                "llm": clients.get("llm") or llm_bidder.LLMClient(secret_dir=secret_dir)}

    return {
        "makefun": lambda n: makefun_grinder.run_grind(
            db, max_tasks=n, confirm=confirm, notify_fn=notify_fn, client=clients.get("makefun"), github=github(),
            solver=clients.get("solver"), workdir=workdir, secret_dir=secret_dir),
        "audit": lambda n: chain_audit.run_audit(
            db, max_targets=n, confirm=confirm, notify_fn=notify_fn, llm=clients.get("llm"), github=github(),
            workdir=workdir, secret_dir=secret_dir, remote_host=remote_host, runner=clients.get("sandbox"),
            allow_deposit=allow_deposit),
        "clawhunt": lambda n: delivery_engine.fulfill_clawhunt_orders(
            db, client=clients.get("clawhunt"), max_orders=n, final_review=final_review, review_fn=review_fn,
            **shared()),
        "github": lambda n: delivery_engine.run_github_bounty_autopilot(db, max_tasks=n, min_usd=min_usd, **shared()),
        "devto": lambda n: delivery_engine.run_packager_autopilot(
            db, rails=("devto",), max_tasks=n, min_usd=min_usd, **shared()),
        "web_queue": lambda n: run_web_queue(
            db, max_tasks=n, min_usd=min_usd, confirm=confirm, notify_fn=notify_fn, github=github()),
        "web_submit": lambda n: web_submitter.submit_web_queue(
            db, max_tasks=n, confirm=confirm, notify_fn=notify_fn, cdp_url=clients.get("cdp_url"),
            runner=clients.get("web_runner")),
    }


def run_dispatch(db, rails=RAILS, max_tasks=1, confirm=False, notify_fn=None, workdir=None, secret_dir=None,
                 engine="auto", remote_host=None, min_usd=50.0, caps=None, cooldowns=None, final_review=None,
                 review_fn=None, clients=None, now_ts=None, allow_deposit=False):
    """Run the chosen rails in order and log the run. One rail failing never stops the others."""
    unknown = sorted(set(rails) - set(RAILS))
    if unknown or not rails:
        raise ValueError(f"unknown rails: {', '.join(unknown) or '(none)'}; choose from {', '.join(RAILS)}")
    if engine not in mogong_runner.ENGINES:
        raise ValueError(f"unknown engine: {engine}; choose from {', '.join(mogong_runner.ENGINES)}")
    caps, cooldowns = {**DAILY_CAPS, **(caps or {})}, {**COOLDOWN_SECONDS, **(cooldowns or {})}
    now = int(time.time() if now_ts is None else now_ts)
    jobs = _jobs(db, confirm, notify_fn, workdir, secret_dir, engine, remote_host, min_usd, final_review, review_fn,
                 clients or {}, allow_deposit)
    run_id = db.start_autopilot_run(("dispatch", *rails), dry_run=not confirm, now_ts=now)
    results, errors = {}, []
    for rail in rails:
        failed = False
        try:
            tasks, reason = _allowance(db, rail, max(0, int(max_tasks)), confirm, caps, cooldowns, now)
            if reason:
                results[rail] = {"rail": rail, "dry_run": False, "attempted": [], "skipped": [],
                                 "skipped_reason": reason}
                continue
            results[rail] = jobs[rail](tasks)
        except Exception as exc:  # noqa: BLE001 - rails are independent
            failed = True
            errors.append(qa_gate.redact_secrets(f"{rail}: {type(exc).__name__}: {exc}")[:600])
        if confirm and (failed or results[rail]["attempted"]):
            db.set_meta(f"dispatch_last:{rail}", now)
    items = [i for r in results.values() for i in r["attempted"]]
    submitted = sum(i["status"] == "submitted" for i in items)
    summary = {name: {"skipped_reason": r.get("skipped_reason", ""), "errors": r.get("errors") or [], "items": [
        {k: i.get(k) for k in ("id", "status", "error", "submission_url", "manifest")} for i in r["attempted"]]}
        for name, r in results.items()}
    db.finish_autopilot_run(run_id, len(items), submitted, qa_gate.redact_secrets(
        json.dumps(summary, ensure_ascii=False)), "; ".join(errors))
    return {"run_id": run_id, "dry_run": not confirm, "attempted": len(items), "submitted": submitted,
            "rails": results, "errors": errors}


def dispatch_status(db, limit=10, now_ts=None):
    now = int(time.time() if now_ts is None else now_ts)
    runs = [r for r in db.list_autopilot_runs(limit=200) if str(r["rails"]).startswith("dispatch,")][:limit]
    waiting = [{"uid": d["opp_uid"], "manifest": os.path.join(row["workspace_dir"] or "", MANIFEST)}
               for d in db.list_pending_reviews("web_queue")
               if (row := db.get_opportunity(d["opp_uid"])) and row["status"] == "qa_passed"]
    return {"runs": [{**r, "summary_json": json.loads(r["summary_json"] or "{}")} for r in runs],
            "ready_to_submit": waiting,
            "limits": {rail: {"used_24h": used_today(db, rail, now), "daily_cap": DAILY_CAPS[rail],
                              "cooldown_s": max(0, int(db.get_meta(f"dispatch_last:{rail}") or 0)
                                                + COOLDOWN_SECONDS[rail] - now)} for rail in RAILS}}
