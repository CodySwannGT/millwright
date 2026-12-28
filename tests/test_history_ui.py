"""Exercise the installed release dialog and example appointments in sandboxed Chrome."""
import json
import os
import subprocess
import sys
import unittest

from helper import ROOT
from test_product_mcp import OrchardService

sys.path.insert(0, str(ROOT / "engine"))
import delivery_checks


class Appointment(OrchardService):
    def test_decide_only_the_displayed_offer(self):
        self.start(waitlist=True)
        channel = delivery_checks.browser_identity().get("channel")
        env = {key: os.environ[key] for key in ("HOME", "PATH", "PLAYWRIGHT_BROWSERS_PATH") if key in os.environ}
        output = subprocess.check_output(
            ["node", ROOT / "tests/appointment_ui.js"], cwd=ROOT, text=True, timeout=60,
            input=json.dumps({"channel": channel, "port": self.port}), env=env,
        )
        self.assertEqual(json.loads(output), ["accept", "decline", "refresh"])
        code, latest = self.api("/api/booking", id="guest", action="status")
        self.assertEqual(code, 200)
        self.assertEqual((latest["slot"], latest["offer"], latest["generation"]), (9, None, 4))


class History(unittest.TestCase):
    def test_browsing_during_feed_changes(self):
        channel = delivery_checks.browser_identity().get("channel")
        env = {key: os.environ[key] for key in ("HOME", "PATH", "PLAYWRIGHT_BROWSERS_PATH") if key in os.environ}
        output = subprocess.check_output(
            ["node", ROOT / "tests/history_ui.js"], cwd=ROOT, text=True, timeout=60,
            input=json.dumps({"channel": channel}), env=env,
        )
        self.assertEqual(json.loads(output), [["1.3.0", 1220, "en-US"], ["1.2.0", 320, "es-ES"]])

    def check_page(self, style):
        history = [{"version": "3.11.2", "date": "2026-12-01", "notes": [
            {"title": "Openings", "body": "Pick a day"}]}]
        script = (ROOT / "engine/delivery_history.js").read_text().replace("__MW_HISTORY__", json.dumps(history))
        html = ('<!doctype html><style>footer{position:fixed;bottom:0;left:0;height:70px;'
                'width:100%;background:#173047;z-index:2147483647}' + style +
                '</style><main>Book</main><footer></footer><script src="/millwright.js"></script>')
        payload = dict(channel=delivery_checks.browser_identity().get("channel"),
                       history=history, script=script, html=html)
        env = {key: os.environ[key] for key in ("HOME", "PATH", "PLAYWRIGHT_BROWSERS_PATH") if key in os.environ}
        return subprocess.run(
            ["node", ROOT / "engine/delivery_ui.js"], cwd=ROOT, text=True, timeout=35,
            input=json.dumps(payload), env=env, capture_output=True,
        )

    def test_version_beside_a_footer(self):
        check = self.check_page("footer{width:35%}")
        self.assertEqual(check.returncode, 0, check.stderr)
        views = json.loads(check.stdout)["evidence"]
        self.assertEqual([v["width"] for v in views], [320, 1220])
        for view in views:
            self.assertEqual(view["version"], "3.11.2")
            paint = view["versionPaint"]
            self.assertNotEqual(paint["label"], paint["blank"])
            self.assertGreaterEqual(paint["contrast"], 4.5)

    def test_keyboard_focus_is_insufficient_for_obscured_versions(self):
        for style in ("footer{display:none} aside{opacity:0}", "footer{display:none} aside{opacity:.04}",
                      "footer{pointer-events:none}", "footer{left:auto;right:0;width:32px;pointer-events:none}", ""):
            with self.subTest(style=style):
                check = self.check_page(style)
                self.assertEqual(check.returncode, 1, check.stderr)
                self.assertIn("Running version text is not visible", check.stderr)

    def test_visible_version_must_accept_pointer_input(self):
        check = self.check_page("footer{background:transparent}")
        self.assertEqual(check.returncode, 1, check.stderr)
        self.assertIn("intercepts pointer events", check.stderr)
