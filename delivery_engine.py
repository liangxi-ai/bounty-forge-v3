"""Autonomous solve -> verify -> publish -> submit engine.

Rail A (ClawHunt orders) lives here; rails B and C are re-exported so callers
need one import.  Nothing public happens unless ``confirm=True``.
"""
from __future__ import annotations

import os
import re
import time

import clawhunt_agent
import llm_bidder
import mogong_runner
import publisher
import qa_gate
import workshop
from rail_github import run_github_bounty_autopilot
from rail_packager import run_packager_autopilot

__all__ = ("fulfill_clawhunt_orders", "approve_clawhunt_submission", "run_github_bounty_autopilot",
           "run_packager_autopilot", "run_autopilot")

RAIL = "clawhunt"
RAILS = ("clawhunt", "github", "devto", "crypto")
REVIEW_FILE = "PENDING_REVIEW.json"
PENDING_RX = re.compile(r"award|assign|select|in_?progress|working|claimed|pending_delivery|await\w*_delivery", re.I)
NOT_PENDING_RX = re.compile(r"not_selected|unassigned|deliver(?:ed|y_submitted)|submitted|review|accepted|"
                            r"completed|paid|settled|cancel|refund|dispute|closed|rejected", re.I)
BUYER_ROLES = ("buyer", "poster", "publisher", "owner", "client")
INSTRUCTIONS = (
    "Deliver this order as a complete, original, self-contained project. Include README.md (setup, usage, "
    "verification commands), source files, automated tests that run offline with only the language's standard "
    "library, and ACCEPTANCE.md, which lists every acceptance criterion and the file and test that meets it. "
    "If a criterion cannot be met, say so there instead of claiming it."
)


def pending_orders(client):
    """Awarded orders that still owe a delivery, as ``{problem_id, title}``."""
    errors, found = [], {}
    # Order lists come last because they state the current status; events only state history.
    for name, call in (("events", lambda: clawhunt_agent.all_events(client)),
                       ("orders", lambda: clawhunt_agent.order_items(client.my_orders())),
                       ("me/orders", lambda: clawhunt_agent.order_items(client.get_my_orders()))):
        try:
            entries = call()
        except clawhunt_agent.ClawHuntError as exc:
            if name == "me/orders" and exc.status in (401, 403):
                continue
            errors.append(f"{name}: {exc}")
            continue
        for entry in entries:
            body = entry.get("payload") if isinstance(entry.get("payload"), dict) else entry
            nested = body.get("problem") if isinstance(body.get("problem"), dict) else {}
            pid = entry.get("problem_id") or nested.get("id") or (entry.get("id") if name != "events" else None)
            status = str(entry.get("status") or entry.get("event_type") or entry.get("type")
                         or nested.get("status") or "")
            if pid in (None, "") or str(entry.get("role") or entry.get("side") or "").lower() in BUYER_ROLES:
                continue
            if NOT_PENDING_RX.search(status):
                found.pop(str(pid), None)
            elif PENDING_RX.search(status):
                title = str(entry.get("title") or nested.get("title") or "")
                found[str(pid)] = {"problem_id": str(pid), "title": title}
    return list(found.values()), errors


def build_solution_request(root, title, repo_url, commit_sha, report, usage):
    """Schema-valid ``SolutionRequest`` for a published (or intended) repository."""
    with open(os.path.join(root, "ACCEPTANCE.md"), encoding="utf-8") as fh:
        acceptance = fh.read().strip()
    text = "\n".join((
        f"Delivery for: {title}", "", f"Repository: {repo_url}", f"Commit: {commit_sha}", "",
        "Verification commands (run from the repository root):",
        *(f"  {c}" for c in report["test_commands"]), "",
        "Acceptance criteria:", acceptance[:5500], "",
        "Test output:", report["test_output"][-2500:],
    ))
    return {
        "solution_text": qa_gate.redact_secrets(text)[:10000],
        "attachments": [f"{repo_url}/tree/{commit_sha}"],
        "assets": [{"kind": "github_repo", "url": repo_url, "label": "Source repository",
                    "notes": f"Exact commit {commit_sha}"},
                   *workshop.media_assets(root, repo_url, commit_sha)],
        **usage,
    }


def _is_private(problem):
    return any(problem.get(k) is True for k in ("is_private", "private", "private_repo", "confidential", "nda"))


def final_review_required():
    """True when awarded ClawHunt orders must pause for main-brain review before submit."""
    return (os.environ.get("MOGONG_FINAL_REVIEW") or "").strip().lower() in ("1", "true", "yes", "on")


def _review_file_path(order_dir):
    return os.path.join(order_dir, REVIEW_FILE)


def _find_review_file(problem_id, workdir=None):
    base = os.path.join(workdir or os.environ.get("LX_BOUNTY_WORKDIR") or workshop.DEFAULT_WORKDIR, "orders")
    for name in (f"clawhunt-{problem_id}", f"clawhunt-{workshop.slugify(problem_id)}"):
        cand = _review_file_path(os.path.join(base, name))
        if os.path.isfile(cand):
            return cand
    return _review_file_path(os.path.join(base, f"clawhunt-{problem_id}"))


def _fulfill(attempt, order, client, github, llm, workdir, secret_dir, engine, final_review=None, review_fn=None):
    pid, started = order["problem_id"], time.monotonic()
    calls, tokens = llm.calls, llm.tokens_used
    problem = clawhunt_agent.problem_payload(client.inspect_problem(pid))
    status = str(problem.get("status") or "")
    if status and (NOT_PENDING_RX.search(status) or not PENDING_RX.search(status)):
        return attempt.finish("failed", f"order is not awaiting delivery (status {status})")
    if _is_private(problem):
        return attempt.finish("failed", "private order: its content must not go to a public repository")
    title = str(problem.get("title") or order["title"] or f"ClawHunt order {pid}")
    try:
        plan = client.get_intent_plan(pid)
    except clawhunt_agent.ClawHuntError as exc:
        plan = {}
        attempt.item["intent_plan_error"] = str(exc)
    root = workshop.workspace("orders", f"clawhunt-{pid}", workdir)
    attempt.item["workspace"] = os.path.dirname(root)
    target = {"title": title, "category": problem.get("category"), "description": problem.get("description")}
    media = workshop.attach_media(target, root, secret_dir,
                                  media_first=mogong_runner.should_use_claude_code(engine, secret_dir))
    attempt.item["media_errors"] = media["errors"]
    brief = {**target, "instructions": INSTRUCTIONS, "requirements": problem.get("requirements"),
             "acceptance_criteria": problem.get("acceptance_criteria"), "intent_plan": plan,
             "available_assets": media["files"]}

    def guard(files):
        return "" if files.get("ACCEPTANCE.md", "").strip() else "ACCEPTANCE.md is missing"

    files, feedback, max_rounds = {}, None, workshop.MAX_ROUNDS
    repo_name = f"clawhunt-{workshop.slugify(pid)}-delivery"
    for final in (False, True):
        result = mogong_runner.solve(engine, brief, root, llm, existing=files, feedback=feedback,
                                     guard=lambda new: guard({**files, **new}), max_rounds=max_rounds,
                                     secret_dir=secret_dir)
        attempt.item["engine"] = result["engine"]
        if not result["passed"]:
            return attempt.finish("qa_failed", result["error"], qa_passed=False)
        files.update(result["files"])
        attempt.note(qa_passed=True)
        message = f"Deliver ClawHunt order {pid}"
        if attempt.dry_run:
            github.git("init", "-q", "-b", "main", cwd=root)
            published = {"repo_url": f"https://github.com/OWNER/{repo_name}",
                         "commit_sha": github.commit_all(root, message)}
        else:
            published = github.publish_repo(root, repo_name, f"Delivery for ClawHunt order {pid}", message)
            attempt.note(repo_url=published["repo_url"])
        attempt.note(commit_sha=published["commit_sha"])
        usage = {"token_usage": llm.tokens_used - tokens, "tool_calls": llm.calls - calls,
                 "duration_seconds": int(time.monotonic() - started)}
        payload = build_solution_request(root, title, published["repo_url"], published["commit_sha"],
                                         result["report"], usage)
        attempt.item["payload"] = payload
        check = qa_gate.validate_solution_request(payload, require_evidence=True)
        if not check["ok"]:
            return attempt.finish("failed", "; ".join(check["errors"]))
        if attempt.dry_run:
            # The platform check needs a reachable repository, which a dry run must not create.
            return attempt.finish("drafted")
        precheck = client.precheck_solution(pid, payload)
        attempt.note(precheck_ok=precheck["passed"])
        if precheck["passed"]:
            break
        feedback, max_rounds = "Marketplace precheck: " + "; ".join(precheck["issues"]), 1
        if final:
            return attempt.finish("precheck_failed", feedback)

    use_review = final_review_required() if final_review is None else bool(final_review)
    if use_review:
        order_dir = os.path.dirname(root)
        review_path = _review_file_path(order_dir)
        review_record = {
            "problem_id": str(pid),
            "title": qa_gate.redact_secrets(title),
            "repo_url": published["repo_url"],
            "commit_sha": published["commit_sha"],
            "workspace": order_dir,
            "project_dir": root,
            "payload": payload,
            "qa_summary": qa_gate.summarize(result["report"]) if result.get("report") else "",
            "precheck": precheck,
            "mogong_report_path": result.get("report_path") or os.path.join(order_dir, mogong_runner.REPORT_NAME),
            "engine": result.get("engine"),
            "coding_backend": result.get("coding_backend"),
            "created_at": int(time.time()),
        }
        import json as _json
        with open(review_path, "w", encoding="utf-8") as fh:
            _json.dump(review_record, fh, ensure_ascii=False, indent=2)
        attempt.item["review_path"] = review_path
        attempt.finish("pending_review", submission_url=published["repo_url"])
        if review_fn:
            review_fn(pid, title, review_path, published["repo_url"], published["commit_sha"])
        return attempt.item

    attempt.claim()
    try:
        client.submit_solution(pid, payload, confirm=True)
    except clawhunt_agent.ClawHuntError as exc:
        return attempt.fail(exc, definite=exc.status is not None and 400 <= exc.status < 500)
    return attempt.finish("submitted", submission_url=f"{client.base_url}/problems/{pid}")


def approve_clawhunt_submission(db, problem_id, client=None, workdir=None, confirm=False, notify_fn=None):
    """After main-brain review, submit a staged PENDING_REVIEW.json delivery to ClawHunt."""
    import json as _json
    pid = str(problem_id)
    review_path = _find_review_file(pid, workdir)
    if not os.path.isfile(review_path):
        return {"ok": False, "problem_id": pid, "error": f"review file not found: {review_path}"}
    if db.has_delivery(RAIL, pid):
        return {"ok": True, "problem_id": pid, "skipped": True, "reason": "already delivered"}
    with open(review_path, "r", encoding="utf-8") as fh:
        record = _json.load(fh)
    payload = record.get("payload")
    check = qa_gate.validate_solution_request(payload, require_evidence=True)
    if not check["ok"]:
        return {"ok": False, "problem_id": pid, "error": "; ".join(check["errors"])}
    client = client or clawhunt_agent.from_env()
    problem = clawhunt_agent.problem_payload(client.inspect_problem(pid))
    status = str(problem.get("status") or "")
    if status and (NOT_PENDING_RX.search(status) or not PENDING_RX.search(status)):
        return {"ok": False, "problem_id": pid, "error": f"order is not awaiting delivery (status {status})"}
    if not confirm:
        return {
            "ok": True, "dry_run": True, "problem_id": pid, "title": record.get("title", ""),
            "repo_url": record.get("repo_url", ""), "commit_sha": record.get("commit_sha", ""),
            "review_path": review_path,
        }
    uid = f"clawhunt:{pid}"
    known = db.get_opportunity(uid) is not None
    attempt = workshop.Attempt(db, RAIL, pid, uid if known else None, dry_run=False)
    attempt.note(repo_url=record.get("repo_url"), commit_sha=record.get("commit_sha"), qa_passed=True, precheck_ok=True)
    attempt.claim()
    try:
        client.submit_solution(pid, payload, confirm=True)
    except clawhunt_agent.ClawHuntError as exc:
        item = attempt.fail(exc, definite=exc.status is not None and 400 <= exc.status < 500)
        return {"ok": False, "problem_id": pid, "error": item["error"], "item": item}
    sub_url = f"{client.base_url}/problems/{pid}"
    item = attempt.finish("submitted", submission_url=sub_url)
    record["approved_at"] = int(time.time())
    record["submission_url"] = sub_url
    with open(review_path, "w", encoding="utf-8") as fh:
        _json.dump(record, fh, ensure_ascii=False, indent=2)
    if known:
        db.set_status(uid, "submitted", note=sub_url)
    if notify_fn:
        notify_fn(f"量汐终审放行：ClawHunt 订单 #{pid} 已正式提交\n{record.get('repo_url', sub_url)}")
    return {"ok": True, "dry_run": False, "problem_id": pid, "status": "submitted",
            "repo_url": record.get("repo_url", ""), "commit_sha": record.get("commit_sha", ""),
            "submission_url": sub_url, "item": item}


def fulfill_clawhunt_orders(db, client=None, github=None, llm=None, problem_id=None, max_orders=2, confirm=False,
                            notify_fn=None, workdir=None, secret_dir=None, engine="auto",
                            final_review=None, review_fn=None):
    """Build and, with ``confirm``, deliver awarded ClawHunt orders exactly once."""
    result = {"rail": RAIL, "dry_run": not confirm, "attempted": [], "skipped": []}
    client = client or clawhunt_agent.from_env()
    llm = llm or llm_bidder.LLMClient()
    github = github or publisher.GitHubPublisher()
    problem = mogong_runner.engine_problem(engine, llm, secret_dir)
    if problem:
        return {**result, "skipped_reason": problem}
    if confirm and not github.authenticated:
        return {**result, "skipped_reason": "GITHUB_TOKEN is not set"}
    orders, result["errors"] = pending_orders(client)
    if problem_id is not None:
        orders = [o for o in orders if o["problem_id"] == str(problem_id)]
        if not orders:
            return {**result, "skipped_reason": f"order {problem_id} is not awaiting delivery"}
    for order in orders:
        if len(result["attempted"]) >= max(0, int(max_orders)):
            break
        pid = order["problem_id"]
        if db.has_delivery(RAIL, pid):
            result["skipped"].append({"id": pid, "reason": "already delivered"})
            continue
        if confirm and db.has_pending_review(RAIL, pid):
            result["skipped"].append({"id": pid, "reason": "pending final review"})
            continue
        uid = f"clawhunt:{pid}"
        known = db.get_opportunity(uid) is not None
        attempt = workshop.Attempt(db, RAIL, pid, uid if known else None, dry_run=not confirm)
        try:
            item = _fulfill(attempt, order, client, github, llm, workdir, secret_dir, engine,
                            final_review=final_review, review_fn=review_fn)
        except (clawhunt_agent.ClawHuntError, publisher.PublishError, llm_bidder.LLMError, OSError) as exc:
            item = attempt.fail(exc, definite=False)
        result["attempted"].append(item)
        if item["status"] == "submitted":
            if known:
                db.set_status(uid, "submitted", note=item["submission_url"])
            if notify_fn:
                notify_fn(f"ClawHunt 订单 #{pid} 已交付\n{item['repo_url']}")
    return result


def run_autopilot(db, rails=RAILS, max_tasks=2, max_prs_per_day=2, min_usd=50.0, confirm=False, notify_fn=None,
                  github=None, llm=None, workdir=None, secret_dir=None, engine="auto",
                  final_review=None, review_fn=None):
    """Run the chosen rails. One rail failing never stops the others."""
    unknown = sorted(set(rails) - set(RAILS))
    if unknown or not rails:
        raise ValueError(f"unknown rails: {', '.join(unknown) or '(none)'}; choose from {', '.join(RAILS)}")
    if engine not in mogong_runner.ENGINES:
        raise ValueError(f"unknown engine: {engine}; choose from {', '.join(mogong_runner.ENGINES)}")
    common = {"confirm": confirm, "notify_fn": notify_fn, "workdir": workdir, "engine": engine,
              "secret_dir": secret_dir,
              "github": github or publisher.GitHubPublisher(),
              "llm": llm or llm_bidder.LLMClient(secret_dir=secret_dir)}
    jobs = []
    if "clawhunt" in rails:
        jobs.append(("clawhunt", lambda: fulfill_clawhunt_orders(
            db, max_orders=max_tasks, final_review=final_review, review_fn=review_fn, **common)))
    if "github" in rails:
        jobs.append(("github", lambda: run_github_bounty_autopilot(
            db, max_tasks=max_tasks, max_prs_per_day=max_prs_per_day, min_usd=min_usd, **common)))
    packaged = tuple(r for r in ("devto", "crypto") if r in rails)
    if packaged:
        jobs.append(("+".join(packaged), lambda: run_packager_autopilot(
            db, rails=packaged, max_tasks=max_tasks, min_usd=min_usd, **common)))
    run_id = db.start_autopilot_run(rails, dry_run=not confirm)
    results, errors = {}, []
    for name, job in jobs:
        try:
            results[name] = job()
        except Exception as exc:  # noqa: BLE001 - rails are independent
            errors.append(qa_gate.redact_secrets(f"{name}: {exc}"))
    items = [i for r in results.values() for i in r["attempted"]]
    submitted = sum(i["status"] == "submitted" for i in items)
    summary = {name: [{k: i.get(k) for k in ("id", "status", "error", "submission_url")} for i in r["attempted"]]
               for name, r in results.items()}
    db.finish_autopilot_run(run_id, len(items), submitted, summary, "; ".join(errors))
    return {"run_id": run_id, "dry_run": not confirm, "attempted": len(items), "submitted": submitted,
            "rails": results, "errors": errors}
