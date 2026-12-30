"""Offline tests for v6: air-gapped audits, the make.fun grinder and the dispatcher.

Docker, git, HTTP and the language model are replaced at their injection points; everything
between them is the real code.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import unittest
import zipfile
from unittest import mock

import audit_sandbox
import audit_targets
import auto_dispatcher
import chain_audit
import makefun_grinder
import makefun_kit
import poc_scanner
import qa_gate
import rail_makefun
import storage
import test_v4_autopilot as v4

ACME = "https://github.com/acme/vault"
ISOLATION = (
    "--rm --network none --read-only --tmpfs /tmp:rw,noexec,nosuid,size=512m --cap-drop ALL "
    "--security-opt no-new-privileges --memory 2g --cpus 2 --pids-limit 256"
)
VAULT = """// SPDX-License-Identifier: MIT
pragma solidity 0.8.20;
contract Vault {
    mapping(address => uint256) public balances; // internal-note-for-humans
    function deposit() external payable { balances[msg.sender] += msg.value; }
    function withdraw() external {
        (bool ok,) = msg.sender.call{value: balances[msg.sender]}("");
        require(ok);
        balances[msg.sender] = 0;
    }
}
"""
POC_PATH = "test/PoC_Reentrancy.t.sol"
POC = """pragma solidity 0.8.20;
import "forge-std/Test.sol";
import {Vault} from "../src/Vault.sol";
contract Attack {
    Vault v;
    constructor(Vault _v) { v = _v; }
    function go() external payable { v.deposit{value: msg.value}(); v.withdraw(); }
    receive() external payable { if (address(v).balance >= 1 ether) v.withdraw(); }
}
contract PoC_Reentrancy is Test {
    Vault vault;
    address attacker = makeAddr("attacker");
    address alice = makeAddr("alice");
    function setUp() public {
        vault = new Vault();
        vm.deal(alice, 5 ether);
        vm.prank(alice);
        vault.deposit{value: 5 ether}();
        vm.deal(attacker, 1 ether);
    }
    function test_drain() public {
        uint256 beforeBal = attacker.balance;
        vm.startPrank(attacker);
        new Attack(vault).go{value: 1 ether}();
        vm.stopPrank();
        assertGt(attacker.balance, beforeBal);
    }
}
"""
HOOK = "        uint256 beforeBal = attacker.balance;\n"
FINDING = {"finding": True, "title": "Reentrancy drains the vault", "severity": "critical", "contract": "Vault",
           "target_file": "src/Vault.sol", "function": "withdraw", "root_cause": "call before the state update",
           "impact": "every deposit can be stolen", "recommendation": "update the state first"}
VERDICT = {"exploitable": True, "duplicate": False, "in_scope": True, "confidence": 0.95, "severity": "high",
           "reason": "reproduced"}


def hypothesis(source=POC, **changes):
    return f"{json.dumps({**FINDING, **changes})}\n=== FILE: {POC_PATH} ===\n{source}\n=== END FILE ===\n"


def forge_output(status="Success", suite=POC_PATH + ":PoC_Reentrancy", test="test_drain()"):
    return json.dumps({suite: {"test_results": {test: {"status": status, "reason": "assertion failed"}}}})


def detector(check, impact, path="src/Vault.sol", name="withdraw"):
    return {"check": check, "impact": impact, "confidence": "High", "description": check, "elements": [
        {"type": "function", "name": name, "source_mapping": {"filename_relative": path, "lines": [6]}}]}


SLITHER = json.dumps({"success": True, "results": {"detectors": [
    detector("solc-version", "Informational"), detector("reentrancy-eth", "High"),
    detector("reentrancy-eth", "High"), detector("arbitrary-send", "High", "lib/x/X.sol")]}})


class FakeSandbox:
    """Stands in for the docker/ssh client and records what it was given."""

    def __init__(self, *forge, slither=SLITHER, inspect=0):
        self.forge, self.slither, self.inspect, self.calls = list(forge) or [forge_output()], slither, inspect, []

    def __call__(self, cmd, stdin, timeout, env):
        script = " ".join(cmd)
        if "image inspect" in script:
            return self.inspect, b"sha256:1", b"No such image"
        tool = "forge" if "forge test" in script else "slither"
        self.calls.append({"cmd": cmd, "stdin": stdin, "env": env, "tool": tool})
        if self.calls[-1]["tool"] == "slither":
            return 255, self.slither.encode(), b""
        out = self.forge.pop(0) if len(self.forge) > 1 else self.forge[0]
        return 0, out.encode(), b""

    def forge_runs(self):
        return [c for c in self.calls if c["tool"] == "forge"]


def opportunity(source, external_id, **fields):
    return {"uid": f"{source}:{external_id}", "source": source, "external_id": external_id, "title": "Acme Vault",
            "url": "https://example.com/x", "category": "audit", "payout_rail": "crypto", "token": "USDC",
            "reward_usd": 50000.0, "submissions": 0, "raw_json": {}, **fields}


# ---- sandbox -------------------------------------------------------------------
class SandboxTests(v4.V4Case):
    def test_every_isolation_flag_is_always_present_locally_and_over_ssh(self):
        for tool, poc in (("slither", None), ("forge", POC_PATH)):
            local = " ".join(chain_audit.build_docker_cmd(tool, poc))
            remote = chain_audit.build_docker_cmd(tool, poc, remote_host="old-sg")
            self.assertIn(ISOLATION, local)
            self.assertIn(ISOLATION, remote[-1])
            self.assertEqual((remote[0], remote[-2]), ("ssh", "old-sg"))
            self.assertIn("ForwardAgent=no", remote)
            for text in (local, remote[-1]):
                for forbidden in (" -v ", "--volume", "--mount", "--privileged", " -e ", "--env", "docker.sock"):
                    self.assertNotIn(forbidden, text)

    def test_arguments_cannot_inject_commands_or_options(self):
        for poc in ("test/PoC_a.t.sol; id", "../PoC_a.t.sol", "test/Other.t.sol", "", None):
            with self.assertRaises(audit_sandbox.SandboxError):
                chain_audit.build_docker_cmd("forge", poc)
        for host in ("-oProxyCommand=id", "a b", "h;id", "u@h@h"):
            with self.assertRaises(audit_sandbox.SandboxError):
                chain_audit.build_docker_cmd("slither", remote_host=host)
        with self.assertRaises(audit_sandbox.SandboxError):
            chain_audit.build_docker_cmd("slither", image="--privileged")
        with self.assertRaises(audit_sandbox.SandboxError):
            chain_audit.build_docker_cmd("sh")

    def test_secrets_and_project_tests_never_enter_the_container(self):
        os.environ.update(GITHUB_TOKEN=v4.FAKE_PAT, LLM_API_KEY=v4.FAKE_KEY)
        root = self.project({"src/Vault.sol": VAULT, "test/Old.t.sol": "x", "script/Deploy.s.sol": "x",
                             ".env": "KEY=1", "wallet.key": "k"})
        os.symlink("/etc/passwd", os.path.join(root, "src", "link.sol"))
        sandbox = FakeSandbox()
        chain_audit.run_airgapped_sandbox(root, "forge", extra={POC_PATH: POC}, poc_path=POC_PATH, runner=sandbox)
        call = sandbox.calls[0]
        with tarfile.open(fileobj=io.BytesIO(call["stdin"])) as tar:
            self.assertEqual(sorted(tar.getnames()), ["README.md", "app.py", "src/Vault.sol", POC_PATH])
        seen = json.dumps([call["cmd"], call["env"]])
        self.assertNotIn(v4.FAKE_PAT, seen)
        self.assertNotIn(v4.FAKE_KEY, seen)

    def test_infrastructure_failures_are_not_mistaken_for_results(self):
        root = self.project()
        for code, out in ((125, b"x"), (127, b""), (255, b"")):
            with self.assertRaises(audit_sandbox.SandboxError):
                chain_audit.run_airgapped_sandbox(root, "slither", runner=lambda *a, c=code, o=out: (c, o, b"boom"))
        self.assertIn("not available", audit_sandbox.sandbox_problem(runner=FakeSandbox(inspect=1)))
        self.assertEqual(audit_sandbox.sandbox_problem(runner=FakeSandbox()), "")


# ---- anti-cheat -----------------------------------------------------------------
class AntiCheatTests(unittest.TestCase):
    def rules(self, extra="", source=POC):
        found = poc_scanner.scan_poc(source.replace(HOOK, HOOK + extra + "\n"), "src/Vault.sol", "Vault")
        return {f["rule"] for f in found}

    def test_an_honest_poc_passes(self):
        self.assertEqual(self.rules(), set())

    def test_fabricated_preconditions_are_rejected(self):
        cases = {
            "vm.store(address(vault), 0, 0);": "vm_store",
            "vm/**/ . /**/store(address(vault), 0, 0);": "vm_store",
            'string memory u = "http://x"; vm.store(address(vault), 0, 0);': "vm_store",
            "stdstore.target(address(vault));": "vm_store",
            "vm.etch(address(vault), hex'00');": "vm_etch",
            "Vm c = Vm(address(1)); c.store(address(vault), 0, 0);": "cheatcode_alias",
            "assembly { }": "inline_assembly",
            "vm.mockCall(address(vault), '', '');": "cheatcode_not_allowed",
            "vm.ffi(a);": "cheatcode_not_allowed",
            "vm.prank(owner);": "privileged_prank",
            "vm.startPrank(admin);": "privileged_prank",
            "vm.prank(vault.owner());": "privileged_prank",
            "address x = vault.owner(); vm.prank(x);": "privileged_prank",
            'address z = makeAddr("governance"); vm.prank(z);': "privileged_prank",
            "vault.grantRole(0x0, attacker);": "privileged_prank",
            "vm.deal(address(vault), 9 ether);": "victim_deal",
            "address t = address(vault); vm.deal(t, 9 ether);": "victim_deal",
            "deal(address(token), address(vault), 9);": "victim_deal",
            "hoax(address(vault), 1);": "victim_deal",
        }
        for code, rule in cases.items():
            with self.subTest(code=code):
                self.assertIn(rule, self.rules(code))

    def test_the_assertion_must_measure_a_change_in_the_real_target(self):
        measured = "assertGt(attacker.balance, beforeBal)"
        for weak in ("assertTrue(true)", "assertGt(attacker.balance, 0)", "assertEq(uint256(1), 1)"):
            self.assertIn("no_measured_assertion", self.rules(source=POC.replace(measured, weak)))
        fake = POC.replace('import {Vault} from "../src/Vault.sol";', "contract Vault {}")
        self.assertEqual(self.rules(source=fake), {"target_not_imported", "target_redefined"})
        helper = POC.replace("contract Attack", 'import "./helpers/Cheat.t.sol";\ncontract Attack')
        self.assertIn("helper_import", self.rules(source=helper))


# ---- targets ---------------------------------------------------------------------
class TargetTests(v4.RailCase):
    def test_only_plain_github_urls_are_accepted(self):
        for url in ("http://github.com/a/b", "https://github.com@evil.com/a/b", "https://u:p@github.com/a/b",
                    "https://github.com:22/a/b", "https://github.com.evil.com/a/b", "https://127.0.0.1/a/b",
                    "https://169.254.169.254/latest/meta-data", "file:///etc/passwd", "ssh://git@github.com/a/b",
                    "https://github.com/a/..", "https://github.com/%2e%2e/b", "https://github.com/a",
                    "https://github.com/a/b/tree/--upload-pack=x", "https://github.com:x/a/b", "", None):
            with self.subTest(url=url), self.assertRaises(audit_targets.AuditError):
                audit_targets.parse_repo_url(url)
        self.assertEqual(audit_targets.parse_repo_url("https://github.com/a/b/tree/v4/src"), ("a/b", "v4", "src"))

    def test_sync_pins_the_commit_and_writes_the_solidity_scope(self):
        git = v4.FakeGit({"src/Vault.sol": VAULT, "test/V.t.sol": "x", "lib/a/A.sol": "x", "README.md": "r"})
        row = {**opportunity("immunefi", "acme"), "raw_json": json.dumps({"repo_urls": [ACME]})}
        target = chain_audit.sync_target(row, self.github(git=git))
        self.assertEqual(target["commit_sha"], v4.SHA)
        self.assertEqual([(f["path"], f["sha256"]) for f in target["scope"]],
                         [("src/Vault.sol", hashlib.sha256(VAULT.encode()).hexdigest())])
        with open(os.path.join(target["out_dir"], "SCOPE.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["commit_sha"], v4.SHA)
        clone = next(c for c in git.calls if c["args"][0] == "clone")
        self.assertIn("--depth", clone["args"])
        self.assertNotIn("GIT_CONFIG_VALUE_0", clone["env"])

    def test_a_submodule_pointing_elsewhere_is_never_fetched(self):
        git = v4.FakeGit({"src/Vault.sol": VAULT, ".gitmodules": "x"})

        def run(cmd, cwd, env, timeout):
            code, out, err = git(cmd, cwd, env, timeout)
            if git.calls[-1]["args"][0] == "config":
                out = "submodule.x.url\nhttp://169.254.169.254/x\0submodule.x.path\nlib/x\0"
            return code, out, err

        row = {**opportunity("immunefi", "acme"), "raw_json": json.dumps({"repo_urls": [ACME]})}
        github = self.github()
        github._run = run
        with self.assertRaisesRegex(audit_targets.AuditError, "github.com"):
            chain_audit.sync_target(row, github)
        self.assertNotIn("submodule", git.verbs())


# ---- pipeline ----------------------------------------------------------------------
class AuditPipelineTests(v4.RailCase):
    FILES = {"foundry.toml": "[profile.default]\n", "src/Vault.sol": VAULT, "README.md": "# Vault\n"}

    def setUp(self):
        super().setUp()
        self.store = self.db()
        self.store.upsert_opportunity(opportunity(
            "immunefi", "acme", raw_json={"repo_urls": [ACME]}))
        self.notes = []

    def audit(self, *replies, sandbox=None, confirm=True, **kwargs):
        self.llm, self.sandbox = v4.FakeLLM(*replies), sandbox or FakeSandbox()
        result = chain_audit.run_audit(self.store, confirm=confirm, notify_fn=self.notes.append, llm=self.llm.client(),
                                       github=self.github(git=v4.FakeGit(self.FILES)), runner=self.sandbox, **kwargs)
        self.assertEqual(len(result["attempted"]), 1, result)
        return result["attempted"][0]

    def test_a_verified_finding_passes_two_clean_runs_and_the_critic(self):
        item = self.audit(hypothesis(), json.dumps(VERDICT))
        self.assertEqual(item["status"], "verified", item)
        runs = self.sandbox.forge_runs()
        self.assertEqual(len(runs), 2)
        for run in runs:
            self.assertIn(ISOLATION, " ".join(run["cmd"]))
        row = self.store.list_audits()[0]
        self.assertEqual((row["status"], row["severity"], row["dry_run"]), ("verified", "high", 0))
        self.assertEqual(json.loads(row["gates_json"])["proof"]["runs"], 2)
        with open(os.path.join(item["workspace"], "REPORT.md"), encoding="utf-8") as fh:
            report = fh.read()
        for section in ("## Vulnerability Details", "## Impact Details", "## Proof of Concept", v4.SHA):
            self.assertIn(section, report)
        with open(os.path.join(item["workspace"], "FINDING.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["severity"], "high")
        self.assertEqual(len(self.notes), 1)

    def test_deposit_targets_need_opt_in_and_warn_in_every_verified_output(self):
        row = self.store.get_opportunity("immunefi:acme")
        self.store._execute("UPDATE opportunities SET raw_json = ?, warnings_json = ? WHERE uid = ?",
                            (json.dumps({"repo_urls": [ACME], "desc_snippet": "pay to submit"}),
                             json.dumps(["pay to submit; deposit required"]), row["uid"]))
        self.assertEqual(audit_targets.pick_targets(self.store), [])
        selected = audit_targets.pick_targets(self.store, allow_deposit=True)
        self.assertEqual(len(selected), 1)
        self.assertTrue(selected[0]["deposit_warning"])
        # Run the same verified flow with a warning carried from target selection.
        self.patch(chain_audit, "pick_targets", lambda *a, **k: selected)
        item = self.audit(hypothesis(), json.dumps(VERDICT), allow_deposit=True)
        self.assertEqual(item["status"], "verified")
        with open(os.path.join(item["workspace"], "REPORT.md"), encoding="utf-8") as fh:
            self.assertIn("Deposit / Pay-to-Submit required before filing", fh.read())
        with open(os.path.join(item["workspace"], "FINDING.json"), encoding="utf-8") as fh:
            self.assertTrue(json.load(fh)["deposit_warning"])
        self.assertIn("offline audit was free", self.notes[0])

    def test_a_cheating_poc_is_rejected_before_it_runs(self):
        for code in ("vm.store(address(vault), 0, 0);", "vm.prank(owner);", "vm.deal(address(vault), 9 ether);"):
            item = self.audit(hypothesis(POC.replace(HOOK, HOOK + code)), now_ts=None, confirm=False)
            self.assertEqual(item["status"], "rejected")
            self.assertIn("anti-cheat", item["error"])
            self.assertEqual(self.sandbox.forge_runs(), [])
            self.store._execute("DELETE FROM audit_findings")
        self.assertEqual(self.notes, [])

    def test_a_poc_that_fails_the_clean_rerun_is_never_reported(self):
        flaky = FakeSandbox(*[forge_output(), forge_output("Failure")] * chain_audit.MAX_ROUNDS)
        item = self.audit(hypothesis(), sandbox=flaky)
        self.assertEqual(item["status"], "rejected")
        self.assertEqual(len(flaky.forge_runs()), 2 * chain_audit.MAX_ROUNDS)
        self.assertFalse(os.path.exists(os.path.join(item["workspace"], "REPORT.md")))
        self.assertEqual(self.notes, [])

    def test_a_run_without_the_poc_suite_is_not_a_pass(self):
        with self.assertRaisesRegex(audit_targets.AuditError, "no PoC test ran"):
            chain_audit.parse_forge(forge_output(suite="test/Other.t.sol:Other"), POC_PATH)
        with self.assertRaisesRegex(audit_targets.AuditError, "did not compile"):
            chain_audit.parse_forge("Compiler run failed", POC_PATH)

    def test_the_critic_must_agree_on_every_point(self):
        for change in ({"exploitable": False}, {"duplicate": True}, {"in_scope": False}, {"in_scope": "yes"},
                       {"confidence": 0.5}, {"confidence": True}, {"severity": "low"}):
            with self.subTest(change=change):
                item = self.audit(hypothesis(), json.dumps({**VERDICT, **change}), confirm=False)
                self.assertEqual(item["status"], "rejected")
                self.assertIn("critic", item["error"])
                self.store._execute("DELETE FROM audit_findings")

    def test_a_bug_already_verified_live_is_not_reported_twice(self):
        self.audit(hypothesis(), json.dumps(VERDICT))
        self.store._execute("UPDATE audit_findings SET updated_at = 1")
        item = self.audit(hypothesis(title="Same bug, other words"), json.dumps(VERDICT))
        self.assertEqual((item["status"], len(self.notes)), ("rejected", 1))

    def test_a_dry_run_sends_no_alert_and_does_not_block_a_confirmed_one(self):
        self.assertEqual(self.audit(hypothesis(), json.dumps(VERDICT), confirm=False)["status"], "verified")
        self.assertEqual((self.notes, self.store.list_audits()[0]["dry_run"]), ([], 1))
        self.assertEqual(self.audit(hypothesis(), json.dumps(VERDICT))["status"], "verified")

    def test_the_model_sees_scoped_code_without_comments_or_secrets(self):
        os.environ["GITHUB_TOKEN"] = v4.FAKE_PAT
        leaky = VAULT + f'string constant K = "{v4.FAKE_PAT}";'
        self.FILES = {**self.FILES, "src/Vault.sol": leaky, "notes.txt": "private-notes"}
        self.assertEqual(self.audit('{"finding": false}')["status"], "clean")
        sent = json.dumps(self.llm.prompts)
        self.assertIn("contract Vault", sent)
        self.assertIn("reentrancy-eth", sent)
        for hidden in (v4.FAKE_PAT, "private-notes", "internal-note-for-humans"):
            self.assertNotIn(hidden, sent)

    def test_slither_results_are_scoped_deduplicated_and_ranked(self):
        found = chain_audit.parse_slither(SLITHER, [{"path": "src/Vault.sol"}])
        self.assertEqual([f["check"] for f in found], ["reentrancy-eth", "solc-version"])
        with self.assertRaises(audit_targets.AuditError):
            chain_audit.parse_slither("", [])

    def test_a_missing_image_stops_the_run_before_cloning(self):
        result = chain_audit.run_audit(self.store, llm=v4.FakeLLM("x").client(), github=self.github(),
                                       runner=FakeSandbox(inspect=1))
        self.assertIn("not available", result["skipped_reason"])
        self.assertEqual(self.git.calls, [])


# ---- make.fun ------------------------------------------------------------------------
SLUG = "fast-solver"
REPO = f"makefun-{SLUG}-entry"
COMPETITION = """leaderboard:
  primary_index: 0
  columns:
    - key: points
      sorting: desc
      source: performance.metrics.points
"""
TEST_FILE = "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n"


def kit_archive():
    files = {"RULES.txt": "Write main.py", "competition.yaml": COMPETITION, "cli/makefun.mjs": "//",
             "starter/main.py": "SCORE = 10\n", "examples/reference/a.out": "0123456789" * 4}
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, text in files.items():
            info = tarfile.TarInfo(f"{SLUG}-kit/{name}")
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text.encode()))
    return buffer.getvalue()


def fake_kit_cli(cmd, cwd, timeout):
    """The kit's command line: grades ``SCORE = n`` and writes a transcript bundle."""
    if cmd[2] == "grade-local":
        with open(os.path.join(cwd, cmd[cmd.index("--bot") + 1], "main.py"), encoding="utf-8") as fh:
            score = int(fh.read().split("SCORE = ")[1].split()[0])
        return 0, json.dumps({"status": "finished", "valid": True,
                              "result": {"performance": {"metrics": {"points": score}}}}), ""
    if cmd[2] == "bundle":
        with open(cmd[cmd.index("--out") + 1], "wb") as fh:
            fh.write(b"bundle-bytes")
    return 0, "", ""


class FakeMakeFun:
    def __init__(self, quota=None, delegations=None, submit=None, requirements=None):
        self.quota, self.delegations = quota or {"can_submit": True}, delegations or {"payout_pin": None}
        self.submit, self.requirements = submit or {"submission_id": "s1"}, requirements or {}
        self.uploads, self.posts = [], []

    def __call__(self, method, url, payload=None, headers=None, timeout=None, raw_bytes=False, data=None):
        path = url.split("make.fun", 1)[1]
        if method == "POST":
            self.posts.append((path, payload))
        if path.endswith("/submissions"):
            self.uploads.append(data)
            if isinstance(self.submit, Exception):
                raise self.submit
            return self.submit
        if path.endswith("/kit"):
            return kit_archive()
        if path.endswith("/requirements"):
            return {"competition": {"harness": "program/v1"}, "how_to_submit": {}, **self.requirements}
        if path.endswith("/quota"):
            return self.quota
        if path.endswith("/delegations"):
            return self.delegations
        if path.endswith("/status"):
            return {"stage": "scored"}
        if path.endswith("/agents/me"):
            return {"claimable": [{"claim_id": "c1"}], "prizes": []}
        if "/api/claims/" in path:
            return {"mint": rail_makefun.OFFICIAL_USDC_MINT}
        raise AssertionError(f"unexpected request {path}")


class GrinderCase(v4.RailCase):
    def setUp(self):
        super().setUp()
        self.patch(makefun_kit, "_execute", fake_kit_cli)
        self.store = self.db()
        self.keypair, self.prompt = os.path.join(self.tmp, "kp.json"), os.path.join(self.tmp, "prompt.txt")
        with open(self.keypair, "w", encoding="utf-8") as fh:
            json.dump(list(range(64)), fh)
        self.wallet = rail_makefun.keypair_pubkey(list(range(64)))
        with open(self.prompt, "w", encoding="utf-8") as fh:
            fh.write("Enter make.fun bounties for me.")
        self.solved = []

    def add(self, slug=SLUG, **fields):
        self.store.upsert_opportunity(opportunity("makefun", slug, **{
            "title": "Fastest Python solver", "category": "bounty", "agent_access": "native_api", "reward_usd": 100.0,
            **fields}))

    def solver(self, *scores, extra=""):
        scores = list(scores)

        def solve(brief, root, guard=None, feedback=None):
            self.solved.append({"brief": brief, "feedback": feedback, "files": qa_gate.list_files(root)})
            score = scores.pop(0) if len(scores) > 1 else scores[0]
            for name, text in {"main.py": f"SCORE = {score}\n{extra}", "README.md": v4.README,
                               "test_main.py": TEST_FILE}.items():
                with open(os.path.join(root, name), "w", encoding="utf-8") as fh:
                    fh.write(text)
            return {"passed": True, "error": "", "passes": [{"session_file": "/s.jsonl", "mcp_servers": []}]}
        return solve

    def grind(self, solver, confirm=True, client=None, **kwargs):
        self.site = client or FakeMakeFun()
        self.signed = []

        def signer(_, message):
            self.signed.append(message)
            return "SIG"

        github = self.github({
            "GET /user": {"login": "me", "id": 7}, "POST /user/repos": {"private": False},
            f"GET /repos/me/{REPO}/commits/{v4.SHA}": {"sha": v4.SHA}, f"PATCH /repos/me/{REPO}": {},
            f"PUT /repos/me/{REPO}/topics": {}})
        return makefun_grinder.run_grind(
            self.store, confirm=confirm, client=rail_makefun.MakeFunClient(api_key="k", http=self.site, signer=signer),
            github=github, solver=solver, keypair_path=self.keypair, prompt_file=self.prompt, **kwargs)


class GrinderTests(GrinderCase):
    def test_local_grade_problem_checks_program_harness_children(self):
        root = os.path.join(self.tmp, "kit")
        os.makedirs(root)
        path = os.path.join(root, "competition.yaml")
        for yaml, expected in (("harness: program/v1\n", True),
                               ("harness:\n  kind: program/v1\n", True),
                               ("harness:\n  kind: program/v1\n  pack:\n    dev: x\n", False),
                               ("harness:\n  kind: program/v1\n  generator: score.py\n", False),
                               ("harness:\n  kind: bars-replay/v1\n", False)):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(yaml)
            self.assertEqual(bool(makefun_kit.local_grade_problem(root)), expected, yaml)

    def test_competitions_are_ranked_and_unsuitable_ones_skipped(self):
        now = 1_800_000_000
        far = now + 5 * 86400
        self.add("crowded", submissions=99, deadline_ts=far)
        self.add("quiet", submissions=1, deadline_ts=far)
        self.add("closing", deadline_ts=now + 3600)
        self.add("fee", deadline_ts=far, warnings_json=["entry fee of $1 USDC"])
        self.add("logo", title="Draw a poster", deadline_ts=far)
        self.add("cooling", deadline_ts=far)
        self.store.record_makefun_run("cooling", "no_improvement", dry_run=False, now_ts=now - 60)
        self.add("spent", deadline_ts=far)
        self.store.set_meta("makefun_quota:spent", now + 60)
        self.add("live", title="Live trading bot on X", deadline_ts=far)
        self.add("boost", deadline_ts=far, raw_json={"desc_snippet": "Boost make.fun's newest posts"})
        self.add("blind", deadline_ts=far, raw_json={"blind_rounds": 3})
        self.add("cooled", deadline_ts=far)
        self.store.set_meta(f"makefun_server_only:cooled", now + 60)

        def picked():
            return [r["slug"] for r in makefun_grinder.pick_competitions(self.store, 10, now_ts=now)]

        self.assertEqual(picked(), ["quiet", "crowded"])
        os.environ["MAKEFUN_PAID_SLUGS"] = "fee"
        self.assertIn("fee", picked())

    def test_a_server_only_kit_is_skipped_with_a_cooldown_and_the_run_advances(self):
        self.add("solo", reward_usd=200.0, deadline_ts=1_800_000_000 + 5 * 86400)
        self.add(deadline_ts=1_800_000_000 + 5 * 86400)
        now = 1_800_000_000
        self.patch(makefun_kit, "local_grade_problem",
                   lambda kit: "server-only program/v1 competition" if "solo" in kit else "")
        self.site = None
        result = self.grind(self.solver(12), now_ts=now, max_tasks=1)
        self.assertEqual([i["status"] for i in result["attempted"]], ["submitted"])
        self.assertEqual([s["id"] for s in result["skipped"]], ["solo"])
        self.assertIn("server-only", result["skipped"][0]["reason"])
        self.assertEqual(self.store.list_makefun_runs("solo")[0]["status"], "skipped")
        self.assertGreater(int(self.store.get_meta("makefun_server_only:solo")), now + 6 * 86400)
        self.assertEqual(self.solved[-1]["brief"]["title"], "Fastest Python solver")

    def test_the_solver_iterates_until_the_score_beats_the_baseline(self):
        self.add()
        result = self.grind(self.solver(10, 11), confirm=False)
        item = result["attempted"][0]
        self.assertEqual((item["status"], item["baseline"], item["score"]), ("drafted", 10.0, 11.0))
        self.assertEqual(len(self.solved), 2)
        self.assertIn("does not beat the baseline 10", self.solved[1]["feedback"])
        self.assertIn("kit/RULES.txt", self.solved[0]["files"])
        self.assertEqual((self.git.calls, self.site.uploads), ([], []))

    def test_no_improvement_is_never_published(self):
        self.add()
        item = self.grind(self.solver(10))["attempted"][0]
        self.assertEqual(item["status"], "qa_failed")
        self.assertEqual(self.store.list_makefun_runs()[0]["status"], "no_improvement")
        self.assertEqual((self.git.calls, self.site.uploads), ([], []))

    def test_an_entry_that_embeds_example_answers_is_rejected(self):
        self.add()
        item = self.grind(self.solver(99, extra=f'A = "{"0123456789" * 4}"\n'))["attempted"][0]
        self.assertIn("embeds the expected output", item["error"])
        self.assertEqual(self.site.uploads, [])

    def test_a_confirmed_entry_is_signed_uploaded_once_and_recorded(self):
        self.add()
        result = self.grind(self.solver(12))
        item = result["attempted"][0]
        self.assertEqual(item["status"], "submitted", item)
        body = self.site.uploads[0]
        digest = hashlib.sha256(b"bundle-bytes").hexdigest()
        for part in (b'name="entry_signature"\r\n\r\nSIG', b"bundle-bytes", digest.encode(), v4.SHA.encode()):
            self.assertIn(part, body)
        self.assertTrue(self.signed[0].startswith("make.fun entry v1\n"))
        run = self.store.list_makefun_runs()[0]
        self.assertEqual((run["status"], run["submission_id"], run["stage"], run["score"], run["dry_run"]),
                         ("submitted", "s1", "scored", 12.0, 0))
        self.assertTrue(self.store.has_delivery("makefun", SLUG))
        push = next(c for c in self.git.calls if c["args"][0] == "push")
        self.assertIn(f"https://github.com/me/{REPO}.git", push["args"])
        self.assertEqual(push["env"]["GIT_AUTHOR_EMAIL"], "7+me@users.noreply.github.com")
        self.assert_pat_only_in_network_git_env()
        self.store.set_status(f"makefun:{SLUG}", "discovered")
        self.assertEqual(self.grind(self.solver(12))["attempted"], [])

    def test_a_pinned_account_signs_the_payout_and_its_delegation(self):
        self.add()
        message = rail_makefun.build_delegation_message("OWNER", self.wallet)
        digest = hashlib.sha256(message.encode()).hexdigest()
        pinned = {"payout_pin": "OWNER", "delegations": [{"message": message, "sha256": digest, "revoked_at": None}]}
        self.assertEqual(self.grind(self.solver(12), client=FakeMakeFun(delegations=pinned))
                         ["attempted"][0]["status"], "submitted")
        self.assertIn(f"\nPayout: OWNER\nDelegation: {digest}\n", self.signed[0])

    def test_a_payout_mismatch_stops_before_anything_is_published(self):
        self.add()
        os.environ["MAKEFUN_PAYOUT_WALLET"] = "SOMEONE"
        item = self.grind(self.solver(12))["attempted"][0]
        self.assertIn("refusing to sign", item["error"])
        self.assertEqual((self.git.calls, self.site.uploads), ([], []))

    def test_an_unknown_outcome_is_never_resent(self):
        self.add()
        lost = rail_makefun.MakeFunError("connection reset")
        item = self.grind(self.solver(12), client=FakeMakeFun(submit=lost))["attempted"][0]
        self.assertEqual(item["status"], "submitting")
        self.assertEqual(self.grind(self.solver(12))["attempted"], [])

    def test_unpaid_fees_spent_quota_and_closed_formats_are_skipped(self):
        for client in (FakeMakeFun(quota={"can_submit": True, "entry_fee": {"due": True}}),
                       FakeMakeFun(requirements={"how_to_submit": {"strict_transcripts": True}}),
                       FakeMakeFun(quota={"can_submit": False})):
            self.store._execute("DELETE FROM makefun_runs")
            self.add()
            result = self.grind(self.solver(12), client=client)
            self.assertEqual((result["attempted"], len(result["skipped"])), ([], 1))
        self.assertEqual(self.solved, [])
        self.assertIsNotNone(self.store.get_meta(f"makefun_quota:{SLUG}"))

    def test_a_live_run_needs_the_operators_own_prompt(self):
        self.add()
        self.prompt = ""
        self.assertIn("MAKEFUN_PROMPT_FILE", self.grind(self.solver(12))["skipped_reason"])

    def test_prizes_are_only_cleared_with_confirm_and_never_as_a_us_person(self):
        site, notes = FakeMakeFun(), []
        client = rail_makefun.MakeFunClient(api_key="k", http=site)
        self.assertTrue(makefun_grinder.sweep_prizes(client)["claims"][0]["dry_run"])
        self.assertEqual(site.posts, [])
        makefun_grinder.sweep_prizes(client, confirm=True, notify_fn=notes.append)
        self.assertEqual(site.posts, [("/api/claims/c1/clearance", {"us_person": False})])
        self.assertEqual(len(notes), 1)


# ---- dispatcher ------------------------------------------------------------------------
class WebQueueTests(v4.RailCase):
    URLS = {"itch_jam": "https://itch.io/jam/x", "devpost": "https://x.devpost.com/",
            "superteam_bounty": "https://earn.superteam.fun/listings/bounty/x"}

    def setUp(self):
        super().setUp()
        self.store = self.db()

    def packaged(self, source, files=None, **fields):
        out_dir = os.path.join(self.tmp, source)
        for name, text in {"README.md": "# Star Hop\n\nHop between stars in this small browser game.\n",
                           "index.html": "<h1>hi</h1>", "app.js": "let x = 1;\n", "test_a.py": TEST_FILE,
                           "SUBMISSION_PACKET.md": "internal", **(files or {})}.items():
            path = os.path.join(out_dir, "project", name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
        self.store.upsert_opportunity(opportunity(source, "1", **{
            "url": self.URLS[source], "category": "game_jam", "status": "qa_passed", "workspace_dir": out_dir,
            **fields}))
        return out_dir

    def test_an_itch_game_becomes_a_zip_and_a_manifest(self):
        out_dir = self.packaged("itch_jam")
        item = auto_dispatcher.run_web_queue(self.store, confirm=True, github=self.github())["attempted"][0]
        self.assertEqual(item["status"], "pending_review", item)
        with open(os.path.join(out_dir, "READY_TO_SUBMIT.json"), encoding="utf-8") as fh:
            manifest = json.load(fh)
        self.assertLessEqual({"target_url", "title", "summary", "zip_path", "repo_url", "wallets",
                              "requires_human_reason"}, set(manifest))
        self.assertEqual((manifest["title"], manifest["wallets"]), ("Star Hop", {"evm": v4.EVM}))
        self.assertLessEqual({"payment", "two_factor"}, set(manifest["stop_on"]))
        with zipfile.ZipFile(manifest["zip_path"]) as archive:
            self.assertEqual(sorted(archive.namelist()), ["README.md", "app.js", "index.html"])
        self.assertEqual(self.store.get_opportunity("itch_jam:1")["status"], "qa_passed")
        again = auto_dispatcher.run_web_queue(self.store, confirm=True, github=self.github())
        self.assertEqual((again["attempted"], len(again["skipped"])), ([], 1))

    def test_a_dry_run_leaves_no_live_manifest_and_publishes_nothing(self):
        out_dir = self.packaged("devpost")
        item = auto_dispatcher.run_web_queue(self.store, github=self.github())["attempted"][0]
        self.assertEqual(item["status"], "drafted")
        self.assertFalse(os.path.exists(os.path.join(out_dir, "READY_TO_SUBMIT.json")))
        self.assertEqual((self.git.calls, self.http.calls), ([], []))

    def test_a_secret_blocks_the_package_and_removes_an_old_manifest(self):
        out_dir = self.packaged("itch_jam", {"app.js": f'const k = "{v4.FAKE_PAT}";\n'})
        live = os.path.join(out_dir, "READY_TO_SUBMIT.json")
        with open(live, "w", encoding="utf-8") as fh:
            fh.write("{}")
        item = auto_dispatcher.run_web_queue(self.store, confirm=True, github=self.github())["attempted"][0]
        self.assertEqual(item["status"], "qa_failed")
        self.assertNotIn(v4.FAKE_PAT, json.dumps(item))
        self.assertFalse(os.path.exists(live))

    def test_foreign_targets_and_human_only_listings_are_refused(self):
        self.packaged("itch_jam", url="https://itch.io.evil.com/jam/x")
        self.packaged("superteam_bounty", agent_access="HUMAN_ONLY")
        result = auto_dispatcher.run_web_queue(self.store, confirm=True, github=self.github(), max_tasks=5)
        self.assertEqual([i["status"] for i in result["attempted"]], ["failed"])
        self.assertIn("human entries only", result["skipped"][0]["reason"])

    def test_a_misplaced_private_key_is_never_listed_as_a_wallet(self):
        os.environ["LX_BOUNTY_EVM_ADDRESS"] = "0x" + "ab" * 32
        self.assertEqual(auto_dispatcher._public_wallets(), {})


class DispatchTests(v4.RailCase):
    def rails(self, **jobs):
        idle = {r: (lambda n: {"rail": "x", "dry_run": True, "attempted": [], "skipped": []})
                for r in auto_dispatcher.RAILS}
        self.patch(auto_dispatcher, "_jobs", lambda *a: {**idle, **jobs})

    @staticmethod
    def one(tasks):
        return {"rail": "x", "dry_run": False, "skipped": [],
                "attempted": [{"id": str(tasks), "status": "submitted", "error": ""}]}

    def test_one_broken_rail_does_not_stop_the_others_and_leaks_nothing(self):
        def broken(tasks):
            raise RuntimeError(f"bad token {v4.FAKE_PAT}")

        db = self.db()
        self.rails(makefun=broken, web_queue=self.one)
        result = auto_dispatcher.run_dispatch(db)
        self.assertEqual((result["submitted"], len(result["errors"])), (1, 1))
        run = db.list_autopilot_runs()[0]
        self.assertTrue(run["finished_at"] and run["rails"].startswith("dispatch,makefun,"))
        self.assertNotIn(v4.FAKE_PAT, json.dumps([result, run]))

    def test_confirmed_runs_respect_caps_and_cooldowns(self):
        db, now = self.db(), 1_800_000_000
        self.rails(github=self.one)
        options = {"rails": ("github",), "confirm": True, "max_tasks": 9}
        first = auto_dispatcher.run_dispatch(db, now_ts=now, **options)
        self.assertEqual(first["rails"]["github"]["attempted"][0]["id"], "2")
        cooling = auto_dispatcher.run_dispatch(db, now_ts=now + 60, **options)
        self.assertIn("cooling down", cooling["rails"]["github"]["skipped_reason"])
        for number in "12":
            db.record_delivery("github", number, "submitted", dry_run=False, now_ts=now)
        capped = auto_dispatcher.run_dispatch(db, now_ts=now + 7200, **options)
        self.assertEqual(capped["rails"]["github"]["skipped_reason"], "daily cap reached")
        status = auto_dispatcher.dispatch_status(db, now_ts=now + 7200)
        self.assertEqual((status["limits"]["github"]["used_24h"], len(status["runs"])), (2, 3))

    def test_every_rail_is_a_dry_run_by_default(self):
        db, seen = self.db(), {}

        def record(name):
            def call(*args, **kwargs):
                seen[name] = kwargs["confirm"]
                return {"rail": name, "dry_run": True, "attempted": [], "skipped": []}
            return call

        self.patch(makefun_grinder, "run_grind", record("makefun"))
        self.patch(chain_audit, "run_audit", record("audit"))
        self.patch(auto_dispatcher, "run_web_queue", record("web_queue"))
        self.patch(auto_dispatcher.web_submitter, "submit_web_queue", record("web_submit"))
        for name in ("fulfill_clawhunt_orders", "run_github_bounty_autopilot", "run_packager_autopilot"):
            self.patch(auto_dispatcher.delivery_engine, name, record(name))
        result = auto_dispatcher.run_dispatch(db)
        self.assertEqual((result["errors"], len(seen), set(seen.values())), ([], 7, {False}))


# ---- storage and CLI ---------------------------------------------------------------------
class StorageAndCliTests(v4.V4Case):
    def test_the_new_tables_are_added_to_an_existing_database_without_losing_rows(self):
        with storage.Storage() as db:
            db.upsert_opportunity(opportunity("immunefi", "old"))
            db._conn.executescript("DROP TABLE audit_findings; DROP TABLE makefun_runs;")
        for _ in range(2):
            with storage.Storage() as db:
                self.assertIsNotNone(db.get_opportunity("immunefi:old"))
                self.assertEqual((db.list_audits(), db.list_makefun_runs()), ([], []))
        with storage.Storage() as db, self.assertRaises(ValueError):
            db.record_audit("u", "immunefi", "verified", private_key="x")

    def test_cli_options_reach_the_pipelines(self):
        done = {"rail": "x", "dry_run": False, "attempted": [], "skipped": [], "errors": []}
        cases = (
            (chain_audit, "run_audit", ["audit", "run", "--remote-host", "old-sg", "--max-targets", "3", "--confirm"],
             {"remote_host": "old-sg", "max_targets": 3, "confirm": True}),
            (chain_audit, "run_audit", ["audit", "run"], {"remote_host": None, "max_targets": 1, "confirm": False}),
            (makefun_grinder, "run_grind", ["makefun", "grind", "--max-tasks", "2"],
             {"max_tasks": 2, "confirm": False}),
            (auto_dispatcher, "run_dispatch", ["dispatch", "run", "--rails", "audit,web_queue", "--max-tasks", "4"],
             {"rails": ("audit", "web_queue"), "max_tasks": 4, "confirm": False}),
        )
        for module, name, argv, expected in cases:
            with self.subTest(argv=argv), mock.patch.object(module, name, return_value={**done, "rails": {}}) as call:
                self.assertEqual(self.run_cli([*argv, "--json"])[0], 0)
                self.assertLessEqual(expected.items(), {k: v for k, v in call.call_args.kwargs.items()}.items())

    def test_cli_status_scan_and_prizes(self):
        with storage.Storage() as db:
            db.upsert_opportunity(opportunity("cantina", "1", raw_json={"repo_urls": ["https://github.com/a/b"]}))
        self.assertIn("a/b", self.run_cli(["audit", "scan"])[1])
        for argv in (["audit", "status"], ["dispatch", "status"]):
            self.assertEqual(self.run_cli(argv)[0], 0)
        self.assertEqual(self.run_cli(["dispatch", "run", "--rails", "nope"])[0], 2)
        notes = []
        with mock.patch.object(rail_makefun, "_http_request", FakeMakeFun()) as site, \
                mock.patch("bounty_loop._notify_fn", return_value=notes.append):
            self.assertEqual(self.run_cli(["makefun", "prizes"])[0], 0)
            self.assertEqual(site.posts, [])
            self.assertEqual(self.run_cli(["makefun", "prizes", "--confirm"])[0], 0)
            self.assertEqual(site.posts, [("/api/claims/c1/clearance", {"us_person": False})])
            self.assertEqual(len(notes), 1)


if __name__ == "__main__":
    unittest.main()
