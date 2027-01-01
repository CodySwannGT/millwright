"""Local RPC transport and diagnostics for installed acceptance."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import tempfile
import traceback
import unittest
from unittest.mock import patch

from helper import BIN, ROOT, Factory


class PublicReadContract(unittest.TestCase):
    """Run either implementation through the binary. Observe the shared storage format independently."""

    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.instance = self.f("record", kind="system", id="instance")["uuid"]

    def ticket(self):
        self.f("project.create", id="example")
        criterion = "Show the checkout total in euros"
        return self.f("ticket.submit", project="example", title="Checkout total in €",
                      acceptance=[criterion], scope=["app/**"], verification={criterion: ["product"]},
                      authorized=True)

    def ledger(self):
        uri = (self.f.home / "state.db").as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("begin")
            records = list(db.execute("select * from records order by kind, id"))
            events = list(db.execute("select * from events order by seq"))
            receipts = {key: (digest, reply) for key, digest, reply in db.execute(
                "select id, fingerprint, response from requests"
            )}
        return records, events, receipts

    @staticmethod
    def canonical(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)

    def read(self, op, *, request=None, target=None, reason="ok", cli=False, **args):
        records, events, receipts = self.ledger()
        if cli:
            self.assertIsNone(target)
            command = [BIN, op, json.dumps(args)]
            if request:
                command.extend(["--request", request])
            process = subprocess.run(command, text=True, capture_output=True, timeout=60,
                                     env=dict(os.environ, MW_HOME=str(self.f.home)))
            self.assertEqual(process.returncode, 0 if reason == "ok" else 1)
            reply = json.loads(process.stdout)
        else:
            query = dict(op=op, args=args)
            if request:
                query["request"] = request
            if target:
                query["target"] = target
            reply = self.f.rpc(query)

        self.assertEqual((reply["instance"], reply["target"], reply["reason"]), (self.instance, op, reason))
        self.assertIs(reply["ok"], reason == "ok")
        self.assertIs(type(reply["schema"]), int)
        self.assertEqual(reply["schema"], 1)
        self.assertIs(type(reply["revision"]), int)
        self.assertEqual(reply["evidence"], [])
        if request:
            self.assertEqual(reply["request"], request)
        else:
            self.assertRegex(reply["request"], r"^[0-9a-f]{32}$")
        key = "owner/owner/" + reply["request"]
        if reply["ok"]:
            result = reply["result"]
            self.assertIsNone(reply["next"])
            self.assertEqual(reply["revision"], result.get("rev", 0) if isinstance(result, dict) else 0)
            # Some implicit reads have durable receipts. Replays must leave the original bytes alone.
            if request or op in ("context", "platform.notes"):
                fingerprint = self.canonical([op, args, self.instance, "owner"])
                stored = hashlib.sha256(fingerprint.encode()).hexdigest(), self.canonical(reply)
                self.assertEqual(receipts.setdefault(key, stored), stored)
        else:
            self.assertNotIn("result", reply)
            self.assertEqual(reply["revision"], 0)
            self.assertTrue(reply["next"])
        self.assertEqual(self.ledger(), (records, events, receipts))
        return reply

    def test_status_replay_across_hold_and_interfaces(self):
        work = self.ticket()
        ticket = work["id"]
        first = self.read("status", ticket=ticket, request="snapshot", cli=True)
        self.assertEqual(first["result"], work)
        self.f("ticket.hold", ticket=ticket, hold=True, expected=work["rev"])
        self.assertEqual(self.read("status", ticket=ticket, request="snapshot"), first)
        self.read("status", request="snapshot", reason="request_conflict")
        self.read("explain", ticket=ticket, request="snapshot", reason="request_conflict")
        self.read("status", ticket=ticket, request="snapshot", target="different", reason="wrong_instance")
        fresh = self.read("status", ticket=ticket)["result"]
        self.assertIs(fresh["hold"], True)
        self.assertGreater(fresh["rev"], first["revision"])
        self.assertEqual(self.read("status", ticket=ticket, request="snapshot"), first)

    def test_queue_preview_and_context_do_not_reserve_a_worker(self):
        work = self.ticket()
        ticket = work["id"]
        queued, = self.read("status", cli=True)["result"]["queue"]
        self.assertEqual(queued["ticket"], ticket)
        self.assertIs(queued["eligible"], True)
        self.assertIsNone(queued["route"])
        preview = self.read("explain", ticket=ticket)["result"]
        self.assertEqual((preview["ticket"], preview["revision"]), (ticket, work["rev"]))
        self.assertEqual(preview["reasons"], [])
        self.assertIs(preview["eligible"], True)
        self.assertEqual(preview["route"]["profile"], "offline")
        self.assertEqual(preview["next"], "claim")
        self.assertIs(preview["worker_reserved"], False)
        normal = self.read("context", ticket=ticket, cli=True)["result"]
        self.assertEqual(normal["role"], "implementer")
        charter = (ROOT / "AGENTS.md").read_text().partition("\n## ")[0].strip()
        self.assertEqual(normal["agent_mandate"], charter)
        for key in ("id", "rev", "title", "acceptance", "scope"):
            self.assertEqual(normal["work"][key], work[key])
        options = dict(ticket=ticket, role="reviewer", request="review")
        review = self.read("context", **options)
        self.assertEqual(review["result"]["role"], "reviewer")
        self.assertEqual(review["result"]["agent_mandate"], charter)
        self.assertEqual(review["result"]["work"], normal["work"])
        self.f("ticket.hold", ticket=ticket, hold=True, expected=work["rev"])
        held = self.read("explain", ticket=ticket, cli=True)["result"]
        self.assertIs(held["eligible"], False)
        self.assertIn("held", held["reasons"])
        self.assertIsNone(held["route"])
        self.assertGreater(held["revision"], work["rev"])
        self.assertEqual(self.read("context", **options), review)
        self.assertEqual(self.read("context", ticket=ticket)["result"]["work"]["rev"], held["revision"])

    def test_read_errors_do_not_consume_request_ids(self):
        for op in ("status", "explain", "context"):
            with self.subTest(op=op):
                self.read(op, ticket="absent", request="unused", reason="missing")
        self.read("history", request="unused", tail=True, reason="invalid_tail", cli=True)
        self.read("history", request="unused", tail=1)

    def test_history_preserves_order_filters_and_saved_page(self):
        work = self.ticket()
        ticket = work["id"]
        before = self.read("history", tail=2, request="tail")
        self.f("ticket.hold", ticket=ticket, hold=True, expected=work["rev"])
        history = self.read("history", cli=True)["result"]
        stored = [
            dict(seq=seq, kind=kind, id=key, actor=actor, at=at, data=json.loads(data), prev=prev, hash=digest)
            for seq, kind, key, actor, at, data, prev, digest in self.ledger()[1]
        ]
        self.assertEqual(self.canonical(history), self.canonical(stored))
        seq = [row["seq"] for row in history]
        self.assertEqual(seq, sorted(set(seq)))
        self.assertGreater(len(history), 2)
        self.assertEqual(history[-1]["id"], ticket)
        self.assertIs(history[-1]["data"]["body"]["hold"], True)
        self.assertEqual(self.read("history", after=seq[-3], limit=1)["result"], history[-2:-1])
        self.assertEqual(self.read("history", tail=2)["result"], history[-2:])
        self.assertNotEqual(before["result"], history[-2:])
        self.assertEqual(self.read("history", tail=2, request="tail", cli=True), before)
        filtered = self.read("history", ticket=ticket)["result"]
        self.assertEqual(filtered, [row for row in history if row["id"] == ticket])
        self.read("history", tail=1, ticket=ticket, reason="invalid_tail")

    def test_record_snapshot_and_explicit_replay_have_different_lifetimes(self):
        work = self.ticket()
        args = dict(kind="ticket", id=work["id"])
        # A concurrent writer must neither block these owner reads nor expose its uncommitted edits.
        with contextlib.closing(sqlite3.connect(self.f.home / "state.db")) as db:
            db.execute("begin immediate")
            edit = db.execute("update records set data=? where kind='ticket' and id=?",
                              (self.canonical(dict(work, title="draft")), work["id"]))
            self.assertEqual(edit.rowcount, 1)
            self.assertEqual(self.read("record", cli=True, **args)["result"], work)
            self.assertEqual(self.read("list", kind="ticket", cli=True)["result"], [work])
            db.rollback()
        first = self.read("record", request="saved", **args)
        self.assertEqual(first["result"], work)
        self.f("ticket.hold", ticket=work["id"], hold=True, expected=work["rev"])
        self.read("record", request="saved", target="different", reason="wrong_instance", **args)
        self.assertEqual(self.read("record", request="saved", cli=True, **args), first)
        fresh = self.read("record", **args)
        self.assertIs(fresh["result"]["hold"], True)
        self.assertGreater(fresh["revision"], work["rev"])
        self.read("record", kind="ticket", id="other", request="saved", reason="request_conflict")
        self.read("record", kind="ticket", id="other", reason="missing")

    def test_list_preserves_creation_order_and_projects_named_like_probes(self):
        self.assertEqual(self.read("list", kind="project")["result"], [])
        first = self.f("project.create", id="zulu")
        saved = self.read("list", kind="project", request="projects")
        second = self.f("project.create", id="probe-0123456789")
        self.assertEqual(saved["result"], [first])
        self.assertEqual(self.read("list", kind="project", request="projects"), saved)
        self.assertEqual(self.read("list", kind="project", cli=True)["result"], [first, second])
        self.assertEqual(self.read("list", kind="project", workloads=True)["result"], [first, second])

    def test_evidence_checks_all_bytes_before_limiting_decoded_text(self):
        text = "a" * 99997 + "€😀"
        data = b"\xff" + text.encode() + b"!"
        digest = hashlib.sha256(data).hexdigest()
        artifact = self.f.home / "artifacts" / digest
        artifact.parent.mkdir(exist_ok=True)
        self.read("evidence", hash="invalid", reason="digest")
        self.read("evidence", hash=digest, reason="missing_artifact")
        artifact.write_bytes(data)
        saved = self.read("evidence", hash=digest, request="text", cli=True)
        self.assertEqual(saved["result"], dict(hash=digest, text="\ufffd" + text))
        artifact.write_bytes(data[:-1] + b"?")
        self.read("evidence", hash=digest, cli=True, reason="artifact_corrupt")
        self.assertEqual(self.read("evidence", hash=digest, request="text", cli=True), saved)

    def test_audit_checks_the_whole_journal_and_reports_its_latest_head(self):
        work = self.ticket()
        before = self.read("audit.verify", request="check")
        self.f("ticket.hold", ticket=work["id"], hold=True, expected=work["rev"])
        events = self.ledger()[1]
        current = self.read("audit.verify", cli=True)["result"]
        self.assertEqual(current, dict(count=len(events), head=events[-1][-1]))
        self.assertGreater(current["count"], before["result"]["count"])
        self.assertEqual(self.read("audit.verify", request="check"), before)
        # Corrupt one earlier entry in this disposable home, leaving the last event intact.
        with contextlib.closing(sqlite3.connect(self.f.home / "state.db")) as db:
            db.execute("update events set data='{}' where seq=?", (events[0][0],))
            db.commit()
        self.read("audit.verify", reason="audit_corrupt")

    def test_notes_describe_the_installed_binary(self):
        notes = self.read("platform.notes", cli=True)["result"]
        version = subprocess.check_output([BIN, "--version"], text=True, timeout=60,
                                          env=dict(os.environ, MW_HOME=str(self.f.home))).strip()
        self.assertEqual(notes["schema"], 1)
        self.assertEqual(notes, json.loads((ROOT / "docs/changelog.json").read_text()))
        self.assertEqual("millwright " + notes["history"][0]["version"], version)
        self.assertTrue(notes["history"][0]["changes"])
        self.assertEqual(self.read("platform.notes", request="notes")["result"], notes)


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
            ("executor_failed", "Browser replay crash SIGPRIVATEWORDS at launch", None),
            ("executor_failed", "Browser replay crash SIGSEGV at dark.selection", None),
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
        data = dict(ok=False, reason="executor_failed", message="Browser replay crash SIGSEGV at launch")
        proc = subprocess.CompletedProcess([], 1, json.dumps(data), self.private)
        _, row = self.exercise(proc, "failure=declined exit=1 reason=executor_failed stage=launch kind=crash SIGSEGV")
        self.assertEqual(row["probe"], dict(stage="launch", kind="crash SIGSEGV"))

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
