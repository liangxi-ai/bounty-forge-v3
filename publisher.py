"""Outbound publishing: GitHub repositories and pull requests, DEV.to articles.

The GitHub token reaches git only through ``GIT_CONFIG_*`` environment variables
of the single network command that needs it.  It is never on a command line, in
a URL, in ``.git/config`` or in an error message.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

import qa_gate

GITHUB_API = "https://api.github.com"
DEVTO_API = "https://dev.to/api"
UA = "lx-bounty-loop/4.0"
TIMEOUT = 45
GIT_TIMEOUT = 300
FORK_POLLS = 10
AUTHOR_NAME = "lx-bounty-loop"
AUTHOR_EMAIL = "lx-bounty-loop@users.noreply.github.com"
REPO_RX = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+")
SHA_RX = re.compile(r"[0-9a-f]{40}")


class PublishError(RuntimeError):
    """Publishing failure. ``status`` is None when the outcome is unknown."""

    def __init__(self, message, status=None):
        super().__init__(qa_gate.redact_secrets(message)[:600])
        self.status = status

    @property
    def definite(self):
        """True when the server clearly refused, so nothing was created."""
        return self.status is not None and 400 <= self.status < 500


def _http_json(method, url, payload=None, headers=None, timeout=TIMEOUT):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    hdrs = {"User-Agent": UA, "Accept": "application/json", **(headers or {})}
    if body is not None:
        hdrs["Content-Type"] = "application/json"
    where = f"{method} {urlsplit(url).netloc}{urlsplit(url).path}"
    try:
        with urlopen(Request(url, data=body, headers=hdrs, method=method), timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except HTTPError as exc:
        with exc:
            detail = exc.read()[:300].decode("utf-8", "replace")
        raise PublishError(f"{where} -> HTTP {exc.code} {detail}", exc.code) from exc
    except (URLError, TimeoutError, ConnectionError) as exc:
        raise PublishError(f"{where} unreachable: {getattr(exc, 'reason', exc)}") from exc
    try:
        return json.loads(raw or "{}")
    except ValueError as exc:
        raise PublishError(f"{where} returned non-JSON") from exc


def _run_git(cmd, cwd, env, timeout):
    try:
        proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, errors="replace",
                              stdin=subprocess.DEVNULL, timeout=timeout)
    except FileNotFoundError as exc:
        raise PublishError("git is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise PublishError(f"git timed out after {timeout}s") from exc
    return proc.returncode, proc.stdout, proc.stderr


class GitHubPublisher:
    """GitHub REST plus git, with injectable transports for offline tests."""

    def __init__(self, token=None, http=None, run=None, sleep=time.sleep):
        self._token = (token if token is not None else os.environ.get("GITHUB_TOKEN") or "").strip()
        self._basic = base64.b64encode(f"x-access-token:{self._token}".encode()).decode() if self._token else ""
        self._http = http or _http_json
        self._run = run or _run_git
        self._sleep = sleep
        self._login = ""
        self.author = (AUTHOR_NAME, AUTHOR_EMAIL)

    @property
    def authenticated(self):
        return bool(self._token)

    def __repr__(self):
        return f"GitHubPublisher(authenticated={self.authenticated})"

    # -- transports ------------------------------------------------------
    def api(self, method, path, payload=None):
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self._token:
            headers["Authorization"] = "Bearer " + self._token
        return self._http(method, GITHUB_API + path, payload=payload, headers=headers)

    def git(self, *args, cwd=None, auth=False):
        """Run git without user/system config, hooks, prompts or credential helpers."""
        env = {
            "PATH": os.environ.get("PATH", os.defpath), "HOME": os.devnull, "LANG": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
            "GIT_LFS_SKIP_SMUDGE": "1",
            "GIT_AUTHOR_NAME": self.author[0], "GIT_AUTHOR_EMAIL": self.author[1],
            "GIT_COMMITTER_NAME": self.author[0], "GIT_COMMITTER_EMAIL": self.author[1],
        }
        if auth:
            if not self._token:
                raise PublishError("GITHUB_TOKEN is not set", 401)
            env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                       GIT_CONFIG_VALUE_0="Authorization: Basic " + self._basic)
        # core.symlinks=false checks links out as plain files, so a cloned
        # repository cannot redirect our writes outside the sandbox.
        cmd = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.symlinks=false",
               "-c", "credential.helper=", "-c", "protocol.file.allow=user", *args]
        code, out, err = self._run(cmd, cwd, env, GIT_TIMEOUT)
        if code != 0:
            detail = qa_gate.redact_secrets(err or out, [self._token, self._basic])
            raise PublishError(f"git {args[0]} failed: {detail.strip()[-400:]}")
        return out

    def login(self):
        if not self._login:
            self._login = str(self.api("GET", "/user").get("login") or "")
            if not self._login:
                raise PublishError("GitHub token has no user login", 401)
        return self._login

    # -- repositories ----------------------------------------------------
    def commit_all(self, root, message):
        """Commit everything in ``root``, ignored files included, and return the full SHA."""
        self.git("add", "-A", "-f", cwd=root)
        self.git("commit", "-q", "--allow-empty", "-m", message, cwd=root)
        sha = self.git("rev-parse", "HEAD", cwd=root).strip()
        if not SHA_RX.fullmatch(sha):
            raise PublishError("git returned no commit SHA")
        return sha

    def publish_repo(self, root, name, description, message):
        """Push ``root`` to a public repository we own; returns its URL and exact commit."""
        owner = self.login()
        full = f"{owner}/{name}"
        try:
            repo = self.api("POST", "/user/repos", {"name": name, "description": description, "private": False,
                                                    "has_wiki": False, "auto_init": False})
        except PublishError as exc:
            if exc.status != 422:
                raise
            repo = self.api("GET", f"/repos/{full}")
            # The description is our ownership marker: never push into an unrelated repository.
            if repo.get("description") != description:
                raise PublishError(f"repository {full} already exists and was not created for this task", 409) from exc
        if repo.get("private") is not False:
            raise PublishError(f"repository {full} is not public", 409)
        remote = f"https://github.com/{full}.git"
        self.git("init", "-q", "-b", "main", cwd=root)
        if self.git("ls-remote", "--heads", remote, "main", cwd=root, auth=True).strip():
            self.git("fetch", "-q", "--depth", "1", remote, "main", cwd=root, auth=True)
            self.git("reset", "-q", "--soft", "FETCH_HEAD", cwd=root)
        sha = self.commit_all(root, message)
        self.git("push", "-q", remote, "HEAD:refs/heads/main", cwd=root, auth=True)
        if str(self.api("GET", f"/repos/{full}/commits/{sha}").get("sha") or "") != sha:
            raise PublishError("published commit could not be verified")
        return {"full_name": full, "repo_url": f"https://github.com/{full}", "commit_sha": sha}

    def clone(self, repo, dest):
        if not REPO_RX.fullmatch(str(repo or "")):
            raise PublishError("invalid repository name", 400)
        self.git("clone", "-q", "--depth", "1", "--no-tags", f"https://github.com/{repo}.git", dest)

    # -- issues and pull requests ----------------------------------------
    def issue(self, repo, number):
        if not REPO_RX.fullmatch(str(repo or "")):
            raise PublishError("invalid repository name", 400)
        return self.api("GET", f"/repos/{repo}/issues/{int(number)}")

    def push_fork_branch(self, repo, root, branch, message):
        """Fork ``repo`` and push the working tree as ``branch``; returns head ref and SHA."""
        fork = str(self.api("POST", f"/repos/{repo}/forks", {"default_branch_only": True}).get("full_name") or "")
        if not REPO_RX.fullmatch(fork) or fork.split("/")[0].lower() != self.login().lower():
            raise PublishError("GitHub returned an unexpected fork", 409)
        for attempt in range(FORK_POLLS):
            try:
                self.api("GET", f"/repos/{fork}")
                break
            except PublishError as exc:
                if exc.status != 404 or attempt == FORK_POLLS - 1:
                    raise
                self._sleep(3)
        # A fork that is behind upstream refuses pushes from a shallow clone.
        if self.git("rev-parse", "--is-shallow-repository", cwd=root).strip() == "true":
            self.git("fetch", "-q", "--unshallow", "--no-tags", f"https://github.com/{repo}.git", cwd=root)
        self.git("checkout", "-q", "-b", branch, cwd=root)
        sha = self.commit_all(root, message)
        self.git("push", "-q", f"https://github.com/{fork}.git", f"HEAD:refs/heads/{branch}", cwd=root, auth=True)
        return {"head": f"{fork.split('/')[0]}:{branch}", "fork_url": f"https://github.com/{fork}", "commit_sha": sha}

    def open_pr(self, repo, head, base, title, body):
        resp = self.api("POST", f"/repos/{repo}/pulls",
                        {"title": title[:250], "head": head, "base": base, "body": body,
                         "maintainer_can_modify": True})
        if not resp.get("html_url"):
            raise PublishError("GitHub returned no pull request URL")
        return {"url": str(resp["html_url"]), "number": resp.get("number")}


def publish_devto(title, body_markdown, tags, published, api_key, http=None):
    """Create a DEV.to article, then read a live one back through the public API."""
    http = http or _http_json
    clean_tags = [t for t in (re.sub(r"[^a-z0-9]", "", str(tag).lower()) for tag in tags) if t][:4]
    try:
        resp = http("POST", DEVTO_API + "/articles",
                    payload={"article": {"title": title[:128], "body_markdown": body_markdown,
                                         "published": bool(published), "tags": clean_tags}},
                    headers={"api-key": api_key, "Accept": "application/vnd.forem.api-v1+json"})
    except PublishError as exc:
        raise PublishError(qa_gate.redact_secrets(str(exc), [api_key]), exc.status) from None
    article_id = resp.get("id")
    if not article_id:
        raise PublishError("DEV.to returned no article id")
    result = {"id": article_id, "url": str(resp.get("url") or ""), "published": bool(published),
              "verified": False, "verify_error": ""}
    if published:
        try:
            seen = http("GET", f"{DEVTO_API}/articles/{quote(str(article_id), safe='')}")
            result["verified"] = str(seen.get("id")) == str(article_id)
            result["url"] = str(seen.get("url") or result["url"])
        except PublishError as exc:
            result["verify_error"] = str(exc)
    return result
