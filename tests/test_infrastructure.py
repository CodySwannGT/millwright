"""Operator commands stay separate and cannot turn plans into authority."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

from helper import BIN, ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import account_factory
import factory_cloud
import factory_common
import runner_host
from factory_common import Invalid, encode, read, save, sha


class Infrastructure(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.state = self.home / "registry"
        self.file = self.home / "input"

    def cli(self, *args, error=None):
        env = dict(PATH=os.environ["PATH"], HOME=str(self.home), MW_OPERATOR_HOME=str(self.state),
                   MW_HOME=str(self.home / "controller"), AWS_EC2_METADATA_DISABLED="true")
        proc = subprocess.run([BIN, *args], capture_output=True, env=env, timeout=12)
        r = json.loads(proc.stdout)
        self.assertEqual((r["ok"], proc.returncode == 0), (error is None, error is None), r)
        if error:
            self.assertEqual(r["reason"], error)
        self.assertFalse((self.home / "controller").exists())
        return r.get("result")

    def test_disjoint_registries(self):
        c = self.cli("ci", "example", "aws")
        save(self.file, c)
        self.cli("ci", "init", "work", "--config", self.file)
        self.cli("ci", "init", "work", "--config", self.file)
        self.assertEqual(self.cli("ci", "list"), ["work"])
        for kind in ("factory", "foundation", "account"):
            self.assertEqual(self.cli(kind, "list"), [])
        save(self.file, dict(c, slots=4))
        self.cli("ci", "init", "work", "--config", self.file, error="registration_conflict")
        self.cli("ci", "plan", "work", error="prepare_cdk_required")
        self.cli("ci", "activate", "work", "--app-id", "200", error="missing_plan")

    def test_digests_and_uninspected_host(self):
        c = runner_host.example()
        save(self.file, c)
        self.cli("ci", "init", "work", "--config", self.file)
        path = self.state / ".ci/work"
        p = dict(name="work", kind="ci", config=sha(encode(c)), deployable=False)
        digest = sha(encode(p))
        save(path / "plan.json", dict(p, plan_sha256=digest))
        self.cli("ci", "deploy", "work", "--approve", "deadbeef", error="approval_mismatch")
        self.cli("ci", "deploy", "work", "--approve", digest, error="refresh_inspection_and_plan")
        save(path / "plan.json", dict(read(path / "plan.json"), deployable=True))
        self.cli("ci", "deploy", "work", "--approve", digest, error="plan_changed")
        self.assertFalse((path / "intent.json").exists())

    def test_runner_scope(self):
        c = runner_host.example()
        org = dict(c, target="acme", runnerGroupId=5, trustedRepositories=["acme/one"])
        self.assertEqual(runner_host.validate(org, "ci"), org)
        for invalid in (dict(org, runnerGroupId=1), dict(org, trustedRepositories=[]),
                        dict(org, trustedRepositories=["other/team"]), dict(c, label="self-hosted"),
                        dict(c, target="org/../app"), dict(c, githubParameter="/ssm/key"),
                        dict(c, githubParameter="/private/../app"), dict(c, githubKey="secret"),
                        dict(c, slots=True), dict(c, storageGiB=49), dict(c, runnerGroupId=5)):
            with self.subTest(invalid=invalid), self.assertRaises(Invalid):
                runner_host.validate(invalid, "ci")

    def test_unlimited_credits_state_the_most_they_can_add(self):
        c = dict(factory_common.example("aws"), instanceType="t3a.medium", cpuCredits="unlimited", storageGiB=20)
        prices = {"Compute Instance": 0.0376, "Storage": 0.08, "CPU Credits": 0.05}
        asked = []

        def price(c, family, unit, **fields):
            asked.append((family, unit, fields))
            return prices[family]
        with unittest.mock.patch.object(factory_cloud, "price", side_effect=price):
            row = factory_cloud.estimate(c, 2)
            # Two vCPUs busy all month, less the 20 % baseline of each, at 0.05 USD per vCPU-hour.
            self.assertEqual(row["surplus_ceiling_usd"], 58.4)
            self.assertIn("58.4 USD", row["scope"])
            self.assertIn(("CPU Credits", "vCPU-Hours", dict(operatingSystem="Linux", instance="T3A")), asked)
            standard = factory_cloud.estimate(dict(c, cpuCredits="standard"), 2)
        self.assertNotIn("surplus_ceiling_usd", standard)
        self.assertEqual(standard["monthly_usd"], row["monthly_usd"])

    def test_account_and_foundation_boundaries(self):
        token = account_factory.request_token("f" * 64)
        self.assertLessEqual(len("012345678901-" + token), 64)
        self.assertEqual(token, account_factory.request_token("f" * 64))
        legacy = factory_common.example("aws")
        legacy.pop("publicIpv4")
        legacy.pop("cpuCredits")
        self.assertEqual(factory_common.validate(legacy), legacy)  # An older configuration keeps its hash.
        with self.assertRaises(Invalid):
            factory_common.validate(dict(legacy, publicIpv4="false"))
        burstable = dict(legacy, instanceType="t3a.medium")
        for credits in ("standard", "unlimited"):
            self.assertEqual(factory_common.validate(dict(burstable, cpuCredits=credits))["cpuCredits"], credits)
        for invalid in (dict(burstable, cpuCredits="Unlimited"), dict(burstable, cpuCredits=True),
                        dict(legacy, cpuCredits="unlimited"), dict(burstable, instanceType="t4g.medium",
                                                                   cpuCredits="unlimited")):
            with self.subTest(invalid=invalid), self.assertRaises(Invalid):
                factory_common.validate(invalid)
        self.assertEqual(factory_common.validate(dict(legacy, cpuCredits="standard"))["cpuCredits"], "standard")
        network = dict(profile="team", account="012345678901", region="us-east-1", az="us-east-1a")
        self.assertEqual(runner_host.validate(network, "foundation")["cidr"], "10.76.0.0/20")
        for cidr in ("0.0.0.0/0", "172.15.0.0/20", "10.0.2.0/20", "10.0.0.0/24"):
            with self.assertRaises(Invalid):
                runner_host.validate(dict(network, cidr=cidr), "foundation")
        save(self.file, network)
        self.cli("account", "plan", "team", "--config", self.file, error="account_fields_required")
        self.cli("foundation", "plan", "../team", "--config", self.file, error="invalid_name")
        ou = "ou-abcd-12345678"
        baseline = dict(target=ou, name="AWSControlTowerBaseline", status="SUCCEEDED", inheritance_drift="IN_SYNC")
        self.assertTrue(account_factory.enrolled(dict(baselines=[baseline]), ou))
        self.assertFalse(account_factory.enrolled(dict(baselines=[baseline]), "012345678901"))
        self.assertFalse(account_factory.enrolled(dict(baselines=[dict(baseline, inheritance_drift=None)]), ou))
        self.assertFalse(account_factory.enrolled(dict(baselines=None), ou))
