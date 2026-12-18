"""Offline operator boundaries for the dedicated gateway."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch

from helper import BIN, ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import gateway_cloud as gateway
import release
from factory_common import Invalid, encode, read, save, sha


class GatewayCloud(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.registry = self.home / "operator"
        self.net = self.registry / ".foundation/gateway-net"
        self.net.mkdir(parents=True, mode=0o700)
        self.registry.chmod(0o700)
        self.path = self.registry / ".gateway/vault"
        self.config = self.home / "input"
        self.raw = gateway.example()
        save(self.config, self.raw)
        self.foundation(False)

    def foundation(self, public):
        c = dict(account="012345678901", profile="isolated", publicIpv4=public, cidr="10.76.0.0/20",
                 region="us-east-1", az="us-east-1b")
        p = dict(kind="foundation", target=c, name=self.net.name, config=sha(encode(c)))
        approval = sha(encode(p))
        r = dict(plan_sha256=approval, config=p["config"], state="running", id="foundation-stack",
                 network=dict(AvailabilityZone=c["az"], Bucket="private-artifacts", SubnetId="subnet-12345678",
                              VpcId="vpc-12345678"))
        save(self.net / "config.json", c)
        save(self.net / "plan.json", dict(p, plan_sha256=approval))
        save(self.net / "deployment.json", r)

    def cli(self, *args, error=None):
        env = dict(PATH=os.environ["PATH"], HOME=str(self.home), MW_OPERATOR_HOME=str(self.registry),
                   AWS_EC2_METADATA_DISABLED="true", MW_HOME=str(self.home / "controller"))
        p = subprocess.run([BIN, "gateway", "aws", *args],
                           env=env, capture_output=True, timeout=12)
        result = json.loads(p.stdout)
        self.assertEqual((result["ok"], p.returncode == 0), (not error, not error), result)
        if error:
            self.assertEqual(result["reason"], error)
        self.assertFalse((self.home / "controller").exists())
        return result.get("result")

    def test_registration_binds_approved_network_without_invoking_aws(self):
        self.assertEqual(self.cli("example"), self.raw)
        r = self.cli("init", "vault", "--config", self.config)
        self.assertEqual(r["target"]["account"], "012345678901")
        self.assertEqual(r["target"]["profile"], "isolated")
        self.assertEqual(r["target"]["storageGiB"], 16)
        self.assertEqual(r["target"]["instanceType"], "t3a.micro")
        self.assertEqual(self.cli("list"), ["vault"])
        self.assertEqual(self.cli("init", "vault", "--config", self.config), r)
        self.cli("plan", "vault", error="prepare_gateway_first")
        save(self.config, dict(self.raw, peers=["10.81.2.1/32"]))
        self.cli("init", "vault", "--config", self.config, error="registration_conflict")
        save(self.net / "plan.json", dict(read(self.net / "plan.json"), name="moved"))
        self.cli("plan", "vault", error="plan_changed")

    def test_subnet_reserved_addresses_and_excess_scope(self):
        for patch in [dict(ami="junk"), dict(account="000000000000"), dict(foundation="../other"),
                      dict(publicIpv4=True), dict(secret="forbidden"), dict(peers=[]),
                      dict(peers=self.raw["peers"] * 2), dict(privateIp="10.76.0.3"),
                      dict(privateIp="10.76.7.255"), dict(privateIp="10.76.8.10")]:
            with self.subTest(patch=patch), self.assertRaises(Invalid):
                gateway.resolve(self.registry, dict(self.raw, **patch))
        for peer in ("0.0.0.0/0", "8.8.8.8/32", "10.75.0.1", "10.75.0.0/24", "127.0.0.1/32",
                     "10.76.8.22/32", "10.01.2.3/32", "::1/128", "169.254.169.254/32", "10.80.0.10/32\n"):
            with self.subTest(peer=peer), self.assertRaises(Invalid):
                gateway.resolve(self.registry, dict(self.raw, peers=[peer]))
        self.foundation(True)
        c, _ = gateway.resolve(self.registry, dict(self.raw, privateIp="10.76.8.10"))
        self.assertTrue(c["publicIpv4"])
        self.assertEqual(c["subnetCidr"], "10.76.8.0/24")
        with self.assertRaises(Invalid):
            gateway.resolve(self.registry, self.raw)

    def test_existing_workload_in_gateway_account_blocks_preflight(self):
        c, _ = gateway.resolve(self.registry, self.raw)
        for file in (self.registry / "one/factory.json", self.registry / ".ci/two/config.json"):
            file.parent.mkdir(parents=True)
            save(file, dict(account=c["account"]))
            with self.assertRaisesRegex(Invalid, "dedicated_gateway_account_required"):
                gateway.vacant(self.registry, c)
            file.unlink()

    def test_reject_live_ssh_public_ingress_and_host_drift(self):
        c, _ = gateway.resolve(self.registry, self.raw)
        eni = dict(PrivateIpAddress=c["privateIp"], VpcId=c["vpc"], SubnetId=c["subnet"],
                   Groups=[dict(GroupId="sg-pinned")])
        host = dict(NetworkInterfaces=[eni], InstanceType="t3a.micro", ImageId=c["ami"], State=dict(Name="running"),
                    MetadataOptions=dict(HttpTokens="required", HttpPutResponseHopLimit=1))
        rule = dict(IpProtocol="tcp", FromPort=8443, ToPort=8443, IpRanges=[dict(CidrIp=c["peers"][0])])
        group = dict(GroupId="sg-pinned", VpcId=c["vpc"], IpPermissions=[rule])
        gateway.verify_host(c, host, group)
        for rules in ([], [rule, dict(rule, FromPort=22, ToPort=22)], [dict(rule, IpProtocol="-1")],
                      [dict(rule, UserIdGroupPairs=[dict(GroupId="sg-untrusted")])],
                      [dict(rule, IpRanges=[dict(CidrIp="0.0.0.0/0")])], [dict(rule, Ipv6Ranges=[dict(CidrIpv6="::/0")])]):
            with self.assertRaisesRegex(Invalid, "gateway_ingress_changed"):
                gateway.verify_host(c, host, dict(group, IpPermissions=rules))
        for changes in (dict(InstanceType="t3a.large"), dict(KeyName="extra"), dict(PublicIpAddress="198.51.100.1"),
                        dict(MetadataOptions=dict(HttpTokens="optional"))):
            with self.assertRaisesRegex(Invalid, "host_changed"):
                gateway.verify_host(c, dict(host, **changes), group)

    def test_deploy_wrong_digest_unverified_plan_and_historical_receipt(self):
        c = self.cli("init", "vault", "--config", self.config)["target"]
        p = dict(name="vault", kind="gateway", target=c, config=sha(encode(c)), deployable=False)
        digest = sha(encode(p))
        save(self.path / "plan.json", dict(p, plan_sha256=digest))
        self.cli("deploy", "vault", "--approve", "bad", error="approval_mismatch")
        self.cli("deploy", "vault", "--approve", digest, error="refresh_inspection_and_plan")
        save(self.path / "plan.json", dict(p, plan_sha256=digest, deployable=True))
        self.cli("deploy", "vault", "--approve", digest, error="plan_changed")
        self.assertFalse((self.path / "intent.json").exists())
        p.update(deployable=True)
        digest = sha(encode(p))
        save(self.path / "plan.json", dict(p, plan_sha256=digest))
        save(self.path / "deployment.json", dict(plan_sha256=digest, instance="i-12345678"))
        self.assertTrue(self.cli("deploy", "vault", "--approve", digest)["replayed"])

    def test_reject_tampered_signed_feed_and_wrong_pin(self):
        self.cli("init", "vault", "--config", self.config)
        feed = self.home / "feed"
        feed.mkdir()
        key = self.home / "throwaway.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519", "-out", key], check=True)
        subprocess.run(["openssl", "pkey", "-in", key, "-pubout", "-out", feed / "trust.pem"], check=True)
        signer = sha((feed / "trust.pem").read_bytes())
        meta = dict(signer=signer, host="Linux-x86_64", schema=1, channel="stable", dirty=False,
                    version="millwright " + gateway.VERSION, expires=int(time.time()) + 86400, sha256="a" * 64)
        save(feed / "stable.json", meta)
        subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", key,
                        "-in", feed / "stable.json", "-out", feed / "stable.sig"], check=True)
        save(feed / (meta["sha256"] + ".tar.gz"), b"altered")
        args = ("prepare", "vault", "--feed", feed)
        self.cli(*args, error="private_feed_and_signer_required_together")
        self.cli(*args, "--signer", "b" * 64, error="untrusted_linux_signer")
        self.cli(*args, "--signer", signer, error="linux_package_mismatch")
        save(feed / "stable.json", dict(meta, sha256="0" * 64))
        self.cli(*args, "--signer", signer, error="bad_linux_signature")
        self.assertFalse((self.path / "prepared.json").exists())

    def upgraded(self, original="0.5.0"):
        c = self.cli("init", "vault", "--config", self.config)["target"]
        self.enterContext(patch.dict(os.environ, MW_OPERATOR_HOME=str(self.registry)))
        # A real signed feed, staged executable and separate installation record.
        feed = self.home / "feed"
        feed.mkdir()
        key = self.home / "key"
        subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519", "-out", key], check=True)
        public = subprocess.check_output(["openssl", "pkey", "-in", key, "-pubout"])
        save(feed / "trust.pem", public)
        signer = sha(public)
        prefix = self.home / "opt/mw-gateway"
        stage = self.home / "tree"
        (stage / "bin").mkdir(parents=True)
        (stage / "bin/millwright").write_bytes(b"staged binary")
        (stage / "bin/millwright").chmod(0o555)
        with tarfile.open(feed / "archive", "w:gz") as archive:
            archive.add(stage / "bin/millwright", "bin/millwright")
        package = sha((feed / "archive").read_bytes())
        self.archive = feed / (package + ".tar.gz")
        (feed / "archive").rename(self.archive)
        tree = prefix / "versions" / package
        tree.parent.mkdir(parents=True)
        stage.rename(tree)
        self.executable = tree / "bin/millwright"
        self.link = self.home / "usr/local/bin/millwright"
        self.link.parent.mkdir(parents=True)
        self.link.symlink_to(self.executable)
        version = "millwright " + gateway.VERSION
        meta = dict(signer=signer, host="Linux-x86_64", schema=1, channel="stable", dirty=False,
                    version=version, expires=int(time.time()) + 86400, sha256=package, sequence=17,
                    files=release.inventory(tree))
        save(feed / "stable.json", meta)
        subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", key, "-in", feed / "stable.json",
                        "-out", feed / "stable.sig"], check=True)
        save(prefix / "install.json", dict(keys={signer: public.decode()}, revoked=[], channel="stable",
                                          desired=package, installed=package, sequence=17))
        host = self.home / "etc/mw-gateway/host.json"
        host.parent.mkdir(parents=True)
        save(host, dict(version=version, package=package, signer=signer, privateIp=c["privateIp"]))
        systemctl = self.home / "systemctl"
        systemctl.write_text("#!/bin/sh\necho 0\n")
        systemctl.chmod(0o700)

        caller = "arn:aws:sts::012345678901:assumed-role/Owner/"
        p = dict(name="vault", kind="gateway", target=c, config=sha(encode(c)), signer=signer, version=original,
                 inspection=dict(caller=caller + "setup"))
        digest = sha(encode(p))
        save(self.path / "plan.json", dict(p, plan_sha256=digest))
        save(self.path / "deployment.json", dict(plan_sha256=digest, version=p["version"], instance="i-12345678",
                                                 private_ip=c["privateIp"], config=p["config"]))
        self.state = dict(host_ready=True, active=False, enabled=False, privateIp=c["privateIp"], version=version,
                          public="MCowBQYDK2VwAyEA" + "a"*43 + "=", bws="bws 2.1.0",
                          certificate="-----BEGIN CERTIFICATE-----\n" + "A"*160 + "\n-----END CERTIFICATE-----\n")
        save(self.path / "status.json", dict(self.state, version="millwright " + original, instance="i-12345678"))

        def observe(config, receipt, command):
            if command != gateway.probe(None):
                # Run the entire read-only SSM verifier against the isolated fixture.
                code = command.removesuffix("exec " + gateway.probe(None)).replace("/usr/bin/python3", sys.executable)
                for part in ("/etc/mw-gateway", "/opt/mw-gateway", "/usr/local/bin/millwright"):
                    code = code.replace(part, str(self.home) + part)
                if subprocess.run(["/bin/sh", "-c", code], env={"PATH": str(self.home)}, capture_output=True).returncode:
                    raise Invalid("ssm_operation_failed")
            return self.state

        self.enterContext(patch.object(gateway.cloud, "remote", side_effect=observe))
        self.enterContext(patch.object(gateway.cloud, "confirm"))
        self.enterContext(patch.object(gateway, "verify_host"))
        self.enterContext(patch.object(gateway.cloud, "aws", return_value=dict(SecurityGroups=[{}],
            Reservations=[dict(OwnerId=c["account"], Instances=[dict(InstanceId="i-12345678",
                                                                     SecurityGroups=[dict(GroupId="group")])])])))
        self.who = dict(caller=caller + "renewed")
        self.enterContext(patch.object(gateway.cloud, "identity", return_value=self.who))
        return ("reconcile", "vault", "--feed", str(feed))

    def command(self, *args):
        with patch.object(sys, "argv", ["gateway", *args]):
            return gateway.main()

    def test_reconcile_signed_upgrade(self):
        args = self.upgraded()
        immutable = {x: x.read_bytes() for x in (self.path / "deployment.json", self.path / "plan.json")}
        with self.assertRaisesRegex(Invalid, "host_config_mismatch"):
            self.command("status", "vault")
        preview = self.command(*args)
        self.assertFalse((self.path / "reconciliation.json").exists())
        with self.assertRaisesRegex(Invalid, "approval_mismatch"):
            self.command(*args, "--approve", "bad")
        approval = preview["plan_sha256"]
        for _ in range(2):
            result = self.command(*args, "--approve", approval)
            self.assertEqual(result["reconciliation"], approval)
        self.assertEqual(read(self.path / "reconciliation.json"), preview)
        self.assertEqual(self.command("status", "vault")["package"], preview["package"])
        self.assertEqual({x: x.read_bytes() for x in immutable}, immutable)
        self.executable.chmod(0o444)
        with self.assertRaisesRegex(Invalid, "ssm_operation_failed"):
            self.command("policy", "vault", "--config", str(self.config))
        self.executable.chmod(0o555)
        save(self.executable, b"changed binary")
        self.executable.chmod(0o555)
        with self.assertRaisesRegex(Invalid, "ssm_operation_failed"):
            self.command("status", "vault")
        save(self.path / "reconciliation.json", dict(preview, instance="other"))
        with self.assertRaisesRegex(Invalid, "invalid_gateway_receipt"):
            self.command("status", "vault")

    def test_reconcile_denies_drift(self):
        args = self.upgraded()
        approval = self.command(*args)["plan_sha256"]
        self.state["public"] = "MCowBQYDK2VwAyEA" + "b"*43 + "="
        with self.assertRaisesRegex(Invalid, "gateway_identity_changed"):
            self.command(*args, "--approve", approval)
        self.link.unlink()
        self.link.symlink_to(self.archive)
        with self.assertRaisesRegex(Invalid, "ssm_operation_failed"):
            self.command(*args)
        self.who["caller"] = "arn:aws:sts::012345678901:assumed-role/Other/renewed"
        with self.assertRaisesRegex(Invalid, "gateway_operator_changed"):
            self.command(*args)
        self.archive.write_bytes(b"wrong package")
        with self.assertRaisesRegex(Invalid, "linux_package_mismatch"):
            self.command(*args)
        self.assertFalse((self.path / "reconciliation.json").exists())

    def test_reconcile_rejects_initial_downgrade(self):
        args = self.upgraded("999.0.0")
        with self.assertRaisesRegex(Invalid, "gateway_rollback"):
            self.command(*args)
