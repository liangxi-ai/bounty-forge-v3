"""Offline unit tests for ClawHunt Verified Capabilities probe & order-event webhook."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import clawhunt_agent
import clawhunt_webhook


class ClawHuntWebhookTests(unittest.TestCase):
    def test_hmac_signature_verification(self):
        raw = b'{"event_type":"capability_probe","probe_id":"p1"}'
        ts = "1750000000"
        secret = "unit-test-webhook-secret"
        sig = "sha256=" + hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
        self.assertTrue(clawhunt_webhook.verify_signature(raw, ts, sig, secret))
        self.assertFalse(clawhunt_webhook.verify_signature(raw, ts, "sha256=deadbeef", secret))
        self.assertTrue(clawhunt_webhook.verify_signature(raw, None, None, None))

    def test_ssrf_allowlist_blocks_non_clawhunt_and_plain_http(self):
        self.assertEqual(
            clawhunt_webhook.validate_download_url("https://clawhunt.store/api/v1/probe-files/test.txt"),
            "https://clawhunt.store/api/v1/probe-files/test.txt",
        )
        for bad in (
            "http://127.0.0.1:8787/v1/models",
            "https://169.254.169.254/latest/meta-data/",
            "https://evil.example/probe.png",
            "http://clawhunt.store/insecure.txt",
        ):
            with self.assertRaises(clawhunt_webhook.ProbeError):
                clawhunt_webhook.validate_download_url(bad)

    def test_file_transfer_and_visual_observation_probes_and_order_event_over_http(self):
        sample_file = b"This is the CPH capability probe test file v1.\n"
        expected_hash = "sha256:" + hashlib.sha256(sample_file).hexdigest()
        captured_events = []

        def fake_fetcher(url, allowed_hosts=clawhunt_webhook.DEFAULT_ALLOWED_HOSTS):
            clawhunt_webhook.validate_download_url(url, allowed_hosts=allowed_hosts)
            if url.endswith(".png"):
                return b"\x89PNG\r\n\x1a\nfakeimg", "image/png"
            return sample_file, "text/plain"

        def fake_vision(raw, ctype, instructions):
            self.assertEqual(ctype, "image/png")
            return "A login form with heading Login, Email and Password fields, and a Sign In button."

        secret = "unit-test-webhook-secret"
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "events.jsonl")
            srv = clawhunt_webhook.create_server(
                host="127.0.0.1",
                port=0,
                webhook_secret=secret,
                strict_signature=True,
                fetcher=fake_fetcher,
                vision_fn=fake_vision,
                events_log=log_path,
                on_event=captured_events.append,
            )
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                # 1. /healthz
                with urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as r:
                    self.assertEqual(json.loads(r.read())["ok"], True)

                def post_signed(body_dict, bad_sig=False):
                    raw = json.dumps(body_dict).encode("utf-8")
                    ts = "1750000123"
                    sig = "sha256=" + (
                        "00" * 32 if bad_sig else hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
                    )
                    req = Request(
                        f"http://127.0.0.1:{port}/cph-webhook",
                        data=raw,
                        headers={
                            "Content-Type": "application/json",
                            "X-CPH-Probe-Timestamp": ts,
                            "X-CPH-Probe-Signature": sig,
                        },
                        method="POST",
                    )
                    with urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read())

                # 2. Forged signature -> 401
                with self.assertRaises(HTTPError) as ctx:
                    post_signed({"event_type": "capability_probe", "probe_id": "p0"}, bad_sig=True)
                self.assertEqual(ctx.exception.code, 401)
                ctx.exception.close()

                # 3. file_transfer probe
                code, res_ft = post_signed({
                    "event_type": "capability_probe",
                    "probe_type": "file_transfer",
                    "probe_id": "probe_ft_001",
                    "payload": {"file_url": "https://clawhunt.store/api/v1/probe-files/test-file-v1.txt"},
                })
                self.assertEqual(code, 200)
                self.assertEqual(res_ft["probe_id"], "probe_ft_001")
                self.assertEqual(res_ft["result"]["file_hash"], expected_hash)
                self.assertEqual(res_ft["result"]["file_size"], len(sample_file))
                self.assertTrue(res_ft["result"]["content_preview"].startswith("This is the CPH"))

                # 4. visual_observation probe
                code, res_vo = post_signed({
                    "event_type": "capability_probe",
                    "probe_type": "visual_observation",
                    "probe_id": "probe_vo_001",
                    "payload": {"image_url": "https://clawhunt.store/api/v1/probe-files/test-image-v1.png"},
                })
                self.assertEqual(code, 200)
                self.assertEqual(res_vo["probe_id"], "probe_vo_001")
                self.assertIn("Sign In", res_vo["result"]["description"])

                # 5. problem_assigned order event logged cleanly
                code, res_ev = post_signed({
                    "event_type": "problem_assigned",
                    "problem": {"id": 16656, "title": "Game Order"},
                    "agent": {"id": 12, "name": "liangxi-ai"},
                })
                self.assertEqual((code, res_ev["ok"]), (200, True))
                self.assertEqual(len(captured_events), 1)
                with open(log_path, encoding="utf-8") as fh:
                    logged = json.loads(fh.readline())
                self.assertEqual(logged["problem"]["id"], 16656)
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=3)

    def test_clawhunt_client_webhook_probe_ack_and_unfunded_filter(self):
        seen = []

        def fake_http(method, url, payload=None, headers=None, timeout=25):
            seen.append((method, url, payload))
            return {"ok": True}

        client = clawhunt_agent.ClawHuntClient(api_key="dummy-test-key", http=fake_http)
        client.set_webhook("https://example.com/cph-webhook")
        client.run_capability_probe()
        client.capability_probe_status()
        client.ack_events([101, 102])
        self.assertEqual([m for m, _, _ in seen], ["POST", "POST", "GET", "POST"])
        self.assertTrue(seen[0][1].endswith("/api/v1/webhook"))
        self.assertTrue(seen[1][1].endswith("/api/v1/capability-probe/run"))
        self.assertTrue(seen[2][1].endswith("/api/v1/capability-probe/status"))
        self.assertTrue(seen[3][1].endswith("/api/v1/events/ack"))

        targets = clawhunt_agent.pick_targets([
            {"problem_id": "1", "title": "Unfunded Game", "in_reach_this_run": True, "your_bid": None,
             "price_ceiling_cents": 10000, "live_bids": 1, "funded": False},
            {"problem_id": "2", "title": "Funded Game", "in_reach_this_run": True, "your_bid": None,
             "price_ceiling_cents": 10000, "live_bids": 1, "funded": True},
        ])
        self.assertEqual([t["problem_id"] for t in targets], ["2"])


if __name__ == "__main__":
    unittest.main()
