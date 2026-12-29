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


class CommissionDiagnostics(unittest.TestCase):
    instance = "a" * 32
    private = "PRIVATE-PRODUCT-OUTPUT"

    def setUp(self):
        self.client = Factory.__new__(Factory)
        self.client.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.client.test = self.id()
        self.trace = self.client.home / "trace"
        self.enterContext(patch.dict(os.environ, MW_TRACE=str(self.trace)))
        self.probe = dict(state="unavailable", reason="executor_unavailable", candidate="c" * 32, evidence=["f" * 64])
        probes = [dict(state="failed", reason="static_failure"), dict(state="failed", reason=None), self.probe]
        self.failure = dict(
            ok=False, instance=self.instance, reason="qualification_failed", message=json.dumps(probes)
        )
        self.proof = dict(
            self.probe, id=self.probe["candidate"], verifier=self.instance, passed=False,
            tests=[dict(rule="product", state="passed", log=self.private)], message="node TimeoutExpired"
        )
        self.read = dict(ok=True, reason="ok", instance=self.instance, target="record", result=self.proof)

    def exercise(self, observation, expected=None):
        self.trace.unlink(missing_ok=True)
        failed = subprocess.CompletedProcess([], 1, json.dumps(self.failure), "")
        if isinstance(observation, dict):
            observation = subprocess.CompletedProcess([], 0, json.dumps(observation), self.private)
        captured = io.StringIO()
        with (patch.object(subprocess, "run", side_effect=[failed, observation]) as invoke,
              contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured)):
            with self.assertRaises(AssertionError) as raised:
                self.client("commission")
        self.assertEqual(raised.exception.args, (("commission", self.failure),))
        notes = getattr(raised.exception, "__notes__", [])
        self.assertEqual([json.loads(note) for note in notes], [expected] if expected else [])
        self.assertEqual(invoke.call_count, 2)
        read = invoke.call_args.kwargs
        self.assertEqual(read["timeout"], 10)
        self.assertEqual(
            json.loads(read["input"]),
            dict(schema=1, op="record", target=self.instance, args=dict(kind="proof", id=self.probe["candidate"])),
        )
        self.assertEqual(json.loads(self.trace.read_text())["op"], "commission")
        self.assertNotIn(self.private, self.trace.read_text() + captured.getvalue() + str(notes))

    def test_only_the_observed_executor_and_product_result_are_reported(self):
        self.exercise(self.read, dict(commission_probe=3, executor="node", cause="TimeoutExpired", product="passed"))
        self.proof.update(tests=[], message="docker FileNotFoundError")
        self.exercise(
            self.read, dict(commission_probe=3, executor="docker", cause="FileNotFoundError", product="no_result")
        )

    def test_unrelated_or_unrecognized_evidence_is_ignored(self):
        for change in (dict(verifier="b" * 32), dict(candidate="c"), dict(evidence=[]), dict(state="passed"),
                       dict(passed=True), dict(reason="other"), dict(message="node TimeoutExpired " + self.private),
                       dict(tests=[dict(rule="product", state=self.private)])):
            self.exercise(dict(self.read, result=dict(self.proof, **change)))
        self.exercise(dict(self.read, instance="b" * 32))
        self.exercise(dict(self.read, ok=False))

    def test_lost_diagnostic_never_replaces_or_retries_commission(self):
        self.exercise(subprocess.TimeoutExpired("record", 10, output=self.private))
        self.exercise(subprocess.CompletedProcess([], 0, self.private, self.private))
        self.exercise(subprocess.CompletedProcess([], 1, json.dumps(self.read), self.private))

    def test_only_unexpected_executor_refusals_get_a_diagnostic(self):
        ok = subprocess.CompletedProcess([], 0, json.dumps(dict(ok=True, reason="ok", result={"qualified": True})), "")
        failed = subprocess.CompletedProcess([], 1, json.dumps(self.failure), "")
        other = subprocess.CompletedProcess([], 1, json.dumps(dict(self.failure, reason="wrong_instance")), "")
        with patch.object(subprocess, "run", side_effect=[ok, failed, other, failed]) as invoke:
            self.assertEqual(self.client("commission"), {"qualified": True})
            self.assertEqual(self.client.fail("commission"), "qualification_failed")
            with self.assertRaises(AssertionError):
                self.client("commission")
            with self.assertRaises(AssertionError):
                self.client("tick")
        self.assertEqual(invoke.call_count, 4)
