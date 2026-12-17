"""Optional factory access. Exercise real local validation, encryption and the operator command boundary."""

import base64
import gzip
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from helper import BIN, ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import factory_access as access
from factory_common import Invalid, encode, example, read, save, sha


def key(value):
    return "ssh-ed25519 " + base64.b64encode(
        bytes.fromhex("0000000b7373682d6564323535313900000020") + bytes([value]) * 32).decode()


class FactoryAccess(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.base = Path(home.name).resolve()
        self.path = self.base / "forge"
        self.path.mkdir(mode=0o700)
        self.c = example("aws")
        self.r = dict(name="forge", instance="i-01234567890123456", controller="a"*32,
                      plan_sha256="b"*64, config=sha(encode(self.c)), private_ip="10.0.0.15")
        self.cfg = dict(sshKey=key(1), rex=True, tailscaleLogin="owner@example.org", tailnet="example.org")
        save(self.path / "factory.json", self.c)
        save(self.path / "deployment.json", self.r)
        save(self.base / "input", self.cfg)

    def cli(self, *args, error=None):
        p = subprocess.run([BIN, "factory", *args], capture_output=True, timeout=10,
                           env=dict(os.environ, MW_OPERATOR_HOME=str(self.base), HOME=str(self.base),
                                    AWS_EC2_METADATA_DISABLED="true", MW_HOME=str(self.base / "unused")))
        self.assertFalse((self.base / "unused").exists())
        reply = json.loads(p.stdout)
        self.assertEqual((reply["ok"], p.returncode == 0), (not error, not error), reply)
        if error:
            self.assertEqual(reply["reason"], error)
        return reply.get("result")

    def test_preview_without_cloud_and_scope(self):
        self.assertEqual(self.cli("example", "access"), dict(sshKey="", rex=False, tailscaleLogin="", tailnet=""))
        args = ["access", "forge", "--config", self.base / "input"]
        result = self.cli(*args)
        self.assertEqual(result["proposal"]["script"], sha(access.SCRIPT.read_bytes()))
        self.assertEqual(result["proposal"]["ssh_key_sha256"], sha(key(1).encode()))
        self.assertNotIn(key(1), json.dumps(result))
        self.cli(*args, "--login", error="approved_login_required")
        self.cli("access", "forge", "--disable", error="no_managed_access")
        for changed in (dict(sshKey=key(2)), dict(tailnet="elsewhere.org"), dict(rex=False)):
            save(self.base / "input", dict(self.cfg, **changed))
            self.cli(*args, "--approve", result["plan_sha256"], error="approval_mismatch")
        self.assertFalse((self.path / "access.json").exists())
        save(self.path / "deployment.json", dict(self.r, config="c"*64))
        self.cli(*args, error="run_factory_status")
        save(self.path / "factory.json", example("ssh"))
        self.cli(*args, error="aws_only")

    def test_no_implicit_access_or_credential_fields(self):
        self.assertEqual(access.readiness(self.path, self.c, self.r), {})
        self.assertFalse(access.settings(dict(sshKey=key(1)))["rex"])
        for bad in (dict(sshKey="not-a-key"), dict(sshKey=key(1)+"\n"+key(2)), dict(rex=1),
                    dict(tailscaleLogin=""), dict(tailnet=""), dict(tailnet="net\nexit"),
                    dict(authKey="private"), dict(tailscaleParameter="/secret"), dict(sshKey="")):
            with self.subTest(bad=tuple(bad)), self.assertRaises(Invalid):
                access.settings(dict(self.cfg, **bad))
        existing = dict(self.c, sshKey=key(2))
        save(self.path / "deployment.json", dict(self.r, config=sha(encode(existing))))
        with self.assertRaisesRegex(Invalid, "access_managed_by_bootstrap"):
            access.access(self.path, existing, self.cfg, None)

    def test_exact_host_and_inbound_guard(self):
        host = dict(InstanceId=self.r["instance"], PrivateIpAddress=self.r["private_ip"],
                    VpcId=self.c["vpc"], SubnetId=self.c["subnet"], State=dict(Name="running"),
                    NetworkInterfaces=[dict(Groups=[dict(GroupId=g)]) for g in ("a", "b")])
        groups = [dict(GroupId=g, IpPermissions=[]) for g in ("a", "b")]

        def check(machine, policies):
            with patch.object(access.cloud, "aws", side_effect=[
                    dict(Reservations=[dict(Instances=[machine])]), dict(SecurityGroups=policies)]):
                access.no_ingress(self.c, self.r)
        check(host, groups)
        for bad in (groups[:1], [groups[0], dict(groups[1], IpPermissions=[dict(FromPort=22)])]):
            with self.assertRaisesRegex(Invalid, "inbound_rules"):
                check(host, bad)
        with self.assertRaisesRegex(Invalid, "host_changed"):
            check(dict(host, VpcId="vpc-other"), groups)

    def test_approved_script_and_recovery(self):
        def call(raw, approval=None):
            return access.access(self.path, self.c, raw, approval)
        digest = call(self.cfg)["plan_sha256"]
        pending = dict(state="pending", ip="", hostKey=key(2), sealed="")
        ready = dict(pending, state="ready", ip="100.90.5.4")
        with patch.object(access.cloud, "identity"), patch.object(access, "no_ingress"), \
                patch.object(access.cloud, "remote", side_effect=[
                    Invalid("ssm_outcome_unknown"), pending.copy(), pending.copy(), ready.copy(), ready.copy(),
                    dict(ready, hostKey=key(3)), dict(ready, ip="203.0.113.5"), dict(state="disabled")]) as remote:
            with self.assertRaisesRegex(Invalid, "unknown"):
                call(self.cfg, digest)
            self.assertEqual(read(self.path / "access.json")["state"], "unconfirmed")
            self.assertEqual(call(self.cfg, digest)["state"], "pending")
            self.assertIsNone(access.readiness(self.path, self.c, self.r)["tailscale"])
            self.assertEqual(call(self.cfg, digest)["state"], "ready")
            self.assertEqual(access.readiness(self.path, self.c, self.r), dict(rex=True, ssh=True, tailscale=True))
            with self.assertRaisesRegex(Invalid, "changed_ssh_host_key"):
                call(self.cfg, digest)
            with self.assertRaisesRegex(Invalid, "invalid_tailscale_address"):
                call(self.cfg, digest)
            with self.assertRaisesRegex(Invalid, "disable_existing"):
                call(dict(self.cfg, sshKey=key(4)))
            with self.assertRaisesRegex(Invalid, "approval_mismatch"):
                call(None, digest)
            self.assertEqual(call(None, call(None)["plan_sha256"]), dict(state="disabled"))
            self.assertFalse((self.path / "access.json").exists())
            self.assertEqual(read(self.path / "deployment.json"), self.r)
            cmd = remote.call_args_list[0].args[-1]
            self.assertNotIn("PRIVATE KEY", cmd)
            self.assertNotIn("https://", cmd)
            self.assertLess(len(cmd), 16000)
            packed = re.search(r"echo (\S+) \| base64 -d \| gzip", cmd)[1]
            self.assertEqual(gzip.decompress(base64.b64decode(packed)), access.SCRIPT.read_bytes())
            self.assertIn(sha(access.SCRIPT.read_bytes()), cmd)
            self.assertIn(" status ", remote.call_args_list[2].args[-1])
            self.assertIn(" disable ", remote.call_args_list[-1].args[-1])

    def test_login_envelope_and_origin(self):
        if not shutil.which("age") or not shutil.which("age-keygen"):
            # The optional operator tools are absent from minimal Linux installations.
            with patch.object(access, "run", return_value=b"https://login.tailscale.com.evil.example/a/abcdefgh"):
                with self.assertRaisesRegex(Invalid, "unrecognized"):
                    access.browser("unused", "")
            return
        private = self.base / "age"
        subprocess.run(["age-keygen", "-o", private], check=True, capture_output=True)
        public = subprocess.check_output(["age-keygen", "-y", private]).decode().strip()
        for url in ("https://login.tailscale.com/a/0123456789abcdef", "https://elsewhere.invalid/a/0123456789abcdef",
                    "https://login.tailscale.com/a/0123456789abcdef?next=bad"):
            payload = subprocess.check_output(["age", "-r", public], input=url.encode())
            with patch.object(access.webbrowser, "open", return_value=True) as opened:
                if "elsewhere" in url or "?" in url:
                    with self.assertRaisesRegex(Invalid, "unrecognized"):
                        access.browser(private, base64.b64encode(payload))
                    opened.assert_not_called()
                else:
                    access.browser(private, base64.b64encode(payload))
                    opened.assert_called_once_with(url, new=2)
