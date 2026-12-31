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
    import delivery_baseline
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
                missing=[] if passed else spec["cases"], controls=[], log=f"{path}={observed}\n",
                observed=len(spec["cases"]) if passed else 0, passed_cases=spec["cases"] if passed else [])


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # The real program resolves its home; on macOS the temporary folder is reached through /var -> /private/var.
        self.root = Path(tmp.name).resolve()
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

    def revision(self):
        return self.c.get("assurance", "p", {}).get("rev", 0)

    def configure(self, settings=PERIODIC, **extra):
        args = dict(project="p", expected=self.revision(), settings=settings, **extra)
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
        self.refresh()
        return {"src": git(self.src, "rev-parse", "HEAD")}

    def refresh(self):
        self.c.call("project.refresh", dict(project="p", expected=self.project()["rev"]))

    def release(self, pins, *, paths=("lib/view.py",), risk="routine", deferred=("load",), state="active",
                recorded=None, receipt=None):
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
                        reconciliation=dict(material=["src/" + x for x in paths]),
                        assurance=dict(tier="standard", deferred=list(deferred), blocking=["content"],
                                       settings=core.digest(self.c.get("assurance", "p", {}).get("settings"))))
        rid = core.digest(manifest)
        r = self.c.put("release", rid, dict(project="p", manifest=manifest, created=core.now(), state=state,
                                            **({"receipt": receipt} if receipt else {})))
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
        self.adopt()
        args = dict(project="p", expected=0, settings=PERIODIC)
        preview = self.c.call("assurance.configure", args)
        self.assertFalse(preview["applied"])
        self.assertIsNone(self.c.get("assurance", "p"))
        self.assertEqual(preview["scope"]["effective"]["deferral"], dict(days=7, deploys=20))
        self.assertEqual(preview["review"]["escapes"], [])
        with self.code("approval_changed"):
            self.c.call("assurance.configure", dict(args, approve="0" * 64))
        with self.code("approval_changed"):
            self.c.call("assurance.configure", dict(args, settings=dict(tier="prototype", **PERIODIC),
                                                    approve=preview["approve"]))
        done = self.c.call("assurance.configure", dict(args, approve=preview["approve"]))
        self.assertTrue(done["applied"])
        stored = self.c.need("assurance", "p")
        self.assertEqual((stored["settings"], stored["rev"]), (PERIODIC, 1))
        self.assertEqual(stored["approval"]["digest"], preview["approve"])
        with self.code("stale_revision"):
            self.c.call("assurance.configure", dict(args, approve=preview["approve"]))
        with self.code("denied"):
            self.c.role = "worker"
            self.c.call("assurance.configure", dict(args, expected=1))

    def test_a_policy_change_after_preview_needs_a_new_preview(self):
        self.adopt()
        args = dict(project="p", expected=0, settings=PERIODIC)
        preview = self.c.call("assurance.configure", args)
        self.c.call("project.policy", dict(project="p", expected=self.project()["rev"],
                                           policy=dict(checks=[CONTENT, LOAD], timeout=60)))
        with self.code("approval_changed"):
            self.c.call("assurance.configure", dict(args, approve=preview["approve"]))

    def test_new_escape_supersedes_a_preview(self):
        self.adopt()
        args = dict(project="p", expected=0, settings=PERIODIC)
        preview = self.c.call("assurance.configure", args)
        self.c.put("escape", "e1", dict(project="p", check="load", release="r", recorded=core.now(), state="open"))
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
                                         classes=dict(auth=["*/Gate/*"], exports=["*/export/*"])))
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

    def test_validation_keeps_bound_required_and_obligated_checks_blocking(self):
        base = dict(checks=[CONTENT, LOAD])
        cases = [
            (dict(base, review=dict(bindings={"Fast": ["load"]})), PERIODIC, "bound_check"),
            (dict(base, note_contracts={"T": dict(checks=["load"])}), PERIODIC, "bound_check"),
            (dict(base, required=["load"]), PERIODIC, "required_check"),
            (base, dict(obligations=["SOC 2 CC7.1: load"], **PERIODIC), "obligation_check"),
            (base, dict(obligations=["PCI DSS 11.3: LOAD-test before launch"], **PERIODIC), "obligation_check"),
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
        assurance.validate(dict(obligations=["Download speed review", "Overload drill"], **PERIODIC), base)

    def test_post_deploy_waits_for_progressive_delivery(self):
        p = self.adopt()
        settings = dict(placement={"load": {"mode": "post_deploy", "severity": "low"}})
        assurance.validate(settings, p["policy"])
        with self.code("post_deploy_requires_progressive_delivery"):
            self.c.call("assurance.configure", dict(project="p", expected=0, settings=settings))

    def test_configure_leaves_the_policy_and_a_pending_canary_alone(self):
        p = self.adopt()
        serving = delivery.serving_policy(p["policy"])
        self.c.put("deployment", "p", dict(sequence=1, pending="r1", active=None))
        self.configure()
        after = self.project()
        self.assertEqual((after["rev"], after["policy"]), (p["rev"], p["policy"]))
        self.assertEqual(delivery.serving_policy(after["policy"]), serving)
        # project.policy has no special case: it neither refuses nor carries the key.
        self.c.call("project.policy", dict(project="p", expected=p["rev"],
                                           policy=dict(checks=[CONTENT, LOAD], timeout=60)))
        self.assertEqual(self.c.need("assurance", "p")["settings"], PERIODIC)
        self.assertEqual(self.placed(self.plan()), (["content"], ["load"]))

    def test_configure_waits_for_an_installing_or_canary_release(self):
        self.adopt()
        self.configure()
        pending = self.release(delivery.heads(self.project()), state="installing")
        args = dict(project="p", expected=self.revision(), settings=None)
        with self.code("pending_release"):
            self.c.call("assurance.configure", args)
        self.c.put("release", pending["id"], dict(self.c.need("release", pending["id"]), state="canary"))
        with self.code("pending_release"):
            self.c.call("assurance.configure", args)
        self.c.put("release", pending["id"], dict(self.c.need("release", pending["id"]), state="active"))
        self.assertIn("approve", self.c.call("assurance.configure", args))

    def test_settings_change_changes_every_plan(self):
        self.adopt()
        self.configure()
        t = self.ticket()
        cand = self.candidate(t, ["lib/view.py"])
        before = delivery.resolved_plan(self.c, self.project(), t, cand)
        self.configure(dict(PERIODIC, tier="prototype"))
        after = delivery.resolved_plan(self.c, self.project(), t, cand)
        self.assertEqual(self.placed(before), self.placed(after))
        self.assertNotEqual(before["assurance"]["settings"], after["assurance"]["settings"])
        self.assertNotEqual(core.digest(before), core.digest(after))

    def test_settings_null_removes_the_policy(self):
        self.adopt()
        self.configure()
        self.configure(None)
        self.assertIsNone(self.c.get("assurance", "p"))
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
        t = self.ticket(acceptance=["Fast"], verification={"Fast": ["load"]})
        spec = self.plan(t=t)
        self.assertEqual(self.placed(spec), (["content", "load"], []))
        self.assertIn("acceptance", spec["assurance"]["reasons"]["load"])

    def test_required_checks_always_block(self):
        self.adopt()
        self.configure()
        self.c.call("project.policy", dict(project="p", expected=self.project()["rev"],
                                           policy=dict(checks=[CONTENT, LOAD], required=["load"])))
        self.assertIn("required_check", self.plan()["assurance"]["reasons"]["load"])

    def test_never_releases_with_zero_executed_checks(self):
        self.adopt()
        self.configure(dict(placement={"content": {"mode": "periodic", "severity": "low"},
                                       "load": {"mode": "periodic", "severity": "low"}}))
        t = self.ticket(acceptance=["Docs read well"], verification={})
        spec = self.plan(t=t, paths=["lib/view.py"])
        self.assertEqual(self.placed(spec), (["content"], ["load"]))
        self.assertEqual(spec["assurance"]["reasons"]["content"], ["last_blocking_check"])

    def test_each_hard_to_undo_class_blocks(self):
        self.adopt()
        self.configure()
        examples = dict(
            migration=["db/migrations/0002_add.py", "src/migration/1700000000000-AddUser.ts",
                       "db/migration/V2__add_index.sql", "src/main/resources/db/changelog/db.changelog-master.yaml",
                       "app/Migrator.java"],
            auth=["app/auth/tokens.py", "app/users/PasswordReset.ts", "api/jwt.go", "app/mfa/enroll.py",
                  "app/otp/verify.rb"],
            payments=["billing/invoice.py"],
            secrets=["config/.env.production", "certs/Server.PFX", "certs/client.p12", "deploy/tls.key",
                     "certs/ca.pem"],
            customer_sends=["jobs/send_email.py"],
            deletion=["tasks/purge_accounts.py", "api/RemoveUser.cs", "db/drop_legacy.rb"])
        for name, paths in examples.items():
            for path in paths:
                with self.subTest(name=name, path=path):
                    spec = self.plan([path])
                    self.assertEqual(self.placed(spec), (["content", "load"], []))
                    self.assertIn(name, spec["assurance"]["classes"])
                    self.assertIn("hard_to_undo", spec["assurance"]["reasons"]["load"])

    def test_declared_risk_classes_block_on_neutral_paths(self):
        self.adopt()
        self.configure(dict(classes=dict(exports=["*/reports/*"]), **PERIODIC))
        for risk in (*assurance.CLASSES, "exports"):
            with self.subTest(risk=risk):
                spec = self.plan(t=self.ticket(risk=risk))
                self.assertEqual(spec["assurance"]["classes"], [risk])
                self.assertIn("hard_to_undo", spec["assurance"]["reasons"]["load"])
                self.assertEqual(self.placed(spec), (["content", "load"], []))
        spec = self.plan(["lib/checkout.py"], t=self.ticket(risk="AUTH, customer sends / customer-sends"))
        self.assertEqual(spec["assurance"]["classes"], ["auth", "customer_sends", "payments"])
        for label in ("routine", "authoring", "exportsettings"):
            self.assertEqual(self.placed(self.plan(t=self.ticket(risk=label)))[1], ["load"])

    def test_explicit_policy_terms_refer_to_the_same_classes_as_file_matches(self):
        self.adopt()
        self.configure(dict(classes=dict(data_export=["*/reports/*"]), **PERIODIC))
        labels = {"migrations": "migration", "permissions": "auth", "authentication": "auth",
                  "authorization": "auth", "payment": "payments", "secret": "secrets",
                  "customer-facing sends": "customer_sends", "deletions": "deletion",
                  "customer\u2011facing sends": "customer_sends", "DATA\u2010EXPORT": "data_export",
                  "risk: customer\u2014facing sends": "customer_sends"}
        for risk, name in labels.items():
            with self.subTest(risk=risk):
                spec = self.plan(t=self.ticket(risk=risk))
                self.assertEqual(spec["assurance"]["classes"], [name])
                self.assertEqual(self.placed(spec)[1], [])
        for label in ("data exporter", "metadata-export", "customers facing sends", "authoring"):
            self.assertEqual(self.placed(self.plan(t=self.ticket(risk=label)))[1], ["load"])

    def test_surviving_companion_risk_can_only_tighten_the_check_plan(self):
        self.adopt()
        self.configure()
        t = self.ticket()
        companion = self.ticket(risk="deletion")
        candidate = self.candidate(t, ["view.py"])
        spec = delivery.resolved_plan(self.c, self.project(), t, candidate)
        self.assertEqual(self.placed(spec)[1], ["load"])
        spec["companions"] = {companion["id"]: {}}
        assurance.widen(self.c, self.project(), t, candidate, spec, {"material": ["src/other.py"]})
        self.assertEqual(self.placed(spec), (["content", "load"], []))
        self.assertEqual(spec["assurance"]["classes"], ["deletion"])
        self.assertIn("hard_to_undo", spec["assurance"]["reasons"]["load"])
        spec["companions"] = {}
        assurance.widen(self.c, self.project(), t, candidate, spec, {"material": []})
        self.assertEqual(self.placed(spec)[1], [])

    def test_owner_classes_and_schema_changes_block(self):
        self.adopt()
        self.configure(dict(classes=dict(exports=["*/export/*"]), **PERIODIC))
        self.assertEqual(self.plan(["lib/export/csv.py"])["assurance"]["classes"], ["exports"])
        self.c.put("schema", "s1", dict(project="p", phase="expand", read="old"))
        self.assertEqual(self.plan()["assurance"]["classes"], ["migration"])

    def test_more_than_one_landing_blocks(self):
        self.adopt()
        self.configure()
        t = self.ticket()
        cand = self.c.put("candidate", "two", dict(project="p", ticket=t["id"], attempt="a", created=core.now(),
                                                    bases=delivery.heads(self.project()),
                                                    pins=delivery.heads(self.project()),
                                                    changed={"src": ["lib/a.py"], "api": ["lib/b.py"]}))
        spec = delivery.resolved_plan(self.c, self.project(), t, cand)
        self.assertIn("multi_landing", spec["assurance"]["reasons"]["load"])

    def test_unknown_impact_and_stale_approval_fail_closed(self):
        self.adopt()
        self.configure()
        spec = self.plan(None)
        self.assertEqual(spec["assurance"]["impact"], "unknown")
        self.assertIn("unknown_impact", spec["assurance"]["reasons"]["load"])
        self.assertEqual(self.placed(spec)[1], [])
        entry = self.c.need("assurance", "p")
        self.c.put("assurance", "p", dict(entry, settings=dict(tier="prototype", **PERIODIC)))
        spec = self.plan()
        self.assertFalse(spec["assurance"]["approved"])
        self.assertIn("approval_stale", spec["assurance"]["reasons"]["load"])
        self.assertEqual(self.placed(spec)[1], [])
        self.c.put("assurance", "p", entry)
        self.assertEqual(self.placed(self.plan())[1], ["load"])
        # Changing the placed check's command through project.policy also needs a new approval.
        faster = dict(LOAD, argv=["python3", "-ISc", 'report_case("fast",True)'])
        self.c.call("project.policy", dict(project="p", expected=self.project()["rev"],
                                           policy=dict(checks=[CONTENT, faster])))
        self.assertIn("approval_stale", self.plan()["assurance"]["reasons"]["load"])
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
        self.assertEqual(self.plan()["assurance"]["reasons"]["load"], ["deferral_budget_deploys"])
        debt = self.c.call("check.debt", dict(project="p"))
        self.assertEqual(debt["outstanding"], 2)
        self.assertEqual(debt["budget"]["load"]["exceeded"], ["deferral_budget_deploys"])
        # A later verified release of these same pins clears both deferrals.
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

    def test_exposed_withdrawn_releases_stay_debt(self):
        self.adopt()
        self.configure()
        pins = delivery.heads(self.project())
        self.release(pins, state="withdrawn", receipt=dict(artifact="x"))
        self.release(pins, state="withdrawn")
        self.release(pins, state="installing")
        statuses = sorted(r["status"] for r in self.c.call("check.debt", dict(project="p"))["records"])
        self.assertEqual(statuses, ["outstanding", "pending", "unexposed"])


class ProofKey(Case):
    def test_reasons_that_leave_the_placement_alone_keep_the_key(self):
        self.adopt()
        both = dict(placement={x: {"mode": "periodic", "severity": "low"} for x in ("content", "load")})
        self.configure(both)
        t = self.ticket()
        cand = self.candidate(t, ["lib/view.py"])
        before = delivery.resolved_plan(self.c, self.project(), t, cand)
        # An escape on the check already kept blocking adds a reason but moves nothing.
        self.c.put("escape", "e1", dict(project="p", check="content", release="r", recorded=core.now(), state="open"))
        after = delivery.resolved_plan(self.c, self.project(), t, cand)
        self.assertEqual(self.placed(before), (["content"], ["load"]))
        self.assertEqual(self.placed(after), self.placed(before))
        self.assertNotEqual(before["assurance"]["reasons"], after["assurance"]["reasons"])
        self.assertEqual(assurance.keyed(before), assurance.keyed(after))
        self.assertEqual(set(assurance.keyed(after)["assurance"]), {"settings", "deferred", "blocking"})

    def test_resuming_a_release_reuses_its_recorded_placement(self):
        self.adopt()
        self.configure()
        installing = self.release(delivery.heads(self.project()), state="installing")
        t = self.c.need("ticket", installing["manifest"]["ticket"])
        cand = self.c.need("candidate", installing["manifest"]["candidate"])
        # A new escape would now keep the check blocking, but the release keeps its placement.
        self.c.put("escape", "e1", dict(project="p", check="load", release="r", recorded=core.now(), state="open"))
        self.assertIn("open_escape", self.plan()["assurance"]["reasons"]["load"])
        spec = delivery.resolved_plan(self.c, self.project(), t, cand)
        self.assertEqual(self.placed(spec), (["content"], ["load"]))
        self.assertEqual(spec["assurance"]["pinned"], installing["id"])
        recorded = installing["manifest"]["assurance"]
        self.assertEqual(assurance.keyed(spec)["assurance"],
                         {k: recorded[k] for k in ("settings", "deferred", "blocking")})


class Periodic(Case):
    def setUp(self):
        super().setUp()
        self.adopt()
        self.configure()

    def run_periodic(self, **args):
        return self.c.call("check.periodic", dict(project="p", **args))["results"]

    def test_runs_against_deployed_pins_not_heads(self):
        deployed = delivery.heads(self.project())
        self.release(deployed)
        self.commit(load="slow")  # Landed, not yet deployed. It must not be blamed.
        self.refresh()
        self.assertNotEqual(delivery.heads(self.project()), deployed)
        trace, = self.run_periodic()
        self.assertEqual(trace["outcome"], "passed")
        self.assertEqual(trace["runs"][0]["pins"], deployed)
        self.assertEqual(len(trace["verified"]), 1)
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 0)
        self.assertEqual(self.c.all("escape"), [])

    def bisect(self):
        base = self.release(delivery.heads(self.project()), deferred=())  # Fully verified.
        r1 = self.release(self.commit(notes="one"), paths=["lib/one.py"])
        r2 = self.release(self.commit(notes="list"), paths=["lib/list.py"])
        r3 = self.release(self.commit(load="slow"), paths=["lib/cache.py"])
        r4 = self.release(self.commit(notes="other"), paths=["lib/other.py"], deferred=())
        self.refresh()
        return base, r1, r2, r3, r4

    def test_failure_is_traced_to_the_first_failing_release(self):
        base, r1, r2, r3, r4 = self.bisect()
        trace, = self.run_periodic(check="load")
        self.assertEqual((trace["outcome"], trace["responsible"], trace["baseline"]), ("escape", r3["id"], base["id"]))
        self.assertEqual([run["release"] for run in trace["runs"]][:2], [r4["id"], base["id"]])
        self.assertLessEqual(len(trace["runs"]), 4)
        escape = trace["escape"]
        self.assertEqual((escape["release"], escape["check"], escape["paths"]), (r3["id"], "load", ["src/lib/cache.py"]))
        self.assertEqual((escape["risk"], escape["classes"], escape["classes_now"]), ("routine", [], []))
        ticket = self.c.need("ticket", escape["incident"])
        self.assertEqual((ticket["kind"], ticket["dedup"]), ("incident", core.digest(["p", "load", r3["id"]])))
        rows = {r["release"]: r["status"] for r in self.c.call("check.debt", dict(project="p"))["records"]}
        self.assertEqual(rows, {r1["id"]: "outstanding", r2["id"]: "verified", r3["id"]: "escaped"})
        self.assertNotIn(r1["id"], {r["release"] for r in trace["runs"]})
        # Measuring the same transition again must reuse the original escape and incident.
        tickets = len(self.c.all("ticket"))
        again, = self.run_periodic(check="load")
        self.assertEqual(again["escape"]["id"], escape["id"])
        self.assertIn(r1["id"], {r["release"] for r in again["runs"] if r["state"] == "passed"})
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 1)
        self.assertEqual((len(self.c.all("ticket")), len(self.c.all("escape"))), (tickets, 1))

    def test_unresolved_escape_blocks_its_check_everywhere(self):
        self.bisect()
        self.run_periodic()
        self.assertIn("open_escape", self.plan(["lib/unrelated.py"])["assurance"]["reasons"]["load"])

    def test_baseline_failure_is_not_an_escape(self):
        self.release(self.commit(load="slow"), deferred=())  # The environment or command drifted.
        self.release(self.commit(notes="x"))
        trace, = self.run_periodic()
        self.assertEqual(trace["outcome"], "baseline_failing")
        self.assertEqual((self.c.all("escape"), assurance.ratchets(self.c, "p")), ([], []))
        self.assertEqual(self.c.need("ticket", trace["incident"])["kind"], "incident")

    def test_no_passing_predecessor_is_inconclusive(self):
        self.release(self.commit(load="slow"))  # The first release ever deferred the check.
        trace, = self.run_periodic()
        self.assertEqual((trace["outcome"], trace["baseline"]), ("inconclusive", None))
        self.assertIn("incident", trace)
        self.assertEqual((self.c.all("escape"), assurance.ratchets(self.c, "p")), ([], []))

    def test_manual_failure_without_debt_opens_a_no_debt_incident(self):
        self.release(self.commit(load="slow"), deferred=())
        trace, = self.run_periodic(check="load")
        self.assertEqual(trace["outcome"], "no_debt")
        self.assertIn("no debt", self.c.need("ticket", trace["incident"])["title"])
        self.assertEqual(self.c.all("escape"), [])

    def test_withdrawn_exposed_release_is_in_the_chain(self):
        self.release(delivery.heads(self.project()), deferred=())
        bad = self.release(self.commit(load="slow"), paths=["lib/cache.py"], state="withdrawn",
                           receipt=dict(artifact="x"))
        self.release(self.commit(notes="after"))
        trace, = self.run_periodic()
        self.assertIn(bad["id"], trace["chain"])
        self.assertEqual((trace["outcome"], trace["responsible"]), ("escape", bad["id"]))

    def test_baseline_is_what_the_first_deferral_replaced(self):
        base = self.release(delivery.heads(self.project()), deferred=())
        # Rolled back after exposure, between the baseline and the debt. It is not the baseline.
        self.release(self.commit(load="slow"), deferred=(), state="withdrawn", receipt=dict(artifact="x"))
        r1 = self.release(self.commit(notes="one"), paths=["lib/one.py"])
        self.assertEqual(r1["manifest"]["previous"], base["id"])
        trace, = self.run_periodic()
        self.assertEqual((trace["baseline"], trace["outcome"], trace["responsible"]), (base["id"], "escape", r1["id"]))

    def test_later_blocking_pass_does_not_clear_different_deployed_pins(self):
        self.release(delivery.heads(self.project()), deferred=())
        missed = self.release(self.commit(load="slow"))
        repaired = self.release(self.commit(load="fast"), deferred=())
        self.c.put("verification", repaired["manifest"]["run"], dict(tests=[dict(rule="load", state="passed")]))
        row, = self.c.call("check.debt", dict(project="p"))["records"]
        self.assertEqual(row["status"], "outstanding")
        trace, = self.run_periodic()
        self.assertEqual((trace["outcome"], trace["responsible"]), ("escape", missed["id"]))

    def test_passing_active_check_cannot_hide_an_unavailable_older_revision(self):
        self.release(delivery.heads(self.project()), deferred=())
        old = self.release(self.commit(notes="first"))
        current = self.release(self.commit(notes="second"))
        real = assurance.measure

        def unavailable(c, p, rid, check):
            if rid == old["id"]:
                return dict(release=rid, state="unavailable", at=core.now())
            return real(c, p, rid, check)

        with patch.object(assurance, "measure", unavailable):
            trace, = self.run_periodic()
        self.assertEqual(trace["outcome"], "inconclusive")
        self.assertFalse(self.c.all("escape"))
        rows = self.c.call("check.debt", dict(project="p"))["records"]
        self.assertEqual({r["release"]: r["status"] for r in rows},
                         {old["id"]: "outstanding", current["id"]: "verified"})
        again, = self.run_periodic()
        self.assertEqual(again["outcome"], "passed")
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 0)

    def test_older_failure_needs_its_own_passing_predecessor(self):
        # The healthy active revision came later. It cannot establish where the failure began.
        self.release(self.commit(load="slow"), deferred=())
        self.release(self.commit(notes="old"))
        self.release(self.commit(load="fast"))
        trace, = self.run_periodic()
        self.assertEqual(trace["outcome"], "baseline_failing")
        self.assertIn("incident", trace)
        self.assertFalse(self.c.all("escape"))
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 1)

    def test_periodic_budget_keeps_unmeasured_releases_due_and_makes_progress(self):
        self.release(delivery.heads(self.project()), deferred=())
        releases = [self.release(self.commit(notes=str(i)))["id"] for i in range(6)]
        with patch.object(assurance, "MAX_RUNS", 3):
            first, = self.run_periodic()
            self.assertEqual(first["outcome"], "partial")
            self.assertEqual(len(first["runs"]), 3)
            self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 3)
            self.assertLessEqual(assurance.due(self.c, self.project())[0], core.now())
            second, = self.run_periodic()
            self.assertEqual(second["outcome"], "partial")
            self.assertEqual(len(second["runs"]), 3)
            last, = self.run_periodic()
        self.assertEqual(last["outcome"], "passed")
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 0)
        self.assertEqual({r["release"] for t in (first, second, last) for r in t["runs"]}, set(releases))

    def test_non_deferred_active_failure_is_not_a_deferred_escape(self):
        self.release(delivery.heads(self.project()), deferred=())
        older = self.release(self.commit(notes="one"))
        self.release(self.commit(load="slow"), deferred=())
        trace, = self.run_periodic()
        self.assertEqual(trace["outcome"], "no_debt")
        self.assertIn("incident", trace)
        self.assertFalse(self.c.all("escape"))
        row, = self.c.call("check.debt", dict(project="p"))["records"]
        self.assertEqual((row["release"], row["status"]), (older["id"], "verified"))

    def test_bisection_cannot_skip_a_failing_non_deferred_predecessor(self):
        self.release(delivery.heads(self.project()), deferred=())
        self.release(self.commit(notes="first"))
        earlier = self.release(self.commit(load="slow"), deferred=())
        latest = self.release(self.commit(notes="second"))
        trace, = self.run_periodic()
        self.assertEqual(trace["outcome"], "baseline_failing")
        self.assertEqual(trace["runs"][-1]["release"], earlier["id"])
        self.assertFalse(self.c.all("escape"))
        rows = self.c.call("check.debt", dict(project="p"))["records"]
        self.assertEqual([r["release"] for r in rows if r["status"] == "outstanding"], [latest["id"]])

    def test_released_writer_cannot_verify_a_superseded_trace(self):
        self.release(delivery.heads(self.project()), deferred=())
        older = self.release(self.commit(notes="old"))
        self.release(self.commit(notes="new"))
        real = assurance.measure

        def change(c, p, rid, check):
            result = real(c, p, rid, check)
            if rid == older["id"]:
                new = dict(c.need("deployment", "p"), active=older["id"])
                c.put("deployment", "p", new)
            return result

        with patch.object(assurance, "measure", change):
            trace, = self.run_periodic()
        self.assertEqual((trace["outcome"], trace["state"]), ("superseded", "superseded"))
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 2)
        self.assertFalse(self.c.all("escape"))

    def test_open_escape_does_not_starve_newer_unobserved_pins(self):
        self.release(delivery.heads(self.project()), deferred=())
        bad = self.release(self.commit(load="slow"))
        middle = self.release(self.commit(load="fast"))
        self.release(self.commit(notes="repair"))
        first, = self.run_periodic()
        self.assertEqual(first["responsible"], bad["id"])
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 2)
        second, = self.run_periodic()
        self.assertIn(middle["id"], [r["release"] for r in second["runs"] if r["state"] == "passed"])
        self.assertEqual(len(self.c.all("escape")), 1)
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 1)
        args = dict(project="p", expected=self.revision(), settings=PERIODIC, clear=[first["escape"]["id"]])
        preview = self.c.call("assurance.configure", args)
        self.c.call("assurance.configure", dict(args, approve=preview["approve"]))
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 0)
        statuses = {r["release"]: r["status"] for r in self.c.call("check.debt", dict(project="p"))["records"]}
        self.assertEqual(statuses[bad["id"]], "cleared")
        self.assertEqual(self.run_periodic(), [])
        self.assertFalse(assurance.owes(self.c, "p"))

    def series(self, pattern):
        baseline = self.release(delivery.heads(self.project()), deferred=())
        return [baseline] + [
            self.release(self.commit(notes=str(i), load="slow" if kind == "F" else "fast"),
                         paths=[f"lib/view{i}.py"]) for i, kind in enumerate(pattern, 1)]

    def test_a_failing_predecessor_cannot_hide_a_separate_repaired_regression(self):
        base, first, neighbor, repaired, second, active = self.series("FFPFP")
        one, = self.run_periodic()
        blocked, = self.run_periodic()
        two, = self.run_periodic()
        self.assertEqual(one["responsible"], first["id"])
        self.assertEqual(blocked["outcome"], "baseline_failing")
        self.assertNotIn("responsible", blocked)
        self.assertEqual(two["outcome"], "escape")
        self.assertEqual(two["responsible"], second["id"])
        self.assertEqual([r["release"] for r in two["runs"]], [active["id"], repaired["id"], second["id"]])
        self.assertEqual(two["escape"]["trace"], two["id"])
        self.assertEqual(two["escape"]["runs"], two["runs"])
        self.assertNotEqual(one["escape"]["incident"], two["escape"]["incident"])
        debt = self.c.call("check.debt", dict(project="p"))
        self.assertEqual({r["release"]: r["status"] for r in debt["records"]}, {
            first["id"]: "escaped", neighbor["id"]: "outstanding", repaired["id"]: "verified",
            second["id"]: "escaped", active["id"]: "verified"})
        self.assertTrue(assurance.calibration(self.c, "p")["below_floor"])
        self.assertEqual(len(assurance.ratchets(self.c, "p")), 2)
        self.configure(clear=[one["escape"]["id"]])
        self.assertEqual([e["release"] for e in assurance.escapes(self.c, "p", "open")], [second["id"]])
        self.assertIn("open_escape", self.plan()["assurance"]["reasons"]["load"])

    def test_a_second_failure_of_one_check_has_its_own_incident_and_original_trace(self):
        _, first, repaired, second, _ = self.series("FPFP")
        one, = self.run_periodic()
        two, = self.run_periodic()
        self.assertEqual(two["responsible"], second["id"])
        self.assertEqual(two["escape"]["release"], second["id"])
        self.assertEqual(two["escape"]["trace"], two["id"])
        self.assertEqual(one["escape"]["release"], first["id"])
        self.assertEqual(two["runs"][-2]["release"], repaired["id"])
        self.assertNotEqual(one["escape"]["incident"], two["escape"]["incident"])
        self.run_periodic()
        self.assertEqual(len(assurance.escapes(self.c, "p")), 2)
        for original in (one, two):
            self.assertEqual(self.c.need("escape", original["escape"]["id"]), original["escape"])

    def test_a_failing_active_release_cannot_keep_repeating_the_same_bisection(self):
        rows = self.series("FFPF")
        traces = [self.run_periodic()[0] for _ in range(6)]
        self.assertTrue(all(t["runs"][0]["release"] == rows[-1]["id"] for t in traces))
        self.assertTrue(all(t["outcome"] != "passed" and len(t["runs"]) <= assurance.MAX_RUNS for t in traces))
        self.assertEqual({r["release"] for t in traces for r in t["runs"]}, {r["id"] for r in rows})
        self.assertEqual({e["release"] for e in assurance.escapes(self.c, "p")}, {rows[1]["id"], rows[4]["id"]})

    def test_a_failure_at_the_run_limit_gets_room_for_its_actual_predecessor(self):
        self.release(delivery.heads(self.project()), deferred=())
        missing = self.release(self.commit(notes="missing"))
        prior = self.release(self.commit(notes="required"), deferred=())
        failed = self.release(self.commit(load="slow"))
        active = self.release(self.commit(load="fast"))
        measure = assurance.measure

        def unavailable(c, p, rid, check):
            if rid == missing["id"]:
                return dict(release=rid, state="unavailable", at=core.now())
            return measure(c, p, rid, check)

        with patch.object(assurance, "MAX_RUNS", 3), patch.object(assurance, "measure", unavailable):
            first, = self.run_periodic()
            self.assertEqual((first["outcome"], len(first["runs"])), ("inconclusive", 3))
            self.assertNotIn("escape", first)
            second, = self.run_periodic()
        self.assertEqual([x["release"] for x in second["runs"]], [active["id"], failed["id"], prior["id"]])
        self.assertEqual(second["escape"]["release"], failed["id"])
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 2)

    def test_unavailable_active_and_older_pins_cannot_starve_an_independent_pair(self):
        _, old1, old2, good, failed, active = self.series("PPPFP")
        missing = {r["id"] for r in (active, old1, old2)}
        measure = assurance.measure

        def unavailable(c, p, rid, check):
            if rid in missing:
                return dict(release=rid, state="unavailable", at=core.now())
            return measure(c, p, rid, check)

        with patch.object(assurance, "MAX_RUNS", 3), patch.object(assurance, "measure", unavailable):
            first, = self.run_periodic()
            self.assertEqual([x["state"] for x in first["runs"]], ["unavailable"] * 3)
            self.assertNotIn("escape", first)
            second, = self.run_periodic()
        self.assertEqual([x["release"] for x in second["runs"]], [active["id"], good["id"], failed["id"]])
        self.assertEqual(second["escape"]["release"], failed["id"])
        rows = self.c.call("check.debt", dict(project="p"))["records"]
        self.assertEqual({r["release"] for r in rows if r["status"] == "outstanding"}, missing)

    def test_interrupted_sweep_keeps_the_active_failure_and_cannot_be_misread_as_a_pass(self):
        _, first, _, _, active = self.series("FFPF")
        initial, = self.run_periodic()
        self.assertEqual(initial["responsible"], first["id"])
        trace = assurance.start(self.c, self.project(), "load", "h")
        assurance.step(self.c, trace["id"], "h")
        self.c.commit()
        saved = self.c.need("assurance_trace", trace["id"])
        self.assertEqual(saved["phase"], "history")
        self.assertEqual(saved["runs"][0]["release"], active["id"])
        self.assertEqual(saved["runs"][0]["state"], "failed")
        self.assertEqual(saved["revision"], dict(project=self.project()["rev"], format=3))
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["trace"]["revision"], self.project()["rev"])
        assurance.release(self.c, trace["id"], "h")
        done, = self.run_periodic()
        self.assertEqual((done["id"], done["outcome"]), (trace["id"], "baseline_failing"))
        self.assertEqual(len(assurance.escapes(self.c, "p")), 1)

    def test_eligible_work_goes_first_even_between_partial_traces(self):
        import work

        self.release(delivery.heads(self.project()), deferred=())
        for i in range(4):
            self.release(self.commit(notes=str(i)), recorded=core.now() - 2 * 86400)
        ticket = self.ticket()
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True))
        order = []
        real = assurance.measure

        def measured(*args):
            order.append("measure")
            return real(*args)

        def dispatch(c, args):
            self.assertEqual(args["ticket"], ticket["id"])
            order.append("dispatch")
            return dict(state="progress")

        with (patch("agents.qualified"), patch.object(work, "order", return_value=[ticket]),
              patch.object(work, "blockers", return_value=[]), patch.object(work, "run", dispatch),
              patch.object(assurance, "MAX_RUNS", 2), patch.object(assurance, "measure", measured)):
            for _ in range(6):
                order.clear()
                self.assertEqual(self.c.call("tick", {})["state"], "progress")
                self.assertEqual(order, ["dispatch", "measure"])
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 0)
        self.assertCountEqual([t["outcome"] for t in self.c.all("assurance_trace")], ["partial", "partial", "passed"])

    def test_unqualified_dispatch_still_checks_deployed_releases(self):
        self.release(delivery.heads(self.project()), recorded=core.now() - 2 * 86400)
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True))
        with patch("agents.qualified", side_effect=core.Error("commission_required")):
            with self.code("commission_required"):
                self.c.call("tick", {})
        self.c.db.rollback()
        self.c.lock()
        trace, = self.c.all("assurance_trace")
        self.assertEqual((trace["outcome"], len(trace["runs"])), ("passed", 1))
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 0)

    def test_pause_during_dispatch_prevents_a_following_measurement(self):
        import work

        self.release(delivery.heads(self.project()), recorded=core.now() - 2 * 86400)
        ticket = self.ticket()
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True))

        def pause(c, args):
            c.put("system", "instance", dict(c.need("system", "instance"), paused=True))
            return dict(state="progress")

        with (patch("agents.qualified"), patch.object(work, "order", return_value=[ticket]),
              patch.object(work, "blockers", return_value=[]), patch.object(work, "run", pause),
              patch.object(assurance, "measure", side_effect=AssertionError("paused"))):
            self.assertEqual(self.c.call("tick", {})["state"], "progress")
        self.assertFalse(self.c.all("assurance_trace"))
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 1)

    def test_active_proof_and_pause_preempt_catch_up(self):
        self.release(delivery.heads(self.project()), recorded=core.now() - 2 * 86400)
        self.c.put("proof", "busy", dict(state="running"))
        with patch.object(assurance, "measure", side_effect=AssertionError("verifier in use")):
            self.c.call("tick", {})
            self.assertFalse(self.c.all("assurance_trace"))
            self.c.put("proof", "busy", dict(state="finished"))
            self.c.put("system", "instance", dict(self.c.need("system", "instance"), paused=True))
            self.c.call("tick", {})
            self.assertFalse(self.c.all("assurance_trace"))
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), paused=False))
        self.c.call("tick", {})
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 0)

    def test_tick_revisits_a_repaired_failure_one_measurement_at_a_time(self):
        base = self.release(delivery.heads(self.project()), deferred=())
        old = self.release(self.commit(load="slow"), recorded=core.now() - 2 * 86400)
        current = self.release(self.commit(load="fast"))
        for count, release in enumerate((current, old, base), 1):
            self.c.call("tick", {})
            trace, = self.c.all("assurance_trace")
            self.assertEqual(len(trace["runs"]), count)
            self.assertEqual(trace["runs"][-1]["release"], release["id"])
            if count < 3:
                self.assertEqual(trace["state"], "running")
                self.assertFalse(self.c.all("escape"))
        self.assertEqual((trace["outcome"], trace["responsible"]), ("escape", old["id"]))
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 1)

    def test_attribution_cannot_overrun_the_measurement_limit(self):
        self.release(delivery.heads(self.project()), deferred=())
        self.release(self.commit(load="slow"))
        self.release(self.commit(load="fast"))
        with patch.object(assurance, "MAX_RUNS", 2):
            trace, = self.run_periodic()
        self.assertEqual((trace["outcome"], len(trace["runs"])), ("inconclusive", 2))
        self.assertFalse(self.c.all("escape"))
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 1)

    def test_missing_blocking_run_is_not_a_pass_even_on_identical_pins(self):
        pins = delivery.heads(self.project())
        self.release(pins, deferred=("content",))
        later = self.release(pins, deferred=())
        self.c.delete("verification", later["manifest"]["run"])
        row, = self.c.call("check.debt", dict(project="p"))["records"]
        self.assertEqual((row["check"], row["status"]), ("content", "outstanding"))

    def test_rolled_back_release_after_the_active_one_is_traced(self):
        self.release(delivery.heads(self.project()), deferred=())
        r1 = self.release(self.commit(notes="one"), paths=["lib/one.py"])
        r2 = self.release(self.commit(load="slow"), paths=["lib/cache.py"], state="withdrawn",
                          receipt=dict(artifact="x"))
        self.assertEqual(self.c.need("deployment", "p")["active"], r1["id"])
        trace, = self.run_periodic()
        self.assertEqual((trace["outcome"], trace["responsible"]), ("escape", r2["id"]))
        self.assertEqual([run["release"] for run in trace["runs"]], [r1["id"], r2["id"]])
        rows = {r["release"]: r["status"] for r in self.c.call("check.debt", dict(project="p"))["records"]}
        self.assertEqual(rows, {r1["id"]: "verified", r2["id"]: "escaped"})

    def test_incomplete_result_is_never_an_escape(self):
        """A skipped or inconclusive run on the active release says nothing about it (#126 review)."""
        self.release(delivery.heads(self.project()), deferred=())
        self.release(self.commit(notes="one"), paths=["lib/one.py"], recorded=core.now() - 2 * 86400)
        run_at = delivery_baseline.run_at
        for observed in ("skipped", "inconclusive", "unknown"):
            def incomplete(c, project, pins, ids, observed=observed):
                tests = run_at(c, project, pins, ids)
                if pins == self.c.need("release", self.c.get("deployment", "p")["active"])["manifest"]["pins"]:
                    tests = [dict(t, state=observed, rc=0) for t in tests]
                return tests

            with patch.object(delivery_baseline, "run_at", incomplete):
                trace = assurance.start(self.c, self.project(), "load", "h")
                trace = assurance.step(self.c, trace["id"], "h")
            self.assertEqual((observed, trace["state"], trace.get("outcome")), (observed, "finished", "unavailable"))
            self.assertEqual(trace["runs"][0]["observed"], observed)
            self.assertNotIn("escaped", {r["status"] for r in
                                         self.c.call("check.debt", dict(project="p"))["records"]})

    def test_rolled_back_release_that_passes_is_verified(self):
        self.release(delivery.heads(self.project()), deferred=())
        self.release(self.commit(notes="one"), paths=["lib/one.py"])
        self.release(self.commit(notes="two"), paths=["lib/two.py"], state="withdrawn", receipt=dict(artifact="x"))
        trace, = self.run_periodic()
        self.assertEqual(trace["outcome"], "passed")
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 0)

    def test_lease_is_renewed_before_the_run_and_outlasts_it(self):
        self.c.call("project.policy", dict(project="p", expected=self.project()["rev"],
                                           policy=dict(checks=[CONTENT, LOAD], timeout=200)))
        self.release(delivery.heads(self.project()))
        trace = assurance.start(self.c, self.project(), "load", "h")
        # A second start for the same check returns the unfinished trace.
        self.assertEqual(assurance.start(self.c, self.project(), "load", "h")["id"], trace["id"])
        self.c.put("assurance_trace", trace["id"], dict(trace, lease=dict(holder="h", expires=core.now() + 1)))
        seen = []
        measure = assurance.measure

        def observed(c, p, release_id, check):
            seen.append(c.need("assurance_trace", trace["id"])["lease"])
            return measure(c, p, release_id, check)

        with patch.object(assurance, "measure", observed):
            assurance.step(self.c, trace["id"], "h")
        self.assertEqual(seen[0]["holder"], "h")
        self.assertGreaterEqual(seen[0]["expires"], core.now() + 200 + 500)

    def test_tick_never_starts_a_second_trace_for_a_check(self):
        self.release(delivery.heads(self.project()), recorded=core.now() - 2 * 86400)
        trace = assurance.start(self.c, self.project(), "load", "elsewhere")
        self.c.put("assurance_watch", "p", dict(checks={}))  # Due again, while the trace is still leased.
        self.c.call("tick", {})
        self.assertEqual([x["id"] for x in self.c.all("assurance_trace")], [trace["id"]])

    def test_superseded_trace_leaves_the_check_due(self):
        self.release(delivery.heads(self.project()), deferred=())
        self.release(self.commit(load="slow"), recorded=core.now() - 2 * 86400)
        self.c.call("tick", {})
        first, = self.c.all("assurance_trace")
        self.assertEqual(first["state"], "running")
        self.c.call("project.policy", dict(project="p", expected=self.project()["rev"],
                                           policy=dict(checks=[CONTENT, LOAD], timeout=60)))
        self.c.call("tick", {})
        self.assertEqual(self.c.need("assurance_trace", first["id"])["state"], "superseded")
        self.assertLessEqual(assurance.due(self.c, self.project())[0], core.now())
        self.c.call("tick", {})
        self.assertEqual(len(self.c.all("assurance_trace")), 2)

    def test_tick_skips_projects_without_debt_or_running_traces(self):
        self.release(delivery.heads(self.project()), deferred=())
        self.c.put("assurance_trace", "old", dict(project="p", check="load", state="finished", started=core.now()))
        with patch.object(assurance, "ledger", side_effect=AssertionError("scanned")):
            self.c.call("tick", {})
        self.assertEqual(assurance.unfinished(self.c), [])

    def test_escape_ratchets_and_lowers_calibration(self):
        base, r1, r2, r3, r4 = self.bisect()
        self.run_periodic()
        ratchet, = assurance.ratchets(self.c, "p")
        self.assertEqual((ratchet["paths"], ratchet["release"]), (["src/lib/cache.py"], r3["id"]))
        state = self.c.call("assurance.plan", dict(project="p"))
        self.assertEqual((state["calibration"]["score"], state["calibration"]["below_floor"]), (0.7, False))
        self.assertIn("ratchet", self.plan(["lib/cache.py"])["assurance"]["reasons"]["load"])
        self.c.put("escape", "second", dict(project="p", check="other", release="r", recorded=core.now(), state="open"))
        self.assertTrue(assurance.calibration(self.c, "p")["below_floor"])
        self.assertIn("calibration", self.plan(["lib/view.py"])["assurance"]["reasons"]["load"])

    def test_only_an_approved_configure_clears_the_escape(self):
        self.bisect()
        self.run_periodic()
        escape, = assurance.escapes(self.c, "p", "open")
        self.c.call("project.policy", dict(project="p", expected=self.project()["rev"],
                                           policy=dict(checks=[CONTENT, LOAD], timeout=60)))
        self.assertEqual(len(assurance.ratchets(self.c, "p")), 1)
        args = dict(project="p", expected=self.revision(), settings=PERIODIC)
        with self.code("invalid_clear"):
            self.c.call("assurance.configure", dict(args, clear=["unknown"]))
        plain = self.c.call("assurance.configure", args)
        preview = self.c.call("assurance.configure", dict(args, clear=[escape["id"]]))
        self.assertEqual([e["id"] for e in preview["review"]["escapes"]], [escape["id"]])
        self.assertEqual(preview["review"]["debt"]["checks"], ["load"])
        with self.code("approval_changed"):
            self.c.call("assurance.configure", dict(args, clear=[escape["id"]], approve=plain["approve"]))
        done = self.c.call("assurance.configure", dict(args, clear=[escape["id"]], approve=preview["approve"]))
        self.assertEqual(done["cleared"], [escape["id"]])
        self.assertEqual((assurance.ratchets(self.c, "p"), assurance.escapes(self.c, "p", "open")), ([], []))
        self.assertEqual(self.placed(self.plan(["lib/cache.py"]))[1], ["load"])

    def test_debt_is_traced_after_the_settings_are_removed(self):
        self.release(delivery.heads(self.project()), recorded=core.now() - 2 * 86400)
        self.configure(None)
        self.c.call("tick", {})
        trace, = self.c.all("assurance_trace")
        self.assertEqual(trace["outcome"], "passed")

    def test_tick_takes_one_measurement_and_resumes(self):
        base, r1, r2, r3, r4 = self.bisect()
        for row in self.c.all("deferral"):
            self.c.put("deferral", row["id"], dict(row, recorded=core.now() - 2 * 86400))
        self.c.call("tick", {})
        trace, = self.c.all("assurance_trace")
        self.assertEqual((trace["state"], len(trace["runs"]), trace["phase"]), ("running", 1, "baseline"))
        # A crash mid-step leaves a lease. Another holder waits for it, then resumes.
        self.c.put("assurance_trace", trace["id"], dict(trace, lease=dict(holder="crashed", expires=core.now() + 60)))
        with self.code("busy"):
            self.run_periodic()
        self.c.call("tick", {})
        self.assertEqual(len(self.c.need("assurance_trace", trace["id"])["runs"]), 1)
        self.c.put("assurance_trace", trace["id"], dict(self.c.need("assurance_trace", trace["id"]),
                                                       lease=dict(holder="crashed", expires=core.now() - 1)))
        for _ in range(6):
            self.c.call("tick", {})
        trace = self.c.need("assurance_trace", trace["id"])
        self.assertEqual((trace["state"], trace["outcome"], trace["responsible"]), ("finished", "escape", r3["id"]))
        self.assertEqual(len(self.c.all("assurance_trace")), 1)

    def test_manual_resume_acquires_an_expired_lease_without_repeating_saved_work(self):
        base, _, _, bad, active = self.bisect()
        trace = assurance.start(self.c, self.project(), "load", "previous")
        saved = assurance.step(self.c, trace["id"], "previous")
        self.assertEqual(saved["phase"], "baseline")
        self.c.commit()
        with self.code("busy"):
            self.run_periodic()
        self.c.put("assurance_trace", trace["id"], dict(saved, lease=dict(holder="previous", expires=core.now())))
        self.c.commit()
        done, = self.run_periodic()
        self.assertEqual((done["state"], done["id"], done["responsible"]), ("finished", trace["id"], bad["id"]))
        runs = [run["release"] for run in done["runs"]]
        self.assertEqual(runs[:2], [active["id"], base["id"]])
        self.assertEqual(runs.count(active["id"]), 1)
        self.assertEqual(len(self.c.all("assurance_trace")), 1)

    def test_a_manual_run_losing_its_lease_does_not_take_over_again(self):
        self.bisect()
        trace = assurance.start(self.c, self.project(), "load", "h")
        other = dict(holder="other", expires=core.now() - 1)

        def transferred(c, p, rid, check):
            self.assertEqual(measured.call_count, 1)
            current = c.need("assurance_trace", trace["id"])
            c.put("assurance_trace", trace["id"], dict(current, lease=other))
            return dict(release=rid, state="failed", at=core.now())

        with patch.object(assurance, "measure", side_effect=transferred) as measured:
            result = assurance.complete(self.c, trace["id"], "h")
        self.assertEqual(measured.call_count, 1)
        self.assertEqual((result["state"], result["runs"], result["lease"]), ("running", [], other))
        self.assertFalse(self.c.all("escape"))

    def test_legacy_trace_upgrades_before_an_old_controller_can_misread_history(self):
        self.release(delivery.heads(self.project()), deferred=())
        older = self.release(self.commit(load="slow"))
        self.release(self.commit(load="fast"))
        rev = self.project()["rev"]
        trace = assurance.start(self.c, self.project(), "load", "h")
        # A previous controller saved only the project revision before the first step.
        self.c.put("assurance_trace", trace["id"], dict(trace, revision=rev))
        for phase in ("history", "predecessor"):
            assurance.step(self.c, trace["id"], "h")
            saved = self.c.need("assurance_trace", trace["id"])
            self.assertEqual(saved["phase"], phase)
            # This is the revision comparison made by the older reader before measuring.
            self.assertNotEqual(saved["revision"], rev)
            self.assertEqual(self.c.call("check.debt", dict(project="p"))["trace"]["revision"], rev)
        done = assurance.complete(self.c, trace["id"], "h")
        self.assertEqual((done["outcome"], done["responsible"], done["revision"]), ("escape", older["id"], rev))

    def test_unknown_trace_format_is_superseded_without_a_measurement(self):
        self.release(delivery.heads(self.project()), recorded=core.now() - 2 * 86400)
        trace = assurance.start(self.c, self.project(), "load", "h")
        future = dict(trace, revision=dict(project=self.project()["rev"], format=3), phase="future")
        self.c.put("assurance_trace", trace["id"], future)
        with patch.object(assurance, "measure", side_effect=AssertionError("unknown trace format")):
            stale = assurance.step(self.c, trace["id"], "h")
        self.assertEqual((stale["outcome"], stale["runs"]), ("superseded", []))
        self.assertFalse(self.c.all("escape"))
        self.assertLessEqual(assurance.due(self.c, self.project())[0], core.now())
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 1)

    def test_previous_rolled_back_phase_remains_resumable(self):
        good = self.release(delivery.heads(self.project()), deferred=())
        bad = self.release(self.commit(load="slow"), state="withdrawn", receipt=dict(artifact="x"))
        trace = assurance.start(self.c, self.project(), "load", "h")
        active = assurance.measure(self.c, self.project(), good["id"], "load")
        older = dict(trace, revision=self.project()["rev"], phase="rolled_back",
                     rolled_back_releases=[bad["id"]], runs=[active])
        self.c.put("assurance_trace", trace["id"], older)
        done = assurance.complete(self.c, trace["id"], "h")
        self.assertEqual((done["outcome"], done["responsible"]), ("escape", bad["id"]))
        self.assertEqual([r["release"] for r in done["runs"]], [good["id"], bad["id"]])

    def test_tick_waits_for_the_cadence(self):
        self.release(delivery.heads(self.project()))
        self.c.recheck = core.now() + 10 * 86400
        self.c.call("tick", {})
        self.assertEqual(self.c.all("assurance_trace"), [])
        self.assertLessEqual(self.c.recheck, core.now() + 86400)

    def test_owner_only(self):
        self.c.role = "worker"
        with self.code("denied"):
            self.c.call("check.periodic", dict(project="p"))


class Delivery(Case):
    """The whole local pipeline in process: dispatch, verify, land, promote and trace."""

    def change(self, scope=None, **files):
        work = self.root / ("patch-" + core.uid()[:6])
        shutil.copytree(self.src, work)
        git(work, "fetch", "-q", self.project()["mirrors"]["src"], "main")
        git(work, "reset", "-q", "--hard", "FETCH_HEAD")
        for name, text in files.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(text)
        git(work, "add", ".")
        return self.ticket(edits=[{"src": git(work, "diff", "--cached") + "\n"}], **({"scope": scope} if scope else {}))

    def deliver(self, until=None, scope=None, **files):
        t = self.change(scope, **files)
        result = self.c.call("run", dict(ticket=t["id"], **({"until": until} if until else {})))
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
        self.assertEqual(self.deliver(**{"lib/first.py": "A = 1\n"})[1]["state"], "completed")
        self.configure()
        t, result = self.deliver(**{"lib/view.py": "VIEW = 1\n", "load": "slow"})
        self.assertEqual(result["state"], "completed")
        proof = self.c.need("proof", self.c.need("ticket", t["id"])["candidate"])
        self.assertEqual([x["rule"] for x in proof["tests"]], ["content"])
        self.assertEqual([x["id"] for x in proof["plan"]["deferred"]], ["load"])
        release = self.c.need("release", self.c.need("deployment", "p")["active"])
        self.assertEqual(release["manifest"]["assurance"]["deferred"], ["load"])
        row, = self.c.all("deferral")
        self.assertEqual((row["release"], row["ticket"], row["state"]), (release["id"], t["id"], "outstanding"))
        self.assertEqual(sorted(row["paths"]), ["src/lib/view.py", "src/load"])
        trace, = self.c.call("check.periodic", dict(project="p"))["results"]
        self.assertEqual((trace["outcome"], trace["responsible"]), ("escape", release["id"]))
        self.assertEqual(trace["escape"]["ticket"], t["id"])
        spec = self.plan(["load"])
        self.assertEqual(self.placed(spec), (["content", "load"], []))
        self.assertIn("ratchet", spec["assurance"]["reasons"]["load"])

    def test_unreleased_landings_count_toward_the_release(self):
        self.c.call("setup", dict(slots=2))  # The landed ticket keeps its slot until it is released.
        self.adopt()
        self.configure()
        landed, result = self.deliver(until="land", scope=["src/billing/**"], **{"billing/charge.py": "AMOUNT = 1\n"})
        self.assertEqual(result["state"], "staging")
        t, result = self.deliver(scope=["src/lib/**"], **{"lib/view.py": "VIEW = 1\n"})
        proof = self.c.need("proof", self.c.need("ticket", t["id"])["candidate"])
        self.assertEqual([x["rule"] for x in proof["tests"]], ["content", "load"])
        self.assertIn("payments", proof["plan"]["assurance"]["classes"])
        self.assertEqual(self.c.all("deferral"), [])

    def test_deferral_records_everything_the_release_ships(self):
        self.c.call("setup", dict(slots=2))  # The landed ticket keeps its slot until it is released.
        self.adopt()
        self.configure()
        self.deliver(until="land", scope=["src/lib/first.py"], **{"lib/first.py": "A = 1\n"})
        t, result = self.deliver(scope=["src/lib/second.py"], **{"lib/second.py": "B = 1\n"})
        self.assertEqual(result["state"], "completed")
        row, = self.c.all("deferral")
        self.assertEqual(row["paths"], ["src/lib/first.py", "src/lib/second.py"])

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
    def test_obligations_match_tokens_ignoring_case(self):
        self.assertTrue(assurance.named("PCI 11.3: LOAD-test", "load"))
        self.assertTrue(assurance.named("run Load.Test weekly", "load.test"))
        self.assertFalse(assurance.named("Overload drill", "load"))


if __name__ == "__main__":
    unittest.main()
