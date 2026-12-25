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
        external = {"channel": "chrome", "executable": "/opt/google/chrome/chrome", "sha256": "a" * 64}
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(checks.sys, "platform", "linux"), \
                mock.patch.object(checks, "playwright_identity", return_value=original), \
                mock.patch.object(checks, "system_chrome", return_value=external) as available:
            self.assertEqual(checks.browser_identity(), original)
            available.assert_not_called()
            os.environ["MW_CHECK_BROWSER"] = "chrome"
            self.assertEqual(checks.browser_identity(), {**original, **external})
            available.assert_called_once()
            del os.environ["MW_CHECK_BROWSER"]
            self.assertEqual(checks.browser_identity(), original)
            self.assertNotIn("channel", original)

    def test_paths_and_unknown_channels_are_rejected(self):
        for host, value in (("linux", "/opt/google/chrome/chrome"), ("darwin", "chrome"), ("linux", "auto")):
            with self.subTest(host=host, value=value), mock.patch.object(checks.sys, "platform", host), \
                    mock.patch.dict(os.environ, MW_CHECK_BROWSER=value):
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

    def test_missing_or_writable_install_cannot_fall_back(self):
        path = mock.MagicMock()
        with mock.patch.object(checks, "Path", return_value=path):
            path.resolve.side_effect = FileNotFoundError()
            with self.assertRaisesRegex(Error, "missing_check_browser"):
                checks.system_chrome()
            path.resolve.side_effect = None
            path.resolve.return_value = path
            path.is_file.return_value = True
            path.parents = [mock.Mock()]
            path.stat.return_value = os.stat_result((0o100755, 0, 0, 1, 0, 0, 0, 0, 0, 0))
            with mock.patch.object(checks.os, "access", return_value=True):
                for uid, mode in ((0, 0o40775), (1001, 0o40755)):
                    path.parents[0].stat.return_value = os.stat_result((mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))
                    with self.assertRaisesRegex(Error, "untrusted_check_browser"):
                        checks.system_chrome()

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
        choice = os.environ.get("MW_CHECK_BROWSER", "")
        actual = checks.browser_identity()
        if not choice:
            self.assertNotIn("channel", actual)
            self.assertIn("chromium", [r["name"] for r in actual["revisions"]])
            return
        self.assertEqual(choice, "chrome")
        self.assertEqual(actual["channel"], choice)
        self.assertEqual(actual["executable"], "/opt/google/chrome/chrome")
        with open(actual["executable"], "rb") as executable:
            self.assertEqual(actual["sha256"], hashlib.file_digest(executable, "sha256").hexdigest())
