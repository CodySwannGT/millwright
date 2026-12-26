"""Client quality policy and periodic checks traced to releases. Offline, in process, no Docker."""
from contextlib import contextmanager
import fnmatch
import shutil
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helper import ROOT
from test_control import git, repo

sys.path.insert(0, str(ROOT / "engine"))
try:
    import assurance
    import core
    import delivery
    import delivery_checks as checks
finally:
    sys.path.pop(0)

CONTENT = dict(id="content", cwd="src", cases=["right"],
               argv=["python3", "-ISc", 'v=open("text").read();report_case("right",v=="right")'])
LOAD = dict(id="load", cwd="src", cases=["fast"],
            argv=["python3", "-ISc", 'v=open("load").read();report_case("fast",v=="fast")'])
PERIODIC = dict(placement={"load": {"mode": "periodic", "severity": "low"}})


def container(artifact, policy, spec, *, executor=None):
    """Stand in for the container boundary, which these offline tests never start.

    Reads the exact input archive the runner built, so the pins under test decide the result."""
    path, expected = {"content": ("src/text", "right"), "load": ("src/load", "fast")}[spec["id"]]
    with tarfile.open(artifact) as archive:
        observed = archive.extractfile(path).read().decode()
    passed = observed == expected
    return dict(rule=spec["id"], argv=spec["argv"], state="passed" if passed else "failed", rc=0 if passed else 1,
                missing=[] if passed else spec["cases"], controls=[], log=f"{path}={observed}\n")


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "src"
        repo(self.src, {"text": "right", "load": "fast"})
        sys.path.insert(0, str(ROOT / "engine"))
        self.addCleanup(sys.path.remove, str(ROOT / "engine"))
        self.c = core.Context(self.root / "home", core.uid(), True)
        self.addCleanup(self.c.close)
        self.enterContext(patch.object(checks, "test_command", container))
        self.enterContext(patch.object(checks, "launch", side_effect=AssertionError("no containers")))
        self.sequence = 0

    @contextmanager
    def code(self, expected):
        with self.assertRaises(core.Error) as caught:
            yield
        self.assertEqual(caught.exception.code, expected, caught.exception.message)

    def adopt(self, **policy):
        return self.c.call("project.adopt", dict(id="p", repos={"src": str(self.src)},
                                                 policy=dict(checks=[CONTENT, LOAD], **policy)))

    def project(self):
        return self.c.need("project", "p")

    def configure(self, settings=PERIODIC, **extra):
        args = dict(project="p", expected=self.project()["rev"], settings=settings, **extra)
        preview = self.c.call("assurance.configure", args)
        self.assertFalse(preview["applied"])
        return self.c.call("assurance.configure", dict(args, approve=preview["approve"]))

    def ticket(self, **kw):
        return self.c.call("ticket.submit", dict(dict(
            project="p", title="Change the view " + core.uid()[:6], scope=["src/**"], acceptance=["Correct content"],
            verification={"Correct content": ["content"]}, authorized=True), **kw))

    def candidate(self, t, paths, pins=None):
        pins = pins or delivery.heads(self.project())
        return self.c.put("candidate", core.uid()[:32], dict(
            project="p", ticket=t["id"], attempt="a-" + t["id"], bases=pins, pins=pins,
            changed={"src": list(paths)} if paths is not None else {}, created=core.now()))

    def plan(self, paths=("lib/view.py",), t=None):
        t = t or self.ticket()
        return delivery.resolved_plan(self.c, self.project(), t, self.candidate(t, paths))

    def placed(self, spec):
        return [x["id"] for x in spec["commands"]], [x["id"] for x in spec.get("deferred", [])]

    def commit(self, **files):
        for name, text in files.items():
            (self.src / name).write_text(text)
        git(self.src, "add", ".")
        git(self.src, "commit", "-qm", "change " + core.uid()[:6])
        return {"src": git(self.src, "rev-parse", "HEAD")}

    def refresh(self):
        self.c.call("project.refresh", dict(project="p", expected=self.project()["rev"]))

    def release(self, pins, *, paths=("lib/view.py",), risk="routine", deferred=("load",), state="active",
                recorded=None):
        """A deployed release as promote leaves it, without the container or signature."""
        self.sequence += 1
        t = self.ticket(risk=risk)
        cand = self.candidate(t, paths, pins)
        d = self.c.get("deployment", "p", dict(sequence=0))
        if d.get("active") and state == "active":
            prior = self.c.need("release", d["active"])
            self.c.put("release", prior["id"], dict(prior, state="retired"))
        run = "run-" + cand["id"]
        self.c.put("verification", run, dict(tests=[dict(rule="content", state="passed")]))
        manifest = dict(project="p", ticket=t["id"], candidate=cand["id"], pins=pins, version=f"1.{self.sequence}.0",
                        deployment=self.sequence, migrations=[], run=run, previous=d.get("active"),
                        assurance=dict(tier="standard", approval=None, deferred=list(deferred), blocking=["content"],
                                       classes=[], risk=risk))
        rid = core.digest(manifest)
        r = self.c.put("release", rid, dict(project="p", manifest=manifest, created=core.now(), state=state))
        assurance.record(self.c, r)
        if recorded is not None:
            for row in self.c.all("deferral"):
                if row["release"] == rid:
                    self.c.put("deferral", row["id"], dict(row, recorded=recorded))
        if state == "active":
            self.c.put("deployment", "p", dict(d, active=rid, pending=None, sequence=self.sequence))
        return r


class Configure(Case):
    def test_preview_approve_and_revision_binding(self):
        p = self.adopt()
        args = dict(project="p", expected=p["rev"], settings=PERIODIC)
        preview = self.c.call("assurance.configure", args)
        self.assertFalse(preview["applied"])
        self.assertNotIn("assurance", self.project()["policy"])
        self.assertEqual(preview["scope"]["effective"]["deferral"], dict(days=7, deploys=20))
        self.assertEqual(preview["review"]["escapes"], [])
        with self.code("approval_changed"):
            self.c.call("assurance.configure", dict(args, approve="0" * 64))
        with self.code("approval_changed"):
            self.c.call("assurance.configure", dict(args, settings=dict(tier="prototype", **PERIODIC),
                                                    approve=preview["approve"]))
        done = self.c.call("assurance.configure", dict(args, approve=preview["approve"]))
        self.assertTrue(done["applied"])
        stored = self.project()["policy"]["assurance"]
        self.assertEqual(stored["settings"], PERIODIC)
        self.assertEqual(stored["approval"]["digest"], preview["approve"])
        with self.code("stale_revision"):
            self.c.call("assurance.configure", dict(args, approve=preview["approve"]))
        with self.code("denied"):
            self.c.role = "worker"
            self.c.call("assurance.configure", dict(args, expected=self.project()["rev"]))

    def test_new_escape_supersedes_a_preview(self):
        self.adopt()
        args = dict(project="p", expected=self.project()["rev"], settings=PERIODIC)
        preview = self.c.call("assurance.configure", args)
        self.c.put("escape", "e1", dict(project="p", check="load", release="r", recorded=core.now()))
        with self.code("superseded"):
            self.c.call("assurance.configure", dict(args, approve=preview["approve"]))
        again = self.c.call("assurance.configure", args)
        self.assertEqual([e["id"] for e in again["review"]["escapes"]], ["e1"])
        self.assertTrue(self.c.call("assurance.configure", dict(args, approve=again["approve"]))["applied"])

    def test_presets_are_defaults_and_fields_override(self):
        self.assertEqual(assurance.effective({})["tier"], "standard")
        self.assertEqual(assurance.effective({})["deferral"], dict(days=7, deploys=20))
        self.assertEqual(assurance.effective(dict(tier="prototype"))["deferral"], dict(days=14, deploys=50))
        regulated = assurance.effective(dict(tier="regulated"))
        self.assertEqual((regulated["deferral"], regulated["max_unverified_severity"]), (dict(days=0, deploys=0), "none"))
        mixed = assurance.effective(dict(tier="prototype", deferral=dict(days=1), max_unverified_severity="high",
                                         classes=dict(auth=["*/gate/*"], exports=["*/export/*"])))
        self.assertEqual(mixed["deferral"], dict(days=1, deploys=50))
        self.assertEqual(mixed["max_unverified_severity"], "high")
        self.assertIn("*/gate/*", mixed["classes"]["auth"])
        self.assertIn("*auth*", mixed["classes"]["auth"])
        self.assertEqual(mixed["classes"]["exports"], ["*/export/*"])
        policy = dict(checks=[CONTENT, LOAD])
        with self.code("unverified_severity"):
            assurance.validate(dict(tier="regulated", **PERIODIC), policy)
        assurance.validate(dict(tier="regulated", max_unverified_severity="low", **PERIODIC), policy)
        with self.code("unverified_severity"):
            assurance.validate(dict(placement={"load": {"mode": "periodic"}}), policy)
        assurance.validate(dict(tier="prototype", placement={"load": {"mode": "periodic", "severity": "medium"}}),
                           policy)

    def test_validation_keeps_bound_and_obligated_checks_blocking(self):
        base = dict(checks=[CONTENT, LOAD])
        cases = [
            (dict(base, review=dict(bindings={"Fast": ["load"]})), PERIODIC, "bound_check"),
            (dict(base, note_contracts={"T": dict(checks=["load"])}), PERIODIC, "bound_check"),
            (base, dict(obligations=["SOC 2 CC7.1: load"], **PERIODIC), "obligation_check"),
            (base, dict(placement={"other": {"mode": "periodic", "severity": "low"}}), "unknown_check"),
            (base, dict(placement={"load": {"mode": "never"}}), "invalid_assurance"),
            (base, dict(tier="lenient"), "invalid_assurance"),
            (base, dict(deferral=dict(days=-1)), "invalid_assurance"),
            (base, dict(placement={"load": {"mode": "blocking", "cadence_seconds": 600}}), "invalid_assurance"),
            (base, dict(classes={"Bad Name": ["*"]}), "invalid_assurance"),
        ]
        for policy, settings, code in cases:
            with self.subTest(code=code, settings=settings), self.code(code):
                assurance.validate(settings, policy)
        # Obligations name checks as whole tokens.
        assurance.validate(dict(obligations=["Download speed review"], **PERIODIC), base)

    def test_post_deploy_waits_for_progressive_delivery(self):
        p = self.adopt()
        settings = dict(placement={"load": {"mode": "post_deploy", "severity": "low"}})
        assurance.validate(settings, p["policy"])
        with self.code("post_deploy_requires_progressive_delivery"):
            self.c.call("assurance.configure", dict(project="p", expected=p["rev"], settings=settings))

    def test_pending_canary_refuses_configure(self):
        p = self.adopt()
        self.c.put("deployment", "p", dict(sequence=1, pending="r1", active=None))
        with self.code("pending_deployment"):
            self.c.call("assurance.configure", dict(project="p", expected=p["rev"], settings=PERIODIC))

    def test_project_policy_cannot_change_assurance(self):
        with self.code("use_assurance_configure"):
            self.adopt(assurance=dict(settings=PERIODIC))
        self.adopt()
        self.configure()
        stored = self.project()["policy"]["assurance"]
        with self.code("use_assurance_configure"):
            self.c.call("project.policy", dict(project="p", expected=self.project()["rev"],
                                               policy=dict(checks=[CONTENT, LOAD], assurance=dict(settings={}))))
        self.c.call("project.policy", dict(project="p", expected=self.project()["rev"],
                                           policy=dict(checks=[CONTENT, LOAD], timeout=60)))
        self.assertEqual(self.project()["policy"]["assurance"], stored)
        self.assertEqual(self.project()["policy"]["timeout"], 60)
        self.assertEqual(self.placed(self.plan()), (["content"], ["load"]))

    def test_settings_null_removes_the_policy(self):
        self.adopt()
        self.configure()
        self.configure(None)
        self.assertNotIn("assurance", self.project()["policy"])
        self.assertNotIn("deferred", self.plan())


class Placement(Case):
    def test_no_assurance_plans_exactly_as_before(self):
        self.adopt()
        t = self.ticket()
        cand = self.candidate(t, ["lib/view.py"])
        spec = delivery.resolved_plan(self.c, self.project(), t, cand)
        with patch.object(assurance, "apply", lambda c, p, t, candidate, spec: spec):
            legacy = delivery.resolved_plan(self.c, self.project(), t, cand)
        self.assertEqual(core.digest(spec), core.digest(legacy))
        self.assertFalse({"deferred", "assurance"} & spec.keys())
        self.assertEqual(self.placed(spec), (["content", "load"], []))
        self.assertIn("assurance.py", spec["inputs"])
        self.assertEqual(self.c.call("assurance.plan", dict(project="p"))["configured"], False)

    def test_acceptance_and_placement(self):
        self.adopt()
        self.configure()
        spec = self.plan()
        self.assertEqual(self.placed(spec), (["content"], ["load"]))
        self.assertEqual(spec["assurance"]["reasons"], dict(content=["placement"], load=[]))
        # The ticket's own acceptance depends on the check, so it cannot be deferred.
        t = self.ticket(acceptance=["Fast"], verification={"Fast": ["load"]})
        spec = self.plan(t=t)
        self.assertEqual(self.placed(spec), (["content", "load"], []))
        self.assertIn("acceptance", spec["assurance"]["reasons"]["load"])

    def test_each_hard_to_undo_class_blocks(self):
        self.adopt()
        self.configure()
        examples = dict(migration="db/migrations/0002_add.py", auth="app/auth/tokens.py",
                        payments="billing/invoice.py", secrets="config/.env.production",
                        customer_sends="jobs/send_email.py", deletion="tasks/purge_accounts.py")
        for name, path in examples.items():
            with self.subTest(name=name):
                spec = self.plan([path])
                self.assertEqual(self.placed(spec), (["content", "load"], []))
                self.assertEqual(spec["assurance"]["classes"], [name])
                self.assertIn("hard_to_undo", spec["assurance"]["reasons"]["load"])

    def test_owner_classes_and_schema_changes_block(self):
        self.adopt()
        self.configure(dict(classes=dict(exports=["*/export/*"]), **PERIODIC))
        self.assertEqual(self.plan(["lib/export/csv.py"])["assurance"]["classes"], ["exports"])
        self.c.put("schema", "s1", dict(project="p", phase="expand", read="old"))
        self.assertEqual(self.plan()["assurance"]["classes"], ["migration"])

    def test_unknown_impact_and_stale_approval_fail_closed(self):
        self.adopt()
        self.configure()
        spec = self.plan(None)
        self.assertEqual(spec["assurance"]["impact"], "unknown")
        self.assertIn("unknown_impact", spec["assurance"]["reasons"]["load"])
        self.assertEqual(self.placed(spec)[1], [])
        # Changing the settings without approval.
        p = self.project()
        tampered = dict(p["policy"], assurance=dict(p["policy"]["assurance"], settings=dict(tier="prototype", **PERIODIC)))
        self.c.put("project", "p", dict(p, policy=tampered))
        spec = self.plan()
        self.assertFalse(spec["assurance"]["approved"])
        self.assertIn("approval_stale", spec["assurance"]["reasons"]["load"])
        self.assertEqual(self.placed(spec)[1], [])
        self.c.put("project", "p", p)
        self.assertEqual(self.placed(self.plan())[1], ["load"])
        # Changing the placed check's command through project.policy also needs a new approval.
        faster = dict(LOAD, argv=["python3", "-ISc", 'report_case("fast",True)'])
        self.c.call("project.policy", dict(project="p", expected=self.project()["rev"],
                                           policy=dict(checks=[CONTENT, faster])))
        self.assertIn("approval_stale", self.plan()["assurance"]["reasons"]["load"])
        # A new review binding forces the check back to blocking at plan time too.
        self.configure()
        self.c.call("project.policy", dict(project="p", expected=self.project()["rev"],
                                           policy=dict(checks=[CONTENT, faster], review=dict(bindings={"F": ["load"]}))))
        self.assertIn("bound_check", self.plan()["assurance"]["reasons"]["load"])

    def test_budget_exceeded_by_deploys_and_by_days(self):
        self.adopt()
        self.configure(dict(deferral=dict(days=7, deploys=2), **PERIODIC))
        pins = delivery.heads(self.project())
        self.release(pins)
        self.assertEqual(self.placed(self.plan())[1], ["load"])
        self.release(pins)
        reasons = self.plan()["assurance"]["reasons"]["load"]
        self.assertEqual(reasons, ["deferral_budget_deploys"])
        debt = self.c.call("check.debt", dict(project="p"))
        self.assertEqual(debt["outstanding"], 2)
        self.assertEqual(debt["budget"]["load"]["exceeded"], ["deferral_budget_deploys"])
        # A later release that ran the check before exposure clears the debt behind it.
        self.release(pins, deferred=())
        self.c.put("verification", self.c.need("release", self.c.need("deployment", "p")["active"])["manifest"]["run"],
                   dict(tests=[dict(rule="content", state="passed"), dict(rule="load", state="passed")]))
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 0)
        self.assertEqual(self.placed(self.plan())[1], ["load"])
        self.release(pins, recorded=core.now() - 8 * 86400)
        self.assertEqual(self.plan()["assurance"]["reasons"]["load"], ["deferral_budget_days"])

    def test_regulated_preset_never_defers(self):
        self.adopt()
        self.configure(dict(tier="regulated", max_unverified_severity="low", **PERIODIC))
        self.assertEqual(self.plan()["assurance"]["reasons"]["load"],
                         ["deferral_budget_days", "deferral_budget_deploys"])

    def test_withdrawn_and_unexposed_releases_are_not_debt(self):
        self.adopt()
        self.configure()
        pins = delivery.heads(self.project())
        self.release(pins, state="withdrawn")
        self.release(pins, state="installing")
        statuses = sorted(r["status"] for r in self.c.call("check.debt", dict(project="p"))["records"])
        self.assertEqual(statuses, ["pending", "withdrawn"])


class Periodic(Case):
    def setUp(self):
        super().setUp()
        self.adopt()
        self.configure()

    def test_runs_against_deployed_pins_not_heads(self):
        deployed = delivery.heads(self.project())
        self.release(deployed)
        self.commit(load="slow")  # Landed, not yet deployed. It must not be blamed.
        self.refresh()
        self.assertNotEqual(delivery.heads(self.project()), deployed)
        result = self.c.call("check.periodic", dict(project="p"))
        report, = result["results"]
        self.assertEqual(report["outcome"], "passed")
        self.assertEqual(report["pins"], deployed)
        self.assertEqual(len(report["verified"]), 1)
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 0)
        self.assertEqual(self.c.all("escape"), [])

    def bisect(self):
        first = delivery.heads(self.project())
        r1 = self.release(first)
        r2 = self.release(self.commit(notes="list"), paths=["lib/list.py"])
        r3 = self.release(self.commit(load="slow"), paths=["lib/cache.py"])
        r4 = self.release(self.commit(notes="other"), paths=["lib/other.py"], deferred=())
        self.refresh()
        return r1, r2, r3, r4

    def test_failure_is_traced_to_the_first_failing_release(self):
        r1, r2, r3, r4 = self.bisect()
        report, = self.c.call("check.periodic", dict(project="p", check="load"))["results"]
        self.assertEqual(report["outcome"], "failed")
        self.assertEqual(report["responsible"], r3["id"])
        self.assertEqual([run["state"] for run in report["runs"]][0], "failed")
        self.assertLessEqual(len(report["runs"]), 3)
        escape = report["escape"]
        self.assertEqual((escape["release"], escape["check"], escape["paths"]), (r3["id"], "load", ["src/lib/cache.py"]))
        self.assertEqual(escape["pins"], r3["manifest"]["pins"])
        ticket = self.c.need("ticket", escape["incident"])
        self.assertEqual((ticket["kind"], ticket["project"]), ("incident", "p"))
        self.assertEqual(ticket["dedup"], core.digest(["p", "load", r3["id"]]))
        self.assertIn(r3["manifest"]["version"], ticket["title"])
        rows = {r["release"]: r["status"] for r in self.c.call("check.debt", dict(project="p"))["records"]}
        self.assertEqual(rows, {r1["id"]: "verified", r2["id"]: "verified", r3["id"]: "escaped"})
        # Repeated failures keep one escape and one incident.
        tickets = len(self.c.all("ticket"))
        again, = self.c.call("check.periodic", dict(project="p", check="load"))["results"]
        self.assertEqual(again["escape"]["id"], escape["id"])
        self.assertEqual(len(self.c.all("ticket")), tickets)
        self.assertEqual(len(self.c.all("escape")), 1)

    def test_escape_ratchets_and_lowers_calibration(self):
        r1, r2, r3, r4 = self.bisect()
        self.c.call("check.periodic", dict(project="p"))
        ratchet, = assurance.ratchets(self.c, "p")
        self.assertEqual((ratchet["paths"], ratchet["release"]), (["src/lib/cache.py"], r3["id"]))
        state = self.c.call("assurance.plan", dict(project="p"))
        self.assertEqual(state["calibration"]["score"], 0.7)
        self.assertFalse(state["calibration"]["below_floor"])
        self.assertIn("ratchet", self.plan(["lib/cache.py"])["assurance"]["reasons"]["load"])
        self.assertEqual(self.placed(self.plan(["lib/view.py"]))[1], ["load"])
        # A second unresolved escape puts every placement below the calibration floor.
        self.c.put("assurance_ratchet", "second", dict(ratchet, id="second", escape="second", paths=["src/x"]))
        self.assertTrue(assurance.calibration(self.c, "p")["below_floor"])
        self.assertIn("calibration", self.plan(["lib/view.py"])["assurance"]["reasons"]["load"])

    def test_only_an_approved_configure_clears_the_ratchet(self):
        self.bisect()
        self.c.call("check.periodic", dict(project="p"))
        ratchet, = assurance.ratchets(self.c, "p")
        # A policy edit carries the ratchet forward untouched.
        self.c.call("project.policy", dict(project="p", expected=self.project()["rev"],
                                           policy=dict(checks=[CONTENT, LOAD], timeout=60)))
        self.assertEqual(assurance.ratchets(self.c, "p"), [ratchet])
        args = dict(project="p", expected=self.project()["rev"], settings=PERIODIC)
        with self.code("invalid_clear"):
            self.c.call("assurance.configure", dict(args, clear=["unknown"]))
        plain = self.c.call("assurance.configure", args)
        preview = self.c.call("assurance.configure", dict(args, clear=[ratchet["id"]]))
        self.assertEqual([e["id"] for e in preview["review"]["escapes"]], [ratchet["escape"]])
        self.assertEqual(preview["scope"]["clears"], [ratchet["id"]])
        with self.code("approval_changed"):
            self.c.call("assurance.configure", dict(args, clear=[ratchet["id"]], approve=plain["approve"]))
        done = self.c.call("assurance.configure", dict(args, clear=[ratchet["id"]], approve=preview["approve"]))
        self.assertEqual(done["cleared"], [ratchet["id"]])
        self.assertEqual(assurance.ratchets(self.c, "p"), [])
        self.assertEqual(self.c.need("assurance_ratchet", ratchet["id"])["cleared_by"], preview["approve"])
        self.assertEqual(self.placed(self.plan(["lib/cache.py"]))[1], ["load"])

    def test_tick_runs_one_due_check(self):
        deployed = delivery.heads(self.project())
        self.release(deployed, recorded=core.now() - 2 * 86400)
        self.c.call("tick", {})
        report, = self.c.all("check_periodic")
        self.assertEqual((report["check"], report["outcome"]), ("load", "passed"))
        self.assertIn("load", self.c.need("assurance_watch", "p")["checks"])
        # Nothing is due until the next deferral reaches its cadence.
        self.release(deployed)
        self.c.recheck = core.now() + 10 * 86400
        self.c.call("tick", {})
        self.assertEqual(len(self.c.all("check_periodic")), 1)
        self.assertLessEqual(self.c.recheck, core.now() + 86400)

    def test_owner_only(self):
        self.c.role = "worker"
        with self.code("denied"):
            self.c.call("check.periodic", dict(project="p"))


class Delivery(Case):
    """The whole local pipeline in process: dispatch, verify, land, promote and trace."""

    def change(self, **files):
        work = self.root / ("patch-" + core.uid()[:6])
        shutil.copytree(self.src, work)
        for name, text in files.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(text)
        git(work, "add", ".")
        return self.ticket(edits=[{"src": git(work, "diff", "--cached") + "\n"}])

    def deliver(self, **files):
        t = self.change(**files)
        result = self.c.call("run", dict(ticket=t["id"]))
        return t, result

    def test_without_assurance_every_check_runs(self):
        self.adopt()
        t, result = self.deliver(**{"lib/view.py": "VIEW = 1\n"})
        self.assertEqual(result["state"], "completed")
        proof, = self.c.all("proof")
        self.assertEqual([x["rule"] for x in proof["tests"]], ["content", "load"])
        self.assertNotIn("deferred", proof["review"])
        release, = self.c.all("release")
        self.assertNotIn("assurance", release["manifest"])
        self.assertEqual(self.c.all("deferral"), [])

    def test_deferred_check_is_debt_until_traced(self):
        self.adopt()
        self.configure()
        # The deferred check would fail. Verification runs only the blocking check, so it ships.
        t, result = self.deliver(**{"lib/view.py": "VIEW = 1\n", "load": "slow"})
        self.assertEqual(result["state"], "completed")
        proof, = self.c.all("proof")
        self.assertEqual([x["rule"] for x in proof["tests"]], ["content"])
        self.assertEqual([x["id"] for x in proof["plan"]["deferred"]], ["load"])
        release, = self.c.all("release")
        self.assertEqual(release["state"], "active")
        self.assertEqual(release["manifest"]["assurance"]["deferred"], ["load"])
        row, = self.c.all("deferral")
        self.assertEqual((row["release"], row["ticket"], row["state"]), (release["id"], t["id"], "outstanding"))
        self.assertEqual(sorted(row["paths"]), ["src/lib/view.py", "src/load"])
        report, = self.c.call("check.periodic", dict(project="p"))["results"]
        self.assertEqual((report["outcome"], report["responsible"]), ("failed", release["id"]))
        self.assertEqual(report["escape"]["ticket"], t["id"])
        # The same paths now block for this client, so the fix must pass the check before release.
        spec = self.plan(["load"])
        self.assertEqual(self.placed(spec), (["content", "load"], []))
        self.assertEqual(spec["assurance"]["reasons"]["load"], ["ratchet"])

    def test_hard_to_undo_change_runs_the_check_before_release(self):
        self.adopt()
        self.configure()
        t, result = self.deliver(**{"billing/charge.py": "AMOUNT = 1\n", "load": "slow"})
        self.assertNotEqual(result["state"], "completed")
        proof, = self.c.all("proof")
        self.assertEqual([x["rule"] for x in proof["tests"]], ["content", "load"])
        self.assertFalse(proof["passed"])
        self.assertEqual(proof["plan"]["assurance"]["classes"], ["payments"])
        self.assertEqual(self.c.all("release"), [])


class Baseline(Case):
    def test_baseline_still_runs_every_check_on_heads(self):
        # check.baseline and periodic runs share one runner. A baseline never splits or defers.
        self.adopt()
        self.configure()
        report = self.c.call("check.baseline", dict(project="p"))
        self.assertTrue(report["passed"])
        self.assertEqual([t["rule"] for t in report["tests"]], ["content", "load"])
        self.assertEqual(report["pins"], delivery.heads(self.project()))
        for test in report["tests"]:
            self.assertIn("src/", self.c.read(test["log_ref"]).decode())
            self.assertEqual(len(test["artifact"]), 64)


class Pieces(unittest.TestCase):
    def test_restore_returns_a_companion_check_to_blocking(self):
        spec = dict(commands=[dict(id="content")], deferred=[dict(id="load")],
                    assurance=dict(deferred=["load"], blocking=["content"], reasons=dict(content=[], load=[])))
        assurance.restore(spec, {"load"}, "companion")
        self.assertEqual([x["id"] for x in spec["commands"]], ["content", "load"])
        self.assertEqual((spec["deferred"], spec["assurance"]["deferred"]), ([], []))
        self.assertEqual(spec["assurance"]["reasons"]["load"], ["companion"])
        self.assertEqual(assurance.restore(dict(commands=[]), {"load"}, "companion"), dict(commands=[]))

    def test_class_globs_match_case_insensitively_across_directories(self):
        eff = assurance.effective({})
        hits = {name for name, globs in eff["classes"].items()
                for glob in globs if fnmatch.fnmatchcase("app/src/Auth/Token.py".lower(), glob)}
        self.assertEqual(hits, {"auth"})


if __name__ == "__main__":
    unittest.main()
