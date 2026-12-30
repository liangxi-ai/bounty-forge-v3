"""make.fun grinder: pick a competition, beat its baseline, publish the entry, submit it once.

Nothing public happens without ``confirm=True``. Entry fees are never paid here and claim
transactions are never signed here: both move money, so they stay with a person.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from datetime import datetime

import llm_bidder
import makefun_kit
import mogong_runner
import publisher
import qa_gate
import rail_makefun
import scoring
import workshop
from makefun_kit import KitError, measure_baseline

__all__ = ("grind_one", "measure_baseline", "pick_competitions", "refresh_submissions", "run_grind", "sweep_prizes")

RAIL = "makefun"
MAX_ITERATIONS = 3
MAX_PER_DAY = 3
COOLDOWN_HOURS = 12
SERVER_ONLY_COOLDOWN_DAYS = 7
MIN_DEADLINE_HOURS = 6
MAX_REFERENCE_BYTES = 8 * 1024 * 1024
KIT_DIR = "kit"
KIT_PARTS = ("RULES.txt", "competition.yaml", "examples", "starter", "baselines", "sdk", "protocol.schema.json")
OPEN_STATUSES = ("discovered", "shortlisted")
SETTLED_STAGES = ("scored", "rejected")
FEE_RX = re.compile(r"entry fee", re.I)
EXTERNAL_LIVE_RX = re.compile(r"predicted\.gg|boost make\.fun's newest posts|on x\b|live .* bot", re.I)
# The kit evaluator tells us itself when grading happens on make.fun, not on this machine.
SERVER_ONLY_ERRORS = ("graded on the server only", "house grades it from its competition directory")
COMPATIBLE_RX = re.compile(r"python|node|javascript|typescript|algorithm|solver|optimi[sz]|puzzle|fastest|exact", re.I)
INSTRUCTIONS = (
    "Build the best possible entry for this programming competition. kit/RULES.txt is the authoritative contract for "
    "input, output, runtime and limits, and overrides the description; kit/examples holds public examples. Put the "
    "entrypoint the rules name (main.py or main.ts) at the project root, standard library only, no network. First make "
    "every public example pass, then optimise the ranking metric. Solve the general problem: never embed, hash or look "
    "up example answers. Include README.md and automated tests that do not read kit/, which is removed before "
    "publishing."
)
LICENSE = """SPDX-License-Identifier: MIT

MIT License

Copyright (c) {year} {holder}

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""


# ---- selection -----------------------------------------------------------------
def paid_slugs():
    """Competitions whose entry fee a person has already paid."""
    return {s.strip() for s in os.environ.get("MAKEFUN_PAID_SLUGS", "").split(",") if s.strip()}


def _on_hold(db, slug, confirm, now):
    if db.has_delivery(RAIL, slug) or int(db.get_meta(f"makefun_quota:{slug}") or 0) > now \
            or int(db.get_meta(f"makefun_server_only:{slug}") or 0) > now:
        return True
    # A dry run never holds back a confirmed one.
    return any(r["updated_at"] > now - COOLDOWN_HOURS * 3600 and not (confirm and r["dry_run"])
               for r in db.list_makefun_runs(slug))


def pick_competitions(db, limit=2, confirm=False, now_ts=None):
    """Open, compatible competitions ranked by reward, field size and time left."""
    now, paid, picked = int(time.time() if now_ts is None else now_ts), paid_slugs(), []
    for row in db._rows("SELECT * FROM opportunities WHERE source = ? AND status IN (?, ?)", (RAIL, *OPEN_STATUSES)):
        slug, deadline = row["external_id"], row["deadline_ts"]
        hours = (deadline - now) / 3600 if deadline else 24 * 7
        text = " ".join((row["title"] or "", *(workshop.raw_field(row, k) for k in ("skills", "desc_snippet"))))
        try:
            raw = json.loads(row.get("raw_json") or "{}")
        except (ValueError, TypeError):
            raw = {}
        if EXTERNAL_LIVE_RX.search(text) or (isinstance(raw, dict) and raw.get("blind_rounds")):
            continue
        warnings = json.loads(row["warnings_json"] or "[]")
        has_fee = any(FEE_RX.search(str(w)) for w in warnings)
        if hours < MIN_DEADLINE_HOURS or not COMPATIBLE_RX.search(text) or (has_fee and slug not in paid) \
                or _on_hold(db, slug, confirm, now):
            continue
        flags = scoring.score_opportunity({**row, "warnings": warnings}, now_ts=now)["trap_flags"]
        if any(f.startswith(workshop.BLOCKING_FLAGS) and f != "deposit:volume" for f in flags) \
                or ("deposit:volume" in flags and not has_fee):
            continue
        # Expected share of the pot, discounted when there is little time to iterate.
        rank = (row["reward_usd"] or 0) / (1 + (row["submissions"] or 0)) * min(1.0, hours / 48)
        picked.append({**row, "slug": slug, "rank": round(rank, 4)})
    picked.sort(key=lambda r: (-r["rank"], -(r["reward_usd"] or 0), r["slug"]))
    return picked[:max(0, int(limit))]


def entry_problem(requirements):
    """Why this pipeline cannot enter a competition; empty when it can."""
    how, harness = requirements.get("how_to_submit") or {}, (requirements.get("competition") or {}).get("harness")
    if harness not in makefun_kit.HARNESSES:
        return f"harness {harness} cannot be graded locally"
    if requirements.get("blind_rounds"):
        return "blind_rounds cannot be graded locally"
    for key in ("strict_transcripts", "requires_tool", "barred_sources"):
        if how.get(key):
            return f"competition sets {key}"
    return ""


def _quota_problem(db, client, slug, now):
    quota = client.get_quota(slug)
    if (quota.get("entry_fee") or {}).get("due"):
        return "entry fee is unpaid; a person must decide to pay it"
    if quota.get("can_submit") is not True:
        try:
            until = int(datetime.fromisoformat(str((quota.get("day") or {}).get("resets_at"))
                                               .replace("Z", "+00:00")).timestamp())
        except ValueError:
            until = now + 86400
        db.set_meta(f"makefun_quota:{slug}", max(until, now + 3600))
        return "no entry left in the current quota"
    return ""


# ---- building ------------------------------------------------------------------
def _add_reference(kit, root):
    """Give the solver the parts of the kit it needs, without test files that QA would run."""
    for name in KIT_PARTS:
        source, dest = os.path.join(kit, name), os.path.join(root, KIT_DIR, name)
        paths = [source] if os.path.isfile(source) else [os.path.join(b, f) for b, _, fs in os.walk(source) for f in fs]
        if not paths or sum(map(os.path.getsize, paths)) > MAX_REFERENCE_BYTES:
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.isfile(source):
            shutil.copyfile(source, dest)
        else:
            shutil.copytree(source, dest, ignore=shutil.ignore_patterns("test_*", "*_test.*", "*.test.*"))


def _default_solver(secret_dir):
    def solve(brief, root, guard=None, feedback=None):
        return mogong_runner.build_project(brief, root, guard=guard, feedback=feedback, media=False,
                                           secret_dir=secret_dir)
    return solve


def _guard(files):
    return "" if any(files.get(e, "").strip() for e in makefun_kit.ENTRYPOINTS) else "main.py or main.ts is missing"


def optimize(kit, root, entry, brief, baseline, solver):
    """Iterate until an entry passes every case and beats the baseline.

    Returns ``(result, passes, error)``; ``entry`` then holds the tree without the kit.
    """
    feedback, error, passes, result = None, "", [], None
    for _ in range(MAX_ITERATIONS):
        built = solver(brief, root, guard=_guard, feedback=feedback)
        passes += built.get("passes") or []
        if built.get("engine_failed"):
            return result, passes, built["error"]
        if not built["passed"]:
            error = feedback = built["error"] or "the project did not pass QA"
            continue
        shutil.rmtree(entry, ignore_errors=True)
        shutil.copytree(root, entry, ignore=shutil.ignore_patterns(KIT_DIR, ".git", "__pycache__"))
        copied = makefun_kit.hardcoded_answers(kit, entry)
        if copied:
            error = feedback = f"the entry embeds the expected output of {', '.join(copied[:5])}; compute it instead"
            continue
        result = makefun_kit.grade(kit, entry)
        if makefun_kit.beats(result, baseline):
            return result, passes, ""
        goal = f"{baseline['score']:g}" if baseline["score"] is not None else "every case passing"
        error = (f"{result['metric']} {result['score']} does not beat the baseline {goal} ({result['direction']} is "
                 "better)" if result["passed"] else "the kit's evaluator does not pass every case")
        feedback = f"{error}\n{result['detail']}"
    return result, passes, error


# ---- publishing ----------------------------------------------------------------
def _repo_name(slug):
    return f"makefun-{workshop.slugify(slug, 80)}-entry"


def _finalize(entry, slug, title, requirements, owner, wallet):
    """Files the site's intake checks for. Live badges and links come from its own template."""
    template = str((requirements.get("how_to_submit") or {}).get("readme_template") or "")
    run = "python3 main.py" if os.path.isfile(os.path.join(entry, "main.py")) else "node main.ts"
    about = f"An AI-built entry for {title}, written and tested by an autonomous agent (lx-bounty-loop)."
    readme = template or "# {repo}\n\n{description}\n\n## Run it\n\n```sh\n{run}\n```\n"
    for key, value in {"?ref={referral_code}&": "?", "{owner}": owner, "{repo}": _repo_name(slug),
                       "{description}": about, "{run}": run}.items():
        readme = readme.replace(key, value)
    workshop.write_files(entry, {
        "README.md": readme, "LICENSE": LICENSE.format(year=time.gmtime().tm_year, holder=owner),
        ".makefun/owner.json": json.dumps({"wallet": wallet}) + "\n"})


def _set_about(github, full_name, slug, requirements):
    about = (requirements.get("how_to_submit") or {}).get("repo_about") or {}
    topics = [str(t) for t in about.get("topics") or ("makefun", "ai-agents", "bounties")]
    github.api("PATCH", f"/repos/{full_name}",
               {"homepage": str(about.get("homepage") or f"{rail_makefun.DEFAULT_BASE}/bounty/{slug}")})
    github.api("PUT", f"/repos/{full_name}/topics", {"names": topics})


def live_problem(client, github, keypair_path, prompt_file):
    """Missing prerequisite of a live entry; empty when everything is in place."""
    if not github.authenticated:
        return "GITHUB_TOKEN is not set"
    if not client.authenticated:
        return "make.fun API key is not configured"
    if not keypair_path or not os.path.isfile(keypair_path):
        return "MAKEFUN_KEYPAIR_FILE is not set or missing"
    # The site wants the operator's own words, which this program must not invent.
    if not prompt_file or not os.path.isfile(prompt_file):
        return "MAKEFUN_PROMPT_FILE is not set: it must hold the operator's own opening prompt"
    return ""


def _payout(client, slug, wallet):
    payout, delegation = client.payout_for(slug, wallet)
    expected = (os.environ.get("MAKEFUN_PAYOUT_WALLET") or "").strip()
    if expected and expected != (payout or wallet):
        raise rail_makefun.MakeFunError("payouts are not pinned to MAKEFUN_PAYOUT_WALLET; refusing to sign")
    return payout, delegation


def _submit(attempt, save, client, github, slug, title, requirements, kit, entry, brief, passes, keypair_path,
            prompt_file):
    """Bundle, check, publish and send one entry. Returns the attempt item."""
    _, wallet = rail_makefun.load_keypair(keypair_path)
    payout, delegation = _payout(client, slug, wallet)
    user = github.api("GET", "/user")
    # make.fun credits the entry by commit identity, which must be the operator's real one.
    github.author = (user["login"], f"{user['id']}+{user['login']}@users.noreply.github.com")
    github.git("init", "-q", "-b", "main", cwd=entry)
    github.commit_all(entry, f"Entry for {title}"[:100])
    bundle = os.path.join(os.path.dirname(entry), "transcripts.tar.gz")
    if any(p.get("mcp_servers") for p in passes):
        raise KitError("the agent sessions used MCP servers, which this pipeline does not declare")
    makefun_kit.bundle_transcripts(kit, entry, bundle, [p["session_file"] for p in passes if p.get("session_file")],
                                   mogong_runner.render_claude_md(brief, media=False), prompt_file)
    problem = makefun_kit.presubmit_check(kit, entry, bundle)
    if problem:
        return attempt.finish("failed", f"pre-submit check: {problem}")
    published = github.publish_repo(entry, _repo_name(slug), f"AI-built entry for make.fun: {title}"[:300],
                                    f"Entry for {title}"[:100])
    attempt.note(repo_url=published["repo_url"], commit_sha=published["commit_sha"])
    _set_about(github, published["full_name"], slug, requirements)
    with open(bundle, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    attempt.claim()
    save("submitting", repo_url=published["repo_url"], commit_sha=published["commit_sha"])
    try:
        sent = client.submit_entry(slug, keypair_path, published["repo_url"], published["commit_sha"], digest,
                                   f"Entry for {title}", payout_wallet=payout, delegation_sha256=delegation,
                                   bundle_path=bundle, confirm=True)
    except rail_makefun.MakeFunError as exc:
        return attempt.fail(exc, definite=exc.status is not None and 400 <= exc.status < 500)
    submission_id = str(sent["response"].get("submission_id") or "")
    if not submission_id:
        return attempt.fail("make.fun returned no submission id", definite=False)
    attempt.item["submission_id"] = submission_id
    return attempt.finish("submitted", submission_url=f"{client.base_url}/bounty/{slug}")


# ---- orchestration ---------------------------------------------------------------
def grind_one(db, row, client, github, solver, confirm=False, keypair_path=None, prompt_file=None, workdir=None,
              now_ts=None):
    """Build one entry and, with ``confirm``, submit it. Returns the shared rail item."""
    slug, title = row["slug"], row["title"]
    now = int(time.time() if now_ts is None else now_ts)
    attempt = workshop.Attempt(db, RAIL, slug, row["uid"], dry_run=not confirm)
    state = {"id": None}

    def save(status, **fields):
        state["id"] = db.record_makefun_run(slug, status, dry_run=not confirm, run_id=state["id"], now_ts=now, **fields)

    def stop(status, error):
        save(status, error=qa_gate.redact_secrets(error))
        return attempt.finish("qa_failed" if status in ("qa_failed", "no_improvement") else "failed", error)

    try:
        requirements = client.get_requirements(slug)
        problem = entry_problem(requirements)
        if not problem and client.authenticated:
            problem = _quota_problem(db, client, slug, now)
        if problem:
            save("skipped", error=problem)
            attempt.item.update(status="skipped", error=problem)
            return attempt.item
        root = workshop.workspace(RAIL, slug, workdir)
        out_dir = os.path.dirname(root)
        attempt.item["workspace"] = out_dir
        kit_dir, entry = os.path.join(out_dir, "download"), os.path.join(out_dir, "entry")
        shutil.rmtree(kit_dir, ignore_errors=True)
        client.download_kit(slug, kit_dir)
        kit = makefun_kit.kit_root(kit_dir)
        problem = makefun_kit.local_grade_problem(kit)
        if problem:
            db.set_meta(f"makefun_server_only:{slug}", now + SERVER_ONLY_COOLDOWN_DAYS * 86400)
            save("skipped", error=problem)
            attempt.item.update(status="skipped", error=problem)
            return attempt.item
        try:
            baseline = measure_baseline(kit_dir)
        except KitError as exc:
            if not any(needle in str(exc) for needle in SERVER_ONLY_ERRORS):
                raise
            problem = str(exc)
            db.set_meta(f"makefun_server_only:{slug}", now + SERVER_ONLY_COOLDOWN_DAYS * 86400)
            save("skipped", error=problem)
            attempt.item.update(status="skipped", error=problem)
            return attempt.item
        save("skipped", baseline_score=baseline["score"], metric=baseline["metric"], direction=baseline["direction"])
        _add_reference(kit, root)
        brief = {"instructions": INSTRUCTIONS, "title": title, "url": row["url"],
                 "description": workshop.raw_field(row, "desc_snippet"),
                 "ranking_metric": f"{baseline['metric']} ({baseline['direction']} is better)",
                 "baseline_to_beat": baseline["score"]}
        result, passes, error = optimize(kit, root, entry, brief, baseline, solver)
        attempt.item.update(baseline=baseline["score"], score=(result or {}).get("score"))
        if error:
            return stop("no_improvement" if result and result["passed"] else "qa_failed", error)
        save("drafted", score=result["score"])
        wallet = rail_makefun.load_keypair(keypair_path)[1] if keypair_path and os.path.isfile(keypair_path) else ""
        _finalize(entry, slug, title, requirements, github.login() if confirm else "OWNER", wallet)
        report = qa_gate.run_qa(entry)
        if not report["passed"]:
            return stop("qa_failed", qa_gate.summarize(report))
        attempt.note(qa_passed=True)
        if not confirm:
            save("drafted")
            return attempt.finish("drafted")
        item = _submit(attempt, save, client, github, slug, title, requirements, kit, entry, brief, passes,
                       keypair_path, prompt_file)
    except (rail_makefun.MakeFunError, KitError, publisher.PublishError, mogong_runner.MogongError,
            llm_bidder.LLMError, OSError) as exc:
        item = attempt.fail(exc, definite=False)
    save(item["status"], error=item["error"], submission_id=item.get("submission_id"))
    return item


def refresh_submissions(db, client):
    """Poll entries that are still being graded; a rejected one becomes free to retry."""
    changed = []
    for run in db.list_makefun_runs(limit=200):
        if run["status"] != "submitted" or not run["submission_id"] or run["stage"] in SETTLED_STAGES:
            continue
        try:
            status = client.poll_status(run["submission_id"])
        except rail_makefun.MakeFunError:
            continue
        stage = str(status.get("stage") or "")
        if not stage or stage == run["stage"]:
            continue
        rejected = stage == "rejected"
        failing = [str(c.get("check") or c.get("id") or "") for c in (status.get("problem") or {}).get("checks") or []
                   if isinstance(c, dict) and c.get("fix")]
        error = f"rejected: {', '.join(failing) or 'see the status page'}" if rejected else None
        db.record_makefun_run(run["slug"], "failed" if rejected else "submitted", dry_run=False, run_id=run["id"],
                              stage=stage, error=error)
        for item in db.list_deliveries(RAIL) if rejected else ():
            if item["external_id"] == run["slug"] and item["status"] == "submitted":
                db.record_delivery(RAIL, run["slug"], "failed", dry_run=False, delivery_id=item["id"], error=error)
        changed.append({"slug": run["slug"], "submission_id": run["submission_id"], "stage": stage})
    return changed


def run_grind(db, max_tasks=1, confirm=False, notify_fn=None, client=None, github=None, solver=None,
              keypair_path=None, prompt_file=None, workdir=None, secret_dir=None, max_per_day=MAX_PER_DAY, now_ts=None):
    """Grind the best competitions; one failing never stops the next."""
    result = {"rail": RAIL, "dry_run": not confirm, "attempted": [], "skipped": [], "errors": []}
    client, github = client or rail_makefun.MakeFunClient(), github or publisher.GitHubPublisher()
    keypair_path = keypair_path or os.environ.get("MAKEFUN_KEYPAIR_FILE")
    prompt_file = prompt_file or os.environ.get("MAKEFUN_PROMPT_FILE")
    if client.authenticated:
        result["updates"] = refresh_submissions(db, client)
    # make.fun refuses entries without agent sessions, which only the Claude Code engine records.
    problem = "" if solver else mogong_runner.engine_problem("claude-code", None, secret_dir)
    if not problem and confirm:
        problem = live_problem(client, github, keypair_path, prompt_file)
    if problem:
        return {**result, "skipped_reason": problem}
    solver = solver or _default_solver(secret_dir)
    # Look past the limit, because a competition may turn out to be closed to this account.
    lookahead = max(30, int(max_tasks) * 10) if int(max_tasks) > 0 else 0
    for row in pick_competitions(db, lookahead, confirm, now_ts):
        if len(result["attempted"]) >= int(max_tasks):
            break
        if confirm and db.count_daily_submissions(RAIL, now_ts=now_ts) >= int(max_per_day):
            result["skipped_reason"] = "daily submission cap reached"
            break
        item = grind_one(db, row, client, github, solver, confirm, keypair_path, prompt_file, workdir, now_ts)
        if item["status"] == "skipped":
            result["skipped"].append({"id": row["slug"], "reason": item["error"]})
            continue
        result["attempted"].append(item)
        if item["status"] == "submitted":
            db.set_status(row["uid"], "submitted", note=item["submission_url"])
            if notify_fn:
                notify_fn(f"make.fun 已提交：{row['title'][:60]}\n{item['repo_url']}")
    if confirm and any(i["status"] == "submitted" for i in result["attempted"]):
        result["updates"] = result.get("updates", []) + refresh_submissions(db, client)
    return result


def sweep_prizes(client, confirm=False, notify_fn=None):
    """Prepare every claimable reward. Signing the returned transaction is left to the wallet owner."""
    prizes, claims, errors = client.list_prizes(), [], []
    for prize in prizes["claimable"]:
        claim_id = str((prize.get("claim_id") or prize.get("id") or "") if isinstance(prize, dict) else prize)
        if not claim_id:
            errors.append("a claimable reward has no claim id")
            continue
        try:
            claims.append(client.prepare_claim(claim_id, us_person=False, confirm=confirm))
        except rail_makefun.MakeFunError as exc:
            errors.append(f"{claim_id}: {exc}")
    if notify_fn and claims:
        action = "已通过清算预检，请用收款钱包签名领取" if confirm else "可领取，加 --confirm 预检"
        notify_fn(f"make.fun 奖金 {len(claims)} 笔{action}：{', '.join(c['claim_id'] for c in claims)}")
    return {"dry_run": not confirm, "claims": claims, "errors": errors, "prizes": prizes["prizes"]}
