"""Offline unit tests for Mogong remote headless browser integration."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mogong_runner  # noqa: E402


class TestMogongBrowserIntegration(unittest.TestCase):
    def test_pass_env_includes_remote_cdp_vars(self):
        self.assertIn("MOGONG_CDP_URL", mogong_runner.PASS_ENV)
        self.assertIn("MOGONG_PREVIEW_PORT", mogong_runner.PASS_ENV)

    def test_child_env_passes_remote_cdp_vars(self):
        old_cdp = os.environ.get("MOGONG_CDP_URL")
        old_port = os.environ.get("MOGONG_PREVIEW_PORT")
        try:
            os.environ["MOGONG_CDP_URL"] = "http://127.0.0.1:18922"
            os.environ["MOGONG_PREVIEW_PORT"] = "18923"
            env = mogong_runner.child_env(media=False)
            self.assertEqual(env.get("MOGONG_CDP_URL"), "http://127.0.0.1:18922")
            self.assertEqual(env.get("MOGONG_PREVIEW_PORT"), "18923")
        finally:
            if old_cdp is None:
                os.environ.pop("MOGONG_CDP_URL", None)
            else:
                os.environ["MOGONG_CDP_URL"] = old_cdp
            if old_port is None:
                os.environ.pop("MOGONG_PREVIEW_PORT", None)
            else:
                os.environ["MOGONG_PREVIEW_PORT"] = old_port

    def test_smoke_rules_prefer_remote_browser_cli(self):
        md = mogong_runner.render_claude_md({"instructions": "Build a game"}, media=False)
        self.assertIn("mogong-browser", md)
        self.assertIn("MOGONG_CDP_URL", md)

    def test_mogong_browser_syntax_and_helpers_offline(self):
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mogong_browser.mjs")
        chk = subprocess.run(["node", "--check", script], capture_output=True, text=True)
        self.assertEqual(chk.returncode, 0, chk.stderr)

        js = f"""
import assert from "node:assert/strict";
import {{ rewriteWsUrl, parseViewport, startStaticServer }} from {json.dumps("file://" + script)};
assert.equal(
  rewriteWsUrl("ws://127.0.0.1:9222/devtools/browser/abc", "http://127.0.0.1:18922"),
  "ws://127.0.0.1:18922/devtools/browser/abc"
);
assert.deepEqual(parseViewport("390x844"), {{ width: 390, height: 844 }});
"""
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "index.html"), "w", encoding="utf-8") as fh:
                fh.write("<h1>ok</h1>")
            js += f"""
const {{ server, port }} = await startStaticServer({json.dumps(td)}, 0);
try {{
  const r = await fetch(`http://127.0.0.1:${{port}}/`);
  assert.equal(r.status, 200);
  assert.equal(await r.text(), "<h1>ok</h1>");
  const r404 = await fetch(`http://127.0.0.1:${{port}}/nope.txt`);
  assert.equal(r404.status, 404);
}} finally {{
  await new Promise((resolve) => server.close(resolve));
}}
console.log("OK");
"""
            res = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
