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
