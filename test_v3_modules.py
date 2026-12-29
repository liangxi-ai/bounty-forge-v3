"""Offline test suite for the v3 modules (all network + subprocess mocked)."""
import base64
import contextlib
import io
import json
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

import bounty_loop
import clawhunt_agent
import craft_router
import credentials
import intel_bridge
import multimodal_kit
import scoring
import sources
import storage

NOW = 1_700_000_000
SECRET = "-".join(("SUPERSECRETKEY", "donotleak", "0123456789"))


def clean_env(**extra):
    """Hermetic environment: nothing from the host leaks into the assertions."""
    base = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")}
    base.update(extra)
    return mock.patch.dict(os.environ, base, clear=True)


def make_row(uid="clawhunt:p1", **overrides):
    row = dict(
        uid=uid,
        source="clawhunt",
        external_id="p1",
        title="Build a browser game",
        sponsor="ClawHunt",
        url="https://clawhunt.store/problems/p1",
        category="bounty",
        payout_rail="fiat_cn_friendly",
        token="USD",
        reward_usd=120.0,
        deadline_ts=None,
        submissions=4,
        kyc_required=0,
        agent_access="native_api",
        score=90.0,
        tier="S",
        reasons_json='["境内友好法币打款 +28"]',
        warnings_json="[]",
        raw_json=json.dumps({"in_reach_this_run": True, "region": "Global", "ai_friendly": True,
                             "desc_snippet": "Canvas Phaser 网页游戏"}),
    )
    row.update(overrides)
    return row


class TempFilesMixin:
    def tmpdir(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return tmp.name

    def make_db(self, directory=None):
        directory = directory or self.tmpdir()
        db = storage.Storage(os.path.join(directory, "bounty.db"))
        self.addCleanup(db.close)
        return db, directory


class CredentialsTests(unittest.TestCase):
    def test_env_wins_over_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"api_key": "from-file"}, fh)
            with clean_env(MY_KEY="from-env"):
                self.assertEqual(credentials.load_api_key("MY_KEY", explicit_file=path), "from-env")
                self.assertEqual(credentials.load_api_key("OTHER_KEY", explicit_file=path), "from-file")
                self.assertEqual(credentials.key_source("MY_KEY"), "env:MY_KEY")
                self.assertEqual(credentials.key_source("OTHER_KEY", explicit_file=path), "file:s.json")

    def test_file_env_indirection_and_missing_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clawhunt.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"key": "indirect"}, fh)
            with clean_env(MY_KEY_FILE=path):
                self.assertEqual(credentials.load_api_key("MY_KEY", "MY_KEY_FILE"), "indirect")
                self.assertEqual(credentials.load_api_key("MY_KEY", "NOPE_FILE"), "")
            with clean_env(NOPE_FILE=os.path.join(tmp, "absent.json")):
                self.assertEqual(credentials.load_api_key("MY_KEY", "NOPE_FILE"), "")
                self.assertTrue(credentials.key_source("MY_KEY", "NOPE_FILE").startswith("missing:"))

    def test_bad_file_shapes_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bad.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("[1, 2, 3]")
            self.assertEqual(credentials.load_secret_file(path), "")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write('{"api_key": "   "}')
            self.assertEqual(credentials.load_secret_file(path), "")
            self.assertEqual(credentials.load_secret_file(os.path.join(tmp, "nope.json")), "")

    def test_mask_never_reveals_the_value(self):
        self.assertEqual(credentials.mask(SECRET), "***")
        self.assertEqual(credentials.mask(""), "")
        self.assertEqual(credentials.mask(None), "")


CLAWHUNT_QUEUE = {"data": {"items": [
    {"problem_id": "p1", "title": "浏览器原生平台跳跃小游戏", "summary": "Canvas/Phaser 可运行游戏工程",
     "in_reach_this_run": True, "price_floor_cents": 6000, "price_ceiling_cents": 12000,
     "live_bids": 4, "your_bid": None, "region": "Global", "deadline": "2099-01-01T00:00:00Z"},
    {"problem_id": "p2", "title": "Seedance 副产品 批量素材买断", "in_reach_this_run": True,
     "price_floor_cents": 1000, "price_ceiling_cents": 2000, "live_bids": 1},
    {"problem_id": "p3", "title": "out of reach", "in_reach_this_run": False,
     "price_floor_cents": 1000, "price_ceiling_cents": 9000},
]}}
CLAWHUNT_BOARD = {"open": [
    {"id": "b1", "title": "Build a dashboard", "description": "visual coding dashboard",
     "budget_escrow_cents": 8000, "bid_count": 2},
    {"id": "b2", "title": "Seedance 副产品 素材回收", "price_ceiling_cents": 500},
]}


class ClawHuntSourceTests(unittest.TestCase):
    def setUp(self):
        sources.LAST_ERRORS.clear()

    def tearDown(self):
        sources.LAST_ERRORS.clear()

    def test_keyed_queue_maps_in_reach_items_only(self):
        with clean_env(CLAWHUNT_API_KEY="key-123"), \
                mock.patch.object(sources, "_get_json", return_value=CLAWHUNT_QUEUE) as get_json:
            items = sources.fetch_clawhunt_bounties()
        self.assertEqual([i["uid"] for i in items], ["clawhunt:p1"])
        get_json.assert_called_once_with(
            "https://clawhunt.store/api/v1/bids/queue?limit=100",
            headers={"Authorization": "Bearer key-123"},
        )
        row = items[0]
        self.assertEqual(row["source"], "clawhunt")
        self.assertEqual(row["url"], "https://clawhunt.store/problems/p1")
        self.assertEqual(row["reward_usd"], 120.0)
        self.assertEqual(row["submissions"], 4)
        self.assertEqual(row["payout_rail"], "fiat_cn_friendly")
        self.assertEqual(row["token"], "USD")
        self.assertEqual(row["agent_access"], "native_api")
        self.assertEqual(row["deadline_ts"], int(datetime(2099, 1, 1, tzinfo=timezone.utc).timestamp()))
        raw = json.loads(row["raw_json"])
        self.assertEqual(raw["in_reach_this_run"], True)
        self.assertEqual(raw["price_floor_cents"], 6000)
        self.assertEqual(raw["price_ceiling_cents"], 12000)
        self.assertEqual(raw["live_bids"], 4)
        self.assertTrue(raw["ai_friendly"])
        self.assertEqual(raw["region"], "Global")

    def test_secret_file_key_is_used_and_never_echoed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clawhunt.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"api_key": SECRET}, fh)
            with clean_env(CLAWHUNT_SECRET_FILE=path), \
                    mock.patch.object(sources, "_get_json", return_value={"data": {"items": []}}) as get_json:
                self.assertEqual(sources.fetch_clawhunt_bounties(), [])
        self.assertEqual(get_json.call_args[1]["headers"], {"Authorization": "Bearer " + SECRET})
        self.assertNotIn(SECRET, str(sources.LAST_ERRORS))

    def test_without_key_falls_back_to_public_board(self):
        with clean_env(), mock.patch.object(sources, "_get_json", return_value=CLAWHUNT_BOARD) as get_json:
            items = sources.fetch_clawhunt_bounties()
        get_json.assert_called_once_with("https://clawhunt.store/api/problems/live-board")
        self.assertEqual([i["uid"] for i in items], ["clawhunt:b1"])
        raw = json.loads(items[0]["raw_json"])
        self.assertFalse(raw["in_reach_this_run"])
        self.assertEqual(items[0]["reward_usd"], 80.0)
        self.assertEqual(items[0]["submissions"], 2)

    def test_failures_are_isolated_and_recorded(self):
        with clean_env(CLAWHUNT_API_KEY="k"), \
                mock.patch.object(sources, "_get_json", side_effect=RuntimeError("boom; offline")):
            self.assertEqual(sources.fetch_clawhunt_bounties(), [])
        self.assertEqual(sources.LAST_ERRORS.get("fetch_clawhunt_bounties"),
                         "RuntimeError: boom, offline")


GITHUB_ISSUES = {"items": [
    {"number": 7, "title": "Fix the parser", "body": "We pay $1,200 on merge.",
     "html_url": "https://github.com/acme/tool/issues/7",
     "repository_url": "https://api.github.com/repos/acme/tool", "state": "open",
     "labels": [{"name": "bounty"}], "comments": 3},
    {"number": 8, "title": "Add docs", "body": "Reward: 250 USDC via escrow.",
     "html_url": "https://github.com/acme/tool/issues/8",
     "repository_url": "https://api.github.com/repos/acme/tool", "state": "open", "labels": []},
    {"number": 9, "title": "No money here", "body": "Just a cleanup task.",
     "html_url": "https://github.com/acme/tool/issues/9",
     "repository_url": "https://api.github.com/repos/acme/tool", "state": "open"},
    {"number": 10, "title": "A pull request", "body": "$500 bounty", "pull_request": {"url": "x"},
     "html_url": "https://github.com/acme/tool/pull/10",
     "repository_url": "https://api.github.com/repos/acme/tool"},
]}


class GitHubSourceTests(unittest.TestCase):
    def tearDown(self):
        sources.LAST_ERRORS.clear()

    def test_parses_rewards_and_skips_zero_and_prs(self):
        with clean_env(), mock.patch.object(sources, "_get_json", return_value=GITHUB_ISSUES) as get_json:
            items = sources.fetch_github_bounties()
        self.assertEqual([i["uid"] for i in items], ["github:acme/tool#7", "github:acme/tool#8"])
        get_json.assert_called_once_with(sources.GITHUB_SEARCH_URL, headers=None)
        first, second = items
        self.assertEqual((first["reward_usd"], first["payout_rail"], first["token"]),
                         (1200.0, "fiat_check_rules", "USD"))
        self.assertEqual((second["reward_usd"], second["payout_rail"], second["token"]),
                         (250.0, "crypto", "USDC"))
        self.assertEqual(first["url"], "https://github.com/acme/tool/issues/7")
        self.assertEqual(json.loads(first["raw_json"])["labels"], ["bounty"])

    def test_github_token_is_sent_when_present(self):
        with clean_env(GITHUB_TOKEN="ghp-test"), \
                mock.patch.object(sources, "_get_json", return_value={"items": []}) as get_json:
            sources.fetch_github_bounties()
        self.assertEqual(get_json.call_args[1]["headers"], {"Authorization": "Bearer ghp-test"})

    def test_reward_parser_handles_k_and_usdc(self):
        self.assertEqual(sources._reward_from_text("prize $2k"), 2000.0)
        self.assertEqual(sources._reward_from_text("pays 400 USDC"), 400.0)
        self.assertEqual(sources._reward_from_text("no amount"), 0.0)


class HackerNewsSourceTests(unittest.TestCase):
    def tearDown(self):
        sources.LAST_ERRORS.clear()

    def test_recent_stories_with_cash_only(self):
        now = int(datetime.now(timezone.utc).timestamp())
        payload = {"hits": [
            {"objectID": "1", "title": "Show HN: a $5,000 game jam", "created_at_i": now - 86400,
             "url": "https://example.test/jam", "story_text": "<p>Cash prizes.</p>"},
            {"objectID": "2", "title": "Old bounty $9,000", "created_at_i": now - 40 * 86400},
            {"objectID": "3", "title": "Bounty with no amount", "created_at_i": now - 3600},
            {"objectID": "4", "title": "Hackathon with 1000 USDC prize", "created_at_i": now - 7200,
             "url": None},
        ]}
        with clean_env(), mock.patch.object(sources, "_get_json", return_value=payload) as get_json:
            items = sources.fetch_hackernews_bounties()
        get_json.assert_called_once_with(sources.HN_SEARCH_URL)
        self.assertEqual([i["uid"] for i in items], ["hackernews:1", "hackernews:4"])
        self.assertEqual(items[0]["category"], "hackathon")
        self.assertEqual(items[1]["url"], "https://news.ycombinator.com/item?id=4")
        self.assertEqual(items[1]["payout_rail"], "crypto")
        self.assertEqual(items[0]["reward_usd"], 5000.0)

    def test_failure_is_recorded(self):
        with clean_env(), mock.patch.object(sources, "_get_json", side_effect=RuntimeError("down")):
            self.assertEqual(sources.fetch_hackernews_bounties(), [])
        self.assertIn("fetch_hackernews_bounties", sources.LAST_ERRORS)


class SourceRegistryTests(unittest.TestCase):
    def test_three_new_sources_are_registered(self):
        names = {name: attr for name, attr in bounty_loop.SOURCE_FETCHERS}
        self.assertGreaterEqual(len(bounty_loop.SOURCE_FETCHERS), 16)
        self.assertEqual(names["clawhunt"], "fetch_clawhunt_bounties")
        self.assertEqual(names["makefun"], "fetch_makefun_competitions")
        self.assertEqual(names["github"], "fetch_github_bounties")
        self.assertEqual(names["hackernews"], "fetch_hackernews_bounties")
        for attr in names.values():
            self.assertTrue(callable(getattr(sources, attr)))


class ScoringV3Tests(unittest.TestCase):
    def base(self, **overrides):
        item = dict(title="misc work", payout_rail="crypto", kyc_required=0, reward_usd=100,
                    submissions=100, deadline_ts=None, category="bounty")
        item.update(overrides)
        return item

    def test_cn_friendly_rail_is_bonus_not_fiat_warning(self):
        crypto = scoring.score_opportunity(self.base(), now_ts=NOW)
        friendly = scoring.score_opportunity(self.base(payout_rail="fiat_cn_friendly"), now_ts=NOW)
        rules = scoring.score_opportunity(self.base(payout_rail="fiat_check_rules"), now_ts=NOW)
        self.assertEqual(friendly["score"], crypto["score"] - 2)
        self.assertIn("境内友好法币打款 +28", friendly["reasons"])
        self.assertEqual(friendly["warnings"], [])
        self.assertEqual(rules["score"], 28.0)
        self.assertIn(scoring.FIAT_WARNING, rules["warnings"])

    def test_clawhunt_escrow_bonus_needs_thin_in_reach_queue(self):
        thin = scoring.score_opportunity(
            self.base(source="clawhunt", submissions=35, raw={"in_reach_this_run": True}), now_ts=NOW)
        crowded = scoring.score_opportunity(
            self.base(source="clawhunt", submissions=36, raw={"in_reach_this_run": True}), now_ts=NOW)
        other_source = scoring.score_opportunity(
            self.base(source="superteam_bounty", submissions=35, raw={"in_reach_this_run": True}), now_ts=NOW)
        unreached = scoring.score_opportunity(
            self.base(source="clawhunt", submissions=35, raw={"in_reach_this_run": False}), now_ts=NOW)
        self.assertEqual(thin["score"] - crowded["score"], 12.0)
        self.assertIn("托管直选可自动中标 +12", thin["reasons"])
        for result in (crowded, other_source, unreached):
            self.assertNotIn("托管直选可自动中标 +12", result["reasons"])

    def test_native_api_bonus(self):
        api = scoring.score_opportunity(self.base(agent_access="native_api"), now_ts=NOW)
        plain = scoring.score_opportunity(self.base(agent_access="open"), now_ts=NOW)
        self.assertEqual(api["score"] - plain["score"], 8.0)
        self.assertIn("原生 API 接入 +8", api["reasons"])

    def test_skill_keywords_cover_chinese_and_multimedia_stack(self):
        cases = {
            "浏览器原生平台跳跃小游戏": "浏览器原生游戏工程",
            "Phaser 卡牌解谜": "浏览器原生游戏工程",
            "Visual Coding 网页应用": "浏览器原生游戏工程",
            "Blender 资产管线": "3D与多媒体生产",
            "FFmpeg 视频管线": "3D与多媒体生产",
            "TTS 旁白配音": "3D与多媒体生产",
            "Playwright 自动化验收": "自动化验收与评测",
        }
        for title, label in cases.items():
            with self.subTest(title=title):
                self.assertIn(label, scoring.match_skills(title))
                result = scoring.score_opportunity(self.base(title=title), now_ts=NOW)
                self.assertGreater(result["fit_score"], 0)
        self.assertEqual(scoring.match_skills("misc work"), [])

    def test_legacy_rails_and_scores_unchanged(self):
        self.assertEqual(scoring.score_opportunity(self.base(), now_ts=NOW)["score"], 50.0)
        self.assertEqual(scoring.score_opportunity(self.base(reward_usd=1000), now_ts=NOW)["score"], 60.0)
        self.assertEqual(scoring.score_opportunity(self.base(submissions=10), now_ts=NOW)["score"], 70.0)


PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
MP3 = b"ID3" + b"1" * 32


class IntelBridgeTests(TempFilesMixin, unittest.TestCase):
    def seed(self, db):
        rows = [
            make_row("clawhunt:p1", title="Browser game <b>&</b> jam"),
            make_row("clawhunt:stale", status="shortlisted", deadline_ts=NOW + 10 * 86400),
            make_row("clawhunt:trap", raw_json=json.dumps(
                {"in_reach_this_run": True, "desc_snippet": "This contest excludes China"})),
            make_row("clawhunt:weak", title="meme twitter thread", reward_usd=0, submissions=600,
                     payout_rail="fiat_check_rules", agent_access="", raw_json="{}"),
            make_row("clawhunt:lost", status="lost"),
        ]
        for row in rows:
            db.upsert_opportunity(row, now_ts=NOW)
        # A live row whose deadline slipped past: the export must skip it itself.
        db._execute("UPDATE opportunities SET deadline_ts = ? WHERE uid = ?",
                    (NOW - 10, "clawhunt:stale"))
        return db

    def test_export_filters_and_structured_json(self):
        db, directory = self.make_db()
        self.seed(db)
        res = intel_bridge.export_intel_feeds(db, now_ts=NOW + 100)
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["skipped"], {"expired": 1, "fatal_trap": 1, "below_min_score": 1})
        self.assertEqual(res["json_path"], os.path.join(directory, "intel_bounties.json"))
        self.assertEqual(res["xml_path"], os.path.join(directory, "intel_bounties.xml"))
        with open(res["json_path"], encoding="utf-8") as fh:
            payload = json.load(fh)
        item = payload["items"][0]
        expected_keys = {
            "uid", "title", "url", "source", "category", "tier", "score", "reward_usd", "token",
            "payout_rail", "submissions", "deadline_ts", "published_ts", "ev_usd", "fit_score",
            "summary", "tags",
        }
        self.assertLessEqual(expected_keys, set(item))
        self.assertEqual(item["uid"], "clawhunt:p1")
        self.assertEqual(item["source"], "clawhunt")
        self.assertEqual(item["payout_rail"], "fiat_cn_friendly")
        self.assertEqual(item["submissions"], 4)
        self.assertEqual(item["published_ts"], NOW)
        self.assertGreaterEqual(item["score"], 55.0)
        self.assertIn("预算 120 USD", item["summary"])
        self.assertIn("竞标 4 人", item["summary"])
        self.assertIn("境内友好法币", item["summary"])
        self.assertIn("clawhunt", item["tags"])
        self.assertIn("escrow_auto_select", item["tags"])
        self.assertIn("Browser game", item["title"])
        self.assertIn("浏览器原生游戏工程", item["tags"])

    def test_rss_is_valid_and_escaped(self):
        db, _ = self.make_db()
        self.seed(db)
        res = intel_bridge.export_intel_feeds(db, now_ts=NOW + 100)
        with open(res["xml_path"], encoding="utf-8") as fh:
            raw_xml = fh.read()
        self.assertIn("&lt;b&gt;", raw_xml)
        self.assertIn("&amp;", raw_xml)
        root = ET.fromstring(raw_xml)
        self.assertEqual(root.tag, "rss")
        self.assertEqual(root.get("version"), "2.0")
        channel = root.find("channel")
        self.assertEqual(channel.findtext("title"), intel_bridge.FEED_TITLE)
        items = channel.findall("item")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].findtext("title"), "Browser game <b>&</b> jam")
        self.assertEqual(items[0].findtext("guid"), "clawhunt:p1")
        self.assertEqual(items[0].find("{%s}token" % intel_bridge.BOUNTY_NS).text, "USD")
        self.assertTrue(items[0].findall("category"))

    def test_min_score_limit_and_custom_out_dir(self):
        db, _ = self.make_db()
        self.seed(db)
        nested = os.path.join(self.tmpdir(), "feeds", "intel")
        res = intel_bridge.export_intel_feeds(db, out_dir=nested, now_ts=NOW + 100)
        self.assertTrue(os.path.isfile(os.path.join(nested, "intel_bounties.json")))
        self.assertEqual(res["out_dir"], nested)
        self.assertEqual(intel_bridge.export_intel_feeds(db, min_score=101, now_ts=NOW + 100)["count"], 0)
        self.assertEqual(intel_bridge.export_intel_feeds(db, limit=0, now_ts=NOW + 100)["count"], 0)

    def test_atomic_write_leaves_no_temp_files(self):
        directory = self.tmpdir()
        target = os.path.join(directory, "x.json")
        intel_bridge._atomic_write(target, b'{"a": 1}')
        self.assertEqual(sorted(os.listdir(directory)), ["x.json"])
        with mock.patch.object(intel_bridge.os, "replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                intel_bridge._atomic_write(target, b"{}")
        self.assertEqual(sorted(os.listdir(directory)), ["x.json"])

    def test_memory_db_defaults_to_cwd(self):
        db = storage.Storage(":memory:")
        self.addCleanup(db.close)
        self.assertEqual(intel_bridge._default_out_dir(db), os.getcwd())


class ScanIntelTests(TempFilesMixin, unittest.TestCase):
    def empty_sources(self):
        patches = {attr: mock.Mock(return_value=[]) for _, attr in bounty_loop.SOURCE_FETCHERS}
        return mock.patch.multiple(bounty_loop.sources, **patches)

    def test_run_scan_exports_feed(self):
        db, directory = self.make_db()
        with self.empty_sources():
            res = bounty_loop.run_scan(db, now_ts=NOW)
        self.assertEqual(res["new"], 0)
        self.assertEqual(res["intel"]["count"], 0)
        self.assertTrue(os.path.isfile(os.path.join(directory, "intel_bounties.json")))
        self.assertTrue(os.path.isfile(os.path.join(directory, "intel_bounties.xml")))

    def test_run_scan_swallows_export_failure(self):
        db, _ = self.make_db()
        with self.empty_sources(), mock.patch.object(
                intel_bridge, "export_intel_feeds", side_effect=RuntimeError("disk full")), \
                self.assertLogs("bounty_loop", level="WARNING") as logs:
            res = bounty_loop.run_scan(db, now_ts=NOW)
        self.assertIsNone(res["intel"])
        self.assertIn("intel_bridge:disk full", res["errors"])
        self.assertEqual(res["new"], 0)
        self.assertIn("disk full", "\n".join(logs.output))

    def test_run_scan_can_skip_export(self):
        db, directory = self.make_db()
        with self.empty_sources():
            res = bounty_loop.run_scan(db, now_ts=NOW, export_intel=False)
        self.assertIsNone(res["intel"])
        self.assertFalse(os.path.exists(os.path.join(directory, "intel_bounties.json")))


class DoctorTests(unittest.TestCase):
    def test_unconfigured_everything(self):
        with clean_env(), mock.patch.object(multimodal_kit, "_which", return_value=""):
            res = multimodal_kit.doctor()
        self.assertEqual(set(res["providers"]), set(multimodal_kit.PROVIDERS))
        for name, info in res["providers"].items():
            self.assertFalse(info["ready"], name)
            self.assertEqual(info["key_source"], "none")
            self.assertNotIn("api_key", info)
        for kind in ("image", "audio", "search", "scrape", "compute", "clawhunt"):
            self.assertFalse(res["ready"][kind])
        self.assertFalse(res["ready"]["local_forge"])
        self.assertFalse(res["tools"]["ffmpeg"]["available"])
        self.assertNotIn("api_key", json.dumps(res))

    def test_env_and_secret_dir_metadata_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "tavily.json"), "w", encoding="utf-8") as fh:
                json.dump({"api_key": SECRET}, fh)
            with clean_env(MENGMA_API_KEY=SECRET, ELEVENLABS_API_KEY=SECRET,
                           OPENHANDS_API_KEY=SECRET, PIRTEN_BASE_URL="https://pirten.internal"), \
                    mock.patch.object(multimodal_kit, "_which",
                                      side_effect=lambda n: "/usr/bin/" + n if n in ("ffmpeg", "python3", "node") else ""):
                res = multimodal_kit.doctor(secret_dir=tmp)
        self.assertTrue(res["ready"]["image"])
        self.assertEqual(res["ready"]["audio_providers"], ["elevenlabs"])
        self.assertEqual(res["ready"]["search_providers"], ["tavily"])
        self.assertTrue(res["ready"]["compute"])
        self.assertTrue(res["ready"]["local_forge"])
        self.assertTrue(res["ready"]["video"])
        self.assertFalse(res["ready"]["blender"])
        self.assertEqual(res["providers"]["tavily"]["key_source"], "file:tavily.json")
        self.assertEqual(res["providers"]["pirten"]["base_url"], "https://pirten.internal")
        self.assertEqual(res["providers"]["pirten"]["host"], "pirten.internal")
        rendered = json.dumps(res)
        self.assertNotIn(SECRET, rendered)


class ImageTests(unittest.TestCase):
    def test_b64_payload_is_verified_and_written(self):
        with tempfile.TemporaryDirectory() as tmp, clean_env(MENGMA_API_KEY="k"), \
                mock.patch.object(multimodal_kit, "_post_json",
                                  return_value={"data": [{"b64_json": base64.b64encode(PNG).decode()}]}) as post:
            out = os.path.join(tmp, "a.png")
            res = multimodal_kit.generate_image("a cat", out)
            with open(out, "rb") as fh:
                self.assertEqual(fh.read(), PNG)
            self.assertEqual(sorted(os.listdir(tmp)), ["a.png"])
        self.assertEqual(res["media_type"], "image/png")
        self.assertEqual(res["bytes"], len(PNG))
        self.assertEqual(post.call_args[0][0], "https://mengmaai.pro/v1/images/generations")
        self.assertEqual(post.call_args[0][1],
                         {"model": "gpt-image-2.6-flare", "prompt": "a cat", "size": "1024x1024", "n": 1})
        self.assertEqual(post.call_args[1]["headers"], {"Authorization": "Bearer k"})

    def test_url_payload_is_downloaded(self):
        with tempfile.TemporaryDirectory() as tmp, clean_env(MENGMA_API_KEY="k"), \
                mock.patch.object(multimodal_kit, "_post_json",
                                  return_value={"data": [{"url": "https://cdn.test/x.png"}]}), \
                mock.patch.object(multimodal_kit, "_get_bytes", return_value=(PNG, "image/png")) as getb:
            out = os.path.join(tmp, "a.png")
            multimodal_kit.generate_image("p", out)
            self.assertTrue(os.path.isfile(out))
        self.assertEqual(getb.call_args[0][0], "https://cdn.test/x.png")

    def test_missing_key_and_empty_prompt(self):
        with tempfile.TemporaryDirectory() as tmp, clean_env():
            with self.assertRaises(multimodal_kit.MediaError):
                multimodal_kit.generate_image("p", os.path.join(tmp, "x.png"))
        with clean_env(MENGMA_API_KEY="k"), mock.patch.object(multimodal_kit, "_post_json") as post:
            with self.assertRaises(multimodal_kit.MediaError):
                multimodal_kit.generate_image("   ", "/tmp/never.png")
            post.assert_not_called()

    def test_bad_payloads_never_write_a_file(self):
        with tempfile.TemporaryDirectory() as tmp, clean_env(MENGMA_API_KEY="k"):
            out = os.path.join(tmp, "x.png")
            with mock.patch.object(multimodal_kit, "_post_json", return_value={"data": []}):
                with self.assertRaises(multimodal_kit.MediaError):
                    multimodal_kit.generate_image("p", out)
            with mock.patch.object(multimodal_kit, "_post_json",
                                   return_value={"data": [{"b64_json": base64.b64encode(b"nope").decode()}]}):
                with self.assertRaises(multimodal_kit.MediaError):
                    multimodal_kit.generate_image("p", out)
            with mock.patch.object(multimodal_kit, "_post_json", return_value={"data": [{}]}):
                with self.assertRaises(multimodal_kit.MediaError):
                    multimodal_kit.generate_image("p", out)
            self.assertFalse(os.path.exists(out))


class AudioTests(unittest.TestCase):
    def test_fish_audio_primary(self):
        with tempfile.TemporaryDirectory() as tmp, clean_env(FISH_AUDIO_API_KEY="k"), \
                mock.patch.object(multimodal_kit, "_post_bytes", return_value=(MP3, "audio/mpeg")) as post:
            out = os.path.join(tmp, "v.mp3")
            res = multimodal_kit.synthesize_audio("hello", out, voice_id="v1")
            with open(out, "rb") as fh:
                self.assertEqual(fh.read(), MP3)
        self.assertEqual(res["provider"], "fish_audio")
        self.assertEqual(res["media_type"], "audio/mpeg")
        self.assertEqual(post.call_args[0][0], "https://api.fish.audio/v1/tts")
        self.assertEqual(post.call_args[0][1]["reference_id"], "v1")
        self.assertEqual(post.call_args[1]["headers"], {"Authorization": "Bearer k"})

    def test_elevenlabs_fallback_when_fish_fails(self):
        with tempfile.TemporaryDirectory() as tmp, \
                clean_env(FISH_AUDIO_API_KEY="k", ELEVENLABS_API_KEY="k2"), \
                mock.patch.object(multimodal_kit, "_post_bytes", side_effect=[
                    multimodal_kit.MediaError("fish down"), (MP3, "audio/mpeg")]) as post:
            res = multimodal_kit.synthesize_audio("hello", os.path.join(tmp, "v.mp3"))
        self.assertEqual(res["provider"], "elevenlabs")
        self.assertIn("/v1/text-to-speech/", post.call_args[0][0])
        self.assertEqual(post.call_args[1]["headers"]["xi-api-key"], "k2")

    def test_unconfigured_non_audio_and_unknown_provider(self):
        with tempfile.TemporaryDirectory() as tmp, clean_env():
            with self.assertRaises(multimodal_kit.MediaError):
                multimodal_kit.synthesize_audio("hi", os.path.join(tmp, "a.mp3"))
        with tempfile.TemporaryDirectory() as tmp, clean_env(FISH_AUDIO_API_KEY="k"), \
                mock.patch.object(multimodal_kit, "_post_bytes", return_value=(b"nope", "text/plain")):
            with self.assertRaises(multimodal_kit.MediaError):
                multimodal_kit.synthesize_audio("hi", os.path.join(tmp, "a.mp3"))
        with tempfile.TemporaryDirectory() as tmp, clean_env(FISH_AUDIO_API_KEY="k"):
            with self.assertRaises(multimodal_kit.MediaError):
                multimodal_kit.synthesize_audio("   ", os.path.join(tmp, "a.mp3"))
            with mock.patch.object(multimodal_kit, "_post_bytes", return_value=(MP3, "audio/mpeg")):
                with self.assertRaises(multimodal_kit.MediaError):
                    multimodal_kit.synthesize_audio("hi", os.path.join(tmp, "a.mp3"), provider="bogus")


class SearchTests(unittest.TestCase):
    def test_tavily_results_are_normalised(self):
        payload = {"results": [
            {"title": "A", "url": "https://a.test", "content": "snip", "score": 0.5},
            {"title": "dropped", "url": ""},
        ]}
        with clean_env(TAVILY_API_KEY="k"), \
                mock.patch.object(multimodal_kit, "_post_json", return_value=payload) as post:
            res = multimodal_kit.web_search("q", max_results=3)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["provider"], "tavily")
        self.assertEqual(res[0]["snippet"], "snip")
        self.assertEqual(post.call_args[0][0], "https://api.tavily.com/search")
        self.assertEqual(post.call_args[0][1]["max_results"], 3)

    def test_exa_fallback(self):
        with clean_env(TAVILY_API_KEY="t", EXA_API_KEY="e"), \
                mock.patch.object(multimodal_kit, "_post_json", side_effect=[
                    multimodal_kit.MediaError("tavily down"),
                    {"results": [{"title": "B", "url": "https://b.test", "text": "body"}]}]) as post:
            res = multimodal_kit.web_search("q")
        self.assertEqual(res[0]["provider"], "exa")
        self.assertEqual(res[0]["snippet"], "body")
        self.assertEqual(post.call_args[0][0], "https://api.exa.ai/search")
        self.assertEqual(post.call_args[1]["headers"], {"x-api-key": "e"})

    def test_unconfigured_empty_and_failed(self):
        with clean_env(), mock.patch.object(multimodal_kit, "_post_json") as post:
            with self.assertRaises(multimodal_kit.MediaError):
                multimodal_kit.web_search("q")
            post.assert_not_called()
        with clean_env(TAVILY_API_KEY="k"), \
                mock.patch.object(multimodal_kit, "_post_json", return_value={"results": []}):
            self.assertEqual(multimodal_kit.web_search("q"), [])
        with clean_env(TAVILY_API_KEY="k", EXA_API_KEY="e"), \
                mock.patch.object(multimodal_kit, "_post_json", side_effect=multimodal_kit.MediaError("denied")):
            with self.assertRaises(multimodal_kit.MediaError):
                multimodal_kit.web_search("q")
        with clean_env(TAVILY_API_KEY="k"):
            with self.assertRaises(multimodal_kit.MediaError):
                multimodal_kit.web_search("q", provider="bogus")


class ScrapeTests(unittest.TestCase):
    def test_firecrawl_markdown_wins(self):
        with clean_env(FIRECRAWL_API_KEY="k"), \
                mock.patch.object(multimodal_kit, "_post_json",
                                  return_value={"data": {"markdown": "# T\n\npage body"}}) as post:
            res = multimodal_kit.scrape_url("https://x.test/a")
        self.assertEqual(res["provider"], "firecrawl")
        self.assertIn("page body", res["text"])
        self.assertEqual(post.call_args[0][0], "https://api.firecrawl.dev/v1/scrape")
        self.assertEqual(post.call_args[0][1], {"url": "https://x.test/a", "formats": ["markdown"]})

    def test_stdlib_fallback_cleans_html(self):
        html = ("<html><head><style>x{}</style></head><body><h1>Title</h1>"
                "<p>Hello&nbsp;world</p><script>evil()</script></body></html>")
        with clean_env(), mock.patch.object(multimodal_kit, "_get_text", return_value=html):
            res = multimodal_kit.scrape_url("https://x.test")
        self.assertEqual(res["provider"], "stdlib")
        self.assertNotIn("evil()", res["text"])
        self.assertIn("Hello world", res["text"])

    def test_firecrawl_error_falls_back(self):
        with clean_env(FIRECRAWL_API_KEY="k"), \
                mock.patch.object(multimodal_kit, "_post_json", side_effect=multimodal_kit.MediaError("402")), \
                mock.patch.object(multimodal_kit, "_get_text", return_value="<p>raw body</p>"):
            res = multimodal_kit.scrape_url("https://x.test")
        self.assertEqual(res["provider"], "stdlib")
        self.assertIn("raw body", res["text"])

    def test_invalid_url_and_empty_page(self):
        with clean_env():
            with self.assertRaises(multimodal_kit.MediaError):
                multimodal_kit.scrape_url("ftp://x.test/file")
            with mock.patch.object(multimodal_kit, "_get_text", return_value="<script>only</script>"):
                with self.assertRaises(multimodal_kit.MediaError):
                    multimodal_kit.scrape_url("https://x.test")


class MediaBinaryTests(unittest.TestCase):
    def test_missing_binaries_raise_clear_errors(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(multimodal_kit, "_which", return_value=""):
            with self.assertRaisesRegex(multimodal_kit.MediaError, "ffmpeg"):
                multimodal_kit.transcode_video("in.mp4", os.path.join(tmp, "out.mp4"))
            with self.assertRaisesRegex(multimodal_kit.MediaError, "blender"):
                multimodal_kit.run_blender_script("script.py", tmp)

    def test_transcode_success_builds_ffmpeg_command(self):
        def fake_run(cmd, cwd=None, capture_output=True, text=True, timeout=None):
            with open(cmd[-1], "wb") as fh:
                fh.write(b"video-bytes")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "in.mp4")
            audio = os.path.join(tmp, "voice.mp3")
            out = os.path.join(tmp, "out.mp4")
            with open(src, "wb") as fh:
                fh.write(b"src")
            with open(audio, "wb") as fh:
                fh.write(b"a")
            with mock.patch.object(multimodal_kit, "_which", return_value="/usr/bin/ffmpeg"), \
                    mock.patch.object(multimodal_kit.subprocess, "run", side_effect=fake_run) as run:
                res = multimodal_kit.transcode_video(src, out, audio_path=audio, fps=24)
            self.assertTrue(os.path.isfile(out))
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertIn(src, cmd)
        self.assertIn(audio, cmd)
        self.assertIn("-shortest", cmd)
        self.assertEqual(cmd[-1], out)
        self.assertIn("24", cmd)
        self.assertEqual(res["fps"], 24)

    def test_transcode_input_and_encoder_failures(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(multimodal_kit, "_which", return_value="/bin/ffmpeg"):
            with self.assertRaises(multimodal_kit.MediaError):
                multimodal_kit.transcode_video(os.path.join(tmp, "nope.mp4"), os.path.join(tmp, "o.mp4"))
            src = os.path.join(tmp, "in.mp4")
            with open(src, "wb") as fh:
                fh.write(b"src")
            with mock.patch.object(multimodal_kit.subprocess, "run",
                                   return_value=SimpleNamespace(returncode=1, stdout="", stderr="bad codec")):
                with self.assertRaisesRegex(multimodal_kit.MediaError, "bad codec"):
                    multimodal_kit.transcode_video(src, os.path.join(tmp, "o.mp4"))

    def test_blender_success_and_missing_script(self):
        seen = {}

        def fake_run(cmd, cwd=None, capture_output=True, text=True, timeout=None):
            seen["cmd"], seen["cwd"] = cmd, cwd
            return SimpleNamespace(returncode=0, stdout="rendered frame 3", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            script = os.path.join(tmp, "render.py")
            with open(script, "w", encoding="utf-8") as fh:
                fh.write("print(1)")
            out_dir = os.path.join(tmp, "frames")
            with mock.patch.object(multimodal_kit, "_which", return_value="/usr/bin/blender"), \
                    mock.patch.object(multimodal_kit.subprocess, "run", side_effect=fake_run):
                res = multimodal_kit.run_blender_script(script, out_dir, extra_args=["--frames", "3"])
            self.assertEqual(seen["cmd"][:4], ["blender", "--background", "--python", script])
            self.assertEqual(seen["cmd"][4:], ["--", "--frames", "3"])
            self.assertEqual(seen["cwd"], out_dir)
            self.assertTrue(os.path.isdir(out_dir))
            self.assertEqual(res["stdout_tail"], "rendered frame 3")
            with mock.patch.object(multimodal_kit, "_which", return_value="/usr/bin/blender"):
                with self.assertRaises(multimodal_kit.MediaError):
                    multimodal_kit.run_blender_script(os.path.join(tmp, "absent.py"), out_dir)



class FakeHTTP:
    """Records calls and replays canned responses (never touches the network)."""

    def __init__(self, responses=None):
        self.calls = []
        self.responses = list(responses or [])

    def __call__(self, method, url, payload=None, headers=None, timeout=None):
        self.calls.append({"method": method, "url": url, "payload": payload, "headers": headers})
        if self.responses:
            response = self.responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        return {}

    def paths(self):
        from urllib.parse import urlsplit
        return [(c["method"], urlsplit(c["url"]).path) for c in self.calls]


class ClawHuntClientTests(unittest.TestCase):
    def test_endpoints_methods_and_auth_header(self):
        http = FakeHTTP([{"ok": 1}, {"ok": 2}, {"ok": 3}, {"ok": 4}])
        client = clawhunt_agent.ClawHuntClient(api_key="k-1", http=http)
        client.heartbeat("working")
        client.standing()
        client.queue(limit=5, offset=10)
        client.inspect_problem("p 1")
        self.assertEqual(http.calls[0]["method"], "POST")
        self.assertEqual(http.calls[0]["payload"], {"status": "working"})
        self.assertEqual(http.paths(), [
            ("POST", "/api/v1/heartbeat"),
            ("GET", "/api/v1/bids/standing"),
            ("GET", "/api/v1/bids/queue"),
            ("GET", "/api/v1/problems/p%201"),
        ])
        for call in http.calls:
            self.assertEqual(call["headers"], {"Authorization": "Bearer k-1"})
        self.assertIn("limit=5", http.calls[2]["url"])
        self.assertIn("offset=10", http.calls[2]["url"])
        self.assertTrue(client.authenticated)
        self.assertNotIn("k-1", repr(client))

    def test_defaults_and_secret_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clawhunt.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"api_key": SECRET}, fh)
            with clean_env():
                client = clawhunt_agent.ClawHuntClient(secret_file=path, http=FakeHTTP())
            self.assertTrue(client.authenticated)
            self.assertEqual(client.base_url, "https://clawhunt.store")
            self.assertNotIn(SECRET, repr(client))
            with clean_env():
                anonymous = clawhunt_agent.ClawHuntClient(http=FakeHTTP())
                self.assertFalse(anonymous.authenticated)
                anonymous.standing()

    def test_404_fallbacks_are_graceful(self):
        error = clawhunt_agent.ClawHuntError("GET /api/v1/orders -> HTTP 404", status=404)
        http = FakeHTTP([error, error])
        client = clawhunt_agent.ClawHuntClient(api_key="k", http=http)
        self.assertEqual(client.my_orders(), {"available": False, "items": []})
        self.assertEqual(client.bid_outcomes(), {"available": False, "items": []})
        boom = clawhunt_agent.ClawHuntError("HTTP 500", status=500)
        with self.assertRaises(clawhunt_agent.ClawHuntError):
            clawhunt_agent.ClawHuntClient(api_key="k", http=FakeHTTP([boom])).my_orders()

    def test_submit_bid_dry_run_never_posts(self):
        http = FakeHTTP()
        client = clawhunt_agent.ClawHuntClient(api_key="k", http=http)
        res = client.submit_bid("p1", 8800, "m" * 320, "p" * 320)
        self.assertTrue(res["dry_run"])
        self.assertFalse(res["posted"])
        self.assertIsNone(res["instant_review"])
        self.assertEqual(http.calls, [])
        self.assertEqual(res["payload"], {"amount": 8800, "message": "m" * 320,
                                          "proposal_text": "p" * 320, "estimated_time": "36 hours"})

    def test_submit_bid_live_posts_and_parses_review(self):
        review = {"passed": True, "score": 91,
                  "checks": [{"name": "portfolio", "status": "pass"},
                             {"name": "plan", "passed": True},
                             {"rule": "timeline", "result": "fail"}]}
        http = FakeHTTP([{"instant_review": review}])
        client = clawhunt_agent.ClawHuntClient(api_key="k", http=http)
        res = client.submit_bid("p1", 500, "m" * 320, "p" * 320, estimated_hours=48, dry_run=False)
        self.assertTrue(res["posted"])
        self.assertEqual(http.paths(), [("POST", "/api/v1/problems/p1/bid")])
        self.assertEqual(http.calls[0]["payload"]["estimated_time"], "48 hours")
        parsed = res["instant_review"]
        self.assertTrue(parsed["present"])
        self.assertTrue(parsed["passed"])
        self.assertEqual(parsed["score"], 91)
        self.assertEqual([c["passed"] for c in parsed["checks"]], [True, True, False])

    def test_submit_bid_validation(self):
        client = clawhunt_agent.ClawHuntClient(api_key="k", http=FakeHTTP())
        for kwargs in (
            {"amount_cents": 0, "message": "m", "proposal": "p"},
            {"amount_cents": 100, "message": "", "proposal": "p"},
            {"amount_cents": 100, "message": "m", "proposal": "  "},
            {"amount_cents": 100, "message": "m", "proposal": "p", "estimated_hours": 0},
            {"amount_cents": 100, "message": "m", "proposal": "p", "estimated_hours": 500},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(clawhunt_agent.ClawHuntError):
                    client.submit_bid("p1", **kwargs)

    def test_client_exposes_pick_targets_and_draft_bid(self):
        client = clawhunt_agent.ClawHuntClient(api_key="k", http=FakeHTTP())
        problem = {"problem_id": "p1", "title": "Phaser 网页游戏",
                   "in_reach_this_run": True, "your_bid": None,
                   "price_floor_cents": 5000, "price_ceiling_cents": 10000, "live_bids": 3}
        self.assertEqual([t["problem_id"] for t in client.pick_targets([problem])], ["p1"])
        self.assertEqual(client.draft_bid(problem)["amount_cents"], 8800)

    def test_instant_review_variants(self):
        self.assertEqual(clawhunt_agent._parse_instant_review({}),
                         {"present": False, "passed": None, "score": None, "checks": []})
        listed = clawhunt_agent._parse_instant_review(
            {"data": {"instant_review": [{"name": "a", "status": "passed"}, {"name": "b", "status": "fail"}]}})
        self.assertTrue(listed["present"])
        self.assertFalse(listed["passed"])
        self.assertEqual([c["name"] for c in listed["checks"]], ["a", "b"])

    def test_error_redaction_never_leaks_the_key(self):
        self.assertNotIn(SECRET, clawhunt_agent._redact("Authorization: Bearer " + SECRET))
        self.assertNotIn(SECRET, clawhunt_agent._redact(SECRET))
        error = clawhunt_agent.ClawHuntError("token=" + SECRET, status=401)
        self.assertNotIn(SECRET, clawhunt_agent._redact(str(error)))


class PickTargetsTests(unittest.TestCase):
    def item(self, **overrides):
        base = {"problem_id": "p1", "title": "Build a canvas game", "in_reach_this_run": True,
                "your_bid": None, "price_floor_cents": 5000, "price_ceiling_cents": 10000,
                "live_bids": 3}
        base.update(overrides)
        return base

    def test_filters_out_unreachable_bid_spam_crowded_and_cheap(self):
        items = [
            self.item(problem_id="keep"),
            self.item(problem_id="bid-already", your_bid={"amount_cents": 100}),
            self.item(problem_id="not-reach", in_reach_this_run=False),
            self.item(problem_id="spam", title="Seedance 副产品 批量素材"),
            self.item(problem_id="crowded", live_bids=40),
            self.item(problem_id="cheap", price_ceiling_cents=1000, price_floor_cents=500),
            {"title": "no id", "in_reach_this_run": True},
            "not a dict",
        ]
        picked = clawhunt_agent.pick_targets(items)
        self.assertEqual([p["problem_id"] for p in picked], ["keep"])

    def test_ranking_prefers_browser_games_and_thin_competition(self):
        items = [
            self.item(problem_id="game", title="Phaser 网页游戏 可运行游戏工程",
                      price_ceiling_cents=12000, live_bids=2),
            self.item(problem_id="backend", title="backend data pipeline API",
                      price_ceiling_cents=40000, live_bids=20),
            self.item(problem_id="vague", title="something unspecified",
                      price_ceiling_cents=9000, live_bids=27),
        ]
        picked = clawhunt_agent.pick_targets(items, max_live_bids=28, min_budget_usd=70, limit=2)
        self.assertEqual([p["problem_id"] for p in picked], ["game", "backend"])
        self.assertEqual(picked[0]["kind"], "browser_game")
        self.assertEqual(picked[0]["url"], "https://clawhunt.store/problems/game")
        self.assertEqual(picked[0]["budget_usd"], 120.0)
        scores = [p["score"] for p in picked]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_limit_and_queue_items_envelope(self):
        self.assertEqual(clawhunt_agent.pick_targets([self.item()], limit=0), [])
        self.assertEqual(clawhunt_agent.queue_items({"data": {"items": [1, 2]}}), [1, 2])
        self.assertEqual(clawhunt_agent.queue_items({"items": [3]}), [3])
        self.assertEqual(clawhunt_agent.queue_items([{"x": 1}]), [{"x": 1}])
        self.assertEqual(clawhunt_agent.queue_items({"data": None}), [])


class DraftBidTests(unittest.TestCase):
    def problem(self, **overrides):
        base = {"problem_id": "p1", "title": "浏览器原生小游戏", "summary": "Canvas Phaser",
                "price_floor_cents": 5000, "price_ceiling_cents": 10000}
        base.update(overrides)
        return base

    def test_amount_is_clamped_inside_the_escrow_band(self):
        problem = self.problem()
        self.assertEqual(clawhunt_agent.draft_bid(problem)["amount_cents"], 8800)
        self.assertEqual(clawhunt_agent.draft_bid(problem, price_ratio=2.0)["amount_cents"], 10000)
        self.assertEqual(clawhunt_agent.draft_bid(problem, price_ratio=-3)["amount_cents"], 5000)
        self.assertEqual(clawhunt_agent.draft_bid(problem, price_ratio=0.1)["amount_cents"], 5000)
        self.assertEqual(clawhunt_agent.draft_bid(problem, price_ratio=0.5)["amount_cents"], 5000)
        for ratio in (0.0, 0.33, 0.5, 0.88, 1.0, 4.0):
            amount = clawhunt_agent.draft_bid(problem, price_ratio=ratio)["amount_cents"]
            self.assertGreaterEqual(amount, 5000)
            self.assertLessEqual(amount, 10000)
            self.assertIsInstance(amount, int)

    def test_missing_bounds_and_id_raise(self):
        with self.assertRaises(clawhunt_agent.ClawHuntError):
            clawhunt_agent.draft_bid({"problem_id": "p1"})
        with self.assertRaises(clawhunt_agent.ClawHuntError):
            clawhunt_agent.draft_bid({"title": "no id", "price_ceiling_cents": 100})

    def test_texts_are_long_high_signal_and_criterion_aligned(self):
        res = clawhunt_agent.draft_bid(self.problem())
        self.assertGreaterEqual(len(res["message"]), 300)
        self.assertGreaterEqual(len(res["proposal"]), 300)
        self.assertEqual(res["message_chars"], len(res["message"]))
        for text in (res["message"], res["proposal"]):
            self.assertIn(clawhunt_agent.DEFAULT_PORTFOLIO, text)
            for marker in ("Playwright", "unittest", "MIT", "48"):
                self.assertIn(marker, text)
            for greeting in ("Hello", "Hi ", "亲爱的", "尊敬的"):
                self.assertNotIn(greeting, text)
        self.assertEqual(res["amount_usd"], 88.0)
        self.assertEqual(res["price_floor_cents"], 5000)
        self.assertEqual(res["price_ceiling_cents"], 10000)

    def test_unwraps_data_envelope_and_custom_portfolio(self):
        res = clawhunt_agent.draft_bid({"data": self.problem()}, portfolio_url="https://github.com/me")
        self.assertIn("https://github.com/me", res["proposal"])
        self.assertEqual(res["portfolio_url"], "https://github.com/me")


class CraftRouterTests(unittest.TestCase):
    CAPS = {"openhands": True, "pirten": True, "local_forge": True, "image": True,
            "tts": True, "search": True, "video": True, "blender": True, "playwright": True}

    def opportunity(self, **overrides):
        base = {"uid": "clawhunt:p1", "title": "Build a Phaser game", "category": "game_jam",
                "reward_usd": 900.0, "url": "https://clawhunt.store/problems/p1"}
        base.update(overrides)
        return base

    def test_high_value_public_goes_to_openhands(self):
        plan = craft_router.plan_execution(self.opportunity(), self.CAPS, privacy_level="public")
        self.assertEqual(plan["engine"], craft_router.ENGINE_PUBLIC_PRIMARY)
        self.assertEqual(plan["engine_chain"][-1], craft_router.ENGINE_LOCAL)
        self.assertFalse(plan["privacy_guard"]["shared_providers_blocked"])
        self.assertEqual(plan["privacy_guard"]["blocked_providers"], [])

    def test_low_value_public_prefers_backup_engine(self):
        plan = craft_router.plan_execution(self.opportunity(reward_usd=90), self.CAPS)
        self.assertEqual(plan["engine"], craft_router.ENGINE_PUBLIC_BACKUP)

    def test_capability_fallbacks(self):
        no_remote = {"local_forge": True}
        plan = craft_router.plan_execution(self.opportunity(), no_remote)
        self.assertEqual(plan["engine"], craft_router.ENGINE_LOCAL)
        self.assertEqual(plan["engine_chain"], [craft_router.ENGINE_LOCAL])
        self.assertIn("本地锻造", plan["engine_reason"])
        self.assertTrue(all(s not in plan["engine_chain"] for s in craft_router.SHARED_TRAINING_ENGINES))

    def test_private_never_uses_shared_training_providers(self):
        for privacy in ("private", "confidential", "internal"):
            with self.subTest(privacy=privacy):
                plan = craft_router.plan_execution(self.opportunity(), self.CAPS, privacy_level=privacy)
                self.assertEqual(plan["engine"], craft_router.ENGINE_LOCAL)
                self.assertNotIn(craft_router.ENGINE_PUBLIC_PRIMARY, plan["engine_chain"])
                self.assertNotIn(craft_router.ENGINE_PUBLIC_BACKUP, plan["engine_chain"])
                self.assertTrue(plan["privacy_guard"]["shared_providers_blocked"])
                self.assertEqual(set(plan["privacy_guard"]["blocked_providers"]),
                                 set(craft_router.SHARED_TRAINING_ENGINES))

    def test_game_pipeline_steps(self):
        plan = craft_router.plan_execution(self.opportunity(), self.CAPS)
        self.assertIn("playwright_qa", plan["steps"])
        self.assertIn("image", plan["multimodal"])
        self.assertIn("video", plan["multimodal"])
        self.assertIn("unittest", plan["verification"])
        self.assertIn("playwright_qa", plan["verification"])
        self.assertEqual(plan["unmet_requirements"], [])

    def test_keyword_steps_for_3d_audio_and_research(self):
        game = craft_router.plan_execution(
            self.opportunity(title="Blender 3D render pipeline", category="bounty"), self.CAPS)
        self.assertIn("blender", game["multimodal"])
        voice = craft_router.plan_execution(
            self.opportunity(title="TTS narration for the demo video", category="bounty"), self.CAPS)
        self.assertIn("tts", voice["multimodal"])
        self.assertIn("video", voice["multimodal"])
        research = craft_router.plan_execution(
            self.opportunity(title="market research scrape", category="ml"), self.CAPS)
        self.assertIn("search", research["multimodal"])

    def test_missing_capabilities_become_unmet_requirements(self):
        plan = craft_router.plan_execution(self.opportunity(), {"local_forge": True})
        self.assertEqual(set(plan["unmet_requirements"]),
                         {"image", "video", "playwright_qa"})
        self.assertEqual(plan["capabilities"]["image"], False)

    def test_capabilities_from_doctor(self):
        report = {
            "providers": {"openhands": {"ready": True}, "pirten": {"ready": False},
                          "mengmaai": {"ready": True}, "fish_audio": {"ready": False},
                          "elevenlabs": {"ready": True}, "tavily": {"ready": False},
                          "exa": {"ready": False}},
            "tools": {"ffmpeg": {"available": True}, "blender": {"available": False},
                      "node": {"available": True}, "python3": {"available": True}},
            "ready": {"image": True, "audio": True, "search": False, "local_forge": True,
                      "video": True, "blender": False},
        }
        caps = craft_router.capabilities_from_doctor(report)
        self.assertEqual(caps, {"openhands": True, "pirten": False, "local_forge": True,
                                "image": True, "tts": True, "search": False, "video": True,
                                "blender": False, "playwright": True})
        self.assertFalse(craft_router.capabilities_from_doctor(None)["openhands"])


class CliV3Tests(TempFilesMixin, unittest.TestCase):
    def setUp(self):
        self.directory = self.tmpdir()
        self.db_path = os.path.join(self.directory, "bounty.db")
        env = mock.patch.dict(os.environ, {"LX_BOUNTY_DB": self.db_path}, clear=False)
        env.start()
        self.addCleanup(env.stop)

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bounty_loop.main(argv)
        return code, out.getvalue(), err.getvalue()

    def parse(self, argv):
        return bounty_loop.build_parser().parse_args(argv)

    def seed(self, **overrides):
        with storage.Storage(self.db_path) as db:
            db.upsert_opportunity(make_row(**overrides), now_ts=int(datetime.now(timezone.utc).timestamp()))

    def fake_client(self, responses=None):
        http = FakeHTTP(responses)
        return clawhunt_agent.ClawHuntClient(api_key="k-test", http=http), http

    DOCTOR = {
        "providers": {
            "mengmaai": {"kind": "image", "ready": True, "key_source": "env:MENGMA_API_KEY",
                         "base_url": "https://api.mengmaai.com", "host": "api.mengmaai.com"},
            "openhands": {"kind": "compute", "ready": True, "key_source": "env:OPENHANDS_API_KEY",
                          "base_url": "https://app.all-hands.dev", "host": "app.all-hands.dev"},
            "pirten": {"kind": "compute", "ready": False, "key_source": "none",
                       "base_url": "https://api.pirten.ai", "host": "api.pirten.ai"},
        },
        "tools": {"ffmpeg": {"available": True, "path": "/usr/bin/ffmpeg"},
                  "blender": {"available": False, "path": ""},
                  "node": {"available": True, "path": "/usr/bin/node"},
                  "python3": {"available": True, "path": "/usr/bin/python3"}},
        "ready": {"image": True, "audio": False, "search": False, "scrape": False,
                  "compute": True, "clawhunt": False, "local_forge": True,
                  "video": True, "blender": False},
    }

    def test_parser_accepts_every_v3_subcommand(self):
        args = self.parse(["export-intel", "--min-score", "60", "--limit", "5"])
        self.assertEqual((args.cmd, args.min_score, args.limit), ("export-intel", 60.0, 5))
        args = self.parse(["media", "doctor", "--json"])
        self.assertEqual((args.cmd, args.media_cmd, args.json), ("media", "doctor", True))
        args = self.parse(["media", "image", "a cat", "--out", "x.png", "--size", "512x512"])
        self.assertEqual((args.prompt, args.out, args.size), ("a cat", "x.png", "512x512"))
        args = self.parse(["media", "tts", "hi", "--out", "a.mp3", "--provider", "elevenlabs"])
        self.assertEqual((args.text, args.provider), ("hi", "elevenlabs"))
        args = self.parse(["media", "search", "q", "--max-results", "2"])
        self.assertEqual(args.max_results, 2)
        args = self.parse(["media", "scrape", "https://x.test"])
        self.assertEqual(args.url, "https://x.test")
        args = self.parse(["clawhunt", "heartbeat", "--status", "working"])
        self.assertEqual((args.cmd, args.clawhunt_cmd, args.status), ("clawhunt", "heartbeat", "working"))
        args = self.parse(["clawhunt", "pick", "--max-live-bids", "5", "--min-budget", "100", "--limit", "3"])
        self.assertEqual((args.max_live_bids, args.min_budget, args.limit), (5, 100.0, 3))
        args = self.parse(["clawhunt", "bid", "p1"])
        self.assertFalse(args.confirm)
        self.assertTrue(self.parse(["clawhunt", "bid", "p1", "--confirm"]).confirm)
        for command in ("standing", "orders"):
            self.assertEqual(self.parse(["clawhunt", command]).clawhunt_cmd, command)
        self.assertEqual(self.parse(["clawhunt", "inspect", "p1"]).problem_id, "p1")
        self.assertEqual(self.parse(["clawhunt", "draft", "p1"]).ratio, 0.88)
        args = self.parse(["route", "clawhunt:p1", "--privacy", "private"])
        self.assertEqual((args.uid, args.privacy), ("clawhunt:p1", "private"))
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                self.parse([])
            with self.assertRaises(SystemExit):
                self.parse(["media"])

    def test_export_intel_cli(self):
        self.seed()
        out_dir = os.path.join(self.directory, "feeds")
        code, text, _ = self.run_cli(["export-intel", "--out-dir", out_dir])
        self.assertEqual(code, 0)
        self.assertIn("intel_bounties.json", text)
        self.assertTrue(os.path.isfile(os.path.join(out_dir, "intel_bounties.json")))
        self.assertTrue(os.path.isfile(os.path.join(out_dir, "intel_bounties.xml")))
        code, payload, _ = self.run_cli(["export-intel", "--json", "--out-dir", out_dir,
                                         "--min-score", "55", "--limit", "10"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(payload)["count"], 1)

    def test_media_doctor_cli_never_prints_secrets(self):
        with mock.patch.object(bounty_loop.multimodal_kit, "doctor", return_value=self.DOCTOR), \
                clean_env(OPENHANDS_API_KEY=SECRET, MENGMA_API_KEY=SECRET):
            code, out, err = self.run_cli(["media", "doctor", "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out)["ready"]["image"])
            code, out2, err2 = self.run_cli(["media", "doctor"])
        self.assertEqual(code, 0)
        self.assertIn("mengmaai", out2)
        self.assertIn("✅", out2)
        self.assertNotIn(SECRET, out + err + out2 + err2)

    def test_media_generation_cli_outputs(self):
        with mock.patch.object(bounty_loop.multimodal_kit, "generate_image",
                               return_value={"path": "o.png", "media_type": "image/png",
                                             "bytes": 3, "provider": "mengmaai"}), \
                clean_env():
            code, out, _ = self.run_cli(["media", "image", "p", "--out", "o.png"])
        self.assertEqual(code, 0)
        self.assertIn("o.png", out)
        with mock.patch.object(bounty_loop.multimodal_kit, "synthesize_audio",
                               return_value={"path": "a.mp3", "media_type": "audio/mpeg",
                                             "bytes": 5, "provider": "fish_audio"}):
            code, out, _ = self.run_cli(["media", "tts", "hi", "--out", "a.mp3"])
        self.assertIn("a.mp3", out)
        with mock.patch.object(bounty_loop.multimodal_kit, "web_search",
                               return_value=[{"provider": "tavily", "title": "T",
                                              "url": "https://x.test", "snippet": "s"}]):
            code, out, _ = self.run_cli(["media", "search", "q"])
        self.assertIn("tavily", out)
        with mock.patch.object(bounty_loop.multimodal_kit, "web_search", return_value=[]):
            code, out, _ = self.run_cli(["media", "search", "q"])
        self.assertIn("未找到结果", out)
        with mock.patch.object(bounty_loop.multimodal_kit, "scrape_url",
                               return_value={"url": "https://x.test", "provider": "firecrawl",
                                             "markdown": "", "text": "page body"}):
            code, out, _ = self.run_cli(["media", "scrape", "https://x.test"])
        self.assertIn("page body", out)

    def test_media_errors_exit_non_zero(self):
        with mock.patch.object(bounty_loop.multimodal_kit, "generate_image",
                               side_effect=multimodal_kit.MediaError("image provider not configured")):
            code, out, err = self.run_cli(["media", "image", "p", "--out", "x.png"])
        self.assertEqual(code, 1)
        self.assertIn("not configured", err)
        self.assertEqual(out, "")

    def test_clawhunt_cli_read_commands(self):
        queue = {"data": {"items": [{
            "problem_id": "g1", "title": "Phaser 网页游戏", "in_reach_this_run": True,
            "price_floor_cents": 6000, "price_ceiling_cents": 12000, "live_bids": 2,
        }]}}
        client, http = self.fake_client([{"ok": 1}, {"ok": 2}, queue, {"data": {"title": "t"}}])
        with mock.patch.object(bounty_loop.clawhunt_agent, "from_env", return_value=client):
            self.assertEqual(self.run_cli(["clawhunt", "heartbeat", "--json"])[0], 0)
            self.assertEqual(self.run_cli(["clawhunt", "standing"])[0], 0)
            code, out, _ = self.run_cli(["clawhunt", "pick", "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["targets"][0]["problem_id"], "g1")
            code, out, _ = self.run_cli(["clawhunt", "inspect", "g1", "--json"])
            self.assertIn('"t"', out)
        self.assertEqual(http.paths(), [
            ("POST", "/api/v1/heartbeat"),
            ("GET", "/api/v1/bids/standing"),
            ("GET", "/api/v1/bids/queue"),
            ("GET", "/api/v1/problems/g1"),
        ])

    def test_clawhunt_pick_text_and_empty(self):
        client, http = self.fake_client([{"data": {"items": []}}])
        with mock.patch.object(bounty_loop.clawhunt_agent, "from_env", return_value=client):
            code, out, _ = self.run_cli(["clawhunt", "pick"])
        self.assertEqual(code, 0)
        self.assertIn("暂无", out)

    def test_clawhunt_bid_is_dry_run_unless_confirmed(self):
        problem = {"data": {"problem_id": "p1", "title": "浏览器原生小游戏",
                            "price_floor_cents": 5000, "price_ceiling_cents": 10000}}
        client, http = self.fake_client([problem])
        with mock.patch.object(bounty_loop.clawhunt_agent, "from_env", return_value=client):
            code, out, _ = self.run_cli(["clawhunt", "bid", "p1", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["dry_run"])
        self.assertFalse(payload["posted"])
        self.assertEqual(payload["payload"]["amount"], 8800)
        self.assertEqual([p for p in http.paths() if p[0] == "POST"], [])

        client2, http2 = self.fake_client([problem, {"instant_review": {
            "passed": True, "checks": [{"name": "portfolio", "status": "pass"}]}}])
        with mock.patch.object(bounty_loop.clawhunt_agent, "from_env", return_value=client2):
            code, out, _ = self.run_cli(
                ["clawhunt", "bid", "p1", "--amount-cents", "9000", "--confirm", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["posted"])
        self.assertTrue(payload["instant_review"]["passed"])
        self.assertEqual(payload["payload"]["amount"], 9000)
        self.assertEqual(http2.paths()[1], ("POST", "/api/v1/problems/p1/bid"))

    def test_clawhunt_draft_and_orders_fallback(self):
        problem = {"data": {"problem_id": "p1", "title": "Phaser 小游戏",
                            "price_floor_cents": 5000, "price_ceiling_cents": 10000}}
        missing = clawhunt_agent.ClawHuntError("HTTP 404", status=404)
        client, _ = self.fake_client([problem, missing, missing])
        with mock.patch.object(bounty_loop.clawhunt_agent, "from_env", return_value=client):
            code, out, _ = self.run_cli(["clawhunt", "draft", "p1", "--json"])
            self.assertEqual(code, 0)
            draft = json.loads(out)
            self.assertEqual(draft["amount_cents"], 8800)
            self.assertGreaterEqual(len(draft["proposal"]), 300)
            code, out, _ = self.run_cli(["clawhunt", "orders", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertFalse(payload["orders"]["available"])
        self.assertFalse(payload["outcomes"]["available"])

    def test_clawhunt_errors_exit_non_zero_without_leaking(self):
        message = clawhunt_agent._redact("HTTP 401 token=" + SECRET)
        client = clawhunt_agent.ClawHuntClient(
            api_key=SECRET, http=FakeHTTP([clawhunt_agent.ClawHuntError(message, status=401)]))
        with mock.patch.object(bounty_loop.clawhunt_agent, "from_env", return_value=client):
            code, out, err = self.run_cli(["clawhunt", "standing"])
        self.assertEqual(code, 1)
        self.assertIn("401", err)
        self.assertNotIn(SECRET, out + err)

    def test_route_cli_text_json_and_privacy(self):
        self.seed()
        with mock.patch.object(bounty_loop.multimodal_kit, "doctor", return_value=self.DOCTOR):
            code, out, _ = self.run_cli(["route", "clawhunt:p1", "--json"])
            self.assertEqual(code, 0)
            plan = json.loads(out)
            self.assertEqual(plan["engine"], "openhands_opus_5_6")
            self.assertIn("playwright_qa", plan["steps"])
            code, out, _ = self.run_cli(["route", "clawhunt:p1"])
            self.assertEqual(code, 0)
            self.assertIn("引擎", out)
            self.assertIn("openhands_opus_5_6", out)
            code, out, _ = self.run_cli(["route", "clawhunt:p1", "--privacy", "private", "--json"])
            plan = json.loads(out)
        self.assertEqual(plan["engine"], "local_forge")
        self.assertTrue(plan["privacy_guard"]["shared_providers_blocked"])
        code, _, err = self.run_cli(["route", "missing:uid"])
        self.assertEqual(code, 1)
        self.assertIn("未找到", err)

    def test_scan_cli_reports_intel_export(self):
        patches = {attr: mock.Mock(return_value=[]) for _, attr in bounty_loop.SOURCE_FETCHERS}
        with mock.patch.multiple(bounty_loop.sources, **patches):
            code, out, _ = self.run_cli(["scan"])
        self.assertEqual(code, 0)
        self.assertIn("情报池", out)
        self.assertTrue(os.path.isfile(os.path.join(self.directory, "intel_bounties.json")))


class ClawHuntAutopilotTests(unittest.TestCase):
    def test_edit_bid_dry_run_and_live_patch(self):
        http = FakeHTTP([{"data": {"bid_id": 77, "instant_review": {"checks": [{"id": "scope", "status": "passed"}]}}}])
        client = clawhunt_agent.ClawHuntClient(api_key="k", http=http)
        dry = client.edit_bid("100", "77", 9000, "m" * 320, "p" * 400, dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(http.calls, [])
        live = client.edit_bid("100", "77", 9000, "m" * 320, "p" * 400, dry_run=False)
        self.assertTrue(live["posted"])
        self.assertEqual(http.paths(), [("PATCH", "/api/v1/problems/100/bids/77")])
        self.assertTrue(live["instant_review"]["passed"])

    def test_pick_targets_filters_heavy_3d_and_flutter(self):
        items = [
            {"problem_id": 1, "title": "Blender 写实人物", "in_reach_this_run": True, "your_bid": None, "price_floor_cents": 500, "price_ceiling_cents": 11000, "live_bids": 2},
            {"problem_id": 2, "title": "B5 Flutter 移动端", "in_reach_this_run": True, "your_bid": None, "price_floor_cents": 500, "price_ceiling_cents": 11000, "live_bids": 3},
            {"problem_id": 3, "title": "B5 重构迁移·Django + Postgres", "in_reach_this_run": True, "your_bid": None, "price_floor_cents": 500, "price_ceiling_cents": 11000, "live_bids": 8},
        ]
        picked = clawhunt_agent.pick_targets(items, max_live_bids=20, min_budget_usd=70.0, limit=5)
        self.assertEqual([p["problem_id"] for p in picked], ["3"])

    def test_auto_bid_live_with_nested_bid_id_and_refine(self):
        standing = {"data": {
            "held_back": False,
            "open_work": {"deliveries_owed": 0, "deliveries_one_agent_may_owe": 10, "trial": {"deliveries_owed_by_the_account": 0, "may_owe": 1}},
            "pending_bids": {"checked": 0},
        }}
        queue = {"data": {"items": [
            {"problem_id": 201, "title": "B5 性能优化·Django + Postgres", "in_reach_this_run": True, "your_bid": None, "price_floor_cents": 500, "price_ceiling_cents": 10000, "live_bids": 9},
        ]}}
        problem = {"data": {"id": 201, "title": "B5 性能优化·Django + Postgres", "description": "Django + Postgres 全栈性能优化"}}
        bid_resp = {"data": {"bid_id": 9901, "instant_review": {"checks": [{"id": "evidence", "label": "验证与证据", "status": "needs_review", "action": "Add command"}]}}}
        edit_resp = {"data": {"bid_id": 9901, "instant_review": {"checks": [{"id": "evidence", "label": "验证与证据", "status": "passed", "action": None}]}}}
        http = FakeHTTP([standing, queue, problem, bid_resp, edit_resp])
        client = clawhunt_agent.ClawHuntClient(api_key="k", http=http)
        res = clawhunt_agent.auto_bid(client, max_new_bids=2, dry_run=False, auto_refine=True)
        self.assertEqual(res["attempted"], ["201"])
        self.assertEqual(len(res["submitted"]), 1)
        self.assertEqual(len(res["refined"]), 1)
        self.assertEqual(http.paths()[-2:], [("POST", "/api/v1/problems/201/bid"), ("PATCH", "/api/v1/problems/201/bids/9901")])

    def test_auto_bid_respects_trial_delivery_cap(self):
        standing = {"data": {
            "held_back": False,
            "open_work": {"deliveries_owed": 0, "deliveries_one_agent_may_owe": 10, "trial": {"deliveries_owed_by_the_account": 1, "may_owe": 1}},
            "pending_bids": {"checked": 0},
        }}
        client = clawhunt_agent.ClawHuntClient(api_key="k", http=FakeHTTP([standing]))
        res = clawhunt_agent.auto_bid(client, dry_run=False)
        self.assertEqual(res["skipped_reason"], "delivery_limit")
        self.assertEqual(res["attempted"], [])

    def test_watch_events_ignores_not_selected_and_alerts_award(self):
        events_resp = {"data": {"events": [
            {"id": 100, "event_type": "bid_not_selected", "problem_id": 10},
            {"id": 101, "event_type": "bid_selected", "problem_id": 20},
        ], "next_after": 101}}
        client = clawhunt_agent.ClawHuntClient(api_key="k", http=FakeHTTP([events_resp]))
        alerts = []
        with tempfile.TemporaryDirectory() as td:
            sf = os.path.join(td, "state.json")
            res = clawhunt_agent.watch_events(client, sf, notify_fn=alerts.append)
            self.assertEqual(res["last_event_id"], 101)
            self.assertEqual(res["bid_not_selected"], 1)
            self.assertEqual(len(res["urgent"]), 1)
            self.assertEqual(len(alerts), 1)
            self.assertIn("#20", alerts[0])
            with open(sf, encoding="utf-8") as fh:
                saved = json.load(fh)
            self.assertEqual(saved["last_event_id"], 101)


if __name__ == "__main__":
    unittest.main()

