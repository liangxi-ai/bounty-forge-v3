"""Rail B: solve open GitHub bounty issues and open pull requests."""
from __future__ import annotations

import difflib
import json
import os
import re

import llm_bidder
import mogong_runner
import publisher
import qa_gate
import scoring
import workshop

RAIL = "github"
MAX_CHANGED_FILES = 10
MAX_CHANGED_LINES = 400
CONTEXT_FILES = 12
CONTEXT_FILE_CHARS = 30_000
TREE_ENTRIES = 300
PROTECTED_RX = re.compile(
    r"(^|/)(\.github|\.gitlab|\.circleci|node_modules|vendor)/|(^|/)(package-lock\.json|yarn\.lock"
    r"|pnpm-lock\.yaml|poetry\.lock|uv\.lock|Cargo\.lock|go\.sum|LICENSE[^/]*|CODEOWNERS|\.gitmodules)$", re.I)
TEST_RX = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]+$|[._-](test|spec)\.[a-z]+$", re.I)
POLICY_FILES = ("CONTRIBUTING.md", ".github/CONTRIBUTING.md", "AI_POLICY.md", "README.md")
AI_POLICY_RX = re.compile(
    r"\b(?:do not|don't|will not|won't|cannot|not)\s+(?:accept|allow|submit|permit)\b[^.\n]{0,60}"
    r"\b(?:ai|llm|bot)\b|\b(?:ai|llm|bot)[\s-](?:generated|written|authored)\b[^.\n]{0,60}"
    r"\b(?:closed|rejected|banned|prohibited|not (?:accepted|allowed|permitted))", re.I)
BOARD_REPO_RX = re.compile(
    r"(?:^|/)(?:bounty[-_]?board|bounty[-_]?plaza|floky[-_]?board|bounty[-_]?bot|bounties|open[-_]?bounties|task[-_]?board)(?:$|[-_])", re.I)
EXTERNAL_TARGET_RX = re.compile(
    r"(?:target|source|upstream)\s+(?:repo(?:sitory)?|project)\s*[:：]?\s*"
    r"(?:https?://github\.com/)?([A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+)"
    r"|(?:open|submit)\s+(?:your\s+)?(?:a\s+)?pr\s+(?:in|to|against)\s+"
    r"(?:https?://github\.com/)?([A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+)", re.I)
ACTIVATION_RX = re.compile(
    r"wait(?:ing)?\s+for\s+[^.\n]{0,40}(?:activation|assignment|approval)"
    r"|explicit\s+maintainer\s+(?:activation|approval|assignment)"
    r"|(?:must|need\s+to|please)\s+be\s+(?:assigned|activated|approved)\s+(?:first|before)"
    r"|do\s+not\s+(?:open|submit|start)\s+(?:a\s+)?(?:pr|pull\s+request|work)\s+(?:until|before)\s+(?:being\s+)?(?:assigned|activated|approved)"
    r"|(?:comment|post|reply)\s+[^.\n]{0,40}(?:/attempt|/claim|to\s+claim|a\s+plan\s+and\s+wait)"
    r"|before\s+(?:starting|beginning)\s+(?:any\s+)?paid\s+work",
    re.I)
ACTIVATED_RX = re.compile(
    r"approved\s+activation|has\s+been\s+activated|owner\s+has\s+approved\s+activation"
    r"|(?:^|\s)/(?:attempt|claim)\b"
    r"|assigned\s+to\s+@[\w-]+"
    r"|slot\s+(?:is\s+)?(?:claimed|taken|reserved|activated)"
    r"|bounty\s+(?:has\s+been\s+)?(?:claimed|awarded)",
    re.I)
INSTRUCTIONS = (
    "Fix the issue with the smallest correct change to this repository. Follow its existing style. Add or extend "
    "at least one automated test that fails without the fix. Do not remove or change existing test lines, touch CI, "
    f"lock files or licences, or reformat unrelated code. At most {MAX_CHANGED_FILES} files and "
    f"{MAX_CHANGED_LINES} changed lines."
)


def _read(path, limit=CONTEXT_FILE_CHARS):
    """File text, or None for binary, linked or oversized files."""
    if os.path.islink(path) or os.path.getsize(path) > limit:
        return None
    with open(path, "rb") as fh:
        raw = fh.read()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def relevant_files(root, issue_text):
    """Files most likely to matter: named in the issue first, then by shared words."""
    words = {w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", issue_text)}
    ranked = []
    for rel in qa_gate.list_files(root):
        if PROTECTED_RX.search(rel) or os.path.splitext(rel)[1].lower() not in qa_gate.SOURCE_EXTENSIONS:
            continue
        text = _read(os.path.join(root, rel))
        if text is None:
            continue
        named = rel in issue_text or os.path.basename(rel) in issue_text
        overlap = len(words & {w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", text)})
        ranked.append((-1000 * named - overlap, rel, text))
    ranked.sort(key=lambda r: r[:2])
    return {rel: text for _, rel, text in ranked[:CONTEXT_FILES]}


def make_guard(root):
    """Reject oversized or out-of-bounds patches before they touch the clone."""
    originals = {}

    def guard(files):
        if len(files) > MAX_CHANGED_FILES:
            return f"patch touches {len(files)} files, limit {MAX_CHANGED_FILES}"
        changed = 0
        for rel, content in files.items():
            if PROTECTED_RX.search(rel) or qa_gate.is_forbidden_artifact(rel):
                return f"patch may not touch {rel}"
            if rel not in originals:
                path = os.path.join(root, rel)
                originals[rel] = "" if not os.path.lexists(path) else _read(path, 1_000_000)
            if originals[rel] is None:
                return f"{rel} is binary, linked or too large to edit"
            added = removed = 0
            for line in difflib.ndiff(originals[rel].splitlines(), content.splitlines()):
                added += line.startswith("+ ")
                removed += line.startswith("- ")
            if removed and TEST_RX.search(rel):
                return f"existing test lines in {rel} may not be changed or removed"
            changed += added + removed
        if changed > MAX_CHANGED_LINES:
            return f"patch changes {changed} lines, limit {MAX_CHANGED_LINES}"
        if not any(TEST_RX.search(rel) for rel in files):
            return "patch has no automated test"
        return ""

    return guard


def _issue_problem(issue, repo=""):
    if issue.get("state") != "open" or issue.get("pull_request"):
        return "issue is not open"
    if issue.get("locked"):
        return "issue is locked"
    if issue.get("assignees") or issue.get("assignee"):
        return "issue is already assigned"
    if repo and BOARD_REPO_RX.search(repo):
        return f"repository {repo} looks like a bounty board, not a source repo"
    body = str(issue.get("body") or "")
    if repo:
        m_ext = EXTERNAL_TARGET_RX.search(body)
        if m_ext:
            target_repo = (m_ext.group(1) or m_ext.group(2) or "").rstrip(".,;)")
            if target_repo and target_repo.lower() != repo.lower():
                return f"issue targets external repository {target_repo}, not {repo}"
    if ACTIVATION_RX.search(body):
        return "issue requires explicit maintainer activation or assignment before work"
    text = f"{issue.get('title') or ''}\n{body}"
    result = scoring.score_opportunity({"title": text, "category": "bounty", "reward_usd": 1})
    flags = [f for f in result["trap_flags"] if f.startswith(("geo:", "kyc:", "ai:", "deposit:"))]
    return "issue terms: " + ", ".join(flags) if flags else ""


def _comments_problem(github, repo, number, issue=None):
    """Fail-closed check: reject slots already claimed/activated in comments (including >100-comment tail)."""
    total = int((issue or {}).get("comments") or 0)
    pages = [1]
    if total > 100:
        pages.append((total + 99) // 100)
    for page in pages:
        qs = f"?per_page=100&page={page}" if page > 1 else "?per_page=100"
        try:
            comments = github.api("GET", f"/repos/{repo}/issues/{number}/comments{qs}")
        except Exception as exc:
            return f"could not verify issue comments (fail-closed): {exc}"
        if not isinstance(comments, list):
            return "unexpected issue comments payload (fail-closed)"
        for comment in comments:
            if ACTIVATED_RX.search(str((comment or {}).get("body") or "")):
                return "slot already claimed or activated to another contributor"
    return ""


def _open_pr_problem(github, repo, number):
    """Fail-closed check: skip when another open pull request already addresses this issue."""
    try:
        pulls = github.api("GET", f"/repos/{repo}/pulls?state=open&per_page=50")
    except Exception as exc:
        return f"could not verify open pull requests (fail-closed): {exc}"
    if not isinstance(pulls, list):
        return "unexpected pull requests payload (fail-closed)"
    ref_rx = re.compile(rf"(?:^|[^A-Za-z0-9_])#{int(number)}(?:\b|$)")
    for pr in pulls:
        pr_text = f"{(pr or {}).get('title') or ''}\n{(pr or {}).get('body') or ''}"
        if ref_rx.search(pr_text):
            return f"open pull request already references #{number}"
    return ""


def _policy_problem(root):
    for name in POLICY_FILES:
        path = os.path.join(root, name)
        if os.path.isfile(path) and AI_POLICY_RX.search(_read(path, 1_000_000) or ""):
            return f"{name} does not accept AI contributions"
    return ""


def pr_body(number, title, files, report):
    wallets = workshop.wallet_lines()
    lines = [
        "_This pull request was created by an AI agent (lx-bounty-loop) on behalf of its operator._", "",
        f"Fixes #{number}", "", f"Addresses \"{title}\".", "", "## Changed files", "",
        *(f"- `{f}`" for f in sorted(files)), "", "## Verification", "",
        "Existing and new tests were run locally on this exact patch:", "",
        "````text", report["test_output"][-3000:], "````",
    ]
    if wallets:
        lines += ["", "## Bounty payout address (public)", "", *wallets]
    return qa_gate.redact_secrets("\n".join(lines) + "\n")


def _solve(attempt, row, github, llm, workdir, timeout, engine, secret_dir):
    raw = json.loads(row["raw_json"] or "{}")
    repo, number = str(raw.get("repo") or ""), raw.get("number")
    if not repo or not number:
        return attempt.finish("failed", "opportunity has no repository or issue number")
    issue = github.issue(repo, number)
    problem = _issue_problem(issue, repo=repo)
    if problem:
        return attempt.finish("failed", problem)
    problem = _comments_problem(github, repo, number, issue=issue)
    if problem:
        return attempt.finish("failed", problem)
    problem = _open_pr_problem(github, repo, number)
    if problem:
        return attempt.finish("failed", problem)
    root = workshop.workspace("github", f"{repo}-{number}", workdir)
    out_dir = os.path.dirname(root)
    attempt.item["workspace"] = out_dir
    github.clone(repo, root)
    problem = _policy_problem(root)
    if problem:
        return attempt.finish("failed", problem)
    baseline = qa_gate.gate_tests(root, timeout)
    if not baseline["passed"]:
        return attempt.finish("failed", "tests do not pass before any change: " + baseline["findings"][0]["detail"])

    title = str(issue.get("title") or "")
    text = f"{title}\n{issue.get('body') or ''}"
    brief = {"instructions": INSTRUCTIONS, "title": title, "description": str(issue.get("body") or ""),
             "repository_files": qa_gate.list_files(root)[:TREE_ENTRIES]}
    result = mogong_runner.solve(engine, brief, root, llm, existing=relevant_files(root, text),
                                 guard=make_guard(root), repo=True, secret_dir=secret_dir)
    attempt.item["engine"] = result["engine"]
    if not result["passed"]:
        return attempt.finish("qa_failed", result["error"], qa_passed=False)

    base = github.git("rev-parse", "--abbrev-ref", "HEAD", cwd=root).strip()
    github.git("add", "-A", "-f", cwd=root)
    patch = github.git("diff", "--cached", "--binary", cwd=root)
    # The staged set must be exactly what QA looked at, whatever .gitignore or tests did.
    staged = set(github.git("diff", "--cached", "--name-only", "-z", cwd=root).split("\0")) - {""}
    if not patch.strip() or not staged <= set(result["files"]):
        return attempt.finish("qa_failed", "staged changes do not match the verified files", qa_passed=False)
    if qa_gate.scan_text(patch):
        return attempt.finish("qa_failed", "patch contains a secret", qa_passed=False)
    body = pr_body(number, title, staged, result["report"])
    pr_title = f"Fix #{number}: {title}"
    workshop.write_files(out_dir, {"changes.patch": patch, "PR_DRAFT.md": f"# {pr_title}\n\n{body}"})
    attempt.note(qa_passed=True)
    if attempt.dry_run:
        return attempt.finish("drafted")

    attempt.claim()
    try:
        pushed = github.push_fork_branch(repo, root, f"bounty/issue-{number}", pr_title)
    except publisher.PublishError as exc:
        return attempt.fail(exc)
    attempt.note(repo_url=pushed["fork_url"], commit_sha=pushed["commit_sha"])
    try:
        opened = github.open_pr(repo, pushed["head"], base, pr_title, body)
    except publisher.PublishError as exc:
        return attempt.fail(exc, definite=exc.definite)
    return attempt.finish("submitted", submission_url=opened["url"])


def run_github_bounty_autopilot(db, github=None, llm=None, max_tasks=2, max_prs_per_day=2, min_usd=50.0,
                                confirm=False, notify_fn=None, workdir=None, now_ts=None,
                                timeout=qa_gate.DEFAULT_TEST_TIMEOUT, engine="auto", secret_dir=None):
    """Draft patches for eligible bounty issues; open pull requests only with ``confirm``."""
    result = {"rail": RAIL, "dry_run": not confirm, "attempted": [], "skipped": []}
    llm = llm or llm_bidder.LLMClient()
    github = github or publisher.GitHubPublisher()
    problem = mogong_runner.engine_problem(engine, llm, secret_dir)
    if problem:
        return {**result, "skipped_reason": problem}
    if confirm and not github.authenticated:
        return {**result, "skipped_reason": "GITHUB_TOKEN is not set"}
    for row in workshop.eligible_targets(db, (RAIL,), min_usd, now_ts=now_ts):
        if len(result["attempted"]) >= max(0, int(max_tasks)):
            break
        if confirm and db.count_daily_submissions(RAIL, now_ts=now_ts) >= int(max_prs_per_day):
            result["skipped_reason"] = "daily pull request cap reached"
            break
        if db.has_delivery(RAIL, row["external_id"], any_attempt=True):
            result["skipped"].append({"id": row["external_id"], "reason": "already attempted"})
            continue
        try:
            raw_repo = str(json.loads(row["raw_json"] or "{}").get("repo") or "")
        except ValueError:
            raw_repo = ""
        if raw_repo and BOARD_REPO_RX.search(raw_repo):
            result["skipped"].append({"id": row["external_id"], "reason": f"bounty board repo: {raw_repo}"})
            continue
        attempt = workshop.Attempt(db, RAIL, row["external_id"], row["uid"], dry_run=not confirm)
        try:
            item = _solve(attempt, row, github, llm, workdir, timeout, engine, secret_dir)
        except (publisher.PublishError, llm_bidder.LLMError, OSError, ValueError) as exc:
            item = attempt.fail(exc, definite=False)
        result["attempted"].append(item)
        if item["status"] == "submitted":
            db.set_status(row["uid"], "submitted", note=item["submission_url"])
            if notify_fn:
                notify_fn(f"GitHub 赏金 PR 已提交：{row['title'][:60]}\n{item['submission_url']}")
    return result
