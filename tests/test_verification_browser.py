"""An installed channel is operator-selected, sandboxed and part of verification identity."""
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from helper import ROOT

sys.path.insert(0, str(ROOT / "engine"))
import delivery_checks as checks
from core import Error


class Browser(unittest.TestCase):
    def test_default_and_operator_selection(self):
        original = {"executable": "bundled", "playwright": "local"}
        expected = dict(original, ui=hashlib.sha256((checks.ROOT / "delivery_ui.js").read_bytes()).hexdigest())
        external = {"channel": "chrome", "executable": "/opt/google/chrome/chrome", "sha256": "a" * 64}
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(checks.sys, "platform", "linux"), \
                mock.patch.object(checks, "playwright_identity", return_value=original), \
                mock.patch.object(checks, "system_chrome", return_value=external) as available:
            self.assertEqual(checks.browser_identity(), expected)
            available.assert_not_called()
            os.environ["MW_CHECK_CHROME_SHA256"] = external["sha256"]
            self.assertEqual(checks.browser_identity(), {**expected, **external})
            available.assert_called_once_with(external["sha256"])
            del os.environ["MW_CHECK_CHROME_SHA256"]
            self.assertEqual(checks.browser_identity(), expected)
            self.assertNotIn("channel", original)

    def test_browser_evidence_uses_the_current_ui_driver(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(checks, "ROOT", Path(folder)), \
                mock.patch.object(checks, "playwright_identity", return_value={"node": "same"}), \
                mock.patch.dict(os.environ, {}, clear=True):
            driver = Path(folder, "delivery_ui.js")
            driver.write_bytes(b"first")
            first = checks.browser_identity()
            driver.write_bytes(b"other")
            second = checks.browser_identity()
            self.assertEqual(first["ui"], hashlib.sha256(b"first").hexdigest())
            self.assertEqual(second["ui"], hashlib.sha256(b"other").hexdigest())

    def test_paths_and_unknown_channels_are_rejected(self):
        for host, value in (("linux", "/opt/google/chrome/chrome"), ("darwin", "a" * 64), ("linux", "auto"),
                            ("linux", ""), ("linux", "a" * 63), ("linux", "F" * 64)):
            with self.subTest(host=host, value=value), mock.patch.object(checks.sys, "platform", host), \
                    mock.patch.dict(os.environ, MW_CHECK_CHROME_SHA256=value):
                with self.assertRaisesRegex(Error, "unsupported_check_browser"):
                    checks.browser_identity()

    def test_changed_bytes_invalidate_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "selected"
            path.write_bytes(b"one")
            def key():
                stat = path.stat()
                return path, stat.st_dev, stat.st_ino, stat.st_ctime_ns
            a = key()
            self.assertEqual(checks.chrome_digest(*a), hashlib.sha256(b"one").hexdigest())
            replacement = path.with_suffix(".next")
            replacement.write_bytes(b"two")
            os.replace(replacement, path)
            self.assertEqual(checks.chrome_digest(*key()), hashlib.sha256(b"two").hexdigest())
            with self.assertRaisesRegex(Error, "changed_check_browser"):
                checks.chrome_digest(*a)

    def test_same_tick_in_place_write_requires_current_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "chrome"
            path.write_bytes(b"first")
            observed = path.stat()
            key = (path, observed.st_dev, observed.st_ino, observed.st_ctime_ns)
            # Model a filesystem that reports one inode change time for both writes.
            with mock.patch.object(checks.os, "fstat", return_value=observed):
                self.assertEqual(checks.chrome_digest(*key), hashlib.sha256(b"first").hexdigest())
                path.write_bytes(b"other")
                self.assertEqual(checks.chrome_digest(*key), hashlib.sha256(b"other").hexdigest())

    def test_missing_or_unpinned_install_cannot_fall_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            program = Path(tmp).resolve(strict=True) / "chrome"
            expected = hashlib.sha256(b"owned").hexdigest()
            with mock.patch.object(checks, "Path", return_value=program):
                with self.assertRaisesRegex(Error, "missing_check_browser"):
                    checks.system_chrome(expected)
                program.write_bytes(b"wrong")
                program.chmod(0o755)
                with self.assertRaisesRegex(Error, "changed_check_browser"):
                    checks.system_chrome(expected)
                program.write_bytes(b"owned")
                self.assertEqual(checks.system_chrome(expected)["sha256"], expected)
                other = program.with_suffix(".old")
                program.rename(other)
                program.symlink_to(other)
                with self.assertRaisesRegex(Error, "untrusted_check_browser"):
                    checks.system_chrome(expected)

    def test_only_the_protected_channel_reaches_the_driver(self):
        content = dict(status=200, content=base64.b64encode(b"demo").decode())
        for channel in ("", "chrome"):
            with mock.patch.object(checks, "browser_identity", return_value={"channel": channel}), \
                    mock.patch.object(checks, "response", return_value=content), \
                    mock.patch.object(checks, "private_docker", return_value="unix:///unused"), \
                    mock.patch.object(checks, "cmd", return_value=(0, "{}")) as run:
                checks.browser("dummy", [], {"channel": "user-choice"}, checks.digest(b"demo"), "basic")
                payload = json.loads(run.call_args.kwargs["stdin"])
                self.assertEqual(payload["channel"], channel)
                self.assertNotIn("MW_HOME", run.call_args.kwargs["env"])

    def test_installed_browser_matches_the_controller_choice(self):
        choice = os.environ.get("MW_CHECK_CHROME_SHA256", "")
        actual = checks.browser_identity()
        if not choice:
            self.assertNotIn("channel", actual)
            self.assertIn("chromium", [r["name"] for r in actual["revisions"]])
            return
        self.assertEqual(actual["sha256"], choice)
        self.assertEqual(actual["channel"], "chrome")
        self.assertEqual(actual["executable"], "/opt/google/chrome/chrome")
        with open(actual["executable"], "rb") as executable:
            self.assertEqual(actual["sha256"], hashlib.file_digest(executable, "sha256").hexdigest())

    def test_check_rejects_a_different_browser_after_render(self):
        content = dict(status=200, content=base64.b64encode(b"demo").decode())
        with mock.patch.object(checks, "browser_identity", side_effect=[{"sha256": "old"}, {"sha256": "new"}]), \
                mock.patch.object(checks, "response", return_value=content), \
                mock.patch.object(checks, "private_docker", return_value="unix:///unused"), \
                mock.patch.object(checks, "cmd", return_value=(0, "{}")):
            with self.assertRaisesRegex(Error, "changed_check_browser"):
                checks.browser("dummy", [], {}, checks.digest(b"demo"), "basic")
