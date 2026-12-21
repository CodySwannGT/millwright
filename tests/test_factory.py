"""Operator paths run outside the controller. These tests never need cloud credentials."""

import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from helper import BIN, ROOT, Factory
from test_control import git, repo
import test_signals

sys.path.insert(0, str(ROOT / "scripts"))
from factory_common import Invalid, encode, example, sha, validate
from factory_cloud import baseline, owned, verify


class Operator(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve()
        self.registry = self.path / "registry"
        self.config = self.path / "input.json"

    def call(self, *args, error=None):
        p = subprocess.run([BIN, "factory", *args], capture_output=True, timeout=15,
                           env=dict(os.environ, HOME=str(self.path), MW_OPERATOR_HOME=str(self.registry),
                                    MW_HOME=str(self.path / "controller"), AWS_EC2_METADATA_DISABLED="true"))
        r = json.loads(p.stdout)
        self.assertFalse((self.path / "controller").exists())
        self.assertEqual((r["ok"], p.returncode == 0), (error is None, error is None), r)
        if error:
            self.assertEqual(r["reason"], error)
        return r.get("result")

    def test_offline_scopes_and_approval(self):
        trust = self.path / "trust.pem"
        trust.write_text("untrusted test input")
        c = dict(self.call("example", "ssh"), trust=str(trust))
        self.config.write_bytes(encode(c))
        for name in ("ab", "forge", "ab"):
            self.call("init", name, "--config", self.config)
        self.assertEqual(self.call("list"), ["ab", "forge"])
        self.call("plan", "../ab", error="invalid_factory_name")
        self.call("steps", "forge", error="missing_status")
        first = self.call("plan", "forge")
        self.assertEqual(first, self.call("show", "forge"))
        self.assertEqual(first, self.call("plan", "forge"))
        second = self.call("plan", "ab")
        self.assertNotEqual(first["plan_sha256"], second["plan_sha256"])
        self.call("deploy", "forge", "--approve", second["plan_sha256"], error="approval_mismatch")
        trust.write_text("changed trust")
        self.call("deploy", "forge", "--approve", first["plan_sha256"], error="plan_changed")
        self.config.write_bytes(encode(dict(c, slots=2)))
        self.call("init", "forge", "--config", self.config, error="factory_config_conflict")
        self.assertFalse((self.registry / "forge/deployment.json").exists())
        self.registry.chmod(0o755)
        self.call("list", error="private_operator_directory_required")

    def test_discovery_scope_validation(self):
        args = ("discover", "--region", "us-east-1")
        self.call(*args, "--account", "123", error="invalid_account")
        self.call(*args, "--scope", "organization", "--parent", "infrastructure",
                  error="invalid_organization_parent")
        for scope in ("identity", "resources", "control-tower"):
            self.call(*args, "--scope", scope, "--parent", "ou-abcd-01234567",
                      error="invalid_organization_parent")
        self.assertFalse(self.registry.exists())

    def test_enrollment_evidence(self):
        row = dict(targetIdentifier="arn:aws:organizations::000000000000:account/o-abcdefghij/012345678901",
                   baselineIdentifier="baseline-id", statusSummary=dict(status="SUCCEEDED", statusMessage="private"))
        names = {"baseline-id": "AWSControlTowerBaseline"}
        self.assertEqual(baseline(row, names), dict(target="012345678901", name="AWSControlTowerBaseline",
                                                  status="SUCCEEDED", inheritance_drift=None))
        row["driftStatusSummary"] = {"types": {"inheritance": {"status": "DRIFTED"}}}
        self.assertEqual(baseline(row, names)["inheritance_drift"], "DRIFTED")
        self.assertEqual(baseline(row, {})["name"], "baseline-id")

    def test_aws_config_and_isolation(self):
        aws = self.call("example", "aws")
        self.assertEqual(validate(aws), aws)
        for bad in (dict(slots=True), dict(rex=True), dict(agents=["other"]), dict(agents=["claude", "claude"]),
                    dict(sshKey="private"), dict(token="secret"), dict(backupRecipient="not-an-age-key"),
                    dict(account="123"), dict(az="us-west-1a"), dict(tailscaleParameter="/bad/../path"),
                    dict(profile="x\n"), dict(autonomous=True), dict(instanceType="x;cmd.large")):
            with self.subTest(bad=bad), self.assertRaises(Invalid):
                validate(dict(aws, **bad))
        self.config.write_bytes(encode(aws))
        self.call("init", "forge", "--config", self.config)
        self.call("plan", "forge", error="run_factory_prepare")
        self.call("status", "forge", error="deployment_unconfirmed_resume_same_plan")
        self.call("deploy", "forge", "--approve", "deadbeef", error="missing_plan")
        self.call("prepare", "forge", "--feed", self.path, error="private_feed_and_signer_required_together")
        with self.assertRaises(Invalid):
            owned({"StackId": "unrelated", "Tags": []}, "abc")

    def test_signature_before_cloud(self):
        key = self.path / "key"
        pub = self.path / "trust.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519", "-out", key], check=True)
        subprocess.run(["openssl", "pkey", "-in", key, "-pubout", "-out", pub], check=True)
        signer = sha(pub.read_bytes())
        manifest = self.path / "stable.json"
        manifest.write_bytes(encode(dict(host="Darwin-arm64", schema=1)))
        subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", key, "-in", manifest,
                        "-out", self.path / "stable.sig"], check=True)
        for pin, error in [(signer, "incompatible"), ("0"*64, "untrusted")]:
            with self.assertRaisesRegex(Invalid, error):
                verify(self.path, pin)
        manifest.write_bytes(b"{}")
        with self.assertRaisesRegex(Invalid, "bad_linux_signature"):
            verify(self.path, signer)

    def host(self, f, **payload):
        reply = subprocess.run([sys.executable, "-IB", ROOT / "scripts/factory_host.py",
                                base64.b64encode(encode(payload)).decode()], capture_output=True, timeout=60,
                               env=dict(os.environ, MW_HOME=str(f.home)))
        self.assertEqual(reply.returncode, 0, reply.stderr)
        return json.loads(reply.stdout)

    def test_routes_follow_the_required_operation_across_providers(self):
        tracker = test_signals.Routes()
        self.addCleanup(tracker.doCleanups)
        tracker.setUp()
        f = tracker.f
        tracker.route("desk", ["sync", "issue"], provider="github", hosted=True)
        tracker.route("alternate", ["sync"], provider="linear")
        self.assertTrue(f("integrations.sync", id="desk")["complete"])
        need = dict(kind="capability", id="work.read", environment="prod")
        mission = f("mission.set", project="east", id="work", title="Receive work", needs=[need])

        def status():
            count = len(tracker.requests)
            report = self.host(f, op="status", agents=[], slots=1, projects=["east"], routes=["desk", "alternate"])
            self.assertEqual(len(tracker.requests), count)
            self.assertNotIn(tracker.secret, json.dumps(report))
            return report["verified_routes"]

        def bind(route, expected):
            return f("capability.bind", project="east", id=need["id"], environment="prod", expected=expected,
                     source=dict(kind="integration", id=route, action="sync"))

        first = bind("desk", 0)
        self.assertEqual(status(), ["desk"])
        bind("alternate", first["rev"])
        self.assertEqual(status(), [])
        self.assertTrue(f("integrations.sync", id="alternate")["complete"])
        self.assertEqual(status(), ["alternate"])
        self.assertEqual(f("mission.status", project="east", id="work")["missions"][0]["rev"], mission["rev"])
        f("mission.set", project="east", id="receive", title="Hosted intake", needs=[dict(kind="intake")])
        self.assertEqual(status(), ["alternate", "desk"])

    def test_one_route_receipt_cannot_cover_another_required_action(self):
        tracker = test_signals.Routes()
        self.addCleanup(tracker.doCleanups)
        tracker.setUp()
        f = tracker.f
        tracker.route("desk", ["sync", "issue"], provider="github")
        self.assertTrue(f("integrations.sync", id="desk")["complete"])
        mission = dict(project="east", id="work", title="Read and open issues")
        direct = dict(kind="integration", id="desk")
        saved = f("mission.set", **mission, needs=[direct])
        args = dict(op="status", agents=[], slots=1, projects=["east"], routes=["desk"])
        self.assertEqual(self.host(f, **args)["verified_routes"], [])
        f("mission.set", **mission, expected=saved["rev"], needs=[dict(direct, action="sync")])
        self.assertEqual(self.host(f, **args)["verified_routes"], ["desk"])
        f("mission.set", project="east", id="publish", title="Create issues", needs=[dict(direct, action="issue")])
        self.assertEqual(self.host(f, **args)["verified_routes"], [])
        self.assertFalse(tracker.issues)
        f("integrations.send", route="desk", action="issue", key="one", body=dict(title="Follow up"))
        self.assertEqual(self.host(f, **args)["verified_routes"], ["desk"])
        self.assertEqual(len(tracker.issues), 1)
        # A successful read on this route now contradicts a declared restriction.
        f("capability.bind", project="east", id="work.read", environment="private",
          source=dict(kind="integration", id="desk", action="sync"))
        f("mission.set", project="east", id="retire", title="Restrict reads",
          needs=[dict(kind="capability", id="work.read", environment="private", expect="restricted")])
        self.assertEqual(self.host(f, **args)["verified_routes"], [])

    def test_actual_host_status_and_adoption(self):
        f = Factory(self.path / "remote")
        checkout = self.path / "app"
        repo(checkout, {"a.py": "print(1)\n"})
        original = git(checkout, "rev-parse", "HEAD")

        def host(**payload):
            return self.host(f, **payload)

        status = dict(op="status", agents=["codex"], slots=1, projects=["garden"], routes=["unconfigured"])
        before = host(**status)
        self.assertEqual(before["projects"], [dict(name="garden", state="missing")])
        self.assertFalse(before["autonomous"] or before["agents"]["codex"] or before["service"])
        self.assertFalse(before["routes"]["unconfigured"])
        args = dict(op="adopt", project=dict(id="garden", repos=dict(app=str(checkout))),
                    instance=before["instance"], approval="a"*64)
        result = host(**args)
        self.assertEqual(result, dict(project="garden", mirrors=1, gaps=0))
        self.assertEqual(host(**args), result)
        self.assertNotEqual(host(**status)["projects"][0]["state"], "missing")
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), original)
        self.assertFalse(git(checkout, "status", "--porcelain"))
        self.assertEqual(len(f("list", kind="project")), 1)
        self.assertEqual(f("list", kind="grant"), [])
