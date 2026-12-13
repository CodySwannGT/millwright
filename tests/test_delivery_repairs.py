"""Regression cases against the public API. Only disposable repositories and databases."""
import contextlib
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from helper import Factory
from test_control import git, repo


class DeliveryRepairs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.f = Factory(self.base / "home")

    def prepare(self, policy=None, **extra):
        source = self.base / "source"
        repo(source, {"text.md": "baseline\n"})
        self.f("project.adopt", id="demo", repos={"app": str(source)},
               policy=policy or {"static_only": True})
        t = self.f("ticket.submit", id="TASK-7", project="demo", title="Revise text",
                   scope=["app/**"], acceptance=["new text"], authorized=True, **extra)
        self.args = dict(ticket=t["id"], attempt=self.f("claim", ticket=t["id"])["id"])
        root = Path(self.f("git.prepare", **self.args)["paths"]["app"])
        (root / "text.md").write_text("revision\n")
        return root

    def test_exact_ticket_and_controls(self):
        f = self.f
        root = self.prepare({"static_only": True, "strict_controls": True})
        git(root, "commit", "-am", "TASK-78 unrelated")
        self.assertEqual(f.fail("git.commit", **self.args), "missing_ticket")
        git(root, "commit", "--amend", "-m", "[TASK-7] amend text")
        (root / "Jenkinsfile").write_text("pipeline {}\n")
        cid = f("git.commit", **self.args)["id"]
        plan = f("check.plan", ticket="TASK-7")
        proof = f("check.run", candidate=cid)
        self.assertEqual(plan, proof["plan"])
        self.assertIn("unregistered control Jenkinsfile", plan["conflicts"])
        self.assertEqual(proof["reason"], "control_conflict")

    def test_unsafe_claim(self):
        self.prepare(note=dict(title="Exports", body="All data exports now finish in a second."))
        cid = self.f("git.commit", **self.args)["id"]
        self.assertEqual(self.f.fail("check.run", candidate=cid), "unsafe_note")

    def test_inherited_client(self):
        root = self.prepare()
        (root / "index.html").write_text("<!doctype html><title>Home</title>\n")
        cid = self.f("git.commit", **self.args)["id"]
        proof = self.f("check.run", candidate=cid)
        self.assertEqual(proof["plan"]["version_clients"], ["app/index.html"])
        self.assertEqual(proof["reason"], "control_conflict")

    def test_false_cases_and_exception(self):
        f = self.f
        commands = [["echo", "test_case_NOT_EXECUTED"], ["echo", "test_case"],
                    ["python3", "-c", "print('test_case')"],
                    ["python3", "-c", "print('test_case\\nRan 2 tests in 0.1s\\nOK')"]]
        self.prepare({"checks": [dict(id=str(i), argv=a, cases=["test_case"])
                                  for i, a in enumerate(commands)]})
        cid = f("git.commit", **self.args)["id"]
        proof = f("check.run", candidate=cid)
        self.assertEqual(proof["state"], "inconclusive")
        self.assertEqual([t["missing"] for t in proof["tests"]], [["test_case"]] * 4)
        waiver = f("check.exception", candidate=cid, reason="unavailable scan", expires=int(time.time())+180)
        self.assertEqual(f.fail("git.land", candidate=cid), "proof_required")
        merged = f("git.land", candidate=cid, exception=waiver["run"])
        self.assertFalse(merged["promotion"])
        self.assertEqual(f("list", kind="verified"), [])
        self.assertEqual(f.fail("release.run", candidate=cid), "proof_required")

    def test_telemetry_and_target(self):
        f = self.f
        self.prepare(canary=True)
        cid = f("git.commit", **self.args)["id"]
        self.assertTrue(f("check.run", candidate=cid)["passed"])
        f("git.land", candidate=cid)
        r = f("release.run", candidate=cid)
        sample = dict(release=r["id"], event="test", healthy=True, samples=100,
                      p95=12, errors=0, duplicates=0)
        for invalid in (dict(healthy=None), dict(healthy=1), dict(samples=100.0), dict(samples=True),
                        dict(errors=-1), dict(duplicates=-3), dict(p95=-2), dict(errors=101)):
            self.assertEqual(f.fail("release.observe", **{**sample, **invalid}), "invalid_telemetry")
        self.assertFalse(f("list", kind="observation"))
        self.assertEqual(f("release.run", candidate=cid)["state"], "canary")
        self.assertEqual(f("release.observe", **sample)["state"], "active")
        self.assertEqual(f.fail("release.observe", **dict(sample, healthy=1)), "event_conflict")
        (Path(r["receipt"]["path"]) / "application.tar").write_bytes(b"broken")
        self.assertEqual(f.fail("release.run", candidate=cid), "target_mismatch")
        self.assertEqual(f.fail("release.readback", release=r["id"]), "target_mismatch")

    def test_mixed_writers(self):
        f = self.f
        f("project.create", id="demo", policy={"sqlite_migrations":True, "recovery_window":0})
        target = f.home / "targets/demo"
        target.mkdir(parents=True)
        def step(action):
            return f("schema.evolve", project="demo", action=action, table="slots", key="id",
                     old="oldtime", new="newtime", batch=1, irreversible=True)
        with contextlib.closing(sqlite3.connect(target / "data.sqlite", isolation_level=None)) as db:
            db.executescript("pragma recursive_triggers=on; create table slots(id integer primary key,oldtime integer);"
                             "insert into slots values(1,8),(2,10);")
            step("expand")
            self.assertEqual(step("backfill")["remaining"], 1)
            db.execute("update slots set oldtime=11 where id=2")
            step("switch")
            db.execute("insert into slots(id,newtime) values(3,12)")
            db.execute("update slots set newtime=9 where id=1")
            db.execute("update slots set oldtime=6 where id=2")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("insert into slots values(4,12,15)")
            self.assertEqual(step("rollback")["remaining"], 0)
            self.assertEqual(db.execute("select oldtime,newtime from slots order by id").fetchall(),
                             [(9,9),(6,6),(12,12)])
            step("switch")
            self.assertEqual(step("retire")["phase"], "retired")
            self.assertEqual(db.execute("select newtime from slots order by id").fetchall(),
                             [(9,),(6,),(12,)])

    def test_isolated_clocks(self):
        self.prepare()
        f = self.f
        cid = f("git.commit", **self.args)["id"]
        self.assertTrue(f("check.run", candidate=cid)["passed"])
        for stamp, day in [(0, "1970-01-01"), (1704067200, "2024-01-01")]:
            env = f("environment.prepare", candidate=cid, requires=["clock"], clock=stamp)
            self.addCleanup(f, "environment.stop", environment=env["id"])
            self.assertEqual(env["attestation"]["actual"]["clock"], stamp)
            observed = f("environment.native", environment=env["id"], generation=1,
                         argv=["python3", "-c", "import datetime; print(datetime.date.today())"])
            self.assertEqual(observed["output"].strip(), day)

    def test_intermediate_incompatibility(self):
        f = self.f
        repos = {}
        for name in ("api", "ui"):
            path = self.base / name
            repo(path, {"schema.py": "level = 1\n"})
            repos[name] = str(path)
        check = "from api.schema import level;import ui.schema; assert level==ui.schema.level; print('match')"
        f("project.adopt", id="pair", repos=repos, policy=dict(
            landing_order=["api", "ui"], checks=[dict(id="compat", cases=["match"],
                                                     argv=["python3","-c",check])]))
        t = f("ticket.submit", project="pair", title="Incompatible change", authorized=True,
              scope=["api/**", "ui/**"], acceptance=["match"])
        args = dict(ticket=t["id"], attempt=f("claim", ticket=t["id"])["id"])
        w = f("git.prepare", **args)
        for path in w["paths"].values():
            (Path(path)/"schema.py").write_text("level = 2\n")
        cid = f("git.commit", **args)["id"]
        proof = f("check.run", candidate=cid)
        self.assertEqual(proof["tests"][0]["state"], "passed")
        self.assertEqual(proof["reason"], "unsafe_landing_order")
        self.assertEqual(proof["intermediate"][0]["components"], ["api"])
        self.assertEqual(f.fail("git.land", candidate=cid), "proof_required")
