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
                   scope=["app/**"], acceptance=["new text"], authorized=True,
                   verification={"new text": {"path": "app/text.md", "equals": "revision\n"}}, **extra)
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

    def test_project_hook_manifests(self):
        known = ".agents/hooks.json"
        root = self.prepare(dict(static_only=True, strict_controls=True, known_controls=[known]))
        paths = [known, ".claude/settings.json", ".codex/hooks.json", ".cursor/hooks.json",
                 ".github/hooks/project.json"]
        for name in paths + [".github/hooks/README.md", ".github/hooks/examples/sample.json",
                             "examples/.agents/hooks.json", "hooks.json"]:
            path = root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text('{"hooks":{}}\n')
        cid = self.f("git.commit", **self.args)["id"]
        (root / known).unlink()  # Planning must still report the committed manifest.
        plan = self.f("check.plan", ticket="TASK-7", candidate=cid)
        self.assertCountEqual(plan["controls"], [["app", name, "pinned", "not invoked"] for name in paths])
        self.assertCountEqual(plan["conflicts"], ["unregistered control " + p for p in paths if p != known])
        git(root, "restore", "--", known)
        proof = self.f("check.run", candidate=cid)
        self.assertEqual(proof["plan"], plan)
        self.assertEqual(proof["reason"], "control_conflict")

    def test_project_hook_inventory_is_passive(self):
        root = self.prepare()
        path = root / ".codex/hooks.json"
        path.parent.mkdir()
        path.write_text("unparseable by the harness")
        cid = self.f("git.commit", **self.args)["id"]
        proof = self.f("check.run", candidate=cid)
        self.assertEqual(proof["plan"]["controls"], [["app", ".codex/hooks.json", "pinned", "not invoked"]])
        self.assertEqual(proof["plan"]["conflicts"], [])
        self.assertTrue(proof["passed"])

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
              scope=["api/**", "ui/**"], acceptance=["match"], verification={"match": ["compat"]})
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

    def test_authenticated_observations(self):
        import hmac
        import json
        import os

        f = self.f
        secret = os.urandom(32).hex()
        self.prepare(dict(static_only=True, telemetry=dict(source="metrics", credential="observation")),
                     canary=True)
        with tempfile.NamedTemporaryFile() as key:
            key.write(secret.encode())
            key.flush()
            f("credential.grant", ref="observation", file=key.name, actors=["owner"],
              expires=int(time.time())+600, project="demo", action="telemetry:metrics")
        cid = f("git.commit", **self.args)["id"]
        f("check.run", candidate=cid)
        f("git.land", candidate=cid)
        release = f("release.run", candidate=cid)["id"]
        instance = f("setup")["uuid"]
        sample = dict(source="metrics", at=int(time.time()), sequence=1, cohort=5,
                      event="first", release=release, healthy=True, samples=200, p95=15, errors=0, duplicates=0)
        def signed(**changes):
            data = dict(sample, **changes)
            message = json.dumps(["millwright.telemetry.v1", instance, "demo", data],
                                 sort_keys=True, separators=(",", ":"))
            return dict(data, signature=hmac.new(secret.encode(), message.encode(), "sha256").hexdigest())
        self.assertEqual(f.fail("release.observe", **sample), "unsigned_telemetry")
        self.assertEqual(f.fail("release.observe", **dict(signed(), errors=1)), "unsigned_telemetry")
        self.assertEqual(f.fail("release.observe", **signed(at=1)), "stale_telemetry")
        self.assertEqual(f.fail("release.observe", **signed(cohort=6)), "stale_telemetry")
        partial = signed(samples=2)
        self.assertEqual(f("release.observe", **partial)["state"], "paused")
        self.assertEqual(f.fail("release.observe", **signed(event="second")), "stale_telemetry")
        success = signed(event="second", sequence=2)
        self.assertEqual(f("release.observe", **success)["state"], "active")
        self.assertEqual(f("release.observe", **success)["state"], "active")
        self.assertEqual(f.fail("release.observe", **signed(event="third", sequence=3)), "stale_telemetry")

    def test_reject_poisoned_cache(self):
        self.prepare()
        f = self.f
        cid = f("git.commit", **self.args)["id"]
        proof = f("check.run", candidate=cid)
        self.assertTrue(f("check.run", candidate=cid)["cached"])
        archive = f.home / "artifacts" / proof["manifest"]["artifact"]
        archive.write_bytes(b"substituted archive")
        self.assertEqual(f.fail("check.run", candidate=cid), "artifact_corrupt")
        self.assertEqual(f.fail("git.land", candidate=cid), "artifact_corrupt")

    def test_two_installations_publish_race(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        source = self.base / "source"
        repo(source, {"text.md":"original\n"})
        bare = self.base / "origin.git"
        git(self.base, "clone", "--bare", "--no-local", str(source), str(bare))
        trunk = git(bare, "rev-parse", "main")
        sentinel = "uncommitted personal draft\n"
        (source / "personal.txt").write_text(sentinel)
        clients = [self.f, Factory(self.base / "second")]
        requests = []
        for index, client in enumerate(clients):
            client("project.adopt", id="demo", repos={"app":str(source)}, policy={"static_only":True})
            client("git.connect", id="localgit", repo="app", project="demo",
                   actions=["publish"], url=str(bare), zero_charge=True)
            t = client("ticket.submit", id="SHARED-1", project="demo", title="revise", scope=["app/**"],
                       acceptance=["revision"], authorized=True,
                       verification={"revision": {"path": "app/text.md", "equals": f"revision {index}\n"}})
            a = dict(ticket=t["id"], attempt=client("claim", ticket=t["id"])["id"])
            ws = client("git.prepare", **a)
            (Path(ws["paths"]["app"])/"text.md").write_text("revision " + str(index) + "\n")
            cid = client("git.commit", **a)["id"]
            self.assertTrue(client("check.run", candidate=cid)["passed"])
            requests.append(dict(op="git.publish", args=dict(id="localgit", candidate=cid, expected=1)))
        barrier = Barrier(2)
        def publish(index):
            barrier.wait(timeout=5)
            return clients[index].rpc(requests[index])
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(publish, range(2)))
        self.assertEqual(sum(r["ok"] for r in results), 1)
        winner = next(i for i in range(2) if results[i]["ok"])
        retry = clients[winner].rpc(requests[winner])
        self.assertEqual(retry["result"], results[winner]["result"])
        self.assertEqual(retry["result"]["receipt"], git(bare, "rev-parse", "agent/SHARED-1"))
        self.assertEqual(clients[1-winner].rpc(requests[1-winner])["reason"], "stale_remote")
        self.assertEqual(git(bare, "rev-parse", "main"), trunk)
        self.assertEqual((source/"personal.txt").read_text(), sentinel)
        self.assertEqual((source/"text.md").read_text(), "original\n")
