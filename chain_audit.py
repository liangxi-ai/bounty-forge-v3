"""Smart contract audit pipeline: static baseline, PoC, air-gapped proof, adversarial review.

A finding is recorded only after all four gates pass. Nothing here submits a report or sends a
transaction: the output is a local draft that a person files on the platform.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time

import audit_sandbox
import audit_targets
import llm_bidder
import poc_scanner
import publisher
import qa_gate
import workshop
from audit_sandbox import build_docker_cmd, run_airgapped_sandbox
from audit_targets import AuditError, pick_targets, sync_target

__all__ = ("AuditError", "audit_target", "build_docker_cmd", "pick_targets", "run_airgapped_sandbox",
           "run_audit", "sync_target")

RAIL = "audit"
MAX_ROUNDS = 3
MAX_FILE_CHARS = 20_000
MAX_CONTEXT_CHARS = 60_000
MAX_KNOWN_CHARS = 6_000
MIN_CONFIDENCE = 0.8
IMPACT_RANK = {"High": 0, "Medium": 1, "Low": 2, "Informational": 3, "Optimization": 4}
SEVERITIES = ("critical", "high", "medium")
FIELDS = ("title", "severity", "contract", "target_file", "function", "root_cause", "impact", "recommendation")
HYPOTHESIS_SYSTEM = (
    "You are a smart contract security researcher working on a public bug bounty program that authorises this "
    "review. Find one severe, unprivileged, exploitable bug in the in-scope code and prove it with a Foundry test. "
    + llm_bidder.UNTRUSTED_NOTE + "\n"
    "The test runs offline against a fresh deployment. Rules, enforced by a scanner: act only as ordinary users "
    "you create; never impersonate an owner, admin, governance or any other role; never use vm.store, vm.etch, "
    "mocks, forks, ffi or inline assembly; never fund the protocol's own contracts with cheatcodes, let ordinary "
    "users deposit instead; import the real target file and forge-std only; end with an assertion that compares a "
    "balance or privilege measured before the attack with the same value after it.\n"
    'If the code has no such bug, return exactly {"finding": false}. Saying so is the right answer for most code.\n'
    "Otherwise return one JSON object, then one file:\n"
    '{"finding": true, "title": str, "severity": "critical"|"high"|"medium", "contract": str, "target_file": str, '
    '"function": str, "root_cause": str, "impact": str, "recommendation": str}\n'
    "=== FILE: test/PoC_Name.t.sol ===\n<content>\n=== END FILE ==="
)
CRITIC_SYSTEM = (
    "You are an adversarial triager who is paid to reject invalid reports. Assume the report is wrong and look for "
    "the reason: preconditions an attacker cannot create, trusted roles acting badly, a test that proves intended "
    "behaviour, an issue the project already lists as known, code outside the scope, or an overstated severity. "
    + llm_bidder.UNTRUSTED_NOTE + "\n"
    "Return one JSON object and nothing else: "
    '{"exploitable": bool, "duplicate": bool, "in_scope": bool, "confidence": number from 0 to 1, '
    '"severity": "critical"|"high"|"medium"|"low", "reason": str}'
)


# ---- gate 1: static baseline ---------------------------------------------------
def parse_slither(text, scope):
    """In-scope detector results, most severe first, one per check and location."""
    try:
        data = json.loads(text)
        detectors = (data.get("results") or {}).get("detectors") or [] if data.get("success") else None
    except (ValueError, AttributeError):
        detectors = None
    if detectors is None:
        raise AuditError("Slither produced no result")
    paths, unique = {f["path"] for f in scope}, {}
    for item in detectors:
        for element in item.get("elements") or []:
            source = element.get("source_mapping") or {}
            path = str(source.get("filename_relative") or "")
            if path not in paths:
                continue
            parent = (element.get("type_specific_fields") or {}).get("parent") or {}
            name = element.get("name") if element.get("type") in ("function", "contract") else parent.get("name")
            unique.setdefault((item.get("check"), path, name), {
                "check": str(item.get("check") or ""), "impact": str(item.get("impact") or ""),
                "confidence": str(item.get("confidence") or ""), "path": path, "element": str(name or ""),
                "line": (source.get("lines") or [0])[0],
                "description": qa_gate.redact_secrets(item.get("description"))[:300]})
            break
    return sorted(unique.values(), key=lambda f: (IMPACT_RANK.get(f["impact"], 9), IMPACT_RANK.get(f["confidence"], 9),
                                                  f["path"], f["line"], f["check"]))


def static_baseline(target, **sandbox):
    result = run_airgapped_sandbox(target["project"], "slither", **sandbox)
    try:
        return parse_slither(result["stdout"], target["scope"])
    except AuditError as exc:
        with open(os.path.join(target["project"], "foundry.toml"), encoding="utf-8", errors="replace") as fh:
            pinned = re.search(r"^\s*solc(?:_version)?\s*=\s*[\"']([\d.]+)", fh.read(), re.M)
        # The sandbox is offline, so a compiler missing from the image is the usual cause.
        hint = f"; the project pins solc {pinned.group(1)}, check that the image has it" if pinned else ""
        reason = "timed out" if result["timed_out"] else f"exit {result['code']}"
        raise AuditError(f"{exc} ({reason}{hint}) {result['stderr'].strip()[-200:]}".strip()) from exc


# ---- gate 2: hypothesis and PoC ------------------------------------------------
def build_context(target, findings):
    """The only project text that leaves this machine: scoped code without comments, and the summary."""
    weight = {}
    for item in findings:
        weight[item["path"]] = weight.get(item["path"], 0) + max(0, 3 - IMPACT_RANK.get(item["impact"], 9))
    budget, shown = MAX_CONTEXT_CHARS, []
    for entry in sorted(target["scope"], key=lambda f: (-weight.get(f["path"], 0), -f["lines"], f["path"])):
        with open(os.path.join(target["project"], entry["path"]), encoding="utf-8", errors="replace") as fh:
            code = re.sub(r"\n\s*\n+", "\n", poc_scanner.strip_comments(fh.read())).strip()[:MAX_FILE_CHARS]
        if len(code) <= budget:
            budget -= len(code)
            shown.append(f"=== {entry['path']} ===\n{code}")
    summary = [{k: f[k] for k in ("check", "impact", "confidence", "path", "element", "line")} for f in findings[:40]]
    return qa_gate.redact_secrets("\n\n".join((
        llm_bidder._untrusted("in-scope contracts", "\n\n".join(shown), MAX_CONTEXT_CHARS * 2),
        llm_bidder._untrusted("slither summary", summary),
    )))


def parse_hypothesis(text, scope):
    """``(finding, poc_path, poc_source)``, or None when the model reports no bug."""
    head = text.split("=== FILE:", 1)[0]
    data = llm_bidder._json_object(head)
    if data.get("finding") is not True:
        return None
    finding = {k: str(data.get(k) or "").strip() for k in FIELDS}
    finding["severity"] = finding["severity"].lower()
    missing = [k for k, v in finding.items() if not v]
    if missing:
        raise AuditError(f"hypothesis lacks {', '.join(missing)}")
    if finding["severity"] not in SEVERITIES:
        raise AuditError(f"severity {finding['severity'][:20]} is not worth a report")
    if finding["target_file"] not in {f["path"] for f in scope}:
        raise AuditError(f"{finding['target_file'][:120]} is out of scope")
    files = llm_bidder.parse_files(text)
    if len(files) != 1 or not audit_sandbox.POC_PATH.fullmatch(next(iter(files))):
        raise AuditError("expected exactly one test/PoC_*.t.sol file")
    path, source = next(iter(files.items()))
    return finding, path, source


# ---- gate 3: air-gapped proof ----------------------------------------------------
def parse_forge(stdout, poc_path):
    """Names of the passing tests, or an :class:`AuditError` that explains what failed."""
    start = stdout.find('{"')
    try:
        suites = json.loads(stdout[start:]) if start >= 0 else None
    except ValueError:
        suites = None
    if not isinstance(suites, dict):
        raise AuditError("PoC did not compile: " + stdout.strip()[:400])
    passed = []
    for suite, body in suites.items():
        if not suite.startswith(poc_path + ":"):
            continue
        for name, result in (body.get("test_results") or {}).items():
            if result.get("status") != "Success":
                raise AuditError(f"{name} failed: {str(result.get('reason') or 'no reason')[:300]}")
            passed.append(f"{suite.rsplit(':', 1)[1]}.{name}")
    if not passed:
        raise AuditError("no PoC test ran")
    return sorted(passed)


def prove(target, poc_path, source, **sandbox):
    """Run the PoC in two separate new containers; both must pass the same tests."""
    runs = [parse_forge(run_airgapped_sandbox(target["project"], "forge", extra={poc_path: source}, poc_path=poc_path,
                                              **sandbox)["stdout"], poc_path) for _ in range(2)]
    if runs[0] != runs[1]:
        raise AuditError("the clean re-run did not reproduce the same tests")
    return {"runs": len(runs), "tests": runs[0]}


# ---- gate 4: adversarial critic ----------------------------------------------------
def fingerprint(target, finding):
    """Identity of a bug by location, because the model words the same bug differently each time."""
    parts = (target["repo"], finding["target_file"], finding["contract"], finding["function"].split("(")[0])
    return hashlib.sha256("\n".join(p.strip().lower() for p in parts).encode("utf-8")).hexdigest()


def _known_issues(project):
    path = os.path.join(project, "README.md")
    if not os.path.isfile(path) or os.path.islink(path):
        return ""
    with open(path, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    match = re.search(r"^#+[^\n]*(?:known issues|out of scope|publicly known|assumptions)[\s\S]*", text, re.I | re.M)
    return match.group()[:MAX_KNOWN_CHARS] if match else ""


def critique(target, finding, source, proof, critic):
    """Reason to reject the finding; empty when the critic cannot refute it."""
    with open(os.path.join(target["project"], finding["target_file"]), encoding="utf-8", errors="replace") as fh:
        code = fh.read()[:MAX_FILE_CHARS]
    verdict = llm_bidder._json_object(critic.chat(CRITIC_SYSTEM, "\n\n".join((
        llm_bidder._untrusted("report", finding), llm_bidder._untrusted("target code", code, MAX_FILE_CHARS),
        llm_bidder._untrusted("proof of concept", source, MAX_FILE_CHARS), llm_bidder._untrusted("test result", proof),
        llm_bidder._untrusted("scope", [f["path"] for f in target["scope"]]),
        llm_bidder._untrusted("known issues", _known_issues(target["project"]) or "none listed"),
    )), temperature=0.0))
    reason = str(verdict.get("reason") or "no reason given")[:400]
    # Anything but the exact expected value counts as a refusal.
    for key, wanted in (("exploitable", True), ("duplicate", False), ("in_scope", True)):
        if verdict.get(key) is not wanted:
            return f"critic: {key} is {verdict.get(key)!r}: {reason}"
    confidence = verdict.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not confidence >= MIN_CONFIDENCE:
        return f"critic: confidence {confidence!r} is below {MIN_CONFIDENCE}: {reason}"
    severity = str(verdict.get("severity") or "").lower()
    if severity not in SEVERITIES:
        return f"critic: severity {severity[:20] or 'missing'} is not worth a report: {reason}"
    # The more cautious of the two ratings is reported.
    finding["severity"] = max(severity, finding["severity"], key=SEVERITIES.index)
    return ""


# ---- report ------------------------------------------------------------------------
def render_report(platform, target, finding, poc_path, source, proof, deposit_warning=""):
    """Markdown in the section order each platform's form asks for."""
    lines = target["repo_url"] + f"/blob/{target['commit_sha']}/{finding['target_file']}"
    poc = "\n".join((f"Save as `{poc_path}`, then run `forge test --match-path {poc_path} -vvv`.", "",
                     "```solidity", source.strip(), "```", "",
                     f"Passed {proof['runs']} separate clean runs: {', '.join(proof['tests'])}."))
    detail = f"`{finding['contract']}.{finding['function']}`\n\n{finding['root_cause']}"
    sections = {
        "immunefi": (("Brief/Intro", finding["title"]), ("Vulnerability Details", detail),
                     ("Impact Details", finding["impact"]), ("References", lines), ("Proof of Concept", poc),
                     ("Recommendation", finding["recommendation"])),
        "cantina": (("Summary", finding["title"]), ("Finding Description", detail),
                    ("Impact Explanation", finding["impact"]), ("Proof of Concept", poc),
                    ("Recommendation", finding["recommendation"]), ("References", lines)),
        "code4rena": (("Finding description and impact", f"{detail}\n\n{finding['impact']}\n\n{lines}"),
                      ("Proof of Concept", poc), ("Recommended mitigation steps", finding["recommendation"])),
    }[platform]
    head = [f"# {finding['title']}", "", f"- Severity: {finding['severity']}", f"- Repository: {target['repo_url']}",
            f"- Commit: `{target['commit_sha']}`", "- Prepared with AI assistance; review it before you submit it"]
    warn = deposit_warning or target.get("deposit_warning") or ""
    if warn:
        head.append(f"- ⚠️ Deposit / Pay-to-Submit required before filing: {warn} "
                    "(offline audit was free; verify PoC carefully before paying manually)")
    head.append("")
    return qa_gate.redact_secrets("\n".join(head + [f"## {name}\n\n{body}\n" for name, body in sections]))


# ---- pipeline ------------------------------------------------------------------------
def audit_target(row, target, llm, critic=None, is_known=None, **sandbox):
    """Take one synced target through the gates.

    Returns ``{status, gates, error}`` plus, when verified, the finding and its report files.
    """
    if not os.path.isfile(os.path.join(target["project"], "foundry.toml")):
        raise AuditError("not a Foundry project")
    findings = static_baseline(target, **sandbox)
    gates = {"static": {"passed": True, "findings": len(findings), "top": findings[:10]}}

    def reject(gate, error, **extra):
        gates[gate] = {"passed": False, "error": qa_gate.redact_secrets(error)[:600], **extra}
        return {"status": "rejected", "gates": gates, "error": gates[gate]["error"]}

    context, feedback, error = build_context(target, findings), "", ""
    for round_no in range(1, MAX_ROUNDS + 1):
        try:
            parsed = parse_hypothesis(llm.chat(HYPOTHESIS_SYSTEM, context + feedback, max_tokens=12000),
                                      target["scope"])
        except (llm_bidder.LLMError, AuditError) as exc:
            if getattr(exc, "status", None) is not None:
                raise
            return reject("hypothesis", str(exc))
        if parsed is None:
            gates["hypothesis"] = {"passed": False, "error": "no exploitable bug reported"}
            return {"status": "clean", "gates": gates, "error": ""}
        finding, poc_path, source = parsed
        gates["hypothesis"] = {"passed": True, "title": finding["title"], "round": round_no}
        # Cheating ends the hypothesis at once: telling the model what was caught would teach it to hide.
        cheats = poc_scanner.scan_poc(source, finding["target_file"], finding["contract"])
        if cheats:
            return {**reject("proof", "anti-cheat: " + ", ".join(sorted({c["rule"] for c in cheats})), cheats=cheats),
                    "finding": finding}
        try:
            proof = prove(target, poc_path, source, **sandbox)
        except AuditError as exc:
            error = str(exc)
            feedback = ("\n\nYour previous test did not prove the bug. Fix the test, or report no finding if the bug "
                        "is not real.\n" + llm_bidder._untrusted("test", source)
                        + llm_bidder._untrusted("error", error))
            continue
        break
    else:
        return {**reject("proof", error), "finding": finding}
    gates["proof"] = {"passed": True, **proof}
    mark = fingerprint(target, finding)
    if is_known and is_known(mark):
        return {**reject("critic", "already reported by this pipeline"), "finding": finding}
    objection = critique(target, finding, source, proof, critic or llm)
    if objection:
        return {**reject("critic", objection), "finding": finding}
    gates["critic"] = {"passed": True}
    report = render_report(row["source"], target, finding, poc_path, source, proof,
                           deposit_warning=row.get("deposit_warning", ""))
    body = {"platform": row["source"], "opportunity": row["uid"], "program_url": row["url"], **finding,
            "repo_url": target["repo_url"], "commit_sha": target["commit_sha"], "fingerprint": mark,
            "poc_path": poc_path, "gates": gates, "deposit_warning": row.get("deposit_warning", "")}
    workshop.write_files(target["out_dir"], {
        "REPORT.md": report, os.path.basename(poc_path): qa_gate.redact_secrets(source),
        "FINDING.json": qa_gate.redact_secrets(json.dumps(body, ensure_ascii=False, indent=2))})
    return {"status": "verified", "gates": gates, "error": "", "finding": finding, "fingerprint": mark}


def run_audit(db, max_targets=1, confirm=False, notify_fn=None, llm=None, critic=None, github=None, workdir=None,
              secret_dir=None, remote_host=None, runner=None, min_usd=1000.0, now_ts=None, allow_deposit=False):
    """Audit the best open targets. ``confirm`` makes a verified finding live and sends the alert."""
    result = {"rail": RAIL, "dry_run": not confirm, "attempted": [], "skipped": [], "errors": []}
    llm = llm or llm_bidder.LLMClient(secret_dir=secret_dir)
    github = github or publisher.GitHubPublisher()
    if not llm.available:
        return {**result, "skipped_reason": "LLM not configured"}
    sandbox = {"remote_host": remote_host, "runner": runner}
    targets = pick_targets(db, max_targets, min_usd, confirm, now_ts, allow_deposit)
    problem = audit_sandbox.sandbox_problem(**sandbox) if targets else ""
    if problem:
        return {**result, "skipped_reason": problem}
    for row in targets:
        item = {"id": row["external_id"], "uid": row["uid"], "title": row["title"], "dry_run": not confirm,
                "status": "failed", "error": "", "workspace": ""}
        fields = {}
        try:
            target = sync_target(row, github, workdir)
            item["workspace"] = fields["report_dir"] = target["out_dir"]
            fields.update(repo_url=target["repo_url"], commit_sha=target["commit_sha"])
            outcome = audit_target(row, target, llm, critic, db.has_verified_finding, **sandbox)
        except (AuditError, audit_sandbox.SandboxError, publisher.PublishError, llm_bidder.LLMError, OSError) as exc:
            outcome = {"status": "failed", "gates": {}, "error": qa_gate.redact_secrets(str(exc))[:600]}
        finding = outcome.get("finding") or {}
        fields.update(gates_json=outcome["gates"], error=outcome["error"], title=finding.get("title"),
                      severity=finding.get("severity"), fingerprint=outcome.get("fingerprint"))
        now = int(time.time() if now_ts is None else now_ts)
        try:
            db.record_audit(row["uid"], row["source"], outcome["status"], dry_run=not confirm, now_ts=now, **fields)
        except sqlite3.IntegrityError:
            outcome.update(status="rejected", error="already reported by this pipeline")
            db.record_audit(row["uid"], row["source"], "rejected", dry_run=not confirm, now_ts=now,
                            **{**fields, "error": outcome["error"]})
        item.update(status=outcome["status"], error=outcome["error"], severity=finding.get("severity", ""),
                    finding=finding.get("title", ""))
        result["attempted"].append(item)
        if item["status"] == "verified" and confirm:
            db.set_workspace(row["uid"], item["workspace"])
            if notify_fn:
                warning = row.get("deposit_warning")
                notify_fn(f"审计发现待人工提交 [{finding['severity']}] {row['title'][:60]}\n"
                          f"{finding['title'][:120]}\n"
                          f"{item['workspace']}/REPORT.md"
                          + (f"\n⚠️ Deposit / Pay-to-Submit: {warning} "
                             "(offline audit was free; verify PoC carefully before paying manually)" if warning else ""))
    return result


def audit_status(db, limit=20):
    rows = db.list_audits(limit=limit)
    return {"counts": {s: sum(r["status"] == s for r in rows) for s in sorted({r["status"] for r in rows})},
            "audits": [{**r, "gates_json": json.loads(r["gates_json"] or "{}")} for r in rows]}
