"""Rail C: submission-ready packages for web/crypto bounties, plus DEV.to publishing."""
from __future__ import annotations

import os

import llm_bidder
import mogong_runner
import publisher
import qa_gate
import workshop

DEVTO_SOURCES = ("dev_challenge",)
CRYPTO_SOURCES = ("superteam_bounty", "itch_jam", "devpost")
RAIL_BY_SOURCE = {**{s: "devto" for s in DEVTO_SOURCES}, **{s: "crypto" for s in CRYPTO_SOURCES}}
DEVTO_TAGS = {"dev_challenge": ("devchallenge", "ai", "opensource")}
AI_NOTE = "*This post and its project were created by an AI agent (lx-bounty-loop) on behalf of its operator.*"
INSTRUCTIONS = (
    "Build a complete, original, working entry for this challenge as a self-contained project. Include README.md "
    "(what it does, how to run it, how to test it), source files, and automated tests that run offline with only "
    "the language's standard library. Do not claim deployments, users or results that do not exist."
)
ARTICLE_INSTRUCTIONS = (
    " Also include ARTICLE.md: a DEV.to post in Markdown, starting with one '# Title' line, that explains the "
    "project, how it works and how to run it, and follows the challenge's submission rules."
)


def _packet(row, report, wallets, media_errors):
    lines = [
        f"# Submission packet: {row['title']}", "",
        f"- Target: {row['url']}",
        f"- Reward: {row['reward_usd']:g} {row['token'] or ''}".rstrip(),
        "", "## Payout address (public)", "", *(wallets or ["- not configured"]),
        "", "## Checklist", "",
        "- [ ] Official rules, eligibility and payout method checked by a person",
        "- [ ] Project published and the public link opens without a login",
        "- [ ] Demo or screenshots captured from the real project",
        "- [ ] Entry submitted on the official page",
        f"- [ ] `python3 bounty_loop.py state {row['uid']} submitted --note <url>` recorded",
        "", "## QA report", "", "````text", qa_gate.summarize(report), "", report["test_output"], "````", "",
    ]
    if media_errors:
        lines += ["## Media that could not be generated", "", *(f"- {e}" for e in media_errors), ""]
    return qa_gate.redact_secrets("\n".join(lines))


def split_article(text, fallback_title):
    """``(title, body)`` from ARTICLE.md; front matter is dropped because it could force publishing."""
    body = str(text or "").strip()
    if body.startswith("---\n") and "\n---" in body[4:]:
        body = body[4:].split("\n---", 1)[1].partition("\n")[2].strip()
    first, _, rest = body.partition("\n")
    if first.startswith("# "):
        return first[2:].strip(), rest.strip()
    return fallback_title, body


def _publish_article(attempt, row, root, api_key, http):
    with open(os.path.join(root, "ARTICLE.md"), encoding="utf-8") as fh:
        title, body = split_article(fh.read(), row["title"])
    if not attempt.dry_run:
        attempt.claim()
    try:
        article = publisher.publish_devto(title, f"{AI_NOTE}\n\n{body}", DEVTO_TAGS["dev_challenge"],
                                          not attempt.dry_run, api_key, http=http)
    except publisher.PublishError as exc:
        return attempt.fail(exc, definite=exc.definite)
    attempt.item["article"] = article
    status = "drafted" if attempt.dry_run else "submitted"
    return attempt.finish(status, article["verify_error"],
                          submission_url=article["url"] or f"https://dev.to/dashboard#{article['id']}")


def _package(db, attempt, row, github, llm, http, workdir, secret_dir, engine):
    is_devto = attempt.rail == "devto"
    root = workshop.workspace(attempt.rail, row["uid"], workdir)
    out_dir = os.path.dirname(root)
    attempt.item["workspace"] = out_dir
    target = {"title": row["title"], "category": row["category"], "url": row["url"],
              "description": workshop.raw_field(row, "desc_snippet")}
    media = workshop.attach_media(target, root, secret_dir,
                                  media_first=mogong_runner.should_use_claude_code(engine, secret_dir))
    brief = {**target, "instructions": INSTRUCTIONS + (ARTICLE_INSTRUCTIONS if is_devto else ""),
             "available_assets": media["files"]}

    def guard(files):
        return "ARTICLE.md is missing" if is_devto and not files.get("ARTICLE.md", "").strip() else ""

    result = mogong_runner.solve(engine, brief, root, llm, guard=guard, secret_dir=secret_dir)
    attempt.item["engine"] = result["engine"]
    if not result["passed"]:
        return attempt.finish("qa_failed", result["error"], qa_passed=False)
    packet = _packet(row, result["report"], workshop.wallet_lines(), media["errors"])
    workshop.write_files(root, {"SUBMISSION_PACKET.md": packet})
    if not qa_gate.gate_secrets(root)["passed"]:
        return attempt.finish("qa_failed", "package contains a secret", qa_passed=False)
    github.git("init", "-q", "-b", "main", cwd=root)
    attempt.note(commit_sha=github.commit_all(root, f"Entry for {row['title']}"[:100]), qa_passed=True)
    db.set_workspace(row["uid"], out_dir)
    api_key = (os.environ.get("DEVTO_API_KEY") or "").strip()
    if is_devto and api_key:
        return _publish_article(attempt, row, root, api_key, http)
    # Nothing leaves the machine on this path, so it never counts as a live submission.
    attempt.dry_run = attempt.item["dry_run"] = True
    return attempt.finish("drafted")


def run_packager_autopilot(db, rails=("devto", "crypto"), github=None, llm=None, http=None, max_tasks=2,
                           min_usd=50.0, confirm=False, notify_fn=None, workdir=None, secret_dir=None, now_ts=None,
                           engine="auto"):
    """Package top targets; DEV.to gets an unpublished draft unless ``confirm`` is set."""
    result = {"rail": "+".join(rails), "dry_run": not confirm, "attempted": [], "skipped": []}
    llm = llm or llm_bidder.LLMClient()
    github = github or publisher.GitHubPublisher()
    problem = mogong_runner.engine_problem(engine, llm, secret_dir)
    if problem:
        return {**result, "skipped_reason": problem}
    rows = []
    if "crypto" in rails:
        rows += workshop.eligible_targets(db, CRYPTO_SOURCES, min_usd, now_ts=now_ts)
    if "devto" in rails:
        # A drafted DEV.to entry stays eligible so that --confirm can publish it.
        statuses = ("discovered", "shortlisted", "qa_passed") if confirm else ("discovered", "shortlisted")
        rows += workshop.eligible_targets(db, DEVTO_SOURCES, min_usd, statuses, now_ts=now_ts)
    rows.sort(key=lambda r: (-r["score"], r["uid"]))
    for row in rows:
        if len(result["attempted"]) >= max(0, int(max_tasks)):
            break
        rail = RAIL_BY_SOURCE[row["source"]]
        if db.has_delivery(rail, row["external_id"]):
            result["skipped"].append({"id": row["external_id"], "reason": "already submitted"})
            continue
        attempt = workshop.Attempt(db, rail, row["external_id"], row["uid"], dry_run=not confirm)
        try:
            item = _package(db, attempt, row, github, llm, http, workdir, secret_dir, engine)
        except (publisher.PublishError, llm_bidder.LLMError, OSError) as exc:
            item = attempt.fail(exc, definite=False)
        result["attempted"].append(item)
        if item["status"] == "submitted":
            db.set_status(row["uid"], "submitted", note=item["submission_url"])
        elif item["status"] == "drafted":
            db.set_status(row["uid"], "qa_passed", note=item["workspace"])
        if notify_fn and item["status"] in ("submitted", "drafted"):
            notify_fn(f"投稿包已就绪：{row['title'][:60]}\n{item.get('submission_url') or item['workspace']}")
    return result
