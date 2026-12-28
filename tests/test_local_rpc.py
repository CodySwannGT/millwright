"""Local RPC transport and diagnostics for installed acceptance."""
import contextlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import traceback
import unittest
from unittest.mock import patch

from helper import BIN, Factory


class LongHome(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = directory / ("private-" * 17)
        self.home.mkdir(mode=0o700)

    def rpc(self):
        result = subprocess.run([BIN, "rpc"], env=dict(os.environ, MW_HOME=str(self.home)),
                                input=json.dumps(dict(schema=1, op="setup", args={})), text=True,
                                capture_output=True, timeout=30)
        return json.loads(result.stdout)

    def test_private_setup(self):
        self.assertTrue(self.rpc()["ok"])
        self.assertTrue((self.home / "state.db").is_file())

    def test_broken_symlink_is_not_a_local_fallback(self):
        (self.home / "mw.sock").symlink_to("absent")
        self.assertEqual(self.rpc()["reason"], "transport")
        self.assertFalse((self.home / "state.db").exists())

    def test_regular_file_is_preserved(self):
        reserved = self.home / "mw.sock"
        reserved.write_bytes(b"occupied")
        self.assertEqual(self.rpc()["reason"], "transport")
        self.assertEqual(reserved.read_bytes(), b"occupied")
        self.assertFalse((self.home / "state.db").exists())

    def test_live_socket_via_a_short_alias_keeps_authority(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as short:
            alias = Path(short) / "home"
            alias.symlink_to(self.home, target_is_directory=True)
            with socket.socket(socket.AF_UNIX) as service:
                service.bind(str(alias / "mw.sock"))
                service.listen()
                self.assertTrue((self.home / "mw.sock").is_socket())
                self.assertEqual(self.rpc()["reason"], "transport")
                self.assertFalse((self.home / "state.db").exists())


class ReportDiagnostics(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "trace"
        self.enterContext(patch.dict(os.environ, MW_TRACE=str(self.path)))
        self.client = Factory.__new__(Factory)
        self.client.home = Path(directory)
        self.client.test = self.id()
        self.private = "SENSITIVE-REPLAY-DATA"

    def reply(self, status, **body):
        return subprocess.CompletedProcess([], status, json.dumps(dict(body, message=self.private)), self.private)

    def exercise(self, reply, failure=None, *, decline=False):
        self.path.unlink(missing_ok=True)
        capture = io.StringIO()
        with (
            patch.object(subprocess, "run", side_effect=[reply]) as invoke,
            contextlib.redirect_stdout(capture), contextlib.redirect_stderr(capture),
        ):
            request = self.client.fail if decline else self.client
            try:
                result = request("learning.report", expected=self.private)
            except AssertionError as exc:
                if not failure:
                    raise
                self.assertEqual(str(exc), "learning.report " + failure)
                self.assertNotIn(self.private, traceback.format_exc())
                result = None
            else:
                self.assertIsNone(failure)
        invoke.assert_called_once()
        self.assertEqual(invoke.call_args.args, ([BIN, "rpc"],))
        self.assertEqual(invoke.call_args.kwargs["timeout"], 420)
        self.assertEqual(json.loads(invoke.call_args.kwargs["input"])["args"], {"expected": self.private})
        self.assertEqual(capture.getvalue(), "")
        text = self.path.read_text()
        self.assertNotIn(self.private, text)
        record = json.loads(text)
        self.assertEqual(record["op"], "learning.report")
        expected = "failure={failure} exit={exit} reason={reason}".format(**record)
        if "probe" in record:
            expected += " stage={stage} kind={kind}".format(**record["probe"])
        if failure:
            self.assertEqual(expected, failure)
        else:
            self.assertIsNone(record["failure"])
        return result, record

    def test_interrupted_client_never_retries_or_prints_output(self):
        timeout = subprocess.TimeoutExpired(self.private, 420, output=self.private, stderr=self.private)
        self.exercise(timeout, "failure=timeout exit=None reason=timeout")
        self.exercise(OSError(self.private), "failure=process exit=None reason=process")
        for code, label in ((0, 0), (-9, -9), (123456, "other")):
            invalid = subprocess.CompletedProcess([], code, self.private, self.private)
            self.exercise(invalid, f"failure=decode exit={label} reason=decode")

    def test_missing_reply_and_missing_state_are_distinct(self):
        self.exercise(self.reply(0, ok=1, reason="ok"), "failure=envelope exit=0 reason=envelope")
        for value in (None, {}, {"state": False}, {"state": ""}):
            self.exercise(self.reply(0, ok=True, reason="ok", result=value),
                          "failure=missing_state exit=0 reason=missing_state")

    def test_refusals_do_not_expose_the_response(self):
        self.exercise(self.reply(2, ok=False, reason="transport"), "failure=declined exit=2 reason=transport")
        self.exercise(self.reply(1, ok=False, reason=self.private), "failure=declined exit=1 reason=other")
        self.exercise(self.reply(0, ok=False, reason="internal"), "failure=exit_mismatch exit=0 reason=internal")
        reason, record = self.exercise(self.reply(1, ok=False, reason="wrong_audience"), decline=True)
        self.assertEqual(reason, "wrong_audience")
        self.assertFalse(record["ok"])
        self.assertIsNone(record["result"])

    def test_only_exact_probe_failures_are_labeled(self):
        label = "Browser replay timeout at dark.selection"
        for reason, message, stage in (
            ("executor_failed", label, "dark.selection"),
            ("executor_unavailable", "node TimeoutExpired", "node"),
            ("executor_failed", label + "\n" + self.private, None),
            ("executor_failed", {"label": label}, None),
            ("executor_failed", "Browser replay timeout at " + self.private, None),
            ("executor_unavailable", label, None),
            ("executor_failed", "node TimeoutExpired", None),
            ("internal", label, None),
        ):
            with self.subTest(reason=reason, stage=stage):
                data = dict(ok=False, reason=reason, message=message, detail=self.private)
                proc = subprocess.CompletedProcess([], 1, json.dumps(data), self.private)
                detail = f" stage={stage} kind=timeout" if stage else ""
                _, row = self.exercise(proc, f"failure=declined exit=1 reason={reason}{detail}")
                if stage:
                    self.assertEqual(row["probe"], dict(stage=stage, kind="timeout"))
                else:
                    self.assertNotIn("probe", row)

    def test_returned_state_and_comparisons_remain_available_to_the_test(self):
        for state, label in (("superseded_intent", "superseded_intent"), (self.private, "other")):
            result = dict(state=state, original={"render": self.private})
            reply = self.reply(0, ok=True, reason="ok", result=result, instance=self.private, request=self.private)
            actual, record = self.exercise(reply)
            self.assertEqual(actual, result)
            self.assertEqual(record["result"], {"state": label})
            self.exercise(reply, "failure=unexpected_success exit=0 reason=ok", decline=True)
