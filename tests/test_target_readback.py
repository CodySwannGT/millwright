"""Fresh observations of the local product behind the release gateway."""

import base64
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
try:
    import core
    import delivery_checks as checks
finally:
    sys.path.pop(0)


class TargetReadback(unittest.TestCase):
    def setUp(self):
        self.target = {
            "Id": "instance", "Config": {"Labels": {"millwright": "release"}},
            "State": {"Running": True}, "HostConfig": {"NetworkMode": "none"},
        }
        self.reply = {"status": 200, "script": {"status": 200, "content": base64.b64encode(b"script").decode()}}
        self.code = 0
        self.calls = []

    def command(self, *args, **kwargs):
        if args[1] == "inspect":
            self.assertEqual(args, ("docker", "inspect", "--type=container", "site"))
            self.calls.append("inspect")
            return 0, json.dumps([self.target])
        self.assertEqual(args[:5], ("docker", "exec", self.target["Id"], "/usr/local/bin/python3", "-ISc"))
        self.assertEqual(args[6:], ("archive", "script"))
        self.calls.append("probe")
        return self.code, json.dumps(self.reply)

    def observe(self):
        with patch.object(checks, "cmd", self.command):
            return checks.readback("site", "release", "archive", script=core.digest(b"script"))

    def test_each_request_checks_the_inspected_instance_once(self):
        self.assertEqual(self.observe(), "instance")
        self.target["Id"] = "replacement"
        self.assertEqual(self.observe(), "replacement")
        self.target["State"]["Running"] = False
        with self.assertRaisesRegex(core.Error, "target_mismatch"):
            self.observe()
        self.assertEqual(self.calls, ["inspect", "probe", "inspect", "probe", "inspect"])

    def test_bad_files_or_http_replies_cannot_confirm_a_target(self):
        self.assertEqual(self.observe(), "instance")
        self.code = 1
        with self.assertRaisesRegex(core.Error, "target_mismatch"):
            self.observe()
        self.code = 0
        self.reply["status"] = 503
        with self.assertRaisesRegex(core.Error, "unhealthy_target"):
            self.observe()
        self.reply["status"] = 200
        self.reply["script"]["status"] = 404
        with self.assertRaisesRegex(core.Error, "serving_version"):
            self.observe()
        self.reply["script"] = {"status": 200, "content": base64.b64encode(b"stale").decode()}
        with self.assertRaisesRegex(core.Error, "serving_version"):
            self.observe()
