"""Offline unit tests for Mogong v5.1: isolated Pirten bridge + final-review gate."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import tempfile
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import delivery_engine
import mogong_runner
import notifier
import pirten_bridge
import storage


class PirtenConversionTests(unittest.TestCase):
    def test_anthropic_to_responses_full_roundtrip_shape(self):
        body = {
            "model": "claude-sonnet-4-5",
            "system": [{"type": "text", "text": "You are Mogong."}],
            "max_tokens": 2048,
            "tools": [{
                "name": "write_file",
                "description": "Write file",
                "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            }],
            "tool_choice": {"type": "tool", "name": "write_file"},
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "Start"}]},
                {"role": "assistant", "content": [
                    {"type": "thinking", "thinking": "internal"},
                    {"type": "text", "text": "Working"},
                    {"type": "tool_use", "id": "call_1", "name": "write_file", "input": {"path": "a.py"}},
                ]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "call_1", "content": "ok"},
                    {"type": "text", "text": "Continue"},
                ]},
            ],
        }
        out = pirten_bridge.anthropic_to_responses(body, "gpt-6.3-astra")
        self.assertEqual(out["model"], "gpt-6.3-astra")
        self.assertTrue(out["stream"])
        self.assertEqual(out["instructions"], "You are Mogong.")
        self.assertEqual(out["max_output_tokens"], 2048)
        self.assertEqual(out["tool_choice"], {"type": "function", "name": "write_file"})
        self.assertEqual(len(out["tools"]), 1)
        types = [i.get("type") or i.get("role") for i in out["input"]]
        self.assertEqual(types, ["user", "assistant", "function_call", "function_call_output", "user"])
        self.assertEqual(out["input"][2]["call_id"], "call_1")
        self.assertEqual(out["input"][3]["output"], "ok")

    def test_stream_responses_to_anthropic_sse_text_and_tool(self):
        upstream = [
            'data: {"type":"response.created","response":{"id":"resp_123"}}\n',
            'data: {"type":"response.output_text.delta","delta":"Hello "}\n',
            'data: {"type":"response.output_text.delta","delta":"world"}\n',
            'data: {"type":"response.output_item.done","item":{"type":"function_call","call_id":"fc_1","name":"Bash","arguments":"{\\"command\\":\\"ls\\"}"}}\n',
            'data: {"type":"response.completed","response":{"id":"resp_123","usage":{"input_tokens":12,"output_tokens":34}}}\n',
        ]
        chunks = []
        pirten_bridge.stream_responses_to_anthropic_sse(upstream, chunks.append, "claude-sonnet-4-5")
        joined = b"".join(chunks).decode("utf-8")
        self.assertIn("event: message_start", joined)
        self.assertIn('"text_delta", "text": "Hello "', joined)
        self.assertIn('"type": "tool_use", "id": "fc_1", "name": "Bash"', joined)
        self.assertIn('"stop_reason": "tool_use"', joined)
        self.assertIn("event: message_stop", joined)

    def test_responses_to_anthropic_json(self):
        upstream = [
            'data: {"type":"response.output_text.delta","delta":"Done"}\n',
            'data: {"type":"response.completed","response":{"id":"resp_9","usage":{"input_tokens":5,"output_tokens":7}}}\n',
        ]
        res = pirten_bridge.responses_to_anthropic_json(upstream, "claude-sonnet-4-5")
        self.assertEqual(res["stop_reason"], "end_turn")
        self.assertEqual(res["content"][0]["text"], "Done")
        self.assertEqual(res["usage"], {"input_tokens": 5, "output_tokens": 7})


class PirtenBridgeServerTests(unittest.TestCase):
    def _start_mock(self, handler_cls):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        srv.daemon_threads = True
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        return srv, th, f"http://127.0.0.1:{srv.server_address[1]}"

    def test_auth_count_tokens_primary_secondary_and_fallback(self):
        seen_models = []
        fallback_hits = []

        class MockPirten(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.loads(raw.decode())
                m = body["model"]
                seen_models.append(m)
                if m == "fail-primary":
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b'{"error":"busy"}')
                    return
                if m == "fail-secondary":
                    self.send_response(502)
                    self.end_headers()
                    self.wfile.write(b'{"error":"down"}')
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b'data: {"type":"response.output_text.delta","delta":"OK-PIRTEN"}\n\n')
                self.wfile.write(b'data: {"type":"response.completed","response":{"id":"r1","usage":{"input_tokens":3,"output_tokens":4}}}\n\n')

        class MockFallback(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                fallback_hits.append(self.headers.get("x-api-key"))
                out = json.dumps({"id": "msg_fb", "type": "message", "role": "assistant",
                                  "content": [{"type": "text", "text": "OK-FALLBACK"}],
                                  "model": "tier-scout", "stop_reason": "end_turn",
                                  "usage": {"input_tokens": 1, "output_tokens": 2}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        p_srv, p_th, p_url = self._start_mock(MockPirten)
        f_srv, f_th, f_url = self._start_mock(MockFallback)
        try:
            with pirten_bridge.PirtenLoopbackBridge(
                pirten_api_key="dummy-pirten-test-key",
                pirten_base_url=p_url,
                primary_model="fail-primary",
                secondary_model="gpt-6.2-sol",
                fallback_base_url=f_url,
                fallback_api_key="wk_fallback_secret",
            ) as bridge:
                # Wrong token rejected with 401
                req_bad = Request(bridge.base_url + "/v1/messages", data=b"{}",
                                  headers={"x-api-key": "wrong", "Content-Type": "application/json"}, method="POST")
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(req_bad, timeout=5)
                self.assertEqual(ctx.exception.code, 401)
                ctx.exception.close()

                # count_tokens works with ephemeral token
                req_cnt = Request(bridge.base_url + "/v1/messages/count_tokens", data=b'{"messages":[]}',
                                  headers={"x-api-key": bridge.ephemeral_token, "Content-Type": "application/json"}, method="POST")
                with urlopen(req_cnt, timeout=5) as r:
                    self.assertGreaterEqual(json.loads(r.read().decode())["input_tokens"], 1)

                # Primary fails -> secondary succeeds
                req_ok = Request(
                    bridge.base_url + "/v1/messages",
                    data=json.dumps({"model": "claude-sonnet-4-5", "stream": False,
                                     "messages": [{"role": "user", "content": "hi"}]}).encode(),
                    headers={"x-api-key": bridge.ephemeral_token, "Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req_ok, timeout=5) as r:
                    res = json.loads(r.read().decode())
                self.assertEqual(res["content"][0]["text"], "OK-PIRTEN")
                self.assertEqual(seen_models, ["fail-primary", "gpt-6.2-sol"])

            # Both primary and secondary fail -> local gateway fallback succeeds
            with pirten_bridge.PirtenLoopbackBridge(
                pirten_api_key="dummy-pirten-test-key",
                pirten_base_url=p_url,
                primary_model="fail-primary",
                secondary_model="fail-secondary",
                fallback_base_url=f_url,
                fallback_api_key="wk_fallback_secret",
            ) as bridge2:
                req_fb = Request(
                    bridge2.base_url + "/v1/messages",
                    data=json.dumps({"model": "claude-sonnet-4-5", "stream": False,
                                     "messages": [{"role": "user", "content": "hi"}]}).encode(),
                    headers={"x-api-key": bridge2.ephemeral_token, "Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req_fb, timeout=5) as r:
                    res_fb = json.loads(r.read().decode())
                self.assertEqual(res_fb["content"][0]["text"], "OK-FALLBACK")
                self.assertEqual(fallback_hits, ["wk_fallback_secret"])
        finally:
            p_srv.shutdown()
            p_srv.server_close()
            f_srv.shutdown()
            f_srv.server_close()
            p_th.join(timeout=2)
            f_th.join(timeout=2)

    def test_pirten_key_never_enters_child_env(self):
        fake_key = "dummy-pirten-never-leak-to-child"
        env_patch = {
            "MOGONG_USE_PIRTEN": "1",
            "PIRTEN_API_KEY": fake_key,
            "MOGONG_ANTHROPIC_API_KEY": "wk_test_mogong",
        }
        with mock.patch.dict(os.environ, env_patch, clear=False):
            cenv = mogong_runner.child_env(media=True)
            self.assertNotIn("PIRTEN_API_KEY", cenv)
            self.assertNotIn("MOGONG_PIRTEN_API_KEY", cenv)
            self.assertNotIn(fake_key, json.dumps(cenv))
            doc = mogong_runner.doctor()
            self.assertEqual(doc["coding_backend"]["mode"], "pirten")
            self.assertEqual(doc["coding_backend"]["pirten_model"], "gpt-6.3-astra")
            self.assertEqual(doc["coding_backend"]["pirten_reasoning_effort"], "xhigh")

    def test_max_effort_locked_on_claude_and_pirten_responses(self):
        out = pirten_bridge.anthropic_to_responses(
            {"messages": [{"role": "user", "content": "hi"}]},
            "gpt-6.3-astra",
        )
        self.assertEqual(out["reasoning"], {"effort": "xhigh"})
        with mock.patch.dict(os.environ, {"MOGONG_EFFORT": "ultracode", "MOGONG_MODEL": "claude-fable-5-2"}, clear=False):
            cmd = mogong_runner.build_command("claude-fable-5-2")
            self.assertIn("--effort", cmd)
            self.assertEqual(cmd[cmd.index("--effort") + 1], "ultracode")
            self.assertEqual(cmd[cmd.index("--model") + 1], "claude-fable-5-2")
            cenv = mogong_runner.child_env(media=False)
            self.assertEqual(cenv["CLAUDE_CODE_EFFORT_LEVEL"], "ultracode")


class FinalReviewGateTests(unittest.TestCase):
    def test_notifier_request_review_prefers_gemini_workspace_wakeup(self):
        with tempfile.TemporaryDirectory() as td:
            db = storage.Storage(os.path.join(td, "b.db"))
            key_file = os.path.join(td, "hub.key")
            gem_tok = os.path.join(td, "launch.token")
            s1 = os.path.join(td, "dsh-active.json")
            s2 = os.path.join(td, "ui-active.json")
            with open(key_file, "w", encoding="utf-8") as fh:
                fh.write("lxh_test_hub_key")
            with open(gem_tok, "w", encoding="utf-8") as fh:
                fh.write("gem_test_token")
            with open(s1, "w", encoding="utf-8") as fh:
                json.dump({"uiSessionId": "session-newest-123", "updatedAt": 200}, fh)
            with open(s2, "w", encoding="utf-8") as fh:
                json.dump({"uiSessionId": "gem-older-456", "updatedAt": 100}, fh)
            hub_calls, gem_calls = [], []

            n = notifier.Notifier(
                db, key_file=key_file,
                post_fn=lambda url, payload, key: hub_calls.append((url, payload, key)) or True,
                gem_token_file=gem_tok,
                gem_post_fn=lambda url, payload, tok: gem_calls.append((url, payload, tok)) or True,
                gem_session_files=(s1, s2),
            )
            res = n.request_review("待审 #16657", "请审源码", notify_text="墨工做完了")
            self.assertEqual(res, {"woke": True, "notified": True})
            self.assertEqual(len(gem_calls), 1)
            self.assertTrue(gem_calls[0][0].endswith("/gem/api/internal/wakeup"))
            self.assertEqual(gem_calls[0][1]["uiSessionId"], "session-newest-123")
            self.assertEqual(gem_calls[0][1]["source"], "mogong")
            self.assertEqual(gem_calls[0][1]["status"], "pending_review")
            self.assertEqual(gem_calls[0][2], "gem_test_token")
            self.assertEqual(len(hub_calls), 1)
            self.assertEqual(hub_calls[0][1]["name"], "message_xiong")
            db.close()

    def test_notifier_request_review_falls_back_to_wake_set(self):
        with tempfile.TemporaryDirectory() as td:
            db = storage.Storage(os.path.join(td, "b.db"))
            key_file = os.path.join(td, "hub.key")
            with open(key_file, "w", encoding="utf-8") as fh:
                fh.write("lxh_test_hub_key")
            calls = []

            def fake_post(url, payload, key):
                calls.append((url, payload, key))
                return True

            n = notifier.Notifier(db, key_file=key_file, post_fn=fake_post, gem_token_file="")
            res = n.request_review("待审 #16654", "请审源码", notify_text="墨工做完了")
            self.assertEqual(res, {"woke": True, "notified": True})
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0][1]["name"], "wake_set")
            self.assertEqual(calls[0][1]["arguments"]["when"], "1m")
            self.assertEqual(calls[1][1]["name"], "message_xiong")
            db.close()

    def test_clawhunt_pauses_in_pending_review_then_approves(self):
        with tempfile.TemporaryDirectory() as td:
            db = storage.Storage(os.path.join(td, "b.db"))
            workdir = os.path.join(td, "hunts")
            submitted = []
            wakes = []

            class FakeClient:
                base_url = "https://clawhunt.store"
                authenticated = True

                def events(self, after=0, limit=100):
                    return {"items": [{"id": 1, "problem_id": "16654", "event_type": "assigned", "title": "Game Order"}]}

                def my_orders(self):
                    return {"items": []}

                def get_my_orders(self):
                    return {"items": []}

                def inspect_problem(self, pid):
                    return {"data": {"id": pid, "title": "Game Order", "status": "in_progress",
                                     "description": "Build offline game", "acceptance_criteria": "Runs offline"}}

                def get_intent_plan(self, pid):
                    return {}

                def precheck_solution(self, pid, payload):
                    return {"passed": True, "issues": []}

                def submit_solution(self, pid, payload, confirm=False):
                    submitted.append((pid, confirm))
                    return {"ok": True}

            class FakeGitHub:
                authenticated = True

                def git(self, *args, cwd=None, auth=False):
                    return ""

                def commit_all(self, root, message):
                    return "a" * 40

                def publish_repo(self, root, name, description, message):
                    return {"repo_url": f"https://github.com/liangxi-ai/{name}", "commit_sha": "b" * 40}

            class FakeLLM:
                available = True
                calls = 0
                tokens_used = 0

            def fake_solve(engine, brief, root, llm, **kwargs):
                with open(os.path.join(root, "ACCEPTANCE.md"), "w", encoding="utf-8") as fh:
                    fh.write("# Acceptance\n- Criterion 1: met by app.py\n")
                with open(os.path.join(root, "app.py"), "w", encoding="utf-8") as fh:
                    fh.write("def ok():\n    return True\n")
                return {
                    "passed": True, "engine": "claude-code", "engine_failed": False,
                    "files": {"ACCEPTANCE.md": "ok", "app.py": "ok"},
                    "report": {"passed": True, "gates": [], "test_commands": ["python3 -m unittest"], "test_output": "OK"},
                }

            with mock.patch.object(delivery_engine.mogong_runner, "solve", side_effect=fake_solve), \
                 mock.patch.object(delivery_engine.mogong_runner, "engine_problem", return_value=""), \
                 mock.patch.object(delivery_engine.mogong_runner, "should_use_claude_code", return_value=True), \
                 mock.patch.object(delivery_engine.workshop, "attach_media", return_value={"files": [], "errors": []}):
                res1 = delivery_engine.fulfill_clawhunt_orders(
                    db, client=FakeClient(), github=FakeGitHub(), llm=FakeLLM(),
                    confirm=True, workdir=workdir, engine="claude-code", final_review=True,
                    review_fn=lambda pid, title, rpath, repo, sha: wakes.append((pid, rpath, repo)),
                )
                self.assertEqual(len(res1["attempted"]), 1)
                self.assertEqual(res1["attempted"][0]["status"], "pending_review")
                self.assertEqual(submitted, [])
                self.assertEqual(len(wakes), 1)
                self.assertTrue(os.path.isfile(wakes[0][1]))
                self.assertTrue(db.has_pending_review("clawhunt", "16654"))
                self.assertEqual(len(db.list_pending_reviews("clawhunt")), 1)

                # Second patrol skips already pending_review order
                res2 = delivery_engine.fulfill_clawhunt_orders(
                    db, client=FakeClient(), github=FakeGitHub(), llm=FakeLLM(),
                    confirm=True, workdir=workdir, engine="claude-code", final_review=True,
                )
                self.assertEqual(res2["attempted"], [])
                self.assertEqual(res2["skipped"][0]["reason"], "pending final review")

            # Dry-run approve does not submit
            dry = delivery_engine.approve_clawhunt_submission(db, "16654", client=FakeClient(), workdir=workdir, confirm=False)
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dry_run"])
            self.assertEqual(submitted, [])

            # Confirm approve submits once and clears pending review
            notified = []
            live = delivery_engine.approve_clawhunt_submission(
                db, "16654", client=FakeClient(), workdir=workdir, confirm=True, notify_fn=notified.append
            )
            self.assertTrue(live["ok"])
            self.assertEqual(live["status"], "submitted")
            self.assertEqual(submitted, [("16654", True)])
            self.assertEqual(len(notified), 1)
            self.assertFalse(db.has_pending_review("clawhunt", "16654"))
            self.assertEqual(db.list_pending_reviews("clawhunt"), [])

            # Re-approving is safely skipped
            dup = delivery_engine.approve_clawhunt_submission(db, "16654", client=FakeClient(), workdir=workdir, confirm=True)
            self.assertTrue(dup["skipped"])
            self.assertEqual(len(submitted), 1)
            db.close()


if __name__ == "__main__":
    unittest.main()
