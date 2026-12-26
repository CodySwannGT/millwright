"""Admission, execution and proof through the public controller on disposable projects."""
import json
import sys
from pathlib import Path
import tempfile
import unittest

from helper import Factory, ROOT
from test_control import repo

sys.path.insert(0, str(ROOT / "engine"))
try:
    import delivery_readiness as readiness
    from core import Error
finally:
    sys.path.pop(0)


class Evidence(unittest.TestCase):
    def test_only_one_complete_controller_observation_is_accepted(self):
        token = ("test-nonce:", "a" * 64, {"fixture.sqlite": {"tasks": 1}})
        row = dict(sha256="b" * 64, counts={"tasks": 1})
        actual = dict(artifact=token[1], uid=65534, interfaces=["lo"], databases={"fixture.sqlite": row})
        header = token[0] + json.dumps(actual) + "\n"
        output, proof = readiness.unwrap(token, "diagnostic\n" + header + "test result")
        self.assertEqual(output, "diagnostic\ntest result")
        self.assertEqual(proof["baseline"]["databases"], actual["databases"])
        for data in ["", header + header, header.strip(), "x" + header, token[0] + "{\n"]:
            with self.assertRaises(Error):
                readiness.unwrap(token, data)
        for change in [dict(uid=0), dict(interfaces=["lo", "eth0"]), dict(artifact="e" * 64),
                       dict(databases={}), dict(databases={"fixture.sqlite": dict(row, counts={"tasks": True})})]:
            with self.assertRaises(Error):
                readiness.unwrap(token, token[0] + json.dumps(dict(actual, **change)) + "\n")

    def test_browser_staging_rejects_reuse_or_different_data(self):
        original = dict(id="first", databases={"db": "a"})
        proof = dict(plan=dict(environment=dict(active=True, adapter="orchard")),
                     integrated=dict(baseline=original))
        readiness.confirm_staging(proof, dict(baseline=dict(original, id="second")))
        for invalid in [original, {}, dict(id="other", databases={"db": "b"})]:
            with self.assertRaises(Error):
                readiness.confirm_staging(proof, dict(baseline=invalid))


def sqlite_policy(**changes):
    return dict(dict(adapter="sqlite", schema="CREATE TABLE queue(value TEXT);",
                     seed="INSERT INTO queue VALUES ('waiting');", counts={"queue": 1}), **changes)


class Readiness(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        repo(self.root / "app", {"guide.md": "first\n", "model.py": "def value():\n    return 2\n"})
        self.f = Factory(self.root / "factory")

    def adopt(self, **policy):
        return self.f("project.adopt", id="garden", repos={"app": str(self.root / "app")},
                      policy=policy or dict(static_only=True))

    def ticket(self):
        fact = {"path": "app/guide.md", "equals": "second\n"}
        return self.f("ticket.submit", project="garden", title="Clarify the guide", scope=["app/**"],
                      acceptance=["State the policy"], verification={"State the policy": fact}, authorized=True)

    def candidate(self):
        f = self.f
        t = self.ticket()
        task = dict(ticket=t["id"], attempt=f("claim", ticket=t["id"])["id"])
        path = Path(f("git.prepare", **task)["paths"]["app"])
        (path / "guide.md").write_text("second\n")
        return f("git.commit", **task)["id"]

    def status(self):
        return self.f("mission.status", project="garden")["environment"]

    def test_automatic_does_not_require_a_database_for_static_work(self):
        self.adopt()
        before = self.f("audit.verify")
        row = self.status()
        self.assertEqual(row["evidence"]["mode"], "automatic")
        self.assertEqual(row["reason"], "environment_not_requested")
        self.assertEqual(self.f("audit.verify"), before)

    def test_missing_capability_allows_development_but_stops_verification(self):
        f = self.f
        p = self.adopt(static_only=True, environment=dict(mode="required", requires=["queue"]))
        self.assertIn("millwright.environment", p["policy"]["required"])
        before = f("audit.verify")
        preview = f("environment.plan", project="garden")
        self.assertEqual(preview["outcome"], "unmet_requirements")
        self.assertFalse(preview["executed"])
        row = self.status()
        self.assertEqual(row["state"], "blocked")
        self.assertEqual(row["evidence"]["missing"], ["queue"])
        self.assertEqual(preview["readiness"]["missing"], ["queue"])
        self.assertEqual(f("audit.verify"), before)
        first, = [x for x in f("mission.scan", project="garden")["agent"] if x["kind"] == "environment"]
        self.assertFalse(f("record", kind="ticket", id=first["ticket"])["authorized"])
        self.assertIn(first, f("mission.scan", project="garden")["agent"])
        cid = self.candidate()
        run = f("check.run", candidate=cid)
        self.assertEqual((run["state"], run["reason"]), ("unavailable", "environment_unavailable"))
        self.assertEqual(f.fail("git.land", candidate=cid), "proof_required")
        self.assertEqual(f.fail("release.run", candidate=cid), "proof_required")
        self.assertEqual(f("list", kind="environment"), [])

    def test_disabled_discloses_limit_without_exempting_old_checks(self):
        self.adopt(static_only=True, environment=dict(mode="disabled"))
        self.assertEqual(self.status()["reason"], "environment_disabled")
        cid = self.candidate()
        run = self.f("check.run", candidate=cid)
        self.assertTrue(run["passed"], run)
        self.assertEqual(run["manifest"]["environment"]["mode"], "disabled")
        self.assertNotIn("receipt", run["manifest"]["environment"])
        self.assertEqual(self.f.fail("environment.prepare", candidate=cid, target="production"), "sandbox_only")

    def test_invalid_policy_and_reserved_control_are_refused(self):
        for cfg in [False, {"mode":"disable"}, {"mode":"disabled","requires":["seed"]},
                    {"requires":"sqlite"}, {"mdoe":"required"}, {"adapter":"sqlite"},
                    sqlite_policy(counts={"x":True})]:
            with self.subTest(cfg=cfg):
                self.assertEqual(self.f.fail("project.adopt", id="garden", repos={"app":str(self.root/"app")},
                    policy=dict(environment=cfg)), "invalid_environment_policy")
        self.assertEqual(self.f.fail("project.adopt", id="garden", repos={"app":str(self.root/"app")},
            policy=dict(checks=[dict(id="millwright.environment")])), "reserved_check")

    def test_every_command_gets_the_seeded_state_and_a_separate_writable_copy(self):
        f = self.f
        code = """import sqlite3
db = sqlite3.connect('/tmp/fixture.sqlite')
assert db.execute('SELECT value FROM queue').fetchall() == [('waiting',)]
db.execute("UPDATE queue SET value='delivered'")
db.commit()
print('checked')"""
        self.adopt(environment=sqlite_policy(), checks=[
            dict(id=k, argv=["python3", "-c", code], cases=["checked"], components=["app"])
            for k in ("one", "two")])
        cid = self.candidate()
        run = f("check.run", candidate=cid)
        self.assertTrue(run["passed"], run)
        info = run["manifest"]["environment"]
        self.assertEqual(info["mode"], "automatic")
        digest = info["receipt"]
        self.assertIn(digest, run["evidence"])
        blob = f.home/"artifacts"/digest
        receipts = json.loads(blob.read_bytes())["observations"]
        self.assertEqual(len(receipts), 2)
        self.assertEqual(len({r["id"] for r in receipts}), 2)
        self.assertEqual(len({r["databases"]["fixture.sqlite"]["sha256"] for r in receipts}), 1)
        self.assertTrue(f("check.run", candidate=cid)["cached"])
        f("git.land", candidate=cid)
        self.assertEqual(self.status()["reason"], "environment_verified")
        original = blob.read_bytes()
        blob.write_bytes(original[::-1])
        self.assertEqual(self.status()["state"], "blocked")
        self.assertEqual(f.fail("release.run", candidate=cid), "artifact_corrupt")
        blob.write_bytes(original)
        release = f("release.run", candidate=cid)
        self.assertEqual(release["manifest"]["environment"], info)
        p = f("record", kind="project", id="garden")
        f("project.policy", project="garden", expected=p["rev"],
          policy=dict(static_only=True, environment=sqlite_policy(seed="INSERT INTO queue VALUES ('new');")))
        self.assertNotEqual(self.status()["state"], "ready")

    def test_failed_setup_never_runs_a_green_command(self):
        f = self.f
        self.adopt(environment=sqlite_policy(counts={"queue": 2}),
                   checks=[dict(id="one", argv=["python3", "-c", "import os; assert os.getcwd(); print('checked')"], cases=["checked"])])
        cid = self.candidate()
        run = f("check.run", candidate=cid)
        self.assertEqual((run["state"], run["reason"]),("unavailable", "environment_unavailable"))
        self.assertEqual(run["tests"], [])
        self.assertIn("row counts", run["message"])
        self.assertEqual(self.status()["state"], "blocked")
        self.assertEqual(f.fail("git.land", candidate=cid), "proof_required")

    def test_random_seed_with_the_right_count_cannot_certify_a_baseline(self):
        self.adopt(static_only=True, environment=sqlite_policy(seed="INSERT INTO queue VALUES (randomblob(32));"))
        run = self.f("check.run", candidate=self.candidate())
        self.assertEqual((run["state"], run["reason"]), ("unavailable", "environment_unavailable"))
        self.assertNotIn("environment", run["manifest"])
        self.assertIn("different contents", run["message"])

    def test_required_empty_state_is_checked_before_the_command(self):
        self.adopt(environment=sqlite_policy(mode="required", requires=["sqlite", "empty"]),
                   checks=[dict(id="empty", argv=["python3", "-c", """import sqlite3
db = sqlite3.connect('/tmp/fixture.sqlite')
assert not db.execute('SELECT * FROM queue').fetchall()
print('empty')"""], cases=["empty"])])
        run = self.f("check.run", candidate=self.candidate())
        self.assertTrue(run["passed"], run)
        self.assertEqual(run["manifest"]["environment"]["baseline"], "empty")

    def test_challenge_cannot_take_credit_for_a_dirty_fixture(self):
        # The check accepts both 2 and the fault-injected 3. Only leaked state
        # from the original arm could cause its assertion to reject the fault.
        code = """from app.model import value
import sqlite3
db = sqlite3.connect('/tmp/fixture.sqlite')
observed = value()
assert db.execute('SELECT value FROM queue').fetchone() == ('waiting',)
db.execute("UPDATE queue SET value='changed'")
db.commit()
assert observed > 0
print('positive')"""
        self.adopt(environment=sqlite_policy(),
                   checks=[dict(id="case", argv=["python3", "-c", code], cases=["positive"])])
        run = self.f("check.run", candidate=self.candidate())
        self.assertEqual(run["tests"][0]["state"], "inconclusive")
        self.assertFalse(run["passed"])

    def configure(self, revision=0, seconds=30):
        args = dict(expected=revision, settings=dict(providers=["docker"], max_seconds=seconds))
        preview = self.f("execution.configure", **args)
        self.f("execution.configure", **args, approve=preview["approve"])

    def test_configured_execution_and_policy_are_bound_to_the_observation(self):
        self.configure()
        self.adopt(environment=dict(mode="required"), static_only=True,
                   execution=dict(requires=["offline"]))
        cid = self.candidate()
        run = self.f("check.run", candidate=cid)
        self.assertTrue(run["passed"], run)
        result, = run["tests"]
        self.assertEqual(result["execution"]["provider"], "docker")
        self.assertTrue(result["execution"]["clean"])
        self.assertEqual(result["execution"]["artifact"], result["baseline"]["artifact"])
        self.f("git.land", candidate=cid, defer_release=True)
        self.assertEqual(self.status()["reason"], "environment_verified")
        self.configure(1, 25)
        self.assertEqual(self.status()["reason"], "environment_executor_changed")

    def test_no_fallback_for_a_missing_execution_provider(self):
        self.configure()
        self.adopt(environment=dict(mode="required"), static_only=True,
                   execution=dict(providers=["firecracker"]))
        self.assertEqual(self.status()["reason"], "environment_executor_missing")
        ticket = self.ticket()
        plan = self.f("operation.plan", operation="verification", ticket=ticket["id"])
        self.assertEqual(plan["outcome"], "unmet_requirements")
        self.assertEqual(self.f.fail("claim", ticket=ticket["id"]), "ineligible")
        self.assertEqual(self.f("list", kind="attempt"), [])
        self.assertEqual(self.f("list", kind="verification"), [])

    def test_owner_can_disable_without_dropping_other_required_checks(self):
        p = self.adopt(environment=dict(mode="required"), required=["tests"])
        self.assertIn("millwright.environment", p["policy"]["required"])
        policy = dict(p["policy"], environment=dict(mode="disabled"))
        updated = self.f("project.policy", project="garden", expected=p["rev"], policy=policy)
        self.assertEqual(updated["policy"]["required"], ["tests"])
        run = self.f("check.run", candidate=self.candidate())
        self.assertEqual(run["reason"], "control_conflict")

    def test_setup_never_replaces_missing_product_checks(self):
        self.adopt(environment=dict(mode="required"))
        cid = self.candidate()
        run = self.f("check.run", candidate=cid)
        self.assertEqual(run["reason"], "missing_check")
        self.assertEqual(self.f.fail("git.land", candidate=cid), "proof_required")

    def test_required_remote_stays_unproven(self):
        self.adopt(environment=dict(mode="required"), remote_checks=[dict(id="external")])
        row = self.status()
        self.assertEqual(row["state"], "blocked")
        self.assertIn("remote_attestation", row["evidence"]["missing"])

    def test_unregistered_residue_cannot_make_a_weak_check_look_effective(self):
        code = """from app.model import value
from pathlib import Path
observed = value()
scratch = Path('/tmp/flag')
assert not scratch.exists()
scratch.touch()
assert observed > 0
print('positive')"""
        self.adopt(environment=dict(mode="required"),
                   checks=[dict(id="case", argv=["python3", "-c", code], cases=["positive"])])
        run = self.f("check.run", candidate=self.candidate())
        self.assertEqual(run["tests"][0]["state"], "inconclusive")
        self.assertFalse(run["passed"])
