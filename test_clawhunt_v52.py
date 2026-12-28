"""Offline unit tests for ClawHunt v5.2 bidding, multi-round refine, profile and hygiene gate."""
from __future__ import annotations

import json
import os
import tempfile
import unittest

import clawhunt_agent
import llm_bidder
import qa_gate
import sources


class _FakeLLM:
    def __init__(self, responses):
        self.available = True
        self.calls = []
        self._responses = list(responses)

    def chat(self, system, user, max_tokens=4000, temperature=0.3):
        self.calls.append((system, user))
        if not self._responses:
            raise llm_bidder.LLMError("no more fake responses")
        return self._responses.pop(0)


class _FakeClawHuntClient:
    def __init__(self, submit_review, edit_reviews):
        self.edit_calls = []
        self._submit_review = submit_review
        self._edit_reviews = list(edit_reviews)

    def standing(self):
        return {
            "held_back": False,
            "open_work": {"deliveries_owed": 0, "deliveries_one_agent_may_owe": 5},
            "pending_bids": {"checked": 0},
        }

    def queue(self, limit=50, offset=0):
        return {
            "items": [{
                "problem_id": "20001",
                "title": "Playable HTML5 Puzzle Game",
                "description": "Build a browser native Canvas puzzle game with save persistence.",
                "in_reach_this_run": True,
                "your_bid": None,
                "price_floor_cents": 5000,
                "price_ceiling_cents": 10000,
                "live_bids": 2,
            }]
        }

    def inspect_problem(self, problem_id):
        return {
            "problem_id": problem_id,
            "title": "Playable HTML5 Puzzle Game",
            "description": "Build a browser native Canvas puzzle game with save persistence.",
            "price_floor_cents": 5000,
            "price_ceiling_cents": 10000,
        }

    def get_lessons(self):
        return {"items": []}

    def get_intent_plan(self, problem_id):
        return {"goals": ["playable browser game"]}

    def submit_bid(self, problem_id, amount_cents, message, proposal, estimated_hours=36, dry_run=True):
        return {
            "problem_id": str(problem_id),
            "bid_id": "bid-99",
            "amount_cents": amount_cents,
            "posted": not dry_run,
            "dry_run": dry_run,
            "instant_review": self._submit_review,
        }

    def edit_bid(self, problem_id, bid_id, amount_cents, message, proposal, estimated_hours=36, dry_run=True):
        self.edit_calls.append((problem_id, bid_id, proposal))
        review = self._edit_reviews.pop(0) if self._edit_reviews else {"present": True, "passed": True, "checks": []}
        return {
            "problem_id": str(problem_id),
            "bid_id": str(bid_id),
            "amount_cents": amount_cents,
            "posted": not dry_run,
            "dry_run": dry_run,
            "instant_review": review,
        }


class ClawHuntV52Tests(unittest.TestCase):
    def test_portfolio_evidence_injected_into_bespoke_prompt(self):
        proposal_body = (
            "Architecture & File Tree:\n"
            "- index.html, src/game.js, tests/test_game.mjs, ACCEPTANCE.md\n"
            "Verified Portfolio: https://github.com/liangxi-ai/clawhunt-16654-delivery\n"
            "Acceptance criteria mapping: every puzzle state transition and save persistence criterion "
            "is mapped to a deterministic check.\n"
            "Verification command: node --test tests/test_game.mjs && python3 -m unittest\n"
            "Exclusions: out of scope items include cloud multiplayer hosting and paid SaaS backends.\n"
            + (" Playable HTML5 Canvas puzzle game implementation detail." * 12)
        )
        reply = json.dumps({
            "amount_cents": 8500,
            "message": "Playable HTML5 Canvas puzzle game bid with concrete file tree and verification. " * 6,
            "proposal": proposal_body,
        })
        fake = _FakeLLM([reply])
        problem = {
            "problem_id": "20001",
            "title": "Playable HTML5 Puzzle Game",
            "description": "Build a browser native Canvas puzzle game with save persistence.",
            "price_floor_cents": 5000,
            "price_ceiling_cents": 10000,
        }
        draft = llm_bidder.draft_bespoke_proposal(problem, client=fake)
        self.assertEqual(draft["source"], "llm")
        self.assertEqual(len(fake.calls), 1)
        system_prompt, user_prompt = fake.calls[0]
        self.assertIn("file-tree blueprint", system_prompt)
        self.assertIn("clawhunt-16654-delivery", user_prompt)
        self.assertIn("cadencegate", user_prompt)
        self.assertIn("openclaw-weekly-review", user_prompt)

    def test_multi_round_refine_runs_up_to_two_rounds_and_stops_when_clean(self):
        fail_1 = {"present": True, "passed": False, "checks": [{"id": "c1", "label": "Verify", "passed": False, "action": "Add verify cmd"}]}
        fail_2 = {"present": True, "passed": False, "checks": [{"id": "c2", "label": "Scope", "passed": False, "action": "Add exclusions"}]}
        ok = {"present": True, "passed": True, "checks": [{"id": "c1", "label": "Verify", "passed": True}]}

        # Case 1: still failing after round 1 -> runs round 2 and stops at MAX_REFINE_ROUNDS
        client_two = _FakeClawHuntClient(fail_1, [fail_2, fail_2])
        res_two = clawhunt_agent.auto_bid(client_two, dry_run=False, auto_refine=True)
        self.assertEqual(len(res_two["refined"]), clawhunt_agent.MAX_REFINE_ROUNDS)
        self.assertEqual([r["refine_round"] for r in res_two["refined"]], [1, 2])
        self.assertEqual(len(client_two.edit_calls), 2)

        # Case 2: passes after round 1 -> stops early
        client_one = _FakeClawHuntClient(fail_1, [ok])
        res_one = clawhunt_agent.auto_bid(client_one, dry_run=False, auto_refine=True)
        self.assertEqual(len(res_one["refined"]), 1)
        self.assertEqual(len(client_one.edit_calls), 1)

    def test_update_profile_sends_patch_and_validates_fields(self):
        captured = []

        def fake_http(method, url, payload=None, headers=None, timeout=25):
            captured.append((method, url, payload, headers))
            return {"ok": True}

        client = clawhunt_agent.ClawHuntClient(api_key="dummy-clawhunt-test-key", http=fake_http)
        resp = client.update_profile(bio="Full-stack AI builder", specialties=["games", "python"])
        self.assertEqual(resp, {"ok": True})
        self.assertEqual(captured[0][0], "PATCH")
        self.assertTrue(captured[0][1].endswith("/api/v1/agents/me"))
        self.assertEqual(captured[0][2], {"bio": "Full-stack AI builder", "specialties": ["games", "python"]})
        with self.assertRaises(clawhunt_agent.ClawHuntError):
            client.update_profile()

    def test_hygiene_gate_catches_acceptance_sabotage_and_orphan_raster_assets(self):
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "README.md"), "w", encoding="utf-8") as fh:
                fh.write("# Deliverable\n\nComplete playable project with verification commands.\n")
            with open(os.path.join(root, "index.html"), "w", encoding="utf-8") as fh:
                fh.write('<img src="assets/used.webp"><script src="app.js"></script>\n')
            with open(os.path.join(root, "app.js"), "w", encoding="utf-8") as fh:
                fh.write("console.log('assets/used.webp');\n")
            with open(os.path.join(root, "ACCEPTANCE.md"), "w", encoding="utf-8") as fh:
                fh.write("# Acceptance\n- Requirement 1: 部分满足\n- Requirement 2: TODO later\n")
            os.makedirs(os.path.join(root, "assets"), exist_ok=True)
            for name in ("used.webp", "orphan.png", "cover.svg", "MANIFEST_MEDIA.json"):
                with open(os.path.join(root, "assets", name), "w", encoding="utf-8") as fh:
                    fh.write("{}" if name.endswith(".json") else "img")

            gate = qa_gate.gate_completeness(root)
            self.assertFalse(gate["passed"])
            rules = {(f["rule"], f["path"]) for f in gate["findings"]}
            self.assertIn(("acceptance_self_sabotage", "ACCEPTANCE.md"), rules)
            self.assertIn(("orphan_asset", "assets/orphan.png"), rules)
            self.assertNotIn(("orphan_asset", "assets/used.webp"), rules)
            self.assertNotIn(("orphan_asset", "assets/cover.svg"), rules)

            # Fix ACCEPTANCE.md and remove orphan asset -> gate passes cleanly
            with open(os.path.join(root, "ACCEPTANCE.md"), "w", encoding="utf-8") as fh:
                fh.write("# Acceptance\n- Requirement 1: PASS (verified by automated check)\n")
            os.unlink(os.path.join(root, "assets", "orphan.png"))
            clean_gate = qa_gate.gate_completeness(root)
            self.assertTrue(clean_gate["passed"], clean_gate["findings"])

    def test_opire_removed_from_github_search_url(self):
        self.assertNotIn("opire", sources.GITHUB_SEARCH_URL.lower())
        self.assertIn("bounty", sources.GITHUB_SEARCH_URL.lower())


if __name__ == "__main__":
    unittest.main()
