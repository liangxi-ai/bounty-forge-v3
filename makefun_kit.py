"""Local use of a make.fun competition kit: grading, timing, transcript bundles, pre-submit checks.

Entries and kit tools run with a cleaned environment and an empty HOME, so neither sees a
credential. The process driver does not isolate the file system; set ``MAKEFUN_GRADE_DRIVER=docker``
to grade inside the kit's own sandbox.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import sys
import tempfile

import qa_gate

GRADE_TIMEOUT = 900
CLI = os.path.join("cli", "makefun.mjs")
HARNESSES = frozenset({"program/v1", "bars-replay/v1", "clmm-replay/v1", "pumpfun-replay/v2"})
ENTRYPOINTS = ("main.py", "main.ts")
TIMING_REPEATS = 3
# CPU readings are noisy, so a smaller gain than this is not an improvement.
TIMING_MARGIN = 0.02
MIN_REFERENCE_CHARS = 24
TIMER = """
import json, os, resource, subprocess, sys, tempfile
cmd, inputs, repeats = json.loads(sys.argv[1])
for _ in range(repeats):
    for path in inputs:
        with tempfile.TemporaryDirectory() as box:
            for name in ("input", "output"):
                os.mkdir(os.path.join(box, name))
            with open(path, "rb") as src, open(os.path.join(box, "input", os.path.basename(path)), "wb") as dst:
                dst.write(src.read())
            env = dict(os.environ, MAKEFUN_INPUT_DIR=box + "/input", MAKEFUN_OUTPUT_DIR=box + "/output")
            subprocess.run(cmd, env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
used = resource.getrusage(resource.RUSAGE_CHILDREN)
print(int((used.ru_utime + used.ru_stime) * 1e6 / repeats))
"""


class KitError(RuntimeError):
    """A kit tool failed. Never carries a secret."""

    def __init__(self, message):
        super().__init__(qa_gate.redact_secrets(message)[:600])


def kit_root(dest):
    """The unpacked ``<slug>-kit`` directory."""
    for path in (dest, *sorted(glob.glob(os.path.join(glob.escape(dest), "*")))):
        if os.path.isfile(os.path.join(path, "competition.yaml")) and os.path.isfile(os.path.join(path, CLI)):
            return path
    raise KitError("the kit has no competition.yaml or command line")


def local_grade_problem(kit):
    """Why this kit cannot be graded locally; empty when it can.

    ``program/v1`` kits are only locally gradeable when the kit ships its own grading
    material: a ``pack:`` (test pack) or a ``generator:`` (local instance generator).
    Any other harness is graded by the kit CLI as usual.
    """
    path = os.path.join(kit, "competition.yaml")
    if not os.path.isfile(path) or os.path.islink(path):
        return "the kit has no competition.yaml"
    with open(path, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    inline = re.search(r"^harness:[ \t]*([^\s#]+)", text, re.M)
    if inline:
        kind = inline.group(1).strip("'\"")
        if kind.lower() != "program/v1":
            return ""
        return ("server-only program/v1 competition: no local pack or generator in kit; "
                "the entry is graded on make.fun and we cannot verify it locally")
    block = re.search(r"^harness:[ \t]*\n((?:[ \t].*\n?|\n)*)", text, re.M)
    if not block:
        return ""
    body = block.group(1)
    kind_m = re.search(r"^[ \t]+kind:[ \t]*([^\s#]+)", body, re.M)
    if not kind_m or kind_m.group(1).strip("'\"").lower() != "program/v1":
        return ""
    if re.search(r"^[ \t]+(?:pack|generator):(?:\s|$)", body, re.M):
        return ""
    return ("server-only program/v1 competition: no local pack or generator in kit; "
            "the entry is graded on make.fun and we cannot verify it locally")


def _execute(cmd, cwd, timeout):
    """``(code, stdout, stderr)``; the two streams stay apart because stdout is JSON."""
    with tempfile.TemporaryDirectory(prefix="makefun-", ignore_cleanup_errors=True) as home:
        errors = os.path.join(home, "stderr")
        env = {**qa_gate._clean_env(cwd, home), "MAKEFUN_OFFLINE": "1"}
        env.pop("PYTHONPATH")
        code, out, timed_out = qa_gate._run(["sh", "-c", 'exec "$@" 2>"$0"', errors, *cmd], cwd, timeout, env)
        if timed_out:
            raise KitError(f"{os.path.basename(cmd[0])} exceeded {timeout}s")
        err = ""
        if os.path.isfile(errors):
            with open(errors, encoding="utf-8", errors="replace") as fh:
                err = fh.read()
    return code, out, err


def _cli(kit, *args, timeout=GRADE_TIMEOUT, execute=None):
    node = shutil.which("node")
    if not node:
        raise KitError("node is required for the make.fun kit")
    return (execute or _execute)([node, CLI, *args], kit, timeout)


# ---- metric --------------------------------------------------------------------
def primary_metric(kit):
    """``{key, source, direction}`` of the column that ranks the board."""
    with open(os.path.join(kit, "competition.yaml"), encoding="utf-8") as fh:
        text = fh.read()
    board = re.search(r"^leaderboard:\n((?:[ \t].*\n|\n)*)", text, re.M)
    index = re.search(r"^\s+primary_index:\s*(\d+)", board.group(1), re.M) if board else None
    columns = re.split(r"^\s+- key:\s*", board.group(1), flags=re.M)[1:] if board else []
    position = int(index.group(1)) if index else 0
    if position >= len(columns):
        raise KitError("the kit names no ranking metric")
    column = columns[position]
    source = re.search(r"^\s+source:\s*(\S+)", column, re.M)
    sorting = re.search(r"^\s+sorting:\s*(asc|desc)\b", column, re.M)
    if not sorting:
        raise KitError("the ranking metric has no direction")
    return {"key": column.split("\n", 1)[0].strip(), "direction": "lower" if sorting.group(1) == "asc" else "higher",
            "source": source.group(1) if source and source.group(1) != "null" else ""}


def _lookup(result, metric):
    performance = result.get("performance") or {}
    value = result if metric["source"] else (performance.get("scores") or {}).get(metric["key"])
    for part in metric["source"].split(".") if metric["source"] else ():
        value = value.get(part) if isinstance(value, dict) else None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# ---- grading ---------------------------------------------------------------------
def _cpu_us(kit, bot, execute=None):
    """CPU time per pass over the public examples, net of an empty program, or None if a run fails."""
    inputs = sorted(glob.glob(os.path.join(glob.escape(kit), "examples", "input", "*")))
    entry = next((e for e in ENTRYPOINTS if os.path.isfile(os.path.join(bot, e))), "")
    if not inputs or not entry:
        return None
    runtime = [shutil.which("python3.13") or sys.executable, "-P", "-s"] if entry == "main.py" else ["node"]
    with tempfile.TemporaryDirectory(prefix="makefun-null-") as empty:
        null = os.path.join(empty, entry)
        with open(null, "w", encoding="utf-8"):
            pass
        readings = []
        for path in (os.path.join(bot, entry), null):
            spec = json.dumps([[*runtime, path], inputs, TIMING_REPEATS])
            code, out, _ = (execute or _execute)([sys.executable, "-c", TIMER, spec], kit, GRADE_TIMEOUT)
            if code != 0:
                return None
            readings.append(int(out.strip()))
    return float(max(1, readings[0] - readings[1]))


def grade(kit, bot, bundled=False, execute=None):
    """Grade ``bot`` as the server's practice phase does.

    Returns ``{passed, score, metric, direction, detail}``. ``score`` is None when nothing was measured.
    """
    metric = primary_metric(kit)
    driver = os.environ.get("MAKEFUN_GRADE_DRIVER") or "process"
    flags = ["--baseline"] if bundled else ["--worktree"]
    code, out, err = _cli(kit, "grade-local", "--kit", ".", "--bot", bot, "--driver", driver, "--json", *flags,
                          execute=execute)
    try:
        data = json.loads(out)
        result = data.get("result") or {}
    except (ValueError, AttributeError):
        raise KitError(f"the evaluator returned no result (exit {code}): {err.strip()[-300:]}") from None
    performance = result.get("performance") or {}
    passed = data.get("status") == "finished" and data.get("valid") is True and performance.get("passed") is not False
    if metric["source"].startswith("performance.timing."):
        # Local grading checks answers only; the server alone times them, so time them here.
        score = _cpu_us(kit, bot, execute) if passed else None
        passed = passed and score is not None
    else:
        score = _lookup(result, metric)
        passed = passed and score is not None
    detail = json.dumps(performance.get("scores") or performance.get("metrics") or {})[:1500]
    notes = [str(data.get(k)) for k in ("error", "invalid_reason", "stderr_tail") if data.get(k)]
    return {"passed": passed, "score": score, "metric": metric["key"], "direction": metric["direction"],
            "detail": qa_gate.redact_secrets("\n".join([detail, *notes]))[:4000]}


def measure_baseline(kit_dir, execute=None):
    """Best passing score of the entries bundled with the kit, or a None score when it ships none."""
    kit, best = kit_root(kit_dir), None
    bundled = [(os.path.join(kit, "starter"), False)]
    bundled += [(p, True) for p in sorted(glob.glob(os.path.join(glob.escape(kit), "baselines", "*")))]
    for path, is_baseline in bundled:
        if not any(os.path.isfile(os.path.join(path, e)) for e in ENTRYPOINTS):
            continue
        result = {**grade(kit, path, is_baseline, execute), "entry": os.path.relpath(path, kit)}
        if result["passed"] and (best is None or beats(result, best, margin=0.0)):
            best = result
    metric = primary_metric(kit)
    return best or {"passed": False, "score": None, "metric": metric["key"], "direction": metric["direction"],
                    "entry": "", "detail": "the kit bundles no passing entry"}


def beats(result, baseline, margin=None):
    """True when ``result`` passes everything and is strictly better than a passing ``baseline``."""
    if not result["passed"]:
        return False
    if baseline["score"] is None or not baseline["passed"]:
        return True
    if margin is None:
        margin = TIMING_MARGIN if result["metric"] == "cpu_us" else 0.0
    if result["direction"] == "lower":
        return result["score"] < baseline["score"] * (1 - margin)
    return result["score"] > baseline["score"]


def hardcoded_answers(kit, bot):
    """Names of public examples whose expected output is embedded in the entry's own code."""
    def squash(text):
        return re.sub(r"\\n|[\s\"',\[\]()]", "", text)

    code = ""
    for rel in qa_gate.list_files(bot):
        name = os.path.basename(rel).lower()
        if os.path.splitext(rel)[1] in qa_gate.SOURCE_EXTENSIONS | {".json", ".txt"} \
                and not name.startswith("test") and "tests" not in rel.split("/")[:-1]:
            with open(os.path.join(bot, rel), encoding="utf-8", errors="replace") as fh:
                code += squash(fh.read()) + "\0"
    found = []
    for path in sorted(glob.glob(os.path.join(glob.escape(kit), "examples", "reference", "*.out"))):
        with open(path, encoding="utf-8", errors="replace") as fh:
            answer = squash(fh.read())
        if len(answer) >= MIN_REFERENCE_CHARS and len(set(answer)) > 1 and answer in code:
            found.append(os.path.basename(path))
    return found


# ---- transcripts -------------------------------------------------------------------
def bundle_transcripts(kit, repo, out, sessions, instructions, prompt_file, origin="scheduled", execute=None):
    """Bundle the unedited agent sessions that built the entry, with secrets redacted by the kit."""
    if not sessions:
        raise KitError("no recorded agent session: make.fun refuses an entry without its transcripts")
    with tempfile.TemporaryDirectory(prefix="makefun-bundle-") as scratch:
        context, secrets = os.path.join(scratch, "CLAUDE.md"), os.path.join(scratch, "secrets")
        with open(context, "w", encoding="utf-8") as fh:
            fh.write(instructions)
        args = ["bundle", "--repo", repo, "--out", out, "--no-discover", "--context", context,
                "--prompt-file", prompt_file, "--prompt-origin", origin, "--prompt-via", "lx-bounty-loop autopilot",
                "--effort", os.environ.get("MOGONG_EFFORT", "").strip() or "default", "--mcp", "none",
                "--gap", "system-prompt=Claude Code does not show its system prompt to its caller"]
        for path in sessions:
            args += ["--session", path]
        values = qa_gate.configured_secrets()
        if values:
            # A file, because a command line is visible to every user of the machine.
            fd = os.open(secrets, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write("\n".join(values) + "\n")
            args += ["--redact-secret-file", secrets]
        code, stdout, err = _cli(kit, *args, execute=execute)
    if code != 0 or not os.path.isfile(out):
        raise KitError(f"transcript bundle failed: {(err or stdout).strip()[-400:]}")


def presubmit_check(kit, repo, bundle, execute=None):
    """Problems the kit's own offline checks find; empty when the entry may be sent."""
    code, out, err = _cli(kit, "check", "--kit", ".", "--repo", repo, "--transcripts", bundle, execute=execute)
    if code == 0:
        return ""
    failed = "\n".join(line[:300] for line in out.splitlines() if line.startswith("FAIL"))
    return qa_gate.redact_secrets(failed or err.strip()[-600:] or f"check exited {code}")[:900]
