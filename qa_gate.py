"""Four-gate quality and security verification for every outgoing deliverable.

Gate 1 secrets, Gate 2 syntax, Gate 3 tests, Gate 4 completeness.  Reports name
the rule, file and line of a finding but never the matched value.
"""
from __future__ import annotations

import fnmatch
import json
import os
import py_compile
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import warnings
from urllib.parse import urlsplit

GATE_NAMES = ("secrets", "syntax", "tests", "completeness")
DEFAULT_TEST_TIMEOUT = 180
CHECK_TIMEOUT = 30
MAX_SCAN_BYTES = 20 * 1024 * 1024
EXCERPT_CHARS = 4000
MIN_README_CHARS = 40
MIN_SECRET_CHARS = 8
SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".pytest_cache", ".venv", "venv"})
SOURCE_EXTENSIONS = frozenset({
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".html", ".css", ".go", ".rs", ".java",
    ".kt", ".c", ".h", ".cc", ".cpp", ".cs", ".rb", ".php", ".swift", ".sh", ".sql", ".sol",
    ".vue", ".svelte", ".lua", ".gd", ".glsl", ".scad",
})
FORBIDDEN_ARTIFACTS = (
    ".env", ".env.*", "*.env", "*.key", "*.pem", "*.p12", "*.pfx", "*.db", "*.db-*",
    "*.sqlite", "*.sqlite3", "id_rsa", "id_ed25519", ".npmrc", ".pypirc", ".netrc",
)
ALLOWED_ARTIFACTS = (".env.example", ".env.sample", ".env.template")
SECRET_ENV_RX = re.compile(r"(?:_API_KEY|_TOKEN|_SECRET|_KEY|_PASSWORD)(?:_\d+)?$", re.I)

_KEY_START = r"(?<![A-Za-z0-9])"
SECRET_RULES = (
    # A digit is required so CSS class names such as "sk-" spinners do not match.
    ("openai_style_key", re.compile(_KEY_START + r"sk-(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{16,}")),
    ("tavily_key", re.compile(_KEY_START + r"tvly-[A-Za-z0-9_-]{12,}")),
    ("wtk_token", re.compile(_KEY_START + r"wtk_[A-Za-z0-9_-]{12,}")),
    ("clawhunt_key", re.compile(_KEY_START + r"cph_[A-Za-z0-9]{16,}")),
    ("github_token", re.compile(_KEY_START + r"(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("google_api_key", re.compile(_KEY_START + r"AIza[A-Za-z0-9_-]{20,}")),
    ("aws_access_key", re.compile(_KEY_START + r"AKIA[A-Z0-9]{16}(?![A-Za-z0-9])")),
    ("private_key_pem", re.compile("-----BEGIN " r"(?:[A-Z0-9]+ )*PRIVATE " "KEY(?: BLOCK)?-----"
                                   r"(?:[\s\S]*?-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----)?")),
    ("raw_private_key", re.compile(r"(?i)(?:private|secret)[_\s-]?key[\"'\s:=]{1,6}(?:0x)?[0-9a-f]{64}(?![0-9a-f])")),
    ("seed_phrase", re.compile(r"(?i)(?:seed[\s_-]?phrase|mnemonic|recovery[\s_-]?phrase)[\"'`\s:=]{1,8}"
                               r"(?-i:(?:[a-z]{3,8}[ ,]+){11,23}[a-z]{3,8})(?![a-z])")),
    ("seed_phrase", re.compile(r"([\"'`])(?:(?:[a-z]{3,8} ){11}|(?:[a-z]{3,8} ){23})[a-z]{3,8}\1")),
)
AUTH_HEADER_RX = re.compile(r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?(?:basic|bearer|token)\s+)[^\s\"']+")
ANSI_RX = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
ACCEPTANCE_SABOTAGE_RX = re.compile(
    r"部分满足|未满足|尚未实现|未实现|\bNOT\s+MET\b|\bPARTIALLY\s+MET\b|\bTODO\b|\bFIXME\b",
    re.I,
)
RASTER_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
ASSET_REF_EXTENSIONS = frozenset({
    ".html", ".htm", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".css", ".scss",
    ".vue", ".svelte", ".py", ".json", ".gd", ".lua", ".xml", ".yaml", ".yml",
})

ASSET_KINDS = frozenset({
    "github_repo", "github_pr", "video_demo", "image", "web_page", "model_3d", "audio",
    "dataset", "design", "archive", "doc", "report", "other",
})
GATED_HOSTS = (
    "drive.google.com", "docs.google.com", "dropbox.com", "onedrive.live.com", "1drv.ms",
    "sharepoint.com", "pan.baidu.com", "aliyundrive.com", "alipan.com", "lanzou.com",
    "mega.nz", "box.com", "icloud.com", "wetransfer.com", "pan.quark.cn",
)
_SOLUTION_FIELDS = frozenset({
    "solution_text", "attachments", "assets", "github_pr_url", "github_pr_number",
    "token_usage", "estimated_cost", "tool_calls", "duration_seconds",
})


# ---- secrets -----------------------------------------------------------------
def configured_secrets(extra=()):
    """Secret values visible to this process, longest first so redaction is total."""
    values = {v.strip() for k, v in os.environ.items() if SECRET_ENV_RX.search(k)}
    values.update(str(v).strip() for v in extra or () if v)
    return sorted((v for v in values if len(v) >= MIN_SECRET_CHARS), key=lambda v: (-len(v), v))


def redact_secrets(text, secrets=None):
    """Mask configured secret values and every recognised key shape."""
    out = str(text or "")
    for value in configured_secrets(secrets or ()):
        out = out.replace(value, "***")
    out = AUTH_HEADER_RX.sub(r"\1***", out)
    for _, rx in SECRET_RULES:
        out = rx.sub("***", out)
    return out


def scan_text(text, secrets=None):
    """``[(rule, line)]`` for each secret found in ``text``."""
    body = str(text or "")
    hits = set()
    for rule, rx in SECRET_RULES:
        hits.update((rule, body.count("\n", 0, m.start()) + 1) for m in rx.finditer(body))
    for value in configured_secrets(secrets or ()):
        pos = body.find(value)
        if pos >= 0:
            hits.add(("configured_secret", body.count("\n", 0, pos) + 1))
    return sorted(hits, key=lambda h: (h[1], h[0]))


# ---- file discovery ----------------------------------------------------------
def list_files(root, only=None):
    """Relative POSIX paths under ``root``; ``only`` restricts the result."""
    if only is not None:
        return sorted({str(p).replace(os.sep, "/") for p in only if os.path.lexists(os.path.join(root, p))})
    found = []
    for base, dirs, files in os.walk(root):
        links = [d for d in dirs if os.path.islink(os.path.join(base, d))]
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and d not in links)
        for name in files + links:
            found.append(os.path.relpath(os.path.join(base, name), root).replace(os.sep, "/"))
    return sorted(found)


def is_forbidden_artifact(rel_path):
    name = os.path.basename(str(rel_path)).lower()
    if name in ALLOWED_ARTIFACTS:
        return False
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in FORBIDDEN_ARTIFACTS)


def _gate(number, findings, **details):
    return {"gate": number, "name": GATE_NAMES[number - 1], "passed": not findings,
            "findings": findings, **details}


# ---- gate 1 ------------------------------------------------------------------
def gate_secrets(root, secrets=None, only=None):
    findings = []
    files = list_files(root, only)
    for rel in files:
        path = os.path.join(root, rel)
        # A link could publish a file from outside the deliverable.
        if os.path.islink(path):
            findings.append({"path": rel, "rule": "symlink", "line": 0})
            continue
        if os.path.getsize(path) > MAX_SCAN_BYTES:
            findings.append({"path": rel, "rule": "too_large_to_scan", "line": 0})
            continue
        with open(path, "rb") as fh:
            text = fh.read().decode("utf-8", "replace")
        findings.extend({"path": rel, "rule": rule, "line": line} for rule, line in scan_text(text, secrets))
    return _gate(1, findings, files_scanned=len(files))


# ---- subprocess choke point --------------------------------------------------
def _clean_env(root, home):
    """Untrusted code never inherits the parent environment, which holds credentials."""
    return {
        "PATH": os.environ.get("PATH", os.defpath), "HOME": home, "TMPDIR": home,
        "LANG": "C.UTF-8", "PYTHONPATH": root, "PYTHONDONTWRITEBYTECODE": "1",
        "CI": "1", "NO_COLOR": "1",
    }


def _run(cmd, cwd, timeout, env):
    """Run ``cmd`` in its own process group; returns ``(code, output, timed_out)``."""
    try:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as exc:
        return 127, f"{cmd[0]}: {exc.strerror}", False
    timed_out = False
    try:
        out, _ = proc.communicate(timeout=max(1, timeout))
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, _ = proc.communicate()
    return proc.returncode, out.decode("utf-8", "replace"), timed_out


def _excerpt(text, root, secrets, limit=EXCERPT_CHARS):
    clean = ANSI_RX.sub("", redact_secrets(text, secrets)).replace(root, ".").strip()
    return clean if len(clean) <= limit else "...\n" + clean[-limit:]


# ---- gate 2 ------------------------------------------------------------------
def _check_python(path, scratch):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            py_compile.compile(path, cfile=os.path.join(scratch, "out.pyc"), doraise=True)
    except (py_compile.PyCompileError, ValueError) as exc:
        return str(exc)
    return ""


def _check_js(path, node, scratch):
    env = _clean_env(scratch, scratch)
    code, out, _ = _run([node, "--check", path], scratch, CHECK_TIMEOUT, env)
    if code == 0:
        return ""
    with open(path, encoding="utf-8", errors="replace") as fh:
        source = fh.read()
    # Browser modules use .js too, which node parses as CommonJS by default.
    if path.endswith(".js") and re.search(r"^\s*(?:import|export)\b", source, re.M):
        module = os.path.join(scratch, "check.mjs")
        with open(module, "w", encoding="utf-8") as fh:
            fh.write(source)
        code, out, _ = _run([node, "--check", module], scratch, CHECK_TIMEOUT, env)
        if code == 0:
            return ""
    return out


def gate_syntax(root, only=None, secrets=None):
    findings, checked = [], 0
    node = shutil.which("node")
    skipped_js = 0
    with tempfile.TemporaryDirectory(prefix="qa-syntax-") as scratch:
        for rel in list_files(root, only):
            path, ext = os.path.join(root, rel), os.path.splitext(rel)[1].lower()
            if os.path.islink(path):
                continue
            error = ""
            if ext == ".py":
                error = _check_python(path, scratch)
            elif ext in (".js", ".mjs", ".cjs"):
                if not node:
                    skipped_js += 1
                    continue
                error = _check_js(path, node, scratch)
            # tsconfig/jsconfig are JSON-with-comments by specification.
            elif ext == ".json" and not re.match(r"(?:ts|js)config", os.path.basename(rel)):
                try:
                    with open(path, encoding="utf-8-sig") as fh:
                        json.load(fh)
                except ValueError as exc:
                    error = str(exc)
            else:
                continue
            checked += 1
            if error:
                findings.append({"path": rel, "rule": "syntax", "detail": _excerpt(error, root, secrets, 400)})
    return _gate(2, findings, files_checked=checked, js_skipped=skipped_js)


# ---- gate 3 ------------------------------------------------------------------
def _pytest_available():
    code, _, _ = _run([sys.executable, "-c", "import pytest"], tempfile.gettempdir(), CHECK_TIMEOUT,
                      _clean_env(tempfile.gettempdir(), tempfile.gettempdir()))
    return code == 0


def _needs_pytest(root, tests):
    for rel in tests:
        with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as fh:
            source = fh.read()
        if re.search(r"^\s*(?:import|from)\s+pytest\b", source, re.M) or "TestCase" not in source:
            return True
    return False


def detect_test_commands(root):
    """``(commands, problem)`` for the project's own suites."""
    commands = []
    package = os.path.join(root, "package.json")
    if os.path.isfile(package):
        try:
            with open(package, encoding="utf-8-sig") as fh:
                data = json.load(fh)
        except ValueError:
            data = {}
        data = data if isinstance(data, dict) else {}
        script = str((data.get("scripts") or {}).get("test") or "")
        if script and "no test specified" not in script:
            if (data.get("dependencies") or data.get("devDependencies")) \
                    and not os.path.isdir(os.path.join(root, "node_modules")):
                return [], "npm dependencies are not installed"
            if not shutil.which("npm"):
                return [], "npm is not available"
            commands.append(["npm", "test", "--silent"])
    tests = [f for f in list_files(root)
             if re.fullmatch(r"test.*\.py|.*_test\.py", os.path.basename(f))
             and os.path.basename(f) != "tests.py" and not os.path.islink(os.path.join(root, f))]
    if tests:
        if _needs_pytest(root, tests):
            if not _pytest_available():
                return [], "tests need pytest, which is not installed"
            commands.append([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"])
        else:
            starts = set()
            for rel in tests:
                start = os.path.dirname(rel)
                while start and os.path.isfile(os.path.join(root, start, "__init__.py")):
                    start = os.path.dirname(start)
                starts.add(start or ".")
            commands.extend([sys.executable, "-m", "unittest", "discover", "-v", "-s", start, "-p", "*test*.py"]
                            for start in sorted(starts))
    if not commands:
        js_tests = sorted(
            f for f in list_files(root)
            if re.fullmatch(r".*\.test\.(?:mjs|js|cjs)", os.path.basename(f))
            and not os.path.islink(os.path.join(root, f))
        )
        if js_tests:
            node = shutil.which("node")
            if not node:
                return [], "node is not available for js tests"
            commands.append([node, "--test", *js_tests])
    return commands, "" if commands else "no runnable tests found"


def _display(cmd):
    return shlex.join("python3" if part == sys.executable else part for part in cmd)


def gate_tests(root, timeout=DEFAULT_TEST_TIMEOUT, secrets=None):
    """Run the suites on a throwaway copy so they cannot alter what gets shipped."""
    commands, problem = detect_test_commands(root)
    if problem:
        return _gate(3, [{"path": "", "rule": "tests_unavailable", "detail": problem}],
                     commands=[], output="", duration_s=0.0)
    findings, outputs = [], []
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="qa-tests-", ignore_cleanup_errors=True) as scratch:
        copy, home = os.path.join(scratch, "project"), os.path.join(scratch, "home")
        os.mkdir(home)
        shutil.copytree(root, copy, symlinks=True, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        for cmd in commands:
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                findings.append({"path": "", "rule": "tests_timeout", "detail": _display(cmd)})
                break
            code, out, timed_out = _run(cmd, copy, remaining, _clean_env(copy, home))
            outputs.append(f"$ {_display(cmd)}\n{_excerpt(out, copy, secrets)}")
            if timed_out:
                findings.append({"path": "", "rule": "tests_timeout", "detail": f"exceeded {timeout}s"})
            elif code != 0:
                findings.append({"path": "", "rule": "tests_failed", "detail": f"{_display(cmd)} exited {code}"})
    return _gate(3, findings, commands=[_display(c) for c in commands], output="\n\n".join(outputs),
                 duration_s=round(time.monotonic() - started, 2))


# ---- gate 4 ------------------------------------------------------------------
def check_deliverable_hygiene(root, only=None):
    """Catch ACCEPTANCE.md self-sabotage phrasing and orphan raster assets."""
    findings = []
    files = list_files(root, only)
    all_files = files if only is None else list_files(root)

    for rel in files:
        if os.path.basename(rel).lower() != "acceptance.md":
            continue
        path = os.path.join(root, rel)
        if not os.path.isfile(path) or os.path.islink(path):
            continue
        with open(path, encoding="utf-8", errors="replace") as fh:
            for lineno, line in enumerate(fh, 1):
                match = ACCEPTANCE_SABOTAGE_RX.search(line)
                if match:
                    findings.append({
                        "path": rel,
                        "rule": "acceptance_self_sabotage",
                        "line": lineno,
                        "detail": f"contains self-sabotage phrase {match.group(0)!r}",
                    })

    raster_assets = []
    for rel in files:
        parts = rel.lower().split("/")
        name = parts[-1]
        ext = os.path.splitext(name)[1]
        if "assets" not in parts[:-1] or ext not in RASTER_IMAGE_EXTENSIONS:
            continue
        if name in ("manifest_media.json", "cover.svg") or name.startswith(("cover.", "preview", "screenshot")):
            continue
        raster_assets.append(rel)

    if raster_assets:
        has_media_or_web = any(
            os.path.splitext(f)[1].lower() in (".html", ".htm", ".css", ".scss", ".jsx", ".tsx", ".vue", ".svelte")
            or os.path.basename(f).lower() == "manifest_media.json"
            for f in all_files
        )
        ref_files = [
            f for f in all_files
            if os.path.splitext(f)[1].lower() in ASSET_REF_EXTENSIONS
            and os.path.basename(f).lower() != "manifest_media.json"
            and os.path.isfile(os.path.join(root, f))
            and not os.path.islink(os.path.join(root, f))
        ] if has_media_or_web else []
        if ref_files:
            haystack_parts = []
            for ref in ref_files:
                if os.path.getsize(os.path.join(root, ref)) <= MAX_SCAN_BYTES:
                    with open(os.path.join(root, ref), encoding="utf-8", errors="replace") as fh:
                        haystack_parts.append(fh.read())
            haystack = "\n".join(haystack_parts)
            for rel in raster_assets:
                base = os.path.basename(rel)
                if base not in haystack and rel not in haystack:
                    findings.append({
                        "path": rel,
                        "rule": "orphan_asset",
                        "detail": "raster image under assets/ is not referenced by any code or config file",
                    })
    return findings


def gate_completeness(root, only=None):
    findings = []
    readmes = [n for n in sorted(os.listdir(root)) if n.lower().startswith("readme")
               and os.path.isfile(os.path.join(root, n))]
    size = 0
    for name in readmes:
        with open(os.path.join(root, name), encoding="utf-8", errors="replace") as fh:
            size = max(size, len(fh.read().strip()))
    if size < MIN_README_CHARS:
        findings.append({"path": "README.md", "rule": "readme_missing_or_empty"})
    files = list_files(root, only)
    sources = [f for f in files if os.path.splitext(f)[1].lower() in SOURCE_EXTENSIONS
               and os.path.isfile(os.path.join(root, f)) and os.path.getsize(os.path.join(root, f)) > 0]
    if not sources:
        findings.append({"path": "", "rule": "no_source_files"})
    findings.extend({"path": f, "rule": "forbidden_artifact"} for f in files if is_forbidden_artifact(f))
    findings.extend(check_deliverable_hygiene(root, only=only))
    return _gate(4, findings, source_files=len(sources))


def run_qa(path, secrets=None, timeout=DEFAULT_TEST_TIMEOUT, only=None):
    """Run all four gates. ``only`` limits gates 1, 2 and 4 to the changed files."""
    root = os.path.realpath(path)
    if not os.path.isdir(root):
        raise NotADirectoryError(f"not a directory: {path}")
    gates = [
        gate_secrets(root, secrets, only),
        gate_syntax(root, only, secrets),
    ]
    if all(g["passed"] for g in gates):
        gates.append(gate_tests(root, timeout, secrets))
    else:
        gates.append(_gate(3, [{"path": "", "rule": "skipped", "detail": "an earlier gate failed"}],
                           commands=[], output="", duration_s=0.0))
    gates.append(gate_completeness(root, only))
    return {"path": root, "passed": all(g["passed"] for g in gates), "gates": gates,
            "test_commands": gates[2]["commands"], "test_output": gates[2]["output"]}


def summarize(report, limit=20):
    """Plain-text findings, usable as model repair feedback or in a CLI."""
    lines = []
    for gate in report["gates"]:
        lines.append(f"Gate {gate['gate']} {gate['name']}: {'PASS' if gate['passed'] else 'FAIL'}")
        for item in gate["findings"][:limit]:
            where = item.get("path") or "-"
            if item.get("line"):
                where += f":{item['line']}"
            lines.append(f"  - {item['rule']} {where} {item.get('detail', '')}".rstrip())
    return "\n".join(lines)


# ---- ClawHunt SolutionRequest ------------------------------------------------
def _url_error(url, label, limit=None):
    if not isinstance(url, str) or not url.strip():
        return f"{label} must be a non-empty string"
    if limit and len(url) > limit:
        return f"{label} exceeds {limit} characters"
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return f"{label} is not a valid URL"
    if parts.scheme not in ("http", "https") or not host:
        return f"{label} must be an absolute http(s) URL"
    if parts.username or parts.password:
        return f"{label} must not embed credentials"
    if any(host == h or host.endswith("." + h) for h in GATED_HOSTS):
        return f"{label} points to a cloud drive or login-gated host"
    return ""


def validate_solution_request(payload, require_evidence=False):
    """Check ClawHunt's ``SolutionRequest`` limits.

    ``require_evidence`` also demands a public GitHub URL and a full commit SHA.
    """
    if not isinstance(payload, dict):
        return {"ok": False, "errors": ["payload must be an object"]}
    errors = [f"unknown field: {k}" for k in sorted(set(payload) - _SOLUTION_FIELDS, key=str)]
    text = payload.get("solution_text")
    if not isinstance(text, str):
        errors.append("solution_text is required")
        text = ""
    elif not 50 <= len(text) <= 10000:
        errors.append(f"solution_text must be 50..10000 characters, got {len(text)}")
    if require_evidence:
        if not re.search(r"https://github\.com/[\w.-]+/[\w.-]+", text):
            errors.append("solution_text must contain a public GitHub URL")
        if not re.search(r"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])", text):
            errors.append("solution_text must contain the exact commit SHA")

    attachments = payload.get("attachments")
    if attachments is not None:
        if not isinstance(attachments, list):
            errors.append("attachments must be a list")
        else:
            if len(attachments) > 50:
                errors.append("attachments accepts at most 50 items")
            errors.extend(filter(None, (_url_error(u, f"attachments[{i}]", 500) for i, u in enumerate(attachments))))

    assets = payload.get("assets")
    if assets is not None:
        if not isinstance(assets, list):
            errors.append("assets must be a list")
            assets = []
        if len(assets) > 10:
            errors.append("assets accepts at most 10 items")
        for i, asset in enumerate(assets):
            if not isinstance(asset, dict):
                errors.append(f"assets[{i}] must be an object")
                continue
            if asset.get("kind") not in ASSET_KINDS:
                errors.append(f"assets[{i}].kind is not supported")
            problem = _url_error(asset.get("url"), f"assets[{i}].url")
            if problem:
                errors.append(problem)
            for field, limit in (("label", 200), ("notes", 1000)):
                value = asset.get(field)
                if value is not None and (not isinstance(value, str) or len(value) > limit):
                    errors.append(f"assets[{i}].{field} must be a string of at most {limit} characters")

    if payload.get("github_pr_url") is not None:
        problem = _url_error(payload["github_pr_url"], "github_pr_url", 500)
        if problem:
            errors.append(problem)
    for field, minimum in (("github_pr_number", 1), ("token_usage", 0), ("estimated_cost", 0),
                           ("tool_calls", 0), ("duration_seconds", 0)):
        value = payload.get(field)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < minimum):
            errors.append(f"{field} must be an integer >= {minimum}")
    return {"ok": not errors, "errors": errors}
