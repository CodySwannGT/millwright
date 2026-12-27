"""Losing evidence must fail closed without retaining the single verification slot."""
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from helper import ROOT
from test_control import repo

sys.path.insert(0, str(ROOT / "engine"))
import core
import delivery_checks
import delivery_scope


class Evidence(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        c = self.c = core.Context(self.root / "home", core.uid(), True)
        self.addCleanup(c.close)
        self.enterContext(patch.object(delivery_checks, "test_command", self.inspect))
        self.enterContext(patch.object(delivery_checks, "launch", side_effect=AssertionError("no container")))
        repos = {}
        for name in ("app", "other"):
            path = self.root / name
            repo(path, {"text": "old"})
            repos[name] = str(path)
        commands = [dict(id=name, argv=["python3", "-c", "print('ok')"], cases=["ok"], components=["app"])
                    for name in ("first", "second")]
        c.call("project.adopt", dict(id="shop", repos=repos, policy=dict(checks=commands)))
        ticket = c.call("ticket.submit", dict(project="shop", title="Change the title", scope=["*/**"],
                        acceptance=["title"], verification={"title": ["first"]}, authorized=True))
        claim = c.call("claim", dict(ticket=ticket["id"]))
        self.task = dict(ticket=ticket["id"], attempt=claim["id"])
        self.paths = c.call("git.prepare", self.task)["paths"]
        (Path(self.paths["app"]) / "text").write_text("new")

    def inspect(self, archive, policy, check, **kwargs):
        with tarfile.open(archive) as bundle:
            self.assertEqual(bundle.extractfile("app/text").read(), b"new")
        return dict(rule=check["id"], state="passed", rc=0, argv=check["argv"], controls=[], missing=[],
                    observed=1, passed_cases=["ok"], log="verification output " + check["id"])

    def commit(self, value):
        (Path(self.paths["other"]) / "text").write_text(value)
        return self.c.call("git.commit", self.task)["id"]

    def unavailable(self, candidate, reason):
        proof = self.c.call("check.run", dict(candidate=candidate))
        self.assertFalse(proof["passed"])
        self.assertEqual((proof["state"], proof["reason"]), ("unavailable", reason))
        self.assertNotIn("verification output", json.dumps(proof))
        self.c.commit()
        self.assertEqual(self.c.need("verification", proof["run"])["state"], "unavailable")
        self.assertEqual(self.c.need("proof", candidate)["state"], "unavailable")
        self.assertFalse([p for p in self.c.all("proof") if p["state"] == "running"])
        with self.assertRaisesRegex(core.Error, "proof_required"):
            self.c.call("git.land", dict(candidate=candidate))
        return proof

    def recover(self, candidate):
        fresh = self.c.call("check.run", dict(candidate=candidate, fresh=True))
        self.assertTrue(fresh["passed"], fresh.get("reason"))
        self.assertFalse(any(t["cached"] for t in fresh["tests"]))
        self.assertGreater(self.c.call("audit.verify", {})["count"], 0)

    def test_lost_log_before_component_reuse(self):
        first = self.c.call("check.run", dict(candidate=self.commit("first")))
        target = self.c.home / "artifacts" / first["tests"][0]["log_ref"]
        target.unlink()
        candidate = self.commit("second")
        self.unavailable(candidate, "missing_artifact")
        self.recover(candidate)

    def test_cached_log_read_outage_is_not_a_product_failure(self):
        first = self.c.call("check.run", dict(candidate=self.commit("first")))
        ref = first["tests"][0]["log_ref"]
        read = self.c.read

        def fail_read(key):
            if key == ref:
                raise OSError("private path")
            return read(key)

        candidate = self.commit("second")
        with patch.object(self.c, "read", fail_read):
            proof = self.unavailable(candidate, "evidence_unavailable")
            self.assertNotIn("private path", json.dumps(proof))
        self.recover(candidate)

    def test_lost_log_after_component_selection(self):
        first = self.c.call("check.run", dict(candidate=self.commit("first")))
        target = self.c.home / "artifacts" / first["tests"][0]["log_ref"]
        execute = delivery_scope.execute

        def lose_after_use(*args):
            execute(*args)
            self.assertTrue(args[1]["tests"][0]["cached"])
            target.write_bytes(b"changed")

        second = self.commit("second")
        with patch.object(delivery_scope, "execute", lose_after_use):
            self.unavailable(second, "artifact_corrupt")
        target.unlink()
        self.recover(second)

    def test_log_storage_outage_does_not_save_raw_output(self):
        candidate = self.commit("first")
        save = self.c.blob

        def fail_log(data):
            if data.startswith(b"verification output"):
                raise OSError("private path")
            return save(data)

        with patch.object(self.c, "blob", fail_log):
            proof = self.unavailable(candidate, "evidence_unavailable")
            self.assertNotIn("private path", json.dumps(proof))
        self.assertFalse(self.c.all("check_result"))
        self.recover(candidate)

    def test_partial_cache_write_does_not_publish_a_hit(self):
        candidate = self.commit("first")
        save = self.c.blob
        attempted = []

        def fail_second(data):
            if b'"log_ref":' in data and b'"input":' in data:
                attempted.append(json.loads(data)["rule"])
                if len(attempted) == 2:
                    raise OSError("storage offline")
            return save(data)

        with patch.object(self.c, "blob", fail_second):
            self.unavailable(candidate, "evidence_unavailable")
            self.assertEqual(attempted, ["first", "second"])
        self.assertFalse(self.c.all("check_result"))
        self.recover(candidate)
