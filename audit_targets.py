"""Networked half of the audit pipeline: choose a program, clone its public repository, pin the scope.

Every URL here comes from a third party. Only ``https://github.com/<owner>/<repo>`` is ever
contacted, and that rule covers the submodules a repository asks for.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import Counter
from urllib.parse import urlsplit

import llm_bidder
import publisher
import qa_gate
import scoring
import workshop

PLATFORMS = ("immunefi", "cantina", "code4rena")
OPEN_STATUSES = ("discovered", "shortlisted")
COOLDOWN_DAYS = 7
MAX_REPO_TRIES = 3
MAX_SUBMODULES = 40
SUBMODULE_DEPTH = 3
MAX_SCOPE_FILES = 400
SCOPE_FILE = "SCOPE.json"
REF_RX = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._-]*")
OUT_OF_SCOPE_PARTS = frozenset({
    "test", "tests", "script", "scripts", "mock", "mocks", "lib", "libs", "node_modules", "interfaces",
    "interface", "out", "cache", "artifacts", "examples", "certora", "echidna", "deprecated",
})


class AuditError(RuntimeError):
    """Target or pipeline failure. Never carries a secret."""

    def __init__(self, message):
        super().__init__(qa_gate.redact_secrets(message)[:600])


def parse_repo_url(url):
    """``(owner/repo, ref, path)`` of a public GitHub link; anything else raises."""
    text = str(url or "").strip()
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError as exc:
        raise AuditError("invalid repository URL") from exc
    # Comparing netloc, not hostname, also refuses user:password@ and :port forms.
    if parts.scheme != "https" or parts.netloc.lower() != "github.com" or port or re.search(r"[\\\s%\x00-\x1f]", text):
        raise AuditError("repository URL must be https://github.com/<owner>/<repo>")
    names = [p for p in parts.path.split("/") if p]
    repo = "/".join(names[:2]).removesuffix(".git")
    if len(names) < 2 or ".." in names or not publisher.REPO_RX.fullmatch(repo) or repo.endswith(("/.", "/..")):
        raise AuditError("invalid repository name")
    if len(names) >= 4 and names[2] in ("tree", "blob"):
        if not REF_RX.fullmatch(names[3]):
            raise AuditError("invalid repository ref")
        return repo, names[3], "/".join(names[4:])
    return repo, "", ""


def repo_candidates(row):
    """Repositories a program names, as ``{repo, ref, paths}``, most referenced first."""
    try:
        raw = json.loads(row.get("raw_json") or "{}")
    except ValueError:
        raw = {}
    urls = list(raw.get("repo_urls") or []) if isinstance(raw, dict) else []
    if row.get("source") == "code4rena":
        urls.append(row.get("url"))
    grouped = {}
    for url in urls:
        try:
            repo, ref, path = parse_repo_url(url)
        except AuditError:
            continue
        # Links to non-Solidity files are documentation, not contract scope.
        if os.path.splitext(path)[1] and not path.endswith(".sol"):
            continue
        entry = grouped.setdefault(repo.lower(), {"repo": repo, "refs": Counter(), "paths": [], "links": 0})
        entry["links"] += 1
        entry["refs"][ref] += 1
        entry["paths"].append(path)
    ranked = sorted(grouped.values(), key=lambda e: -e["links"])
    return [{"repo": e["repo"], "ref": e["refs"].most_common(1)[0][0],
             # One link to the whole repository puts all of it in scope.
             "paths": [] if "" in e["paths"] else sorted(set(e["paths"]))} for e in ranked]


def deposit_warning(row, flags):
    """Human-readable join of the deposit/pay-to-submit warnings of one target; empty when free."""
    try:
        warnings = json.loads(row.get("warnings_json") or "[]")
    except ValueError:
        warnings = []
    related = [str(w) for w in warnings
               if any(term in str(w).lower() for term in ("垫资", "刷量", "付费", "押金", "deposit", "pay to submit"))]
    if "deposit:volume" in flags:
        related.append("目标要求先垫资或刷交易量")
    return "；".join(dict.fromkeys(related))


def pick_targets(db, limit=5, min_usd=1000.0, confirm=False, now_ts=None, allow_deposit=False):
    """Open audit programs with a public repository, best first, skipping recently audited ones.

    ``allow_deposit`` lets a manually paid, offline audit pass through programs whose rules require
    a deposit or pay-to-submit. It never lifts KYC, geo or AI exclusions.
    """
    now = int(time.time() if now_ts is None else now_ts)
    rows = db._rows("SELECT * FROM opportunities WHERE source IN (?, ?, ?) AND status IN (?, ?) "
                    "AND COALESCE(kyc_required, 0) = 0", (*PLATFORMS, *OPEN_STATUSES))
    picked = []
    for row in rows:
        # Code4rena publishes its repositories before the pot is known.
        unknown_ok = row["source"] == "code4rena"
        if not unknown_ok and (row["reward_usd"] or 0) < float(min_usd):
            continue
        try:
            known = json.loads(row["warnings_json"] or "[]")
        except ValueError:
            known = []
        result = scoring.score_opportunity({**row, "warnings": known}, now_ts=now)
        flags = [f for f in result["trap_flags"] if not (unknown_ok and f == "reward:unknown")]
        blocking = [f for f in flags if f.startswith(workshop.BLOCKING_FLAGS)
                    and not (allow_deposit and f == "deposit:volume")]
        if "expired" in flags or blocking:
            continue
        # A dry run never holds back a confirmed one.
        recent = [a for a in db.list_audits(opp_uid=row["uid"]) if a["updated_at"] > now - COOLDOWN_DAYS * 86400
                  and not (confirm and a["dry_run"])]
        candidates = repo_candidates(row)
        if recent or not candidates:
            continue
        picked.append({**row, "score": result["score"], "repos": candidates,
                       "deposit_warning": deposit_warning(row, flags)})
    picked.sort(key=lambda r: (-r["score"], -(r["reward_usd"] or 0), r["uid"]))
    return picked[:max(0, int(limit))]


def _sync_submodules(github, root, depth=0):
    """Fetch dependencies level by level, so that each URL is checked before git contacts it."""
    listing = os.path.join(root, ".gitmodules")
    if depth >= SUBMODULE_DEPTH or not os.path.isfile(listing) or os.path.islink(listing):
        return
    out = github.git("config", "-f", ".gitmodules", "-z", "--get-regexp", r"^submodule\..*\.(url|path)$", cwd=root)
    modules = {}
    for record in filter(None, out.split("\0")):
        key, _, value = record.partition("\n")
        name, _, field = key.rpartition(".")
        modules.setdefault(name, {})[field.lower()] = value
    if len(modules) > MAX_SUBMODULES:
        raise AuditError("repository has too many submodules")
    for module in modules.values():
        parse_repo_url(module.get("url"))
        path = llm_bidder.safe_rel_path(module.get("path"))
        github.git("submodule", "update", "-q", "--init", "--depth", "1", "--", path, cwd=root)
        _sync_submodules(github, os.path.join(root, path), depth + 1)


def _listed(root, name):
    """Paths in a Code4rena ``scope.txt`` / ``out_of_scope.txt``, or None when there is no such file."""
    path = os.path.join(root, name)
    if not os.path.isfile(path) or os.path.islink(path):
        return None
    with open(path, encoding="utf-8", errors="replace") as fh:
        return {line.strip().removeprefix("./") for line in fh if line.strip()}


def extract_scope(root, paths=()):
    """In-scope Solidity files as ``[{path, sha256, lines}]``."""
    allowed, excluded = _listed(root, "scope.txt"), _listed(root, "out_of_scope.txt") or set()
    scope = []
    for rel in qa_gate.list_files(root):
        full = os.path.join(root, rel)
        if not rel.endswith(".sol") or os.path.islink(full) or rel in excluded:
            continue
        if allowed is not None:
            if rel not in allowed:
                continue
        elif OUT_OF_SCOPE_PARTS & set(rel.lower().split("/")[:-1]) or rel.endswith((".t.sol", ".s.sol")):
            continue
        if paths and not any(rel == p or rel.startswith(p.rstrip("/") + "/") for p in paths):
            continue
        with open(full, "rb") as fh:
            blob = fh.read()
        scope.append({"path": rel, "sha256": hashlib.sha256(blob).hexdigest(), "lines": blob.count(b"\n") + 1})
    return scope[:MAX_SCOPE_FILES]


def sync_target(row, github=None, workdir=None):
    """Clone the first repository with Solidity in scope, pin its commit and write ``SCOPE.json``.

    Returns ``{repo, repo_url, commit_sha, project, out_dir, scope}``.
    """
    github = github or publisher.GitHubPublisher()
    problems = []
    for candidate in (row.get("repos") or repo_candidates(row))[:MAX_REPO_TRIES]:
        repo, ref = candidate["repo"], candidate["ref"]
        root = workshop.workspace("audits", f"{row['uid']}-{row['title']}", workdir)
        try:
            github.clone(repo, root)
            if ref:
                github.git("fetch", "-q", "--depth", "1", "--no-tags", f"https://github.com/{repo}.git", ref, cwd=root)
                github.git("checkout", "-q", "--detach", "FETCH_HEAD", cwd=root)
            sha = github.git("rev-parse", "HEAD", cwd=root).strip()
            scope = extract_scope(root, candidate["paths"])
            if not scope:
                problems.append(f"{repo}: no Solidity in scope")
                continue
            _sync_submodules(github, root)
        except (publisher.PublishError, llm_bidder.LLMError, AuditError) as exc:
            problems.append(f"{repo}: {exc}")
            continue
        if not publisher.SHA_RX.fullmatch(sha):
            raise AuditError("git returned no commit SHA")
        target = {"repo": repo, "repo_url": f"https://github.com/{repo}", "commit_sha": sha, "scope": scope}
        out_dir = os.path.dirname(root)
        with open(os.path.join(out_dir, SCOPE_FILE), "w", encoding="utf-8") as fh:
            json.dump({"opportunity": row["uid"], "platform": row["source"], **target}, fh, indent=2)
        return {**target, "project": root, "out_dir": out_dir}
    raise AuditError("; ".join(problems) or "program names no public GitHub repository")
