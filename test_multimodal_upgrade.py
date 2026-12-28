"""Offline unit tests for Mogong multimodal art cutout, WebP resize, Agnes AI and dual craft skills."""
from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest

from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import craft_router  # noqa: E402
import mogong_runner  # noqa: E402
import multimodal_kit  # noqa: E402


class TestMultimodalArtUpgrade(unittest.TestCase):
    def test_cutout_makes_white_background_transparent_and_preserves_subject(self):
        im = Image.new("RGB", (128, 128), (255, 255, 255))
        for y in range(36, 92):
            for x in range(36, 92):
                im.putpixel((x, y), (220, 60, 40))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        out_blob, media_type = multimodal_kit.postprocess_image(
            buf.getvalue(), out_path="hero.png", cutout=True, resize="64x64"
        )
        self.assertEqual(media_type, "image/png")
        out_im = Image.open(io.BytesIO(out_blob))
        self.assertEqual(out_im.mode, "RGBA")
        self.assertLessEqual(out_im.width, 64)
        self.assertLessEqual(out_im.height, 64)
        self.assertEqual(out_im.getpixel((0, 0))[3], 0)
        cx, cy = out_im.width // 2, out_im.height // 2
        self.assertGreater(out_im.getpixel((cx, cy))[3], 240)

    def test_webp_resize_postprocess(self):
        im = Image.new("RGB", (512, 512), (40, 120, 90))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        out_blob, media_type = multimodal_kit.postprocess_image(
            buf.getvalue(), out_path="bg.webp", resize="320x180"
        )
        self.assertEqual(media_type, "image/webp")
        out_im = Image.open(io.BytesIO(out_blob))
        self.assertEqual(out_im.size, (320, 180))

    def test_agnes_provider_registered_and_strips_v1(self):
        self.assertIn("agnes_ai", multimodal_kit.PROVIDERS)
        self.assertIn("agnes_ai", mogong_runner.MEDIA_PROVIDERS)
        old_base = os.environ.get("AGNES_BASE_URL")
        try:
            os.environ["AGNES_BASE_URL"] = "https://apihub.agnes-ai.com/v1"
            conf = multimodal_kit.resolve("agnes_ai")
            self.assertEqual(conf["base_url"], "https://apihub.agnes-ai.com")
        finally:
            if old_base is None:
                os.environ.pop("AGNES_BASE_URL", None)
            else:
                os.environ["AGNES_BASE_URL"] = old_base

    def test_game_orders_inject_both_wishland_and_unslop(self):
        with tempfile.TemporaryDirectory() as td:
            for name in ("wishland-game-craft", "unslop"):
                os.makedirs(os.path.join(td, name))
                with open(os.path.join(td, name, "SKILL.md"), "w", encoding="utf-8") as fh:
                    fh.write(f"# {name}\nBody for {name}\n")
            brief = {"title": "[客户代发] B3 可运行游戏工程·商业化上线项目"}
            out = craft_router.load_craft_skills(brief, skills_dir=td)
            self.assertIn("## Craft skill: wishland-game-craft", out)
            self.assertIn("## Craft skill: unslop", out)

    def test_mogong_media_guide_mandates_real_art_cutout_and_tts(self):
        guide = mogong_runner.media_guide()
        self.assertIn("--cutout", guide)
        self.assertIn("media tts", guide)
        self.assertIn("NO LAZY SVG-ONLY", guide)

    def test_github_bounties_prefilter_drops_boards_locked_assigned_and_activation(self):
        from unittest import mock
        import sources
        fake = {
            "items": [
                {
                    "number": 1, "state": "open", "locked": False, "assignees": [],
                    "title": "[Feature] Integrity check", "body": "Fix hash check",
                    "repository_url": "https://api.github.com/repos/org/real-repo",
                    "html_url": "https://github.com/org/real-repo/issues/1",
                    "labels": [{"name": "💎 Bounty"}, {"name": "$100"}],
                },
                {
                    "number": 2, "state": "open", "locked": False, "assignees": [],
                    "title": "[BOUNTY $50] mirror task", "body": "Pays $50",
                    "repository_url": "https://api.github.com/repos/Bx1-dev/bounty-board",
                    "html_url": "https://github.com/Bx1-dev/bounty-board/issues/2",
                    "labels": [{"name": "bounty"}],
                },
                {
                    "number": 3, "state": "open", "locked": True, "assignees": [],
                    "title": "Locked $200 issue", "body": "Locked",
                    "repository_url": "https://api.github.com/repos/org/real-repo",
                    "html_url": "https://github.com/org/real-repo/issues/3",
                    "labels": [{"name": "bounty"}],
                },
                {
                    "number": 4, "state": "open", "locked": False, "assignees": [{"login": "someone"}],
                    "title": "Assigned $200 issue", "body": "Assigned",
                    "repository_url": "https://api.github.com/repos/org/real-repo",
                    "html_url": "https://github.com/org/real-repo/issues/4",
                    "labels": [{"name": "bounty"}],
                },
                {
                    "number": 5, "state": "open", "locked": False, "assignees": [],
                    "title": "Activation $150 issue", "body": "Please comment /claim and wait for assignment before starting paid work.",
                    "repository_url": "https://api.github.com/repos/org/real-repo",
                    "html_url": "https://github.com/org/real-repo/issues/5",
                    "labels": [{"name": "bounty"}],
                },
            ]
        }
        with mock.patch.object(sources, "_get_json", return_value=fake):
            items = sources.fetch_github_bounties()
        self.assertEqual([i["uid"] for i in items], ["github:org/real-repo#1"])
        self.assertEqual(items[0]["reward_usd"], 100.0)


if __name__ == "__main__":
    unittest.main()
