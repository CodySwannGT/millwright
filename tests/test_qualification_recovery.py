"""Exercise expiration through the transactional store without a two-minute clock wait."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helper import ROOT

sys.path.insert(0, str(ROOT / "engine"))
from core import Context, Error, digest, now
import economy
import economy_exchange as exchange
sys.path.pop(0)


def setUpModule():
    # Keep lazy engine imports scoped to this module's tests.
    directory = str(ROOT / "engine")
    sys.path.insert(0, directory)
    unittest.addModuleCleanup(sys.path.remove, directory)


class QualificationRecovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        c = self.c = Context(Path(tmp.name) / "instance", "local", init=True)
        self.addCleanup(c._writer_lock.close)
        self.addCleanup(c.db.close)
        self.ticket = dict(project="lab", state="submitted", scope=["app/**"], profiles=["a","b"], acceptance=["all"])
        c.put("ticket", "t", self.ticket)
        self.args = dict(envelope={"data": {}}, baseline="a", candidate="b", cases=[1], ticket="t")
        self.token = digest([self.args["envelope"], digest([economy._class(self.ticket), "implementation"])])
        c.put("suite", "s", dict(kind="route", batch="batch", until=now()+120, state="running", expires=now()+90, casebook=digest([1]),
                                 baseline="a", candidate="b", due=now()+90))
        c.put("qualification", self.token, dict(state="running", suite="s", ticket="t"))
        # Only the signature check is stubbed. Real distribution and trust are
        # exercised through the installed binary in ProtectedTrials.test_distribution.
        pin = patch.object(exchange, "verify", return_value={"rev": 1})
        self.pin = pin.start()
        self.addCleanup(pin.stop)

    def test_replay_fences_expired_lease(self):
        c = self.c
        live = exchange.qualify(c, self.args)
        self.assertEqual(live["state"], "running")
        with patch("time.time", return_value=now()+100):
            stopped = exchange.qualify(c, self.args)
        self.assertEqual(stopped["state"], "interrupted")
        self.assertEqual(c.need("suite","s")["state"], "interrupted")
        self.assertEqual(exchange.qualify(c, self.args), stopped)
        self.assertEqual(c.all("choice"), [])
        self.assertEqual(c.all("attempt"), [])
        with self.assertRaises(Error):
            c.put("qualification", self.token, dict(live, state="accepted"), live["rev"])

    def test_scheduler_and_explicit_retry(self):
        c = self.c
        # Also repair legacy records whose suite was already swept before upgrade.
        c.put("suite", "s", dict(c.need("suite","s"), state="interrupted"))
        c.call("learning.scan", {})
        old = c.need("qualification", self.token)
        self.assertEqual(old["state"], "interrupted")
        for retry, cases, reason in [("other", [1], "stale_retry"), ("s", [2], "changed_retry")]:
            with self.assertRaises(Error) as exc:
                exchange.qualify(c, dict(self.args, retry_suite=retry, cases=cases))
            self.assertEqual(exc.exception.code, reason)
        self.pin.return_value = {"rev": 3}
        with self.assertRaises(Error) as exc:
            exchange.qualify(c, dict(self.args, retry_suite="s"))
        self.assertEqual(exc.exception.code, "publisher_changed")
        self.assertEqual(c.need("qualification", self.token), old)
        self.assertEqual(c.all("choice"), [])

    def test_missing_comparison_does_not_block_recovery(self):
        self.c.delete("suite", "s")
        self.c.call("recover", {})
        result = self.c.need("qualification", self.token)
        self.assertEqual((result["state"], result["reason"]), ("unavailable", "missing_trial"))
        self.assertEqual(self.c.all("choice"), [])

    def test_lost_retry_is_terminal(self):
        c = self.c
        prior = c.need("qualification", self.token)
        c.put("qualification", self.token, dict(prior, retry_suite="initial"))
        with patch("time.time", return_value=now()+100):
            final = exchange.qualify(c, dict(self.args, retry_suite="initial"))
        self.assertEqual((final["state"], final["retry_remaining"]), ("interrupted", 0))
        with self.assertRaises(Error) as exc:
            exchange.qualify(c, dict(self.args, retry_suite="s"))
        self.assertEqual(exc.exception.code, "retry_exhausted")
        self.assertEqual(c.all("choice"), [])


class QualificationRace(unittest.TestCase):
    """Interleave a second writer while the real evaluator releases its lock."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "factory"
        self.c = c = self.connection("original", True)
        c.call("project.create", dict(id="lab"))
        stamp = now()
        for alias in ("a", "b"):
            c.call("profile.put", dict(id=alias, provider="external", model=alias,
                image=exchange.economy_trials.checks.PYTHON, authorized=True,
                expires=stamp+3600, argv=["python3", "-V"]))
        ticket = c.call("ticket.submit", dict(project="lab", title="Find a route",
            profiles=["a", "b"], scope=["app/**"], acceptance=["all stops"], authorized=False))
        self.args = dict(ticket=ticket["id"], baseline="a", candidate="b",
            cases=[dict(input=[[0,0],[i,2],[1,1]]) for i in range(2,6)],
            envelope=dict(data=dict(issued=stamp, expires=stamp+1800,
                baseline=exchange.fingerprint(c, "a"), candidate=exchange.fingerprint(c, "b"))))
        c.put("publisher", "pub", dict(enabled=True))
        self.entered = False
        self.clock = self.enterContext(patch("time.time", return_value=stamp))
        self.enterContext(patch.object(exchange, "verify", lambda ctx, _: ctx.need("publisher", "pub")))
        self.execute = self.enterContext(patch.object(exchange.economy_trials, "execute", side_effect=self.child))

    def connection(self, request, init=False):
        c = Context(self.home, request, init=init)
        self.addCleanup(c._writer_lock.close)
        self.addCleanup(c.db.close)
        return c

    def child(self, profile, case, *_, **__):
        if not self.entered:
            self.entered = True
            peer = self.connection("peer")
            self.original = peer.all("suite")[0]
            try:
                self.interleave(peer)
            finally:
                peer.unlock()
        return dict(accepted=True, guardrails=True, regression=False, inputs=digest(case["input"]),
                    budget=10, attempts=[8 if profile["id"] == "a" else 2])

    def expire(self, peer):
        self.clock.return_value = self.original["expires"]
        peer.call("recover", {})

    def test_recovery_before_late_reply(self):
        self.interleave = self.expire
        result = self.c.call("learning.qualify", self.args)
        self.assertEqual(result["state"], "interrupted")
        self.assertEqual(self.c.need("suite", self.original["id"])["state"], "interrupted")
        self.assertEqual(self.c.all("choice"), [])
        self.assertEqual(self.c.all("reservation")[0]["status"], "settled")
        self.assertEqual(self.execute.call_count, 1)

    def test_replacement_before_late_reply(self):
        def replace(peer):
            self.expire(peer)
            self.replacement = peer.call("learning.qualify", dict(self.args, retry_suite=self.original["id"]))
        self.interleave = replace
        result = self.c.call("learning.qualify", self.args)
        self.assertEqual(result, self.replacement)
        self.assertEqual(result["state"], "accepted")
        self.assertEqual(self.c.need("suite", self.original["id"])["state"], "interrupted")
        self.assertEqual([x["evaluation"] for x in self.c.all("choice")], [result["evaluation"]])
        self.assertEqual([x["status"] for x in self.c.all("reservation")], ["settled", "settled"])
        self.assertFalse(self.c.need("ticket", self.args["ticket"])["authorized"])
        self.assertEqual(self.c.call("learning.qualify", self.args), result)
        self.assertEqual(self.execute.call_count, 17)

    def test_revoke_and_reenable_during_trial(self):
        def revoke(peer):
            peer.put("publisher", "pub", dict(enabled=False), 1)
            peer.put("publisher", "pub", dict(enabled=True), 2)
        self.interleave = revoke
        result = self.c.call("learning.qualify", self.args)
        self.assertEqual(result["state"], "superseded")
        self.assertEqual(self.c.all("choice"), [])
        self.assertEqual(self.execute.call_count, 1)

    def test_late_reply_before_scheduler(self):
        def delay(peer):
            self.clock.return_value = self.original["expires"]
        self.interleave = delay
        result = self.c.call("learning.qualify", self.args)
        self.assertEqual((result["state"], result["retry_remaining"]), ("interrupted", 1))
        self.assertIn(["qualification_interrupted", result["id"]], self.c.call("health", {})["alerts"])
        old = self.c.need("suite", result["suite"])
        with self.assertRaisesRegex(Error, "qualification_suite"):
            self.c.call("learning.register", dict(id=old["id"], expected=old["rev"], kind="route",
                ticket=self.args["ticket"], metric="distance", until=old["until"],
                baseline="a", candidate="b", cases=self.args["cases"]))
        self.assertEqual(self.c.need("suite", old["id"]), old)
        self.assertEqual(self.c.all("choice"), [])
        self.assertEqual(self.c.call("learning.qualify", self.args), result)
        self.assertEqual(self.execute.call_count, 1)

    def test_dead_caller_without_scheduler(self):
        # The comparison committed its reservation before losing the client.
        # No scheduler or unrelated recovery request should be needed to free that slot.
        self.execute.side_effect = SystemExit
        with self.assertRaises(SystemExit):
            self.c.call("learning.qualify", self.args)
        self.c.db.rollback()
        self.c.lock()
        first = self.c.all("suite")[0]
        self.clock.return_value = first["expires"] + 3
        result = self.c.call("learning.qualify", self.args)
        self.assertEqual(result["state"], "interrupted")
        old = self.c.all("reservation")[0]
        self.assertEqual(old["status"], "settled")
        self.assertEqual(old["debit"]["experiments"], 1)
        self.assertGreaterEqual(old["debit"]["seconds"], first["expires"] - old["at"])
        self.assertEqual(self.c.all("evaluation"), [])
        self.assertEqual(self.c.all("choice"), [])
        self.entered = True
        self.execute.side_effect = self.child
        retry = dict(self.args, retry_suite=first["id"])
        fresh = self.c.call("learning.qualify", retry)
        self.assertEqual(fresh["state"], "accepted")
        self.assertEqual(self.c.call("learning.qualify", retry), fresh)
        self.assertEqual(self.c.need("reservation", old["id"]), old)
        self.c.call("ticket.revise", dict(ticket=self.args["ticket"], expected=1, changes=dict(risk="changed")))
        with self.assertRaisesRegex(Error, "changed_work_class"):
            self.c.call("learning.qualify", self.args)
        self.assertEqual(len(self.c.all("reservation")), 2)
        self.assertEqual(self.execute.call_count, 17)

    def test_recovery_during_pause_and_lost_retry(self):
        self.execute.side_effect = SystemExit
        args = self.args
        for remaining in (1, 0):
            with self.assertRaises(SystemExit):
                self.c.call("learning.qualify", args)
            self.c.db.rollback()
            self.c.lock()
            live = self.c.all("qualification")[0]
            suite = self.c.need("suite", live["suite"])
            self.clock.return_value = suite["expires"]
            self.c.call("pause", dict(expected=self.c.need("system", "instance")["rev"]))
            self.c.call("tick", {})
            stopped = self.c.need("qualification", live["id"])
            self.assertEqual((stopped["state"], stopped["retry_remaining"]), ("interrupted", remaining))
            self.assertTrue(self.c.need("system", "instance")["paused"])
            self.assertEqual(self.c.call("learning.qualify", args), stopped)
            self.c.call("resume", dict(expected=self.c.need("system", "instance")["rev"]))
            args = dict(self.args, retry_suite=suite["id"])
        with self.assertRaisesRegex(Error, "retry_exhausted"):
            self.c.call("learning.qualify", args)
        self.assertEqual(self.c.all("choice"), [])
        self.assertEqual(self.c.all("evaluation"), [])
        self.assertEqual([r["status"] for r in self.c.all("reservation")], ["settled", "settled"])
        alert = ["qualification_interrupted", live["id"]]
        self.assertIn(alert, self.c.call("health", {})["alerts"])
        self.clock.return_value = suite["until"]
        self.assertNotIn(alert, self.c.call("health", {})["alerts"])
        self.assertEqual(self.execute.call_count, 2)

    def intervention(self):
        import metrics

        c = self.c
        metrics.advance(c)
        c.commit()
        ref = next(x["ref"] for x in c.call("improvement.next", dict(project="lab"))["signals"]
                   if x["metric"] == "ticket.created")
        args = dict(project="lab", ticket=self.args["ticket"], metric="ticket.created", ref=ref,
                    hypothesis="Sort the stops", baseline="a", candidate="b", score="distance",
                    grant=dict(until=now()+1800, automatic=True, pilot=False, seconds=180),
                    cases=self.args["cases"])
        preview = c.call("improvement.plan", args)
        plan = c.call("improvement.plan", dict(args, approve=preview["digest"]))
        return dict(id=plan["id"], expected=plan["rev"])

    def test_pending_slice_after_restart(self):
        c = self.c
        request = self.intervention()
        self.entered = True
        first = c.call("improvement.run", request)
        self.assertEqual(first["completed"], 1)
        request["expected"] = first["rev"]
        self.execute.side_effect = SystemExit
        with self.assertRaises(SystemExit):
            c.call("improvement.run", request)
        c.db.rollback()
        c.lock()
        live = c.need("suite", request["id"])
        self.clock.return_value = live["expires"] + 1
        c.call("pause", {})
        c.call("tick", {})
        stopped = c.need("improvement", request["id"])
        self.assertEqual(stopped["state"], "unavailable")
        self.assertEqual(stopped["reason"], "unconfirmed_attempt")
        self.assertEqual(len(stopped["batches"]), 1)
        self.assertEqual(c.need("suite", request["id"])["state"], "interrupted")
        c.call("learning.scan", {})
        self.assertEqual(c.need("improvement", request["id"]), stopped)
        self.assertEqual([r["status"] for r in c.all("reservation")], ["settled", "settled"])
        with self.assertRaisesRegex(Error, "closed"):
            c.call("improvement.run", dict(request, expected=stopped["rev"]))
        self.assertEqual(len(c.all("evaluation")), 1)
        self.assertEqual(self.execute.call_count, 5)
        self.assertEqual(c.all("choice"), [])

    def test_scan_before_late_slice(self):
        def scan(peer):
            self.clock.return_value = self.original["expires"]
            peer.call("learning.scan", {})
            self.stopped = peer.need("improvement", self.original["id"])
        self.interleave = scan
        result = self.c.call("improvement.run", self.intervention())
        self.assertEqual(result["reason"], "unconfirmed_attempt")
        self.assertEqual(self.c.need("improvement", result["id"]), self.stopped)
        self.assertEqual(self.c.need("suite", result["id"])["state"], "interrupted")
        self.assertEqual(result["completed"], 0)
        self.assertEqual(self.execute.call_count, 1)
        self.assertEqual(self.c.all("reservation")[0]["status"], "settled")
        self.assertEqual(self.c.all("choice"), [])

    def test_unavailable_executor_explains_partial_comparison(self):
        import subprocess

        # One complete pair and one unpaired result. Never grade the unpaired observation.
        for detail, cause in (("timeout", subprocess.TimeoutExpired(["private"], 5)),
                              ("os_error", OSError("private"))):
            with self.subTest(detail=detail):
                def stop(profile, case, *_, **__):
                    if self.execute.call_count == 4:
                        raise Error("executor_unavailable", "private") from cause
                    return dict(accepted=True, guardrails=True, regression=False, inputs=digest(case["input"]),
                                budget=10, attempts=[2])
                self.execute.reset_mock()
                self.execute.side_effect = stop
                c = self.c
                c.call("learning.register", dict(id=detail, kind="route", ticket=self.args["ticket"],
                       metric="distance", baseline="a", candidate="b", cases=self.args["cases"], until=now()+900))
                record = c.call("learning.run", dict(id=detail))
                self.assertEqual(record["result"], dict(verdict="unavailable", reason="executor_unavailable"))
                self.assertEqual(record["pairs"], 1)
                arm = "baseline" if self.execute.call_args.args[0]["id"] == "a" else "candidate"
                self.assertEqual(record["interruption"], dict(cause=detail, arm=arm, attempted=4, planned=16))
                self.assertNotIn("private", str(record))
                self.assertEqual(c.need("suite", detail)["remaining"], 0)
                self.assertIsNone(c.call("learning.scan", {})["evaluation"])
                self.assertEqual(self.execute.call_count, 4)
                self.assertFalse(c.all("choice"))
                self.assertTrue(all(x["status"] == "settled" for x in c.all("reservation")))

    def test_ordinary_batch_keeps_its_next_run(self):
        def delay(peer):
            self.expire(peer)
        self.interleave = delay
        c = self.c
        base = dict(id="ordinary", kind="route", ticket=self.args["ticket"], metric="distance",
                    baseline="a", candidate="b", cases=self.args["cases"], until=now()+900,
                    runs=2, interval=60)
        c.call("learning.register", base)
        failed = c.call("learning.run", dict(id="ordinary"))
        self.assertEqual(failed["result"]["verdict"], "unavailable")
        suite = c.need("suite", "ordinary")
        self.assertEqual((suite["state"], suite["remaining"]), ("ready", 1))
        self.clock.return_value = suite["due"]
        self.assertIsNotNone(c.call("learning.scan", {})["evaluation"])
        self.assertIsNone(c.call("learning.scan", {})["evaluation"])
        self.assertEqual(c.need("suite", "ordinary")["state"], "finished")
        self.assertEqual(len(c.all("reservation")), 2)


class TrialOutput(unittest.TestCase):
    """Use real process streams without needing an image or daemon."""

    def evaluate(self, output, warning, code=0):
        trials = exchange.economy_trials
        run = trials.checks.cmd

        def child(*args, **options):
            self.assertEqual(args[:2], ("docker", "run"))
            script = "import sys; sys.stderr.write(sys.argv[2]); sys.stdout.write(sys.argv[1]); sys.exit(int(sys.argv[3]))"
            return run(sys.executable, "-ISc", script, output, warning, str(code), **options)

        with patch.object(trials.checks, "cmd", child):
            return trials.execute({"argv": ["solver"]}, {"input": [[1, 0], [2, 0]]}, "distance", [], {})

    def test_only_stdout_answers_the_trial(self):
        self.assertFalse(self.evaluate("", "[0,1]")["accepted"])
        self.assertFalse(self.evaluate("[0,", "1]")["accepted"])
        self.assertFalse(self.evaluate("extra[0,1]", "")["accepted"])
        self.assertFalse(self.evaluate("[0,1]", "warning", 1)["accepted"])
        with self.assertRaises(Error) as failure:
            self.evaluate("[0,1]", "warning", 125)
        self.assertEqual(failure.exception.code, "instrument_unavailable")

    def test_slow_start_uses_reserved_time_only(self):
        trials = exchange.economy_trials
        limits = []

        def child(*args, **options):
            limits.append(options["timeout"])
            return 0, b"[0,1]"

        case = {"input": [[1, 0], [2, 0]]}
        run = lambda metric="distance", **kw: trials.execute({"argv": ["solver"]}, case if metric != "elapsed"
                                                              else {"input": 1, "expected": 1}, metric, [], {}, **kw)
        with patch.object(trials.checks, "cmd", child), patch.object(trials, "now", return_value=1000):
            self.assertTrue(run(deadline=1031)["accepted"])
            run(deadline=1031, share=3)
            run(deadline=1031, share=100)
            run(deadline=1006)
            run("elapsed", deadline=1031)
            run()
            # Time spent before launch counts: too little left is refused, even for elapsed.
            for metric in ("distance", "elapsed"):
                with self.assertRaises(Error) as refused:
                    run(metric, deadline=1005)
                self.assertEqual(refused.exception.code, "trial_budget")
        # The whole remainder, the spare after 5 s for each later call, the old floor when there is
        # no spare, the floor at the deadline, elapsed, no deadline.
        self.assertEqual(limits, [30, 20, 5, 5, 5, 5])

    def test_runtime_warning_does_not_change_the_score(self):
        quiet = self.evaluate("[0,1]", "")
        warning = "example diagnostic\n"
        noisy = self.evaluate("[0,1]", warning)
        self.assertTrue(quiet["accepted"] and noisy["accepted"])
        self.assertEqual(noisy["attempts"], [4])
        self.assertEqual(noisy["output"], quiet["output"])
        self.assertEqual(noisy["stderr"], dict(bytes=len(warning), sha256=digest(warning.encode())))
        self.assertNotIn("example diagnostic", str(noisy))
        self.assertNotIn("stderr", quiet)

    def test_both_streams_share_the_output_limit(self):
        run = exchange.economy_trials.checks.cmd
        emit = "import sys; sys.stdout.write('x'); sys.stderr.write('y' * 1048576); sys.stderr.seek(0)"
        with self.assertRaises(Error) as failure:
            run(sys.executable, "-ISc", emit, diagnostics={})
        self.assertEqual(failure.exception.code, "excess_output")
        self.assertEqual(run(sys.executable, "-ISc", "import sys; sys.stderr.write('ok')"), (0, "ok"))


class StructuredOutput(unittest.TestCase):
    """Send real, independently controlled process streams through each consumer."""

    def setUp(self):
        import delivery_checks as checks
        import re
        import subprocess

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "artifact"
        self.path.write_bytes(b"fixture")
        self.stdout, self.stderr, self.status = "", "example warning", 0
        run = subprocess.run

        def execute(args, **kwargs):
            self.assertEqual(args[0], "docker")
            emit = "import sys;sys.stdout.write(sys.argv[1]);sys.stderr.write(sys.argv[2]);sys.exit(int(sys.argv[3]))"
            values = (self.stdout, self.stderr, str(self.status)) if args[1] == "run" else ("", "", "0")
            # Preserve a launcher's optional application boundary.
            marker = re.search(r"echo (mw-application-[a-f0-9]+) && ", " ".join(map(str, args)))
            if marker:
                values = (marker[1] + "\n" + values[0], *values[1:])
            return run([sys.executable, "-ISc", emit, *values], **kwargs)

        self.enterContext(patch.object(checks.subprocess, "run", execute))
        self.enterContext(patch.object(checks, "input_directory", lambda name: self.path.parent / name))

    def test_detached_identity_and_unstructured_logs(self):
        import delivery_checks as checks

        self.stdout = "a" * 64 + "\n"
        result = checks.launch(self.path, {}, ["sleep", "5"], ".", persistent=True)
        self.assertEqual(result, (0, self.stdout))
        _, text = checks.launch(self.path, {}, ["tool"], ".")
        self.assertIn(self.stderr, text)

    def test_review_reads_only_a_complete_stdout_object(self):
        import delivery_review as review

        case = dict(id="test", argv=["test"], cwd=".", input={}, obligations=[], expect={"x": 1}, forbid=[])
        self.stdout = '{"x":1}'
        result = review.exercise(None, self.path, {}, case)
        self.assertEqual(result["state"], "passed")
        self.assertEqual(result["stderr"]["sha256"], digest(self.stderr.encode()))
        self.assertNotIn(self.stderr, str(result))
        self.status = 1
        self.assertEqual(review.exercise(None, self.path, {}, case)["state"], "error")
        self.status = 0
        self.stdout, self.stderr = "", self.stdout
        self.assertEqual(review.exercise(None, self.path, {}, case)["state"], "inconclusive")

    def test_native_report_requires_stdout(self):
        import quality_native

        spec = dict(argv=["check"], include=["*.py"], format="json")
        self.stdout = '{"complete":true,"files":[{"path":"a.py","findings":[]}]}'
        self.assertEqual(quality_native.analyze(spec, {"a.py": b"x"}), [])
        self.stdout, self.stderr = "", self.stdout
        with self.assertRaises(Error) as error:
            quality_native.analyze(spec, {"a.py": b"x"})
        self.assertEqual(error.exception.code, "invalid_native_output")

    def test_replay_still_requires_a_valid_sample(self):
        import economy_replay as replay
        from unittest.mock import Mock

        ctx = Mock()
        ctx.read.return_value = b"fixture"
        self.stdout = '{"cases":[]}'
        with patch.object(replay, "assess", return_value={"valid": False}) as check:
            replay.collect(ctx, "src", "probe", "peer", {})
            check.assert_called_once_with(ctx, {"cases": []}, {})
            self.stdout, self.stderr = "", self.stdout
            self.assertEqual(replay.collect(ctx, "src", "probe", "peer", {})["error"], "invalid_sample")
            check.assert_called_once()
