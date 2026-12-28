"""Full offline test suite for the lx-bounty-loop module (all network calls mocked)."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import bounty_loop
import notifier
import scoring
import sources
import storage
import treasury

NOW = 1_700_000_000
CST = timezone(timedelta(hours=8))


def make_item(uid="superteam_bounty:b1", **overrides):
    item = dict(
        uid=uid,
        source="superteam_bounty",
        external_id="b1",
        title="Build agent tool",
        sponsor="ACME Labs",
        url="https://example.test/b1",
        category="bounty",
        payout_rail="crypto",
        token="USDC",
        reward_usd=5000.0,
        deadline_ts=NOW + 10 * 86400,
        submissions=8,
        kyc_required=0,
        agent_access="open",
        score=80.0,
        tier="S",
        reasons_json="[]",
        warnings_json="[]",
        raw_json='{"id":"b1"}',
    )
    item.update(overrides)
    return item


class TempDBMixin:
    def make_db(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "bounty.db")
        db = storage.Storage(path)
        self.addCleanup(db.close)
        return db, path, tmp.name


class SourcesTests(unittest.TestCase):
    def test_superteam_bounties_parse_and_skip_closed(self):
        payload = [
            {
                "id": "b1", "title": "Build an agent SDK", "slug": "agent-sdk",
                "type": "bounty", "token": "USDC", "rewardAmount": 5000,
                "maxRewardAsk": 6000, "minRewardAsk": 1000,
                "deadline": "2099-01-02T03:04:05.000Z", "status": "OPEN",
                "agentAccess": "open", "sponsor": {"name": "ACME"},
                "_count": {"Submission": 7},
            },
            {
                "id": "b2", "title": "Closed task", "slug": "closed", "type": "bounty",
                "status": "CLOSED", "token": "USDC", "rewardAmount": 100,
            },
            {
                "id": "b3", "title": "Announced", "slug": "done", "type": "bounty",
                "status": "OPEN", "isWinnersAnnounced": True, "token": "USDC",
                "rewardAmount": 100,
            },
            {
                "id": "p1", "title": "Project work", "slug": "proj", "type": "project",
                "status": "OPEN", "token": "USDC", "rewardAmount": 1000,
                "deadline": "2099-02-01T00:00:00Z",
            },
        ]
        with mock.patch.object(sources, "_get_json", return_value=payload), \
                mock.patch.object(sources, "_superteam_region_and_desc", return_value=("Global", "")):
            items = sources.fetch_superteam_bounties()
        self.assertEqual(len(items), 2)
        first = items[0]
        self.assertEqual(first["uid"], "superteam_bounty:b1")
        self.assertEqual(first["url"], "https://earn.superteam.fun/listings/bounty/agent-sdk")
        self.assertEqual(first["reward_usd"], 5000.0)
        self.assertEqual(first["submissions"], 7)
        self.assertEqual(first["deadline_ts"], int(
            datetime(2099, 1, 2, 3, 4, 5, tzinfo=timezone.utc).timestamp()))
        self.assertEqual(first["payout_rail"], "crypto")
        self.assertEqual(first["kyc_required"], 0)
        self.assertEqual(first["category"], "bounty")
        self.assertEqual(first["sponsor"], "ACME")
        self.assertIn("b1", first["raw_json"])
        self.assertEqual(items[1]["uid"], "superteam_bounty:p1")
        self.assertTrue(items[1]["url"].endswith("/listings/project/proj"))

    def test_crunchdao_filters_and_maps_competitions_offline(self):
        payload = [
            {"name": "synth", "status": "OPEN", "prizePoolUsd": 1000,
             "prizePoolShortText": "1,000 USDC", "end": "2099-01-02T03:04:05Z",
             "mode": "continuous", "shortDescription": "x" * 350},
            {"name": "points", "status": "OPEN", "prizePoolUsd": 0,
             "prizePoolShortText": "Points"},
            {"name": "closed", "status": "CLOSED", "prizePoolUsd": 20},
            {"name": "no-rewards", "status": "OPEN", "prizePoolUsd": 0,
             "prizePoolShortText": "No rewards"},
            {"name": "no-prize", "status": "LATE_SUBMISSIONS", "prizePoolUsd": 0,
             "prizePoolShortText": "No prize"},
            {"name": "paused-ml", "status": "LATE_SUBMISSIONS", "prizePoolUsd": 200,
             "prizePoolShortText": "Rewards paused"},
        ]
        with mock.patch.object(sources, "_get_json", return_value=payload) as get_json:
            items = sources.fetch_crunchdao_competitions()
        get_json.assert_called_once_with("https://api.hub.crunchdao.com/v1/competitions")
        self.assertEqual({item["external_id"] for item in items}, {"synth", "paused-ml"})
        item = next(item for item in items if item["external_id"] == "synth")
        self.assertEqual(item["category"], "quant")
        self.assertEqual(item["payout_rail"], "crypto")
        self.assertEqual(item["token"], "USDC")
        self.assertEqual(item["kyc_required"], 1)
        self.assertEqual(item["deadline_ts"], int(datetime(2099, 1, 2, 3, 4, 5, tzinfo=timezone.utc).timestamp()))
        raw = json.loads(item["raw_json"])
        self.assertEqual(len(raw["shortDescription"]), 300)
        self.assertTrue(any("暂停" in w for w in json.loads(item["warnings_json"])))
        paused = next(item for item in items if item["external_id"] == "paused-ml")
        self.assertTrue(any("暂停" in w for w in json.loads(paused["warnings_json"])))

    def test_itch_jams_offline_cash_ai_ban_amount_and_deadline(self):
        listing = ('<a href="/jam/ai-cash"><img src="thumb.png"/></a>'
                   '<a href="https://itch.io/jam/ai-cash">$500 AI Game Jam</a>'
                   '<a href="/jam/micro-072"><img src="m.png"/></a>'
                   '<a href="/jam/micro-072">Micro Jam 072 - AI Game Jam</a>')
        first_detail = "Welcome AI tools. $10,0000+ headline; cash prize pool $500 USD cash prize pool. to 2099-02-03 04:05:06"
        banned_detail = "Generative AI is not allowed. $100 prize"
        with mock.patch.object(sources, "_get_text", side_effect=[listing, listing, first_detail, banned_detail]):
            items = sources.fetch_itch_jams()
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["external_id"], "ai-cash")
        self.assertEqual(item["reward_usd"], 500.0)
        self.assertEqual(item["category"], "game_jam")
        self.assertTrue(json.loads(item["raw_json"])["ai_friendly"])
        self.assertEqual(item["deadline_ts"], int(datetime(2099, 2, 3, 4, 5, 6, tzinfo=timezone.utc).timestamp()))

    def test_superteam_grants(self):
        payload = [
            {"slug": "g1", "title": "Ecosystem grant", "minReward": 1000,
             "maxReward": 8000, "token": "USDC", "totalApplications": 12,
             "sponsor": {"name": "Foundation"}},
            {"slug": "g2", "title": "Bad grant"},
        ]
        with mock.patch.object(sources, "_get_json", return_value=payload):
            items = sources.fetch_superteam_grants()
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["uid"], "superteam_grant:g1")
        self.assertEqual(items[0]["category"], "grant")
        self.assertEqual(items[0]["reward_usd"], 8000.0)
        self.assertEqual(items[0]["deadline_ts"], None)
        self.assertEqual(items[0]["submissions"], 12)
        self.assertEqual(items[0]["url"], "https://earn.superteam.fun/grants/g1")
        self.assertEqual(items[1]["reward_usd"], 0.0)

    def test_sherlock_contests_skip_private(self):
        payload = {"items": [
            {"id": 91, "title": "DeFi audit", "rewards": "$50,000", "prize_pool": 50000,
             "token": "USDC", "starts_at": "2099-01-01", "ends_at": 4102444800,
             "status": "RUNNING", "private": False},
            {"id": 92, "title": "Private", "prize_pool": 100, "private": True,
             "status": "RUNNING"},
        ]}
        with mock.patch.object(sources, "_get_json", return_value=payload):
            items = sources.fetch_sherlock_contests()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["uid"], "sherlock:91")
        self.assertEqual(items[0]["category"], "audit")
        self.assertEqual(items[0]["deadline_ts"], 4102444800)
        self.assertEqual(items[0]["url"], "https://audits.sherlock.xyz/contests/91")
        self.assertEqual(items[0]["reward_usd"], 50000.0)

    def test_cantina_filters_completed_and_parses_kyc(self):
        payload = [
            {"id": "c1", "name": "Protocol audit", "url": "https://cantina.xyz/c/1",
             "company": {"name": "Proto"}, "currencyCode": "USDC",
             "totalRewardPot": 150000, "status": "accepting",
             "kycRequired": True, "timeframe": {"end": "2099-03-01T00:00:00Z"}},
            {"id": "c2", "name": "Ended", "status": "COMPLETED", "totalRewardPot": 10,
             "url": "u", "kycRequired": False},
            {"id": "c3", "name": "Escalations", "status": "escalations_ended",
             "totalRewardPot": 10, "url": "u"},
        ]
        with mock.patch.object(sources, "_get_json", return_value=payload):
            items = sources.fetch_cantina_competitions()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["uid"], "cantina:c1")
        self.assertEqual(items[0]["kyc_required"], 1)
        self.assertEqual(items[0]["sponsor"], "Proto")
        self.assertEqual(items[0]["reward_usd"], 150000.0)
        self.assertIsNotNone(items[0]["deadline_ts"])

    def test_sherlock_queries_created_and_running_separately_and_deduplicates(self):
        seen_urls = []

        def fake_get(url):
            seen_urls.append(url)
            if url.endswith("status=CREATED"):
                return {"items": [
                    {"id": 101, "title": "Upcoming Vault", "prize_pool": 40000,
                     "token": "USDC", "ends_at": 4102444800, "private": False},
                    {"id": 102, "title": "Overlap", "prize_pool": 60000,
                     "token": "USDC", "ends_at": 4102444800, "private": False},
                ]}
            if url.endswith("status=RUNNING"):
                return {"items": [
                    {"id": 102, "title": "Overlap", "prize_pool": 60000,
                     "token": "USDC", "ends_at": 4102444800, "private": False},
                    {"id": 103, "title": "Live Bridge", "prize_pool": 80000,
                     "token": "USDC", "ends_at": 4102444800, "private": False},
                ]}
            raise AssertionError(f"unexpected url: {url}")

        with mock.patch.object(sources, "_get_json", side_effect=fake_get):
            items = sources.fetch_sherlock_contests()
        self.assertEqual([u.split("status=")[-1] for u in seen_urls], ["CREATED", "RUNNING"])
        self.assertTrue(all("," not in u for u in seen_urls))
        self.assertEqual([it["uid"] for it in items], ["sherlock:101", "sherlock:102", "sherlock:103"])

        def partial_fail(url):
            if url.endswith("status=CREATED"):
                raise RuntimeError("timeout")
            return {"items": [{"id": 201, "title": "Only Running", "prize_pool": 25000,
                               "token": "USDC", "ends_at": 4102444800, "private": False}]}

        with mock.patch.object(sources, "_get_json", side_effect=partial_fail):
            items = sources.fetch_sherlock_contests()
        self.assertEqual([it["uid"] for it in items], ["sherlock:201"])

    def test_cantina_merges_competitions_and_bounties_and_filters_private_inactive(self):
        comps = [
            {"id": "c1", "name": "Live Contest", "kind": "public_contest", "status": "live",
             "url": "https://cantina.xyz/competitions/c1", "company": {"name": "Alpha"},
             "currencyCode": "USDC", "totalRewardPot": "100000", "kycRequired": False,
             "timeframe": {"end": "2099-03-01T00:00:00Z"}},
            {"id": "c2", "name": None, "kind": "private_contest", "status": "live"},
        ]
        bounties = [
            {"id": "c1", "name": "Dup", "kind": "public_bounty", "status": "live",
             "totalRewardPot": "100000"},
            {"id": "b1", "name": "Morpho", "kind": "public_bounty", "status": "live",
             "url": "https://cantina.xyz/bounties/b1", "company": {"name": "Morpho Labs"},
             "currencyCode": "USDC", "totalRewardPot": "2500000", "kycRequired": False,
             "submissionFee": "30.00", "totalFindings": 120,
             "timeframe": {"start": "2024-01-01T00:00:00Z", "end": None},
             "assetGroups": [{"big": "blob"}], "instructions": "huge markdown"},
            {"id": "b2", "name": "Judging One", "kind": "public_bounty", "status": "judging"},
            {"id": "b3", "name": "Migrated One", "kind": "public_bounty", "status": "migrated"},
            {"id": "b4", "name": None, "kind": "private_bounty", "status": "live"},
        ]

        def fake_get(url):
            if url.endswith("/competitions"):
                return comps
            if url.endswith("/bounties"):
                return bounties
            raise AssertionError(url)

        with mock.patch.object(sources, "_get_json", side_effect=fake_get):
            items = sources.fetch_cantina_competitions()
        self.assertEqual([it["uid"] for it in items], ["cantina:c1", "cantina:b1"])
        b1 = items[1]
        self.assertEqual(b1["submissions"], 120)
        self.assertEqual(b1["kyc_required"], 0)
        self.assertEqual(b1["reward_usd"], 2500000.0)
        self.assertTrue(any("押金" in w and "30" in w for w in json.loads(b1["warnings_json"])))
        raw_obj = json.loads(b1["raw_json"])
        self.assertNotIn("assetGroups", raw_obj)
        self.assertNotIn("instructions", raw_obj)

        def partial_fail(url):
            if url.endswith("/competitions"):
                raise RuntimeError("502")
            return bounties

        with mock.patch.object(sources, "_get_json", side_effect=partial_fail):
            items = sources.fetch_cantina_competitions()
        self.assertEqual([it["uid"] for it in items], ["cantina:c1", "cantina:b1"])

    def test_devpost_html_prize_and_location_filter(self):
        payload = {"hackathons": [
            {"id": "h1", "title": "Online Hackathon", "url": "https://devpost.com/h/h1",
             "organization_name": "Org", "prize_amount": '$<span data-currency-value>10,000</span>',
             "registrations_count": 40, "invite_only": False,
             "displayed_location": {"location": "Online"},
             "submission_period_dates": [{"end": "2099-04-01T00:00:00Z"}]},
            {"id": "h2", "title": "Invite only", "prize_amount": "$100",
             "invite_only": True, "displayed_location": {"location": "Online"}},
            {"id": "h3", "title": "Offline", "prize_amount": "$100",
             "invite_only": False, "displayed_location": {"location": "San Francisco, CA"}},
        ]}
        with mock.patch.object(sources, "_get_json", return_value=payload):
            items = sources.fetch_devpost_hackathons()
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["uid"], "devpost:h1")
        self.assertEqual(item["reward_usd"], 10000.0)
        self.assertEqual(item["payout_rail"], "fiat_check_rules")
        self.assertEqual(item["submissions"], 40)
        self.assertIsNotNone(item["deadline_ts"])
        self.assertTrue(any("规则" in w for w in json.loads(item["warnings_json"])))

    def test_each_source_isolates_fetch_failures(self):
        for fn in (sources.fetch_superteam_bounties, sources.fetch_superteam_grants,
                   sources.fetch_sherlock_contests, sources.fetch_cantina_competitions,
                   sources.fetch_devpost_hackathons):
            with mock.patch.object(sources, "_get_json", side_effect=RuntimeError("offline")):
                self.assertEqual(fn(), [], fn.__name__)

    def test_detail_strips_html_and_scripts(self):
        html = ("<html><head><script>secret()</script><style>x{}</style></head>"
                "<body><h1>Bounty rules</h1><p>Ship &amp; tell &lt;code&gt;.</p></body></html>")
        with mock.patch.object(sources, "_get_text", return_value=html):
            text = sources.fetch_superteam_detail("b1")
        self.assertIn("Bounty rules", text)
        self.assertIn("Ship & tell <code>.", text)
        self.assertNotIn("secret()", text)
        self.assertNotIn("<h1>", text)

    def test_detail_parses_json_description(self):
        payload = json.dumps({"title": "Agent Challenge", "description": "<h2>Goal</h2><p>Build fast</p>"})
        with mock.patch.object(sources, "_get_text", return_value=payload):
            text = sources.fetch_superteam_detail("b1")
        self.assertIn("Agent Challenge", text)
        self.assertIn("Goal Build fast", text)
        self.assertNotIn("<h2>", text)

    def test_devpost_string_date_range(self):
        payload = {"hackathons": [{
            "id": "h9", "title": "Agent Web", "url": "https://devpost.com/h/h9",
            "organization_name": "Org", "prize_amount": '$<span data-currency-value>10,000</span>',
            "registrations_count": 25, "invite_only": False,
            "displayed_location": {"location": "Online"},
            "submission_period_dates": "Nov 11, 2026 - Jan 11, 2027",
        }]}
        with mock.patch.object(sources, "_get_json", return_value=payload):
            items = sources.fetch_devpost_hackathons()
        self.assertEqual(len(items), 1)
        expected = int(datetime(2027, 1, 11, 23, 59, 59, tzinfo=timezone.utc).timestamp())
        self.assertEqual(items[0]["deadline_ts"], expected)


class ScoringTests(unittest.TestCase):
    def base(self, **overrides):
        item = dict(title="misc work", payout_rail="crypto", kyc_required=0,
                    reward_usd=100, submissions=100, deadline_ts=None,
                    category="bounty")
        item.update(overrides)
        return item

    def test_ai_friendly_bonus_and_paused_reward_penalty(self):
        baseline = scoring.score_opportunity(self.base(), now_ts=NOW)
        friendly = scoring.score_opportunity(
            self.base(raw={"ai_friendly": True}), now_ts=NOW)
        paused = scoring.score_opportunity(
            self.base(warnings=["奖励状态暂停，请核实"]), now_ts=NOW)
        self.assertEqual(friendly["score"], baseline["score"] + 6)
        self.assertIn("明确欢迎AI工具 +6", friendly["reasons"])
        self.assertEqual(paused["score"], baseline["score"] - 20)
        self.assertIn("奖励暂停或含费用风险 -20", paused["reasons"])

    def test_base_score_is_50_and_tier_b(self):
        result = scoring.score_opportunity(self.base(), now_ts=NOW)
        self.assertEqual(result["score"], 50.0)
        self.assertEqual(result["tier"], "B")
        self.assertEqual(result["warnings"], [])
        self.assertTrue(result["reasons"])

    def test_expired_short_circuits(self):
        result = scoring.score_opportunity(
            self.base(deadline_ts=NOW - 1, reward_usd=100000, submissions=1), now_ts=NOW)
        self.assertEqual(result["score"], 0.0)
        self.assertEqual(result["tier"], "C")
        self.assertEqual(result["warnings"], ["已截止"])

    def test_rail_and_kyc(self):
        fiat = scoring.score_opportunity(self.base(payout_rail="fiat_check_rules"), now_ts=NOW)
        self.assertEqual(fiat["score"], 28.0)
        self.assertIn("需核验官方规则是否排除大陆居民及收款通道", fiat["warnings"])
        kyc = scoring.score_opportunity(self.base(kyc_required=1), now_ts=NOW)
        self.assertEqual(kyc["score"], 15.0)
        self.assertIn("要求KYC核验", kyc["warnings"])

    def test_reward_tiers_are_exclusive(self):
        expected = {0: 46.0, 300: 55.0, 1000: 60.0, 10000: 64.0}
        for reward, score in expected.items():
            with self.subTest(reward=reward):
                self.assertEqual(scoring.score_opportunity(
                    self.base(reward_usd=reward), now_ts=NOW)["score"], score)

    def test_submission_tiers(self):
        expected = {10: 70.0, 30: 62.0, 80: 54.0, 150: 50.0, 151: 35.0, 600: 25.0}
        for submissions, score in expected.items():
            with self.subTest(submissions=submissions):
                self.assertEqual(scoring.score_opportunity(
                    self.base(submissions=submissions), now_ts=NOW)["score"], score)

    def test_deadline_windows(self):
        cases = [(10 * 86400, 59.0), (3 * 86400, 59.0), (2 * 86400, 50.0),
                 (0.5 * 86400, 26.0), (40 * 86400, 44.0), (None, 50.0)]
        for delta, score in cases:
            with self.subTest(delta=delta):
                deadline = None if delta is None else NOW + int(delta)
                self.assertEqual(scoring.score_opportunity(
                    self.base(deadline_ts=deadline), now_ts=NOW)["score"], score)

    def test_keywords_cap_and_penalty(self):
        positive = scoring.score_opportunity(
            self.base(title="build agent dev code sdk api tool protocol audit"), now_ts=NOW)
        self.assertEqual(positive["score"], 68.0)
        negative = scoring.score_opportunity(
            self.base(title="twitter thread giveaway meme"), now_ts=NOW)
        self.assertEqual(negative["score"], 25.0)
        self.assertIn("疑似低门槛内卷/社媒水单或地域岗位", negative["warnings"])
        both = scoring.score_opportunity(
            self.base(title="build agent twitter thread"), now_ts=NOW)
        self.assertEqual(both["score"], 31.0)

    def test_tier_boundaries_and_clamp(self):
        self.assertEqual(scoring.score_opportunity(
            self.base(title="build an agent", kyc_required=0, reward_usd=10000,
                      submissions=1, deadline_ts=NOW + 3 * 86400), now_ts=NOW)["tier"], "S")
        self.assertEqual(scoring.score_opportunity(
            self.base(reward_usd=1000), now_ts=NOW)["tier"], "A")
        self.assertEqual(scoring.score_opportunity(self.base(), now_ts=NOW)["tier"], "B")
        self.assertEqual(scoring.score_opportunity(
            self.base(deadline_ts=NOW + 40 * 86400), now_ts=NOW)["tier"], "C")
        low = scoring.score_opportunity(
            self.base(payout_rail="fiat_check_rules", kyc_required=1, reward_usd=0,
                      submissions=600, deadline_ts=NOW + 3600,
                      title="meme twitter thread"), now_ts=NOW)
        self.assertEqual(low["score"], 0.0)
        high = scoring.score_opportunity(
            self.base(title="build agent dev code sdk", reward_usd=100000,
                      submissions=0, deadline_ts=NOW + 10 * 86400), now_ts=NOW)
        self.assertEqual(high["score"], 100.0)

    def test_source_warnings_are_merged_and_deduplicated(self):
        result = scoring.score_opportunity(
            self.base(payout_rail="fiat_check_rules",
                      warnings=["需核验官方规则是否排除大陆居民及收款通道", "custom"]),
            now_ts=NOW)
        self.assertEqual(result["warnings"],
                         ["需核验官方规则是否排除大陆居民及收款通道", "custom"])

    def test_regional_grant_is_downweighted(self):
        global_grant = scoring.score_opportunity(
            self.base(category="grant", title="Build Agentic Grants", reward_usd=5000, submissions=5),
            now_ts=NOW)
        regional_grant = scoring.score_opportunity(
            self.base(category="grant", title="Solana Foundation Australia Grants", reward_usd=5000, submissions=5),
            now_ts=NOW)
        self.assertGreater(global_grant["score"], regional_grant["score"])
        self.assertTrue(any("地区定向" in w for w in regional_grant["warnings"]))

    def test_regional_bounty_and_deposit_trap_penalized(self):
        clean_b = scoring.score_opportunity(
            self.base(title="Build Solana CLI", reward_usd=1000, submissions=5, raw={"region": "Global", "desc_snippet": "ship clean code"}),
            now_ts=NOW)
        ua_b = scoring.score_opportunity(
            self.base(title="Build Solana CLI", reward_usd=1000, submissions=5, raw={"region": "Ukraine", "desc_snippet": ""}),
            now_ts=NOW)
        dep_b = scoring.score_opportunity(
            self.base(title="Build Solana CLI", reward_usd=1000, submissions=5, raw={"region": "Global", "desc_snippet": "Fund your agent wallet with at least 20 USDC"}),
            now_ts=NOW)
        self.assertGreater(clean_b["score"], ua_b["score"])
        self.assertGreater(clean_b["score"], dep_b["score"])
        self.assertTrue(any("地区限制：Ukraine" in w for w in ua_b["warnings"]))
        self.assertTrue(any("垫资" in w for w in dep_b["warnings"]))


class StorageTests(TempDBMixin, unittest.TestCase):
    def test_upsert_preserves_managed_fields_and_updates_visible_fields(self):
        db, _, _ = self.make_db()
        item = make_item()
        self.assertEqual(db.upsert_opportunity(item, now_ts=1000), "inserted")
        db.set_status(item["uid"], "shortlisted", note="manual note", now_ts=1100)
        db.set_workspace(item["uid"], "/tmp/ws", now_ts=1150)
        db.set_notified(item["uid"], 1200)
        changed = make_item(title="New title", reward_usd=9000.0, submissions=99,
                            score=95.0, deadline_ts=5000, raw_json='{"id":"b1","v":2}',
                            status="won", note="hacked", first_seen_at=1,
                            notified_at=1)
        self.assertEqual(db.upsert_opportunity(changed, now_ts=2000), "updated")
        row = db.get_opportunity(item["uid"])
        self.assertEqual(row["title"], "New title")
        self.assertEqual(row["reward_usd"], 9000.0)
        self.assertEqual(row["submissions"], 99)
        self.assertEqual(row["score"], 95.0)
        self.assertEqual(row["deadline_ts"], 5000)
        self.assertEqual(row["last_seen_at"], 2000)
        self.assertEqual(json.loads(row["raw_json"])["v"], 2)
        self.assertEqual(row["status"], "shortlisted")
        self.assertEqual(row["note"], "manual note")
        self.assertEqual(row["workspace_dir"], "/tmp/ws")
        self.assertEqual(row["first_seen_at"], 1000)
        self.assertEqual(row["notified_at"], 1200)

    def test_expiry_on_upsert_only_for_open_states(self):
        db, _, _ = self.make_db()
        item = make_item(deadline_ts=1500)
        db.upsert_opportunity(item, now_ts=1000)
        self.assertEqual(db.get_opportunity(item["uid"])["status"], "discovered")
        db.upsert_opportunity(item, now_ts=2000)
        self.assertEqual(db.get_opportunity(item["uid"])["status"], "expired")
        db.set_status(item["uid"], "working")
        db.upsert_opportunity(item, now_ts=3000)
        self.assertEqual(db.get_opportunity(item["uid"])["status"], "working")

    def test_expire_past_deadlines(self):
        db, _, _ = self.make_db()
        db.upsert_opportunity(make_item("a", deadline_ts=1500), now_ts=1000)
        db.upsert_opportunity(make_item("b", deadline_ts=3000), now_ts=1000)
        db.set_status("b", "shortlisted")
        db.upsert_opportunity(make_item("c", deadline_ts=1000), now_ts=1000)
        db.set_status("c", "submitted")
        self.assertEqual(db.expire_past_deadlines(2000), 1)
        self.assertEqual(db.get_opportunity("a")["status"], "expired")
        self.assertEqual(db.get_opportunity("b")["status"], "shortlisted")
        self.assertEqual(db.get_opportunity("c")["status"], "submitted")

    def test_list_filters_and_status_validation(self):
        db, _, _ = self.make_db()
        db.upsert_opportunity(make_item("a", score=90, status="shortlisted"), now_ts=1000)
        db.upsert_opportunity(make_item("b", score=50, payout_rail="fiat_check_rules"), now_ts=1000)
        db.upsert_opportunity(make_item("c", score=70, status="won"), now_ts=1000)
        rows = db.list_opportunities(limit=10, status="shortlisted", rail="crypto", min_score=0)
        self.assertEqual([r["uid"] for r in rows], ["a"])
        rows = db.list_opportunities(limit=10, rail="all", min_score=60)
        self.assertEqual([r["uid"] for r in rows], ["a", "c"])
        rows = db.list_opportunities(limit=1, rail="all")
        self.assertEqual(len(rows), 1)
        with self.assertRaises(ValueError):
            db.set_status("a", "not-a-status")
        with self.assertRaises(KeyError):
            db.set_status("missing", "won")

    def test_snapshots_baseline_and_pruning(self):
        db, _, _ = self.make_db()
        db.record_snapshot("solana", "addr", "SOL", 1.5, "ok", "", checked_at=1000)
        db.record_snapshot("solana", "addr", "SOL", 0.0, "error", "rpc down", checked_at=1100)
        row = db.get_latest_ok_balance("solana", "addr", "SOL")
        self.assertEqual(row["balance"], 1.5)
        self.assertIsNone(db.get_latest_ok_balance("solana", "addr", "USDC"))
        db.record_snapshot("solana", "addr", "SOL", 2.0, "ok", "", checked_at=900000)
        self.assertEqual(db.prune_old_snapshots(keep_days=1, now_ts=900000), 2)
        self.assertEqual(db.get_latest_ok_balance("solana", "addr", "SOL")["balance"], 2.0)

    def test_payout_events_and_meta(self):
        db, _, _ = self.make_db()
        db.set_meta("counter", "7")
        self.assertEqual(db.get_meta("counter"), "7")
        self.assertIsNone(db.get_meta("absent"))
        db.add_payout_event("ethereum", "0xabc", "USDC", 10.0, 11.5, 1.5,
                            detected_at=1000, note="test")
        events = db.list_payout_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["delta"], 1.5)
        self.assertEqual(events[0]["notified"], 0)
        db.mark_payout_notified(events[0]["id"])
        self.assertEqual(db.list_payout_events(notified=True)[0]["notified"], 1)

    def test_scan_runs_recorded(self):
        db, _, _ = self.make_db()
        db.record_scan_run(started_at=1000, finished_at=1005,
                           source_counts={"superteam_bounty": 2}, new_count=2,
                           updated_count=0, error="")
        self.assertEqual(db.latest_scan_run()["new_count"], 2)
        self.assertEqual(json.loads(db.latest_scan_run()["source_counts_json"])["superteam_bounty"], 2)


class TreasuryTests(TempDBMixin, unittest.TestCase):
    def setUp(self):
        db, _, tmp = self.make_db()
        self.db = db
        self.tmp = tmp
        self.env = mock.patch.dict(os.environ, {
            "LX_BOUNTY_SOLANA_ADDRESS": "SoPublicAddr",
            "LX_BOUNTY_ETHEREUM_ADDRESS": "0xAbCdEf0000000000000000000000000000000001",
        }, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_solana_and_evm_encoding_and_baseline_then_alert(self):
        state = {"step": 1}
        calls = []

        def rpc(url, method, params):
            calls.append((method, params))
            if method == "getBalance":
                return {"value": 2_000_000_000 if state["step"] == 1 else 2_020_000_000}
            if method == "getTokenAccountsByOwner":
                if params[1]["mint"] == treasury.SOL_USDC_MINT:
                    amount = 10.0 if state["step"] == 1 else 11.5
                    return {"value": [{"account": {"data": {"parsed": {"info": {
                        "tokenAmount": {"uiAmount": amount}}}}}}]}
                return {"value": []}
            if method == "eth_getBalance":
                return "0xde0b6b3a7640000"
            if method == "eth_call":
                expected = "0x70a08231" + "abcdef0000000000000000000000000000000001".rjust(64, "0")
                self.assertEqual(params[0]["data"], expected)
                if params[0]["to"].lower() == treasury.EVM_CHAINS["ethereum"]["tokens"]["USDC"].lower():
                    amount = 100.0 if state["step"] == 1 else 101.25
                    return hex(int(amount * 1_000_000))
                return "0x0"
            raise AssertionError("unexpected method " + method)

        tr = treasury.Treasury(self.db, rpc_call=rpc)
        self.assertEqual(tr.check_balances(now_ts=1000), [])
        self.assertEqual(len(self.db.list_payout_events()), 0)
        state["step"] = 2
        alerts = tr.check_balances(now_ts=2000)
        self.assertEqual(len(alerts), 3)
        events = self.db.list_payout_events()
        self.assertEqual(len(events), 3)
        self.assertAlmostEqual(max(e["delta"] for e in events), 1.5)
        self.assertTrue(all(e["notified"] == 0 for e in events))
        self.assertTrue(any(m == "getTokenAccountsByOwner" and
                            p[1]["mint"] == treasury.SOL_USDC_MINT for m, p in calls))
        self.assertTrue(any(m == "getBalance" and p == ["SoPublicAddr"] for m, p in calls))

    def test_rpc_error_does_not_overwrite_baseline_or_alert(self):
        state = {"fail": False}

        def rpc(url, method, params):
            if method == "getBalance" and state["fail"]:
                raise treasury.RPCError("public rpc unavailable")
            if method == "getBalance":
                return {"value": 3_000_000_000}
            if method == "getTokenAccountsByOwner":
                return {"value": []}
            if method == "eth_getBalance":
                return "0x0"
            if method == "eth_call":
                return "0x0"
            raise AssertionError(method)

        tr = treasury.Treasury(self.db, rpc_call=rpc)
        tr.check_balances(now_ts=1000)
        state["fail"] = True
        self.assertEqual(tr.check_balances(now_ts=2000), [])
        failed = [r for r in self.db._rows("SELECT * FROM wallet_snapshots WHERE raw_status='error'")]
        self.assertTrue(failed)
        state["fail"] = False
        self.assertEqual(tr.check_balances(now_ts=3000), [])
        self.assertEqual(len(self.db.list_payout_events()), 0)

    def test_no_configured_addresses_is_noop(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            tr = treasury.Treasury(self.db, rpc_call=mock.Mock())
            self.assertEqual(tr.check_balances(now_ts=1000), [])
            self.assertEqual(self.db._rows("SELECT * FROM wallet_snapshots"), [])

    def test_shared_evm_address_covers_all_five_chains(self):
        addr = "0xAbCdEf0000000000000000000000000000000001"
        with mock.patch.dict(os.environ, {"LX_BOUNTY_EVM_ADDRESS": addr}, clear=True):
            tr = treasury.Treasury(
                self.db,
                rpc_call=lambda url, method, params: "0x0",
            )
            self.assertEqual(tr.check_balances(now_ts=1000), [])
            chains = {r["chain"] for r in self.db._rows("SELECT DISTINCT chain FROM wallet_snapshots")}
            self.assertEqual(chains, set(treasury.EVM_CHAINS.keys()))

    def test_multiple_solana_addresses_monitored_independently(self):
        step = {"n": 1}

        def rpc(url, method, params):
            addr = params[0]
            if method == "getBalance":
                return {"value": 0}
            if method == "getTokenAccountsByOwner":
                if addr == "SolPrivy2" and params[1]["mint"] == treasury.SOL_USDC_MINT:
                    amt = 0.0 if step["n"] == 1 else 250.0
                    return {"value": [{"account": {"data": {"parsed": {"info": {
                        "tokenAmount": {"uiAmount": amt}}}}}}]}
                return {"value": []}
            raise AssertionError(method)

        with mock.patch.dict(
            os.environ,
            {"LX_BOUNTY_SOLANA_ADDRESS": "SolSelf1, SolPrivy2, SolSelf1"},
            clear=True,
        ):
            tr = treasury.Treasury(self.db, rpc_call=rpc)
            self.assertEqual(tr.check_balances(now_ts=1000), [])
            addrs = {r["address"] for r in self.db._rows("SELECT DISTINCT address FROM wallet_snapshots")}
            self.assertEqual(addrs, {"SolSelf1", "SolPrivy2"})
            step["n"] = 2
            alerts = tr.check_balances(now_ts=2000)
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]["address"], "SolPrivy2")
            self.assertEqual(alerts[0]["asset"], "USDC")
            self.assertAlmostEqual(alerts[0]["delta"], 250.0)


class NotifierTests(TempDBMixin, unittest.TestCase):
    def make_notifier(self, hour=9, key="hub-key-xyz"):
        db, _, tmp = self.make_db()
        key_file = os.path.join(tmp, "hub.key")
        if key is not None:
            with open(key_file, "w", encoding="utf-8") as fh:
                fh.write(key + "\n")
        posts = []
        n = notifier.Notifier(
            db, key_file=key_file,
            post_fn=lambda url, payload, secret: posts.append((url, payload, secret)) or True,
            now_fn=lambda: datetime(2026, 1, 1, hour, 30, tzinfo=CST),
            max_daily=3)
        return db, n, posts, key_file

    def test_payload_is_exact_and_key_never_in_text(self):
        db, n, posts, _ = self.make_notifier()
        self.assertTrue(n.notify("hello 量汐"))
        self.assertEqual(len(posts), 1)
        url, payload, secret = posts[0]
        self.assertEqual(url, "http://127.0.0.1:8787/brain/hub/tool-call")
        self.assertEqual(payload, {"name": "message_xiong",
                                   "arguments": {"text": "hello 量汐", "push_email": False,
                                                 "source": "量汐链上狩猎"},
                                   "confirm_external": False})
        self.assertEqual(secret, "hub-key-xyz")
        self.assertNotIn("hub-key-xyz", json.dumps(payload, ensure_ascii=False))

    def test_quiet_hours_block_regular_but_not_urgent(self):
        db, n, posts, _ = self.make_notifier(hour=2)
        self.assertFalse(n.notify("quiet"))
        self.assertEqual(posts, [])
        self.assertTrue(n.notify("到账啦", urgent=True))
        self.assertEqual(len(posts), 1)

    def test_daily_cap_applies_to_regular_only(self):
        db, n, posts, _ = self.make_notifier()
        n.max_daily = 1
        self.assertTrue(n.notify("first"))
        self.assertFalse(n.notify("second"))
        self.assertTrue(n.notify("urgent payout", urgent=True))
        self.assertEqual(len(posts), 2)

    def test_missing_or_empty_key_skips_gracefully(self):
        db, n, posts, key_file = self.make_notifier(key=None)
        self.assertFalse(n.notify("no key"))
        self.assertEqual(posts, [])
        with open(key_file, "w", encoding="utf-8") as fh:
            fh.write("   \n")
        self.assertFalse(n.notify("blank key"))
        self.assertEqual(posts, [])

    def test_payout_alert_format(self):
        db, n, posts, _ = self.make_notifier(hour=2)
        alert = {"chain": "solana", "asset": "USDC", "delta": 12.5,
                 "address": "SoPublic", "new_balance": 100.0}
        self.assertTrue(n.send_payout_alert(alert))
        text = posts[0][1]["arguments"]["text"]
        self.assertIn("USDC", text)
        self.assertIn("12.50", text)
        self.assertIn("solana", text)


class CliTests(TempDBMixin, unittest.TestCase):
    def setUp(self):
        self.db, self.db_path, self.tmp = self.make_db()
        self.env = mock.patch.dict(os.environ, {
            "LX_BOUNTY_DB": self.db_path,
            "LX_BOUNTY_SOLANA_ADDRESS": "SoPublic",
            "LX_BOUNTY_ETHEREUM_ADDRESS": "0xabc",
        }, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def run_cli(self, argv):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bounty_loop.main(argv)
        return code, out.getvalue(), err.getvalue()

    def empty_sources(self):
        return mock.patch.multiple(
            bounty_loop.sources,
            fetch_superteam_bounties=mock.Mock(return_value=[]),
            fetch_superteam_grants=mock.Mock(return_value=[]),
            fetch_sherlock_contests=mock.Mock(return_value=[]),
            fetch_cantina_competitions=mock.Mock(return_value=[]),
            fetch_code4rena_audits=mock.Mock(return_value=[]),
            fetch_dev_challenges=mock.Mock(return_value=[]),
            fetch_devpost_hackathons=mock.Mock(return_value=[]),
            fetch_crunchdao_competitions=mock.Mock(return_value=[]),
            fetch_itch_jams=mock.Mock(return_value=[]),
            fetch_immunefi_bounties=mock.Mock(return_value=[]),
            fetch_zindi_competitions=mock.Mock(return_value=[]),
            fetch_ml_contests=mock.Mock(return_value=[]),
            fetch_clawhunt_bounties=mock.Mock(return_value=[]),
            fetch_makefun_competitions=mock.Mock(return_value=[]),
            fetch_github_bounties=mock.Mock(return_value=[]),
            fetch_hackernews_bounties=mock.Mock(return_value=[]),
        )

    def test_scan_list_state_show_scaffold_status_health(self):
        future_dl = int(datetime.now(timezone.utc).timestamp()) + 10 * 86400
        item = make_item(uid="superteam_bounty:b1", deadline_ts=future_dl)
        with self.empty_sources(), mock.patch.object(
                bounty_loop.sources, "fetch_superteam_bounties", return_value=[item]):
            code, out, _ = self.run_cli(["scan", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["scanned"], len(bounty_loop.SOURCE_FETCHERS))
        self.assertEqual(payload["new"], 1)
        row = storage.Storage(self.db_path).get_opportunity("superteam_bounty:b1")
        self.assertEqual(row["status"], "discovered")
        self.assertEqual(row["tier"], "S")

        code, out, _ = self.run_cli(["list", "--json", "--rail", "all"])
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out)), 1)

        code, out, _ = self.run_cli(["state", "superteam_bounty:b1", "shortlisted",
                                     "--note", "reviewed"])
        self.assertEqual(code, 0)
        self.assertEqual(storage.Storage(self.db_path).get_opportunity(
            "superteam_bounty:b1")["note"], "reviewed")

        with mock.patch.object(bounty_loop.sources, "fetch_superteam_detail",
                               return_value="Ship the agent, then publish."):
            code, out, _ = self.run_cli(["show", "superteam_bounty:b1", "--fetch-detail"])
        self.assertEqual(code, 0)
        self.assertIn("Ship the agent", out)

        workdir = os.path.join(self.tmp, "work")
        code, out, _ = self.run_cli(["scaffold", "superteam_bounty:b1", "--workdir", workdir])
        self.assertEqual(code, 0)
        row = storage.Storage(self.db_path).get_opportunity("superteam_bounty:b1")
        self.assertEqual(row["status"], "working")
        self.assertTrue(os.path.isdir(row["workspace_dir"]))
        with open(os.path.join(row["workspace_dir"], "BRIEF.md"), encoding="utf-8") as fh:
            brief = fh.read()
        self.assertIn("Build agent tool", brief)
        self.assertIn("SoPublic", brief)
        with open(os.path.join(row["workspace_dir"], "SUBMISSION_CHECKLIST.md"),
                  encoding="utf-8") as fh:
            checklist = fh.read()
        self.assertIn("QA", checklist)
        self.assertIn("Spam", checklist)

        code, out, _ = self.run_cli(["status", "--json"])
        self.assertEqual(code, 0)
        self.assertIn("working", json.loads(out)["status_counts"])
        code, out, _ = self.run_cli(["health"])
        self.assertEqual(code, 0)

        code, out, _ = self.run_cli(["state", "missing", "won"])
        self.assertEqual(code, 1)

    def test_treasury_and_tick_with_notify(self):
        with self.empty_sources(), mock.patch.object(
                treasury, "_rpc_call", side_effect=RuntimeError("offline")), \
                mock.patch.object(bounty_loop.notifier, "Notifier") as notifier_cls:
            notifier_cls.return_value.notify.return_value = True
            code, out, _ = self.run_cli(["tick", "--json", "--notify"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["scanned"], len(bounty_loop.SOURCE_FETCHERS))
        self.assertIn("treasury", data)


IMMUNEFI_FIXTURE = [
    {"slug": "zeta", "project": "Zeta", "kyc": False, "inviteOnly": False, "isPaused": False, "endDate": None,
     "maxBounty": 250000, "rewardsPool": 0, "rewardsToken": "USDC", "features": ["Pay to Submit"],
     "description": "<p>Derivatives &amp; bridges.</p>", "eligibilityCriteria": ["no_ofac_sdn"],
     "language": ["Solidity"], "programType": ["Smart Contract"]},
    {"slug": "contest", "project": "Contest", "kyc": False, "inviteOnly": False, "isPaused": False,
     "endDate": "2099-01-02T00:00:00.000Z", "maxBounty": 50000, "rewardsPool": 80000, "rewardsToken": "USDC",
     "features": [], "description": "x" * 4000},
    {"slug": "kyc", "project": "K", "kyc": True, "inviteOnly": False, "maxBounty": 1000},
    {"slug": "private", "project": "P", "kyc": False, "inviteOnly": True, "maxBounty": 1000},
    {"slug": "paused", "project": "Q", "kyc": False, "inviteOnly": False, "isPaused": True, "maxBounty": 1000},
    {"slug": "ended", "project": "E", "kyc": False, "inviteOnly": False, "endDate": "2020-01-01T00:00:00Z", "maxBounty": 1000},
    {"slug": "zero", "project": "Z", "kyc": False, "inviteOnly": False, "maxBounty": 0},
]
ZINDI_BASE = {"open": True, "reward_type": "prize", "is_access_restricted": False, "secret_code_required": False,
              "kind": "competition", "organization": None, "participations_count": 1287,
              "end_time": "2099-02-14T23:59:00.000Z", "entries_close_at": None}
ZINDI_FIXTURE = {"data": [
    {**ZINDI_BASE, "id": "robots", "title": "Robot Safety", "reward": "$10 000 USD"},
    {**ZINDI_BASE, "id": "telco", "title": "Telco", "reward": "€25 000 EUR", "organization": "ITU",
     "entries_close_at": "2099-01-06T23:59:00.000Z"},
    {**ZINDI_BASE, "id": "points", "title": "Points", "reward": "Points", "reward_type": "points"},
    {**ZINDI_BASE, "id": "locked", "title": "Locked", "reward": "$5 USD", "secret_code_required": True},
    {**ZINDI_BASE, "id": "naira", "title": "Naira", "reward": "5 000 NGN"},
    {**ZINDI_BASE, "id": "late", "title": "Late", "reward": "$100 USD", "entries_close_at": "2020-01-01T00:00:00Z"},
]}
ZINDI_DETAIL = {"data": {"subtitle": "Predict it", "pages": [
    {"title": "Rules", "content_html": "<p>" + "Long text. " * 400 + "Residents of China are not eligible to win.</p>"}]}}
ML_FIXTURE = {"data": [
    {"name": "Cancer Risk", "url": "https://www.kaggle.com/competitions/risk?ref=mlcontests", "tags": ["tabular"],
     "registration-deadline": "11 Mar 2099", "deadline": "18 Mar 2099", "prize": "$50,000", "platform": "Kaggle", "sponsor": "Novartis "},
    {"name": "Old", "url": "https://x.test/old", "deadline": "18 Mar 2020", "prize": "$5", "platform": "Kaggle"},
    {"name": "Swag", "url": "https://x.test/swag", "deadline": "18 Mar 2099", "prize": "Swag", "platform": "Other"},
    {"name": "Dup", "url": "https://zindi.africa/x", "deadline": "18 Mar 2099", "prize": "$5", "platform": "Zindi"},
]}


class NewSourceTests(unittest.TestCase):
    def test_immunefi_keeps_only_open_public_no_kyc_programs(self):
        with mock.patch.object(sources, "_get_json", return_value=IMMUNEFI_FIXTURE):
            items = {i["external_id"]: i for i in sources.fetch_immunefi_bounties()}
        self.assertEqual(set(items), {"zeta", "contest"})
        zeta, raw = items["zeta"], json.loads(items["zeta"]["raw_json"])
        self.assertEqual((zeta["reward_usd"], zeta["payout_rail"], zeta["kyc_required"]), (250000.0, "crypto", 0))
        self.assertTrue(raw["reward_is_max"] and raw["submissions_unknown"])
        self.assertEqual(raw["desc_snippet"], "Derivatives & bridges.")
        self.assertIn("Pay to Submit", zeta["warnings_json"])
        self.assertEqual(items["contest"]["reward_usd"], 80000.0)
        self.assertEqual(len(json.loads(items["contest"]["raw_json"])["desc_snippet"]), 1500)
        scored = scoring.score_opportunity({**zeta, "warnings": json.loads(zeta["warnings_json"])}, now_ts=NOW)
        self.assertIn("deposit:volume", scored["trap_flags"])
        self.assertIsNone(scored["ev_usd"])

    def test_zindi_currency_deadline_and_buried_eligibility_rule(self):
        def fake(url):
            return ZINDI_FIXTURE if "?" in url else ZINDI_DETAIL
        with mock.patch.object(sources, "_get_json", side_effect=fake):
            items = {i["external_id"]: i for i in sources.fetch_zindi_competitions()}
        self.assertEqual(set(items), {"robots", "telco"})
        self.assertEqual((items["robots"]["reward_usd"], items["robots"]["submissions"]), (10000.0, 1287))
        self.assertEqual((items["telco"]["reward_usd"], items["telco"]["token"]), (25000.0, "EUR"))
        self.assertEqual(items["telco"]["deadline_ts"],
                         int(datetime(2099, 1, 6, 23, 59, tzinfo=timezone.utc).timestamp()))
        snippet = json.loads(items["robots"]["raw_json"])["desc_snippet"]
        self.assertLessEqual(len(snippet), 1500)
        self.assertIn("Residents of China are not eligible", snippet)
        self.assertIn("geo:china_excluded", scoring.score_opportunity(items["robots"], now_ts=NOW)["trap_flags"])

    def test_ml_contests_active_cash_only_without_duplicates(self):
        for payload in (ML_FIXTURE, ML_FIXTURE["data"]):
            with mock.patch.object(sources, "_get_json", return_value=payload):
                items = sources.fetch_ml_contests()
            self.assertEqual([i["title"] for i in items], ["Cancer Risk"])
        self.assertEqual(items[0]["url"], "https://www.kaggle.com/competitions/risk")
        self.assertEqual(items[0]["reward_usd"], 50000.0)
        self.assertEqual(items[0]["sponsor"], "Novartis")
        self.assertEqual(items[0]["deadline_ts"], int(datetime(2099, 3, 11, 23, 59, 59, tzinfo=timezone.utc).timestamp()))

    def test_new_sources_isolate_and_record_failures(self):
        for fn in (sources.fetch_immunefi_bounties, sources.fetch_zindi_competitions, sources.fetch_ml_contests):
            sources.LAST_ERRORS.clear()
            with mock.patch.object(sources, "_get_json", side_effect=RuntimeError("a; b")):
                self.assertEqual(fn(), [])
            self.assertEqual(sources.LAST_ERRORS, {fn.__name__: "RuntimeError: a, b"})
        sources.LAST_ERRORS.clear()

    def test_dev_challenges_clean_title_and_skip_finished(self):
        listing = 'Active Challenges <a href="https://dev.to/challenges/live">x</a><a href="https://dev.to/challenges/done">y</a>'
        live = "Challenges → Agent Jam Agent Jam Sign Up $3,000 in prizes Submissions due: January 10, 2099"
        done = "Challenges → Old Jam CHALLENGE RESULTS Winners Sign Up $3,000 in prizes Submissions due: January 10, 2099"
        with mock.patch.object(sources, "_get_text", side_effect=[listing, live, done]):
            items = sources.fetch_dev_challenges()
        self.assertEqual([(i["title"], i["reward_usd"]) for i in items], [("Agent Jam", 3000.0)])

    def test_code4rena_ignores_old_and_mitigation_repos(self):
        fresh = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        repos = [{"id": 1, "name": "2026-12-new", "created_at": fresh, "html_url": "u"},
                 {"id": 2, "name": "2026-02-old", "created_at": "2020-01-01T00:00:00Z"},
                 {"id": 3, "name": "2026-12-new-mitigation", "created_at": fresh}]
        with mock.patch.object(sources, "_get_json", return_value=repos):
            self.assertEqual([i["external_id"] for i in sources.fetch_code4rena_audits()], ["1"])


class TrapAndValueTests(unittest.TestCase):
    def score(self, snippet="", now_ts=NOW, **over):
        item = dict(title="misc work", payout_rail="crypto", kyc_required=0, reward_usd=1000, submissions=100,
                    deadline_ts=None, category="bounty", raw={"region": "Global", "desc_snippet": snippet})
        item.update(over)
        return scoring.score_opportunity(item, now_ts=now_ts)

    def test_return_shape_is_additive(self):
        for r in (self.score(), self.score(deadline_ts=NOW - 1)):
            self.assertLessEqual({"score", "tier", "reasons", "warnings", "ev_usd", "trap_flags", "fit_score"}, set(r))

    def test_geo_exclusions(self):
        clean = self.score()["score"]
        cases = {
            "Open worldwide, excluding China and Iran.": "geo:china_excluded",
            "This contest is not open to residents of China.": "geo:china_excluded",
            "Residents of mainland China are not eligible.": "geo:china_excluded",
            "Void where prohibited: U.S., Cuba and China": "geo:china_excluded",
            "US-only challenge": "geo:us_only",
            "Entrants must be legal U.S. residents.": "geo:us_only",
            "Open only to residents of the United States": "geo:us_only",
            "EU only": "geo:eu_only", "UK residents only": "geo:uk_only", "Canada-only": "geo:canada_only",
        }
        for text, flag in cases.items():
            with self.subTest(text=text):
                r = self.score(text)
                self.assertIn(flag, r["trap_flags"])
                self.assertEqual(r["score"], clean - 35)
                self.assertTrue(scoring.is_fatal(r["trap_flags"]))
                self.assertTrue(any("地区排除" in w for w in r["warnings"]))

    def test_geo_detector_leaves_welcoming_text_alone(self):
        for text in ("Open to everyone, including developers in China.", "No exclusions. China teams welcome!",
                     "Contact us only via Discord", "Not open source. Chinese docs available",
                     "Join us in building for the United States market"):
            with self.subTest(text=text):
                self.assertEqual(self.score(text)["trap_flags"], [])

    def test_ofac_costs_points_but_is_not_fatal(self):
        r = self.score("Winners in OFAC sanctioned countries cannot be paid")
        self.assertEqual(r["trap_flags"], ["geo:ofac"])
        self.assertEqual(r["score"], self.score()["score"] - 35)
        self.assertFalse(scoring.is_fatal(r["trap_flags"]))

    def test_region_and_regional_grant_are_fatal(self):
        self.assertTrue(scoring.is_fatal(self.score(raw={"region": "Ukraine"})["trap_flags"]))
        self.assertTrue(scoring.is_fatal(self.score(category="grant", title="Korea Grants")["trap_flags"]))

    def test_ai_ban(self):
        clean = self.score()["score"]
        for text in ("Strictly no AI.", "AI-generated entries are prohibited", "AI generated art is not allowed",
                     "Human-made only", "Generative AI is banned", "Entries must not be AI-generated"):
            with self.subTest(text=text):
                r = self.score(text)
                self.assertIn("ai:banned", r["trap_flags"])
                self.assertIn("禁止AI参与", r["warnings"])
                self.assertEqual(r["score"], clean - 40)
        self.assertIn("ai:banned", self.score(raw={"ai_banned": True})["trap_flags"])
        for text in ("No AI experience required", "There is no AI ban", "Use AI tools freely"):
            self.assertEqual(self.score(text)["trap_flags"], [], text)

    def test_kyc_documents_and_paid_entry(self):
        clean = self.score()["score"]
        for text in ("Winners submit a W-9", "a government-issued ID is needed", "KYC is required", "provide your SSN"):
            self.assertEqual(self.score(text)["score"], clean - 30, text)
        self.assertEqual(self.score("No KYC required")["trap_flags"], [])
        self.assertEqual(self.score("Pay to Submit applies")["score"], clean - 25)
        self.assertEqual(self.score("No entry fee is charged")["trap_flags"], [])

    def test_unpaid_and_credits(self):
        jam = dict(category="game_jam", reward_usd=0)
        self.assertIn("reward:unpaid", self.score("Join for exposure", **jam)["trap_flags"])
        self.assertNotIn("reward:unpaid", self.score("Split of a prize pool", **jam)["trap_flags"])
        self.assertNotIn("reward:unpaid", self.score(category="grant", reward_usd=0)["trap_flags"])
        self.assertIn("reward:credits", self.score(token="CREDITS")["trap_flags"])

    def test_expected_value_and_crowding(self):
        self.assertEqual(self.score(reward_usd=5000, submissions=4)["ev_usd"], 1250.0)
        self.assertIsNone(self.score(submissions=0)["ev_usd"])
        self.assertIsNone(self.score(raw={"reward_is_max": True})["ev_usd"])
        self.assertGreater(self.score(reward_usd=9000, submissions=9)["score"], self.score(reward_usd=1000, submissions=9)["score"])
        scores = [self.score(submissions=n)["score"] for n in (100, 200, 400, 600, 5000)]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertIn("crowd:bloodbath", self.score(submissions=5000)["trap_flags"])
        self.assertNotIn("crowd:bloodbath", self.score(reward_usd=100000, submissions=400)["trap_flags"])

    def test_unknown_field_size_earns_no_low_competition_bonus(self):
        self.assertGreater(self.score(submissions=0)["score"],
                           self.score(submissions=0, raw={"submissions_unknown": True})["score"])

    def test_skill_fit(self):
        plain = self.score()
        for title in ("HTML5 canvas entry", "Python CLI", "Interactive dashboard", "Backtest data pipeline"):
            r = self.score(title=title)
            self.assertGreater(r["fit_score"], 0, title)
            self.assertGreater(r["score"], plain["score"], title)
        self.assertEqual(plain["fit_score"], 0)


class DigestTests(TempDBMixin, unittest.TestCase):
    run_cli = CliTests.run_cli
    empty_sources = CliTests.empty_sources

    def setUp(self):
        self.db, self.db_path, self.tmp = self.make_db()
        env = mock.patch.dict(os.environ, {"LX_BOUNTY_DB": self.db_path})
        env.start()
        self.addCleanup(env.stop)

    def seed(self):
        raw = lambda text: json.dumps({"region": "Global", "desc_snippet": text})
        jam = dict(source="itch_jam", category="game_jam", payout_rail="fiat_check_rules", title="HTML5 Game Jam")
        rows = [
            make_item("a:best", raw_json=raw("ship it")),
            make_item("a:jam", **jam, reward_usd=3000, submissions=2, raw_json=raw("$3,000 cash")),
            make_item("a:china", raw_json=raw("excluding China")),
            make_item("a:noai", raw_json=raw("no AI")),
            make_item("a:late", deadline_ts=NOW + 60),
            make_item("a:done", status="submitted"),
        ]
        for r in rows:
            self.db.upsert_opportunity(r, now_ts=NOW)
        self.db.upsert_opportunity(make_item("a:gone", deadline_ts=None), now_ts=NOW - 10 * 86400)
        self.db.record_scan_run(started_at=NOW, finished_at=NOW + 5, new_count=6, updated_count=0,
                                source_counts={"itch_jam": 7, "sherlock": 0, "zindi": 0, "cantina": 3},
                                error="zindi:HTTPError: HTTP Error 503: busy; cantina:timeout")

    def test_digest_ranks_and_filters_every_rail(self):
        self.seed()
        res = bounty_loop.build_digest(self.db, limit=5, now_ts=NOW + 100)
        self.assertEqual([t["uid"] for t in res["targets"]], ["a:best", "a:jam"])
        self.assertEqual(res["skipped"], {"expired": 1, "stale": 1, "fatal_trap": 2})
        self.assertEqual(res["targets"][1]["ev_usd"], 1500.0)
        self.assertEqual({h["source"]: h["status"] for h in res["health"]},
                         {"itch_jam": "ok", "sherlock": "zero", "zindi": "error", "cantina": "partial"})
        self.assertEqual(len(bounty_loop.build_digest(self.db, limit=1, now_ts=NOW + 100)["targets"]), 1)

    def test_digest_cli_text_json_and_alias(self):
        self.seed()
        with mock.patch.object(bounty_loop.time, "time", return_value=NOW + 100):
            code, text, _ = self.run_cli(["digest", "--limit", "2"])
            code2, brief, _ = self.run_cli(["brief", "--json"])
        self.assertEqual((code, code2), (0, 0))
        for want in ("HTML5 Game Jam", "https://example.test/b1", "人均期望 $1500", "❌ zindi: 0", "503", "⚪ sherlock: 0"):
            self.assertIn(want, text)
        self.assertLessEqual({"tier", "score", "ev_usd", "reward_usd", "submissions", "deadline", "trap_flags", "warnings", "url"},
                             set(json.loads(brief)["targets"][0]))

    def test_digest_on_an_empty_database(self):
        code, text, _ = self.run_cli(["digest"])
        self.assertEqual(code, 0)
        self.assertIn("暂无可行动靶子", text)

    def test_scan_never_notifies_trapped_targets_and_records_swallowed_errors(self):
        good = make_item("superteam_bounty:good", deadline_ts=NOW + 864000)
        bad = make_item("superteam_bounty:bad", deadline_ts=NOW + 864000, reward_usd=90000,
                        raw_json=json.dumps({"desc_snippet": "Pay to submit"}))

        def broken():
            sources._note("fetch_zindi_competitions", RuntimeError("down"))
            return []
        with self.empty_sources(), mock.patch.object(sources, "fetch_superteam_bounties", return_value=[good, bad]), \
                mock.patch.object(sources, "fetch_zindi_competitions", side_effect=broken), \
                mock.patch.object(bounty_loop.notifier, "Notifier") as cls:
            cls.return_value.notify.return_value = True
            res = bounty_loop.run_scan(self.db, notify=True, now_ts=NOW)
        self.assertEqual(res["notified"], 1)
        self.assertIsNone(self.db.get_opportunity("superteam_bounty:bad")["notified_at"])
        health = {h["source"]: h["status"] for h in bounty_loop.source_health(self.db.latest_scan_run())}
        self.assertEqual((health["zindi"], health["superteam_bounty"]), ("error", "ok"))


if __name__ == "__main__":
    unittest.main()
