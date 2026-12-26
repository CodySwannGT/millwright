"""Execution policy, learning and fail-closed routing. Offline tests need no VM."""
import base64
from contextlib import contextmanager
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from helper import Factory, ROOT
from test_control import repo

sys.path.insert(0, str(ROOT / "engine"))
try:
    import core
    import delivery_checks as checks
    import execution
    import execution_firecracker as fc
    import execution_study as study
finally:
    sys.path.pop(0)

RULE = dict(id="content", cwd="src", cases=["right"],
            argv=["python3", "-ISc", 'v=open("text").read();report_case("right",v=="right")'])


class Routing(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.src = Path(self.tmp.name) / "source"
        repo(self.src, {"text": "right"})

    def adopt(self, **kw):
        return self.f("project.adopt", id="p", repos={"src": str(self.src)}, policy=dict(checks=[RULE], **kw))

    def enroll(self, **settings):
        args = dict(settings=settings, expected=0)
        preview = self.f("execution.configure", **args)
        self.assertFalse(preview["applied"])
        self.assertEqual(self.f.fail("execution.configure", **args, approve="0" * 64), "approval_changed")
        receipt = self.f("execution.configure", **args, approve=preview["approve"])
        self.assertEqual(receipt["rev"], 1)
        self.assertEqual(self.f.fail("execution.configure", **args, approve=preview["approve"]), "stale_revision")

    def version(self):
        db = sqlite3.connect(self.f.home / "state.db")
        try:
            return db.execute("pragma user_version").fetchone()[0]
        finally:
            db.close()

    def ticket(self, **kw):
        return self.f("ticket.submit", project="p", title="Verify the changed text", scope=["src/**"],
                      acceptance=["Correct content"], verification={"Correct content": ["content"]},
                      authorized=True, **kw)

    def test_default_docker_no_kvm_no_schema_change(self):
        self.adopt()
        x = self.f("execution.plan", project="p")
        self.assertEqual(x["eligible"], ["docker"])
        self.assertIn("disabled", x["blocked"]["firecracker"])
        self.assertEqual(self.version(), 1)
        task = self.ticket()
        self.assertNotIn("execution", self.f("check.plan", ticket=task["id"]))

    def test_requirements_need_the_approved_opt_in(self):
        # A ticket or policy field alone must not raise the reader floor: rollback could pin an older
        # release that cannot open this home.
        self.assertEqual(self.f.fail("project.adopt", id="p", repos={"src": str(self.src)},
                                     policy=dict(checks=[RULE], execution={"requires": ["offline"]})),
                         "execution_not_configured")
        project = self.adopt()
        self.assertEqual(self.f.fail("project.policy", project="p", expected=project["rev"],
                                     policy=dict(checks=[RULE], execution={"requires": ["offline"]})),
                         "execution_not_configured")
        self.assertEqual(self.f.fail("ticket.submit", project="p", title="Verify the changed text",
                                     scope=["src/**"], acceptance=["Correct content"],
                                     verification={"Correct content": ["content"]}, authorized=True,
                                     execution={"requires": ["offline"]}), "execution_not_configured")
        t = self.ticket()
        self.assertEqual(self.f.fail("ticket.revise", ticket=t["id"], expected=t["rev"],
                                     changes={"execution": {"requires": ["offline"]}}), "execution_not_configured")
        self.assertEqual(self.version(), 1)
        self.enroll(providers=["docker"])
        self.assertEqual(self.ticket(execution={"requires": ["offline"]})["execution"], {"requires": ["offline"]})
        self.assertEqual(self.version(), 3)

    def test_enroll_is_an_explicit_revision_bound_decision(self):
        self.adopt()
        self.enroll(providers=["docker"], max_seconds=30)
        self.assertEqual(self.f("execution.plan", project="p")["seconds"], 30)
        self.assertEqual(self.version(), 3)
        self.f("setup")
        self.assertEqual(self.version(), 3)
        self.f("audit.verify")

    def test_recovery_preserves_the_isolation_floor(self):
        self.adopt()
        self.enroll(providers=["docker"], max_seconds=23)
        ticket = self.ticket(execution={"requires": ["private_daemon"]})
        initial = self.f("execution.plan", ticket=ticket["id"])
        root = Path(self.tmp.name)
        key, archive = root / "key", root / "backup"
        subprocess.run(["age-keygen", "-o", key], check=True, capture_output=True)
        recipient = subprocess.check_output(["age-keygen", "-y", key], text=True).strip()
        saved = self.f("backup", output=str(archive), recipient=recipient)
        target = Factory(root / "restored")
        target("restore", file=str(archive), sha256=saved["sha256"], identity=str(key))
        recovered = target("execution.plan", ticket=ticket["id"])
        self.assertIsNone(recovered["selected"])
        for field in ("revision", "seconds", "requires", "ticket_requirements"):
            self.assertEqual(recovered[field], initial[field])
        db = sqlite3.connect(target.home / "state.db")
        try:
            self.assertEqual(db.execute("pragma user_version").fetchone()[0], 3)
        finally:
            db.close()
        target("audit.verify")

    def test_provider_may_be_absent(self):
        self.enroll(providers=["docker"])
        self.adopt(execution=dict(providers=["firecracker"]))
        self.assertEqual(self.version(), 3)
        self.assertIsNone(self.f("execution.plan", project="p")["selected"])
        self.assertEqual(self.f("environment.plan", project="p")["outcome"], "unsupported")
        self.assertEqual(self.f.fail("check.baseline", project="p"), "control_conflict")

    def test_required_never_falls_back(self):
        self.enroll(providers=["docker"])
        self.adopt()
        t = self.ticket(execution={"requires": ["separate_kernel", "private_daemon"]})
        plan = self.f("execution.plan", ticket=t["id"])
        self.assertIsNone(plan["selected"])
        self.assertIn("missing:private_daemon", plan["blocked"]["docker"])
        self.assertEqual(self.f("operation.plan", ticket=t["id"], operation="verification")["outcome"],
                         "unmet_requirements")
        self.assertEqual(self.f("operation.plan", ticket=t["id"], operation="environment")["outcome"],
                         "unsupported")
        self.assertEqual(self.f.fail("claim", ticket=t["id"]), "ineligible")
        self.assertEqual(self.f("list", kind="attempt"), [])
        self.assertEqual(self.f("list", kind="reservation"), [])

    def test_caps_only_tighten(self):
        self.enroll(providers=["docker"], max_seconds=30, max_memory_mib=256)
        self.adopt(execution={"max_seconds": 12, "requires": ["offline"]})
        x = self.f("execution.plan", project="p")
        self.assertEqual(x["seconds"], 12)
        self.assertIn("memory", x["blocked"]["docker"])
        self.assertIsNone(x["selected"])

    def test_invalid_or_injected_config_fails(self):
        for settings in ({"providers": []}, {"providers": ["shell"]}, {"providers": ["docker", "docker"]},
                         {"max_seconds": True}, {"max_memory_mib": 4096}, {"requires": ["socket"]},
                         {"path": "/bin/sh"}, {}, None):
            self.assertEqual(self.f.fail("execution.configure", expected=0, settings=settings), "invalid_execution")
        self.assertEqual(self.version(), 1)
        self.assertEqual(self.f.fail("project.adopt", id="p", repos={"src": str(self.src)},
                                     policy={"execution": {"requires": ["bogus"]}}), "invalid_execution")
        self.adopt()
        self.assertEqual(self.f.fail("ticket.submit", project="p", title="test",
                                     execution={"providers": ["docker"]}), "invalid_execution")

    def test_fractional_project_timeout_still_plans(self):
        self.enroll(providers=["docker"], max_seconds=30)
        self.f("project.adopt", id="p", repos={"src": str(self.src)}, policy=dict(checks=[RULE], timeout=12.5))
        self.assertEqual(self.f("execution.plan", project="p")["seconds"], 12.5)

    def test_ticket_amendment_cannot_lower_project_boundary(self):
        self.enroll(providers=["docker"])
        self.adopt(execution={"requires": ["separate_kernel"]})
        t = self.ticket()
        self.f("ticket.revise", ticket=t["id"], expected=t["rev"], changes={"execution": {"requires": ["offline"]}})
        x = self.f("execution.plan", ticket=t["id"])
        self.assertEqual(x["requires"], ["offline", "separate_kernel"])
        self.assertIsNone(x["selected"])


class Protocol(unittest.TestCase):
    def test_strict_single_bound_result(self):
        request = dict(artifact="123", nonce="challenge")
        data = dict(boot=str(uuid.uuid4()), daemon=str(uuid.uuid4()), rc=0, output="x", image=checks.PYTHON,
                    clean=True, request=core.digest(request))
        def frame(row):
            return b"MW_GUEST " + base64.b64encode(core.canonical(row).encode()) + b"\n"
        good = frame(data)
        self.assertEqual(fc.decode(good, request)[:2], (0, "x"))
        trial = dict(request, stdin="e30=")
        meta = dict(bytes=7, sha256=core.digest(b"warning"))
        row = dict(data, request=core.digest(trial), stderr=meta)
        self.assertEqual(fc.decode(frame(row), trial)[2]["stderr"], meta)
        for bad in (None, {}, dict(meta, bytes=True), dict(meta, bytes=0), dict(meta, bytes=1048577),
                    dict(meta, sha256="x"*64), dict(meta, output="warning")):
            with self.assertRaises(core.Error):
                fc.decode(frame(dict(row, stderr=bad)), trial)
        for bad in (b"", good + good, frame(dict(data, rc=False)), frame(dict(data, boot=data["daemon"])),
                    frame(dict(data, stderr=meta)),
                    frame(dict(data, request="other")), frame(dict(data, clean=False)),
                    frame(dict(data, image="other")), frame(dict(data, extra="ignore"))):
            with self.assertRaises(core.Error):
                fc.decode(bad, request)

    def test_configured_observations_preserve_only_diagnostic_metadata(self):
        with tempfile.TemporaryDirectory() as td, core_context(td) as c:
            import delivery_review
            project = c.put("project", "p", dict(policy={"execution": {"providers": ["docker"]}}))
            choice = execution.plan(c, project)
            case = dict(id="trial", argv=["trial"], cwd=".", input={}, obligations=[], expect={"x": 1}, forbid=[])
            process = checks.cmd

            def run(*args, **options):
                if "run" not in args:
                    return 0, ""
                marker = re.search(r"echo (mw-application-[a-f0-9]+) && ", " ".join(map(str, args)))
                self.assertIsNotNone(marker)
                script = "import sys; print(sys.argv[1]); sys.stdout.write(sys.argv[2]); sys.stderr.write(sys.argv[3])"
                return process(sys.executable, "-ISc", script, marker[1], output, warning, **options)

            with patch.object(checks, "private_docker", return_value="unix:///unused"), \
                 patch.object(checks, "cmd", run), \
                 patch.object(checks, "input_directory", lambda name: Path(td) / name):
                for output, warning, state in [('{"x":1}', "diagnostic only", "passed"),
                                               ("", '{"x":1}', "inconclusive")]:
                    result = delivery_review.exercise(c, Path(__file__), project["policy"], case, choice)
                    self.assertEqual(result["state"], state)
                    self.assertEqual(result["stderr"], dict(bytes=len(warning), sha256=core.digest(warning.encode())))
                    self.assertEqual(result["execution"]["provider"], "docker")
                    self.assertNotIn(warning, str(result))

    def test_os_requirement_optional(self):
        with patch.object(fc.platform, "system", return_value="Darwin"), patch.object(fc, "seal") as seal:
            with self.assertRaisesRegex(core.Error, "dedicated_linux_user_required"):
                fc.host()
            seal.assert_not_called()

    def test_damaged_store_is_refused_before_either_provider(self):
        with tempfile.TemporaryDirectory() as td, core_context(td) as c:
            p, choice = configured(c)
            key = c.blob(checks.tar({"src/text": (0o444, b"right")}))
            source = c.home / "artifacts" / key
            source.write_bytes(checks.tar({"src/text": (0o444, b"wrong")}))
            for provider in ("docker", "firecracker"):
                with self.subTest(provider=provider), patch.object(execution, "adapter") as get:
                    with self.assertRaisesRegex(core.Error, "artifact_corrupt"):
                        execution.dispatch(c, choice, source, p["policy"], ["true"], ".",
                                           study=dict(provider=provider, deadline=float("inf")))
                    get.assert_not_called()

    def test_owner_slot_released_after_interruption(self):
        with tempfile.TemporaryDirectory() as td, core_context(td) as c:
            args = dict(expected=0, settings={"providers": ["docker"]})
            key = execution.handle(c, "execution.configure", args)["approve"]
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                with execution.owner_slot(c):
                    with self.assertRaisesRegex(core.Error, "busy"):
                        execution.handle(c, "execution.configure", dict(args, approve=key))
                    raise RuntimeError("interrupted")
            result = execution.handle(c, "execution.configure", dict(args, approve=key))
            self.assertEqual(result["rev"], 1)

    def test_staged_identity_and_worker_are_rechecked(self):
        with tempfile.TemporaryDirectory() as td, core_context(td) as c:
            project, choice = configured(c)
            source = Path(td) / "input"
            source.write_bytes(b"sample")
            started = []

            def attempt(*args, guard, **kwargs):
                guard(core.digest(b"substitution"))
                started.append(True)

            def revoked(*args, guard, **kwargs):
                old = c.need("worker", "local")
                c.put("worker", "local", dict(old, generation=old["generation"] + 1))
                guard(core.digest(source.read_bytes()))
                started.append(True)

            for callback, reason in [(attempt, "artifact_changed"), (revoked, "superseded")]:
                with patch.object(fc, "launch", callback), self.assertRaisesRegex(core.Error, reason):
                    execution.run(c, {"execution": choice}, source, project["policy"], RULE)
            self.assertEqual(started, [])

    def test_remote_daemon_does_not_receive_input_or_cleanup(self):
        with tempfile.TemporaryDirectory() as td, core_context(td) as c:
            p = c.put("project", "example", dict(policy={"execution": {"providers": ["docker"]}}))
            choice = execution.plan(c, p)
            with patch.object(checks, "private_docker", return_value="tcp://remote"), \
                    patch.object(checks, "launch") as run, patch.object(checks, "remove") as cleanup:
                with self.assertRaisesRegex(core.Error, "private_docker_required"):
                    execution.dispatch(c, choice, Path(__file__), p["policy"], ["true"], ".")
            run.assert_not_called()
            cleanup.assert_not_called()

    def test_no_policy_downgrade_on_executor_error(self):
        with tempfile.TemporaryDirectory() as td, core_context(td) as c:
            project, choice = configured(c)
            artifact = Path(td) / "test"
            artifact.write_bytes(b"sample")
            with patch.object(fc, "launch", side_effect=core.Error("executor_unavailable")), \
                 patch.object(checks, "launch") as docker, patch.object(checks, "remove") as remove:
                with self.assertRaisesRegex(core.Error, "executor_unavailable"):
                    execution.run(c, {"execution": choice}, artifact, project["policy"], RULE)
                docker.assert_not_called()
                remove.assert_not_called()


@contextmanager
def core_context(td):
    sys.path.insert(0, str(ROOT / "engine"))
    c = core.Context(Path(td) / "home", core.uid(), True)
    try:
        with patch.object(fc, "host", return_value="machine"):
            yield c
    finally:
        c.close()
        sys.path.pop(0)


def configured(c):
    c.put("execution", "local", dict(settings={"providers": ["firecracker", "docker"]},
          probe={"clean": True}, kit={"host": "machine"}, worker=execution.local(c), implementation=execution.implementation()))
    p = c.put("project", "p", dict(policy={"checks": [RULE]}))
    return p, execution.plan(c, p)


class Comparisons(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.c = self.enterContext(core_context(self.tmp.name))
        self.p, _ = configured(self.c)
        self.actor = self.c.put("ticket", "t", dict(state="completed", project="p", hold=False))
        self.route = execution.plan(self.c, self.p, self.actor)
        self.assertEqual(self.route["selected"], "firecracker")
        self.calls = []

    def result(self, provider, artifact):
        return dict(state="passed", rule=RULE["id"], missing=[], rc=0, controls=[],
                    case_results={"right": "passed"}, test_digest=None, adapter="inline",
                    execution=dict(artifact=artifact, clean=True, provider=provider, decision=core.digest(self.route),
                                   elapsed=2.0 if provider == "firecracker" else 1.0))

    def proof(self, content, release="a"):
        key = self.c.blob(checks.tar({"src/text": (0o444, content), "MILLWRIGHT-RELEASE.json": (0o444, release.encode())}))
        run = self.c.put("verification", core.uid(), dict(
            passed=True, state="passed", ticket="t", project="p", tests=[self.result("firecracker", key)],
            plan=dict(execution=self.route, inputs={}, commands=[RULE]), verifier=self.c.instance,
            evidence=[key], manifest=dict(artifact=key)))
        return dict(verification=run["id"], check="content", challenger="docker", seconds=60)

    def mock_run(self, c, spec, path, policy, check, *, study):
        self.calls.append(study["provider"])
        row = self.result(study["provider"], path.name)
        if study["provider"] == "firecracker":
            row["execution"]["guest"] = dict(boot=str(uuid.uuid4()), daemon=str(uuid.uuid4()))
        return row

    def compare(self, a):
        preview = study.compare(self.c, a)
        self.assertFalse(preview["executed"])
        return study.compare(self.c, dict(a, approve=preview["approve"]))

    def test_shadow_only_distinct_inputs_and_balance(self):
        with patch.object(execution, "run", self.mock_run):
            for index in range(4):
                x = self.compare(self.proof(str(index).encode()))
                self.assertEqual(x["trial"]["state"], "complete")
                self.assertEqual(x["shadow"]["independent_cases"], index + 1)
                self.assertEqual(x["shadow"]["verdict"], "accepted" if index == 3 else "inconclusive")
                self.assertEqual(self.calls[-4:-2], self.calls[-2:][::-1])
                self.assertFalse(x["shadow"]["live"])
                self.assertEqual(execution.plan(self.c, self.p, self.actor)["selected"], "firecracker")
            self.assertEqual(x["shadow"]["preferred"], "docker")
            self.assertFalse(x["shadow"]["held_out"])
            rows = json.loads(self.c.read(x["shadow"]["evidence"][0]))
            self.assertEqual(len(rows), 8)
            self.assertTrue(all(row["held_out"] is False for row in rows))
            with self.assertRaisesRegex(core.Error, "incomparable"):
                study.economy_learn.paired(self.c, rows)
            with self.assertRaisesRegex(core.Error, "duplicate_case"):
                self.compare(self.proof(b"0", release="b"))
            self.assertEqual(len(self.calls), 16)

    def test_interruption_stops_after_one_and_no_replay(self):
        with patch.object(execution, "run", side_effect=core.Error("executor_unavailable")) as launch:
            a = self.proof(b"first")
            x = self.compare(a)
            self.assertEqual(x["trial"]["state"], "stopped")
            self.assertEqual(x["shadow"]["verdict"], "blocked")
            with self.assertRaisesRegex(core.Error, "duplicate_case"):
                self.compare(a)
            with self.assertRaisesRegex(core.Error, "study_closed"):
                self.compare(self.proof(b"second"))
            self.assertEqual(launch.call_count, 1)

    def test_wrong_case_stops_comparison(self):
        def wrong(*a, **kw):
            r = self.mock_run(*a, **kw)
            r.update(case_results={"wrong": "passed"})
            return r
        with patch.object(execution, "run", wrong):
            x = self.compare(self.proof(b"first"))
        self.assertEqual(x["trial"]["reason"], "regression")
        self.assertIsNone(x["shadow"]["preferred"])
        self.assertEqual(len(self.calls), 1)

    def test_drift_revokes_qualification_and_never_reuses_approval(self):
        a = self.proof(b"first")
        prior = study.compare(self.c, a)
        with patch.object(fc, "host", return_value="different"):
            with self.assertRaisesRegex(core.Error, "superseded"):
                study.compare(self.c, dict(a, approve=prior["approve"]))
            self.assertIsNone(execution.plan(self.c, self.p, dict(self.actor,
                execution={"requires": ["private_daemon"]}))["selected"])

    def test_wrong_project_or_missing_worker_blocks_execution(self):
        with self.assertRaisesRegex(core.Error, "wrong_project"):
            execution.plan(self.c, self.p, dict(self.actor, project="other"))
        local = self.c.need("worker", "local")
        self.c.put("worker", "local", dict(local, enabled=False))
        self.assertIsNone(execution.plan(self.c, self.p, self.actor)["selected"])
        with self.assertRaisesRegex(core.Error, "superseded"):
            execution.current(self.c, self.route)

    def test_ticket_cancellation_or_revision_invalidates_preview(self):
        for name, delta in (("cancellation", {"state": "cancelled"}), ("revision", {"version": 1})):
            with self.subTest(name=name):
                self.c.put("ticket", "t", dict(self.actor, **delta))
                with self.assertRaisesRegex(core.Error, "superseded"):
                    execution.current(self.c, self.route)

    def test_study_rechecks_admission_and_stores_the_stop(self):
        def revoke(*a, **kw):
            result = self.mock_run(*a, **kw)
            self.c.lock()
            worker = self.c.need("worker", "local")
            self.c.put("worker", "local", dict(worker, enabled=False))
            self.c.unlock()
            return result

        with patch.object(execution, "run", revoke):
            outcome = self.compare(self.proof(b"drift"))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(outcome["trial"]["state"], "stopped")
        self.assertEqual(outcome["shadow"], self.c.need("execution_study", outcome["trial"]["group"]))
        self.assertIsNone(outcome["shadow"]["preferred"])

    def test_preview_rejects_scope_change_and_wrong_actor(self):
        a = self.proof(b"x")
        token = study.compare(self.c, a)["approve"]
        with self.assertRaisesRegex(core.Error, "approval_changed"):
            study.compare(self.c, dict(a, seconds=70, approve=token))
        self.c.actor=self.c.role="worker"
        for op in execution.OPS:
            with self.assertRaisesRegex(core.Error, "denied"):
                execution.handle(self.c, op, {})
        self.assertEqual(self.c.all("execution_trial"), [])
