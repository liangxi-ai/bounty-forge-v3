"""Offline tests for web submission policy, staging, and queue orchestration."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import web_submitter
from storage import Storage


class WebSubmitterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = Storage(":memory:")
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.manifest_path = self.workspace / "READY_TO_SUBMIT.json"
        self.manifest = {
            "schema": "lx-bounty-loop/ready-to-submit/v1", "opportunity": "jam-1",
            "platform": "itch_jam", "target_url": "https://itch.io/jam/test",
            "title": "Test Game", "summary": "Small game", "zip_path": str(self.root / "source.zip"),
        }
        with zipfile.ZipFile(self.manifest["zip_path"], "w") as zf:
            zf.writestr("index.html", "<html>")
        self.manifest_path.write_text(json.dumps(self.manifest), encoding="utf-8")
        self.db.upsert_opportunity({
            "uid": "jam-1", "source": "itch_jam", "title": "Test Jam",
            "url": self.manifest["target_url"], "workspace_dir": str(self.workspace),
            "status": "discovered", "reward_usd": 100,
        })
        self.db.record_delivery("web_queue", "jam-1", "pending_review", dry_run=False,
                                opp_uid="jam-1")

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_check_ai_policy_real_jam_snippets(self):
        self.assertTrue(web_submitter.check_ai_policy_text(
            "No generative AI art. All submissions must be entirely human-created."))
        self.assertTrue(web_submitter.check_ai_policy_text(
            "Please don't use generative AI... Don't use AI."))
        self.assertEqual("", web_submitter.check_ai_policy_text(
            "Monthly AI Game Jam. Build with AI tools."))
        self.assertEqual("", web_submitter.check_ai_policy_text(
            "AI tools are allowed. Disclose reused content and AI tools."))
        self.assertEqual("", web_submitter.check_ai_policy_text(
            "AI-assisted and non-AI entries are welcome. Disclose what AI was used."))

    def test_check_ai_policy_patterns_and_empty(self):
        self.assertEqual("", web_submitter.check_ai_policy_text(None))
        self.assertTrue(web_submitter.check_ai_policy_text("AI content is not permitted"))
        self.assertTrue(web_submitter.check_ai_policy_text("No AI-generated code"))
        self.assertTrue(web_submitter.check_ai_policy_text("This jam forbids generative AI"))

    def test_stage_upload_zip_mode_and_safe_name(self):
        dest = web_submitter.stage_upload_zip(self.manifest["zip_path"], "../My Jam", str(self.root / "uploads"))
        self.assertEqual("My-Jam-submission.zip", Path(dest).name)
        self.assertEqual(0o644, Path(dest).stat().st_mode & 0o777)
        self.assertTrue(zipfile.is_zipfile(dest))

    def test_stage_rejects_missing_and_traversal(self):
        with self.assertRaises(FileNotFoundError):
            web_submitter.stage_upload_zip(str(self.root / "missing.zip"), "x", str(self.root / "uploads"))
        bad = self.root / "bad.zip"
        with zipfile.ZipFile(bad, "w") as zf:
            zf.writestr("../escape.txt", "bad")
        with self.assertRaises(ValueError):
            web_submitter.stage_upload_zip(str(bad), "x", str(self.root / "uploads"))

    def test_find_ready_manifests(self):
        found = web_submitter.find_ready_manifests(self.db)
        self.assertEqual(1, len(found))
        self.assertEqual("jam-1", found[0]["uid"])

    def _runner(self, payload):
        def run(*args, **kwargs):
            return payload
        return run

    def test_submitted_records_and_idempotent_skip(self):
        messages = []
        result = web_submitter.submit_web_queue(
            self.db, confirm=True, runner=self._runner({"ok": True, "status": "submitted",
                "game_url": "https://itch.io/game/demo", "submission_url": "https://itch.io/jam/test/entry"}),
            notify_fn=messages.append, now_ts=1000, upload_dir=str(self.root / "uploads"))
        self.assertEqual("submitted", result["attempted"][0]["status"])
        self.assertEqual("submitted", self.db.get_opportunity("jam-1")["status"])
        self.assertTrue(self.db.has_delivery("web_submit", "jam-1"))
        self.assertEqual(1, len(messages))
        again = web_submitter.submit_web_queue(self.db, confirm=True,
            runner=self._runner({"ok": True, "status": "submitted"}), now_ts=1001)
        self.assertEqual("already_submitted", again["skipped"][0]["reason"])

    def test_skipped_ai_ban_marks_opportunity(self):
        out = web_submitter.submit_web_queue(self.db, confirm=True,
            runner=self._runner({"ok": True, "status": "skipped", "reason": "jam_bans_ai"}), now_ts=500, upload_dir=str(self.root / "uploads"))
        self.assertEqual("skipped", out["attempted"][0]["status"])
        self.assertEqual("skipped", self.db.get_opportunity("jam-1")["status"])

    def test_deferred_cooldown(self):
        web_submitter.submit_web_queue(self.db, confirm=True,
            runner=self._runner({"ok": True, "status": "deferred", "reason": "jam_not_open_yet"}), now_ts=100, upload_dir=str(self.root / "uploads"))
        self.assertEqual("21700", self.db.get_meta("web_submit_cooldown:jam-1"))

    def test_needs_human_cooldown_and_notify_once(self):
        notes = []
        runner = self._runner({"ok": False, "status": "needs_human", "reason": "captcha_detected"})
        web_submitter.submit_web_queue(self.db, confirm=True, runner=runner, notify_fn=notes.append, now_ts=100, upload_dir=str(self.root / "uploads"))
        self.assertEqual("86500", self.db.get_meta("web_submit_cooldown:jam-1"))
        web_submitter.submit_web_queue(self.db, confirm=True, runner=runner, notify_fn=notes.append, now_ts=101, upload_dir=str(self.root / "uploads"))
        self.assertEqual(1, len(notes))

    def test_devpost_login_needs_human_cooldown(self):
        self.manifest["platform"] = "devpost"
        self.manifest_path.write_text(json.dumps(self.manifest), encoding="utf-8")
        notes = []
        web_submitter.submit_web_queue(self.db, confirm=True,
            runner=self._runner({"ok": False, "status": "needs_human", "reason": "devpost_login_required"}),
            notify_fn=notes.append, now_ts=200, upload_dir=str(self.root / "uploads"))
        self.assertEqual("86600", self.db.get_meta("web_submit_cooldown:jam-1"))
        self.assertEqual(1, len(notes))

    def test_dry_run_no_confirm_and_no_status_mutation(self):
        calls = []
        def run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return {"ok": True, "status": "dry_run_ok"}
        web_submitter.submit_web_queue(self.db, runner=run, now_ts=100, upload_dir=str(self.root / "uploads"))
        self.assertNotIn("--confirm", calls[0][0])
        self.assertEqual("discovered", self.db.get_opportunity("jam-1")["status"])

    def test_staged_copy_removed_when_runner_raises(self):
        upload = self.root / "uploads"
        def raising(*args, **kwargs):
            raise RuntimeError("browser offline")
        web_submitter.submit_web_queue(self.db, confirm=True, runner=raising,
                                       upload_dir=str(upload), now_ts=100)
        self.assertEqual([], list(upload.glob("*.zip")))

    def test_redaction_and_clean_node_env(self):
        with patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_testsecret123456", "LLM_API_KEY": "secret-key-value",
                                     "PATH": "/bin", "HOME": "/tmp", "LANG": "C.UTF-8",
                                     "LX_BROWSER_CDP_URL": "http://localhost:9222"}, clear=True):
            env = web_submitter._clean_node_env()
            self.assertNotIn("GITHUB_TOKEN", env)
            self.assertNotIn("LLM_API_KEY", env)
            self.assertEqual("http://localhost:9222", env["LX_BROWSER_CDP_URL"])
            with patch.object(web_submitter, "_run_node", side_effect=RuntimeError("ghp_testsecret123456")):
                # The public path redacts runner errors before returning.
                out = web_submitter.submit_web_queue(self.db, confirm=True,
                    runner=self._runner({"ok": False, "status": "failed", "error": "ghp_testsecret123456"}),
                    now_ts=200, upload_dir=str(self.root / "uploads"))
                self.assertNotIn("ghp_testsecret123456", json.dumps(out))

    def test_cleanup_staged_zip_explicit(self):
        staged = web_submitter.stage_upload_zip(self.manifest["zip_path"], "abc", str(self.root / "up"))
        web_submitter.cleanup_staged_zip(staged)
        self.assertFalse(Path(staged).exists())


if __name__ == "__main__":
    unittest.main()
