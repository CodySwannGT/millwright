"""Exercise the installed operator CLI without an existing controller."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from helper import BIN


class GuidedSetup(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.base / "factory"

    def cli(self, *arguments, answers="", success=True):
        proc = subprocess.run(
            [BIN, *arguments], input=answers, text=True, capture_output=True, timeout=30,
            env=dict(os.environ, MW_HOME=str(self.home)),
        )
        reply = json.loads(proc.stdout)
        self.assertEqual(proc.returncode == 0, success, reply.get("reason"))
        self.assertIs(reply["ok"], success)
        return reply["result"] if success else reply["reason"]

    def test_disconnect_keeps_the_initial_configuration_available(self):
        for n, answers in enumerate(("", "flo", "floor\n", "floor\n1")):
            with self.subTest(answers=answers):
                self.home = self.base / str(n)
                reason = self.cli("setup", "--guided", answers=answers, success=False)
                self.assertEqual(reason, "incomplete_setup")
                self.assertFalse(self.home.exists())
                options = dict(label="floor", slots=2)
                path = self.base / "setup.json"
                path.write_text(json.dumps(options))
                configured = self.cli("setup", "--config", str(path))
                self.assertEqual(configured["initial"], options)
                audit = self.cli("audit.verify")
                self.assertEqual(self.cli("setup", "--guided", answers="floor\n2\n"), configured)
                self.assertEqual(self.cli("audit.verify"), audit)

    def test_blank_answers_are_explicit_defaults(self):
        first = self.cli("setup", "--guided", answers="\n\n")
        self.assertEqual(first["initial"], dict(label="private", slots=1))
        self.assertEqual(self.cli("setup", "--guided", answers="\r\n\r\n"), first)
        self.assertEqual(self.cli("setup", "--guided", answers="floor\n3\n", success=False),
                         "already_configured")
        self.assertEqual(self.cli("setup"), first)

    def test_incomplete_answers_do_not_contact_the_remote_controller(self):
        # A completed form would need the operator's SSH alias. No remote command can run here.
        result = subprocess.run(
            [BIN, "--host", "unconfigured", "setup", "--guided"], input="remote\n",
            text=True, capture_output=True, timeout=10,
            env=dict(os.environ, MW_HOME=str(self.home), PATH=str(self.base)),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)["reason"], "incomplete_setup")
        self.assertFalse(self.home.exists())
