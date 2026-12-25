"""Temporary AWS roles on an isolated gateway. No cloud account or user profile required."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import select
import shlex
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from helper import BIN, ROOT

sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "engine")]
from factory_common import Invalid, encode, sha
import capabilities
from core import Error
import gateway_aws as issuer
import gateway_host as host
import gateway_remote as remote
import gateway_service

AWS = dict(profile="observe", region="us-east-1", role="arn:aws:iam::123456789012:role/team/Reader", role_id="AROA" + "A" * 17)
SCOPE = dict(purpose="millwright-aws-session-v1", instance="f" * 32, project="test", environment="lab",
             subject="laptop", binding="e" * 32, operation="observe")
ACTOR = "mtls:" + "0" * 64
ORG, PROJECT, ITEM = [str(uuid.uuid4()) for _ in range(3)]


def operation(**kw):
    return dict(auth="aws-role", fields={}, scope=dict(SCOPE, **kw), aws=AWS)


def policy(*ops):
    return dict(schema=2, expires=int(time.time()) + 7200, provider=dict(kind="ec2"), operations=list(ops),
                remote=dict(clients={op["scope"]["subject"]: dict(kind="mtls") for op in ops}))


def credentials(delta=1800):
    return dict(AccessKeyId="ASIA" + "X" * 16, SecretAccessKey="T" * 40, SessionToken=secrets.token_hex(80),
                Expiration=datetime.fromtimestamp(time.time() + delta, timezone.utc).isoformat())


class Role(unittest.TestCase):
    def test_dedicated_issuer(self):
        p = policy(operation())
        host.validate(p)
        for d in (dict(role="arn:aws:iam::123456789012:user/u"), dict(role_id="u"),
                  dict(region="--endpoint-url"), dict(duration=3600), dict(role=AWS["role"] + "\n"),
                  dict(profile="evil]"), dict(profile="d\nregion=prod")):
            with self.assertRaises(Invalid):
                host.validate(policy(dict(operation(), aws=dict(AWS, **d))))
        for d in (dict(secret=ITEM), dict(fields=dict(value=["SessionToken"])), dict(auth="none"),
                  dict(scope=dict(SCOPE, purpose="millwright-capability-v1")),
                  dict(scope=dict(SCOPE, operation="UPPER"))):
            with self.assertRaises(Invalid):
                host.validate(policy(dict(operation(), **d)))
        with self.assertRaises(Invalid):
            host.validate(policy(operation(), dict(operation(operation="read"), auth="none", url="https://example.com")))
        with self.assertRaises(Invalid):
            host.validate(dict(p, remote=dict(clients=dict(laptop=dict(kind="github")))))
        with self.assertRaisesRegex(Invalid, "duplicate_aws_profile"):
            host.validate(policy(operation(), operation(operation="also")))
        host.validate(policy(operation(), dict(operation(operation="also"), aws=dict(AWS, profile="second"))))
        local = dict(p, schema=1, socket="/tmp/denied")
        del local["remote"]
        with self.assertRaises(Invalid):
            host.validate(local)
        with self.assertRaisesRegex(Invalid, "managed_gateway_blocks_metadata"):
            gateway_service.proposal(p, {})

    def test_exact_request(self):
        op = operation()
        request = dict(op="aws-session", operation="observe", grant=sha(encode(issuer.grant(op))))
        self.assertTrue(issuer.allowed(request, op, ACTOR))
        for d in (dict(op="call"), dict(grant="f" * 64), dict(role=AWS["role"]), dict(operation="other")):
            self.assertFalse(issuer.allowed(dict(request, **d), op, ACTOR))
        for actor in (None, "github:111", "mtls:"):
            self.assertFalse(issuer.allowed(request, op, actor))
        for d in (dict(binding="a" * 32), dict(subject="mini"), dict(instance="d" * 32), dict(project="other")):
            self.assertFalse(issuer.allowed(request, operation(**d), ACTOR))

    def test_source_is_not_a_fallback(self):
        with patch.object(issuer, "_sts") as sts:
            for provider, data in [({"kind": "ec2"}, "{}"), ({"kind": "bitwarden"}, None),
                                   ({"kind": "bitwarden"}, "{}"), ({"kind": "bitwarden"}, '{"AccessKeyId":1}')]:
                with self.assertRaises(Invalid):
                    issuer.issue(operation(), provider, data, ACTOR, 7, time.time() + 7200)
            with self.assertRaises(Invalid):
                issuer.issue(operation(), {"kind": "ec2"}, None, ACTOR, 7, time.time() + 1800)
            sts.assert_not_called()

    def test_both_sts_answers_must_match(self):
        session = "mw-" + "0" * 24 + "-7"
        user = dict(Arn=f"arn:aws:sts::123456789012:assumed-role/Reader/{session}",
                    AssumedRoleId=AWS["role_id"] + ":" + session)
        caller = dict(Arn=user["Arn"], UserId=user["AssumedRoleId"], Account="123456789012")
        first = dict(AssumedRoleUser=user, Credentials=credentials())

        def issue(a, b):
            with patch.object(issuer, "_sts", side_effect=[a, b]) as sts:
                answer = issuer.issue(operation(), {"kind":"ec2"}, None, ACTOR, 7, time.time() + 7200)
                self.assertEqual(sts.call_args_list[0].args[1], {})
                self.assertEqual(sts.call_args_list[1].args[1]["AWS_SESSION_TOKEN"], a["Credentials"]["SessionToken"])
                return answer

        self.assertEqual(issue(first, caller)["credentials"]["AccessKeyId"], first["Credentials"]["AccessKeyId"])
        for name in caller:
            with self.assertRaises(Invalid):
                issue(first, dict(caller, **{name: caller[name] + "z"}))
        for name in user:
            with self.assertRaises(Invalid):
                issue(dict(first, AssumedRoleUser=dict(user, **{name: "other"})), caller)
        for c in (credentials(-1), credentials(3600), dict(credentials(), SessionToken=""),
                  dict(credentials(), Expiration="2020-12-11T00:00:00"), dict(credentials(), extra=True)):
            with self.assertRaises(Invalid):
                issue(dict(first, Credentials=c), caller)


# Stand-ins verify the two CLI contracts and deliberately echo sensitive material on stderr.
VAULT = '''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
root = Path(__file__).parent
item = json.loads((root / "item").read_bytes())
assert sys.argv[1:] == ["secret","get",item["id"],"--output","json"]
assert os.environ["BWS_ACCESS_TOKEN"] == (root / "access").read_text()
print(item["value"], file=sys.stderr)
print(json.dumps(item))
'''

STS = '''#!/usr/bin/env python3
from datetime import datetime, timezone
import json, os, sys, time
from pathlib import Path
root = Path(__file__).parent
assert Path.home().resolve() == Path.cwd() and not Path.home().stat().st_mode & 0o077
assert os.environ["AWS_CONFIG_FILE"] == os.environ["AWS_SHARED_CREDENTIALS_FILE"] == os.devnull
assert not any(k in os.environ for k in ("AWS_PROFILE","AWS_ENDPOINT_URL","BWS_ACCESS_TOKEN","MW_HOME","HTTPS_PROXY"))
assert os.environ["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"] == "true"
assert os.environ["AWS_EC2_METADATA_V1_DISABLED"] == "true"
assert sys.argv[1:11] == ["--no-cli-pager","--region","us-east-1","--output","json","--cli-connect-timeout","3","--cli-read-timeout","6","sts"]
cred = json.loads((root / "temporary").read_bytes())
print(cred, file=sys.stderr)
if sys.argv[11] == "assume-role":
    if (root / "native").exists():
        assert "AWS_SECRET_ACCESS_KEY" not in os.environ and os.environ["AWS_EC2_METADATA_DISABLED"] == "false"
    else:
        source = json.loads(json.loads((root / "item").read_bytes())["value"])
        assert os.environ["AWS_ACCESS_KEY_ID"] == source["AccessKeyId"]
        assert os.environ["AWS_SECRET_ACCESS_KEY"] == source["SecretAccessKey"]
        assert "AWS_SESSION_TOKEN" not in os.environ and os.environ["AWS_EC2_METADATA_DISABLED"] == "true"
    session = sys.argv[17]
    assert sys.argv[12:] == ["--role-arn","arn:aws:iam::123456789012:role/team/Reader","--external-id",
                             "e"*32,"--role-session-name",session,"--duration-seconds","1800"]
    (root / "session").write_text(session)
    cred["Expiration"] = datetime.fromtimestamp(time.time()+1800, timezone.utc).isoformat()
    result = dict(Credentials=cred)
else:
    assert sys.argv[11:] == ["get-caller-identity"]
    assert os.environ["AWS_SESSION_TOKEN"] == cred["SessionToken"]
    assert os.environ["AWS_EC2_METADATA_DISABLED"] == "true"
    session = (root / "session").read_text()
    result = dict(Account="123456789012")
uid = "AROA"+"A"*17+":"+session
arn = "arn:aws:sts::123456789012:assumed-role/Reader/"+session
if "Credentials" in result:
    result.update(AssumedRoleUser=dict(Arn=arn, AssumedRoleId=uid))
else:
    result.update(Arn=arn, UserId=uid)
    if (root / "drift").exists():
        result.update(Account="987654321098")
    if (root / "revoke").exists():
        (root / "gateway" / "policy.json").write_text("{}")
print(json.dumps(result))
'''


def write(path, data, mode=0o600):
    path.write_bytes(data if isinstance(data, bytes) else encode(data))
    path.chmod(mode)


class Exchange(unittest.TestCase):
    def setup_gateway(self, native=False):
        tmp = tempfile.TemporaryDirectory(prefix="mw roles ")
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name).resolve()
        self.env = dict(os.environ, PATH=str(root) + os.pathsep + os.environ["PATH"], AWS_PROFILE="wrong",
                        AWS_ACCESS_KEY_ID="ambient", AWS_SECRET_ACCESS_KEY="ambient", AWS_SESSION_TOKEN="ambient",
                        AWS_ENDPOINT_URL="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1")
        self.access = secrets.token_hex(48)
        self.source = secrets.token_hex(20)
        self.temp = credentials()
        self.forbidden = [v.encode() for v in (self.access, self.source, self.temp["SessionToken"], self.temp["SecretAccessKey"])]
        self.home = root / "gateway"
        self.cmd("init", "--home", self.home)
        self.policy = p = policy(operation(), operation(subject="mini", operation="measure"))
        for client in p["remote"]["clients"]:
            p["remote"]["clients"][client] = self.cmd("identity", "--home", root / client)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            p["remote"].update(address="127.0.0.1", port=s.getsockname()[1])
        key, cert = self.home / "tls.key", self.home / "tls.pem"
        subprocess.run(["openssl", "req", "-newkey", "rsa:2048", "-x509", "-nodes", "-days", "1", "-subj", "/CN=gateway",
                        "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", key, "-out", cert], capture_output=True, check=True)
        key.chmod(0o600)
        cert.chmod(0o600)
        if native:
            (root / "native").touch()
        else:
            p.update(provider=dict(kind="bitwarden", organization=ORG, project=PROJECT))
            for op in p["operations"]:
                op.update(secret=ITEM)
            write(self.home / "access-token", self.access.encode())
            write(root / "access", self.access.encode())
            self.rotate()
        write(root / "bws", VAULT.encode(), 0o700)
        write(root / "aws", STS.encode(), 0o700)
        write(root / "temporary", self.temp)
        self.start()

    def rotate(self):
        self.source = secrets.token_hex(20)
        self.forbidden.append(self.source.encode())
        pair = dict(AccessKeyId="AKIA" + "Z" * 16, SecretAccessKey=self.source)
        write(self.root / "item", dict(organizationId=ORG, projectId=PROJECT, id=ITEM, value=encode(pair).decode()))

    def clean(self, data):
        self.assertFalse(any(v in data for v in self.forbidden), "credentials escaped")

    def cmd(self, *args, error=False, raw=False):
        p = subprocess.run([BIN, "gateway", *args], capture_output=True, timeout=12, env=self.env)
        self.clean(p.stdout + p.stderr)
        self.assertEqual(p.returncode, int(error), p.stderr)
        return p.stdout if raw or error else json.loads(p.stdout)["result"]

    def start(self):
        write(self.home / "policy.json", self.policy)
        args = ["--home", self.home]
        self.digest = self.cmd("plan", *args)["plan_sha256"]
        server = subprocess.Popen([BIN, "gateway", "serve", *args, "--approve", self.digest],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env)

        def stop():
            if server.poll() is None:
                server.terminate()
            out, err = server.communicate(timeout=5)
            self.clean(out + err)
            self.assertFalse(err)

        self.addCleanup(stop)
        self.assertTrue(select.select([server.stdout], [], [], 8)[0])
        self.assertTrue(json.loads(server.stdout.readline())["ok"])
        self.server = server

    def profile(self, subject):
        raw = self.cmd("aws-client", "--home", self.home, "--approve", self.digest, "--subject", subject, raw=True)
        path = self.root / subject / "roles.json"
        write(path, raw)
        text = self.cmd("aws-profile", "--remote", path, raw=True).decode()
        return path, text

    def process(self, profile, fail=False):
        command = shlex.split(profile.split("credential_process = ")[1])
        p = subprocess.run(command, env=self.env, capture_output=True, timeout=12)
        self.clean(p.stderr)
        self.assertEqual(p.returncode, int(fail))
        if fail:
            self.assertEqual(p.stdout, b"")
        else:
            self.check_credentials(p.stdout)

    def check_credentials(self, raw):
        values = json.loads(raw)
        self.assertEqual(values["Version"], 1)
        self.assertTrue(all(values[k] == self.temp[k] for k in ("SessionToken", "SecretAccessKey", "AccessKeyId")))
        self.assertTrue(values["Expiration"].endswith("Z"))

    def test_two_devices_rotation_and_isolation(self):
        self.setup_gateway()
        laptop, profile = self.profile("laptop")
        mini, other = self.profile("mini")
        self.assertIn("[profile mw-observe]", profile)
        self.assertIn("[profile mw-observe]", other)
        self.assertNotIn("measure", profile)
        exe = self.root / "stable"
        exe.symlink_to(Path(BIN).resolve())
        self.assertIn(str(exe).encode(), self.cmd("aws-profile", "--remote", mini, "--executable", exe, raw=True))
        self.cmd("aws-profile", "--remote", mini, "--executable", self.root / "aws", error=True)
        self.process(profile)
        self.rotate()
        self.process(other)
        self.process(profile)
        op = self.policy["operations"][0]
        target = json.loads(mini.read_bytes())["result"]["remote"]
        for req in (dict(op="call", operation="measure"),
                    dict(op="aws-session", operation="observe", grant=sha(encode(issuer.grant(op))))):
            self.assertFalse(remote.exchange(mini, req, config=target)["ok"])
        self.assertEqual(remote.exchange(mini, dict(op="list"), config=target)["result"], [])
        wire = json.loads(laptop.read_bytes())
        write(mini, wire)
        self.cmd("aws-profile", "--remote", mini, error=True)
        self.process(other, fail=True)
        wire["result"]["roles"]["observe"]["aws"]["role_id"] = "AROA" + "C" * 17
        write(laptop, wire)
        self.process(profile, fail=True)
        self.process(self.cmd("aws-profile", "--remote", laptop, raw=True).decode(), fail=True)
        audit = self.cmd("audit", "--home", self.home)
        self.assertEqual(sum(r["result"] == "succeeded" for r in audit), 3)
        self.assertEqual(len({r["actor"] for r in audit if r["result"] == "succeeded"}), 2)
        self.clean((self.home / "audit.sqlite").read_bytes())
        receipt = self.cmd("receipt", "--home", self.home, "--operation", "observe", raw=True)
        data = json.loads(receipt)["data"]
        self.assertEqual(data["result"], "succeeded")
        self.assertEqual(data["grant"], sha(encode(issuer.grant(op))))
        self.assertEqual(data["actor"], next(r["actor"] for r in audit if r["operation"] == "observe"))
        binding = dict(SCOPE, nonce=SCOPE["binding"], rev=1, source=dict(kind="gateway", subject="laptop"))
        controller = SimpleNamespace(instance=SCOPE["instance"], need=lambda kind, key: binding)
        with self.assertRaisesRegex(Error, "wrong_scope"):
            capabilities.observe(controller, json.loads(receipt))

    def test_native_role_and_late_failure(self):
        self.setup_gateway(native=True)
        _, profile = self.profile("laptop")
        self.process(profile)
        (self.root / "drift").touch()
        self.process(profile, fail=True)
        (self.root / "drift").unlink()
        (self.root / "revoke").touch()
        self.process(profile, fail=True)
        self.process(profile, fail=True)
        self.assertFalse((self.home / "access-token").exists())
        self.assertEqual(sum(r["result"] == "succeeded" for r in self.cmd("audit", "--home", self.home)), 1)

    def test_revoking_one_device_preserves_the_other_profile(self):
        self.setup_gateway()
        _, a = self.profile("laptop")
        _, b = self.profile("mini")
        self.process(a)
        self.process(b)
        self.server.terminate()
        self.server.wait(timeout=5)
        del self.policy["remote"]["clients"]["laptop"]
        self.policy["operations"] = self.policy["operations"][1:]
        self.start()
        self.process(a, fail=True)
        self.process(b)
        self.assertEqual([r["subject"] for r in self.cmd("audit", "--home", self.home)
                          if r["result"] == "succeeded"], ["mini", "mini", "laptop"])

    def test_refuse_stale_approval_unsafe_file_and_redirected_output(self):
        self.setup_gateway()
        self.cmd("aws-client", "--home", self.home, "--subject", "mini", "--approve", "0" * 64, error=True)
        path, profile = self.profile("laptop")
        with (self.root / "refused").open("wb") as f:
            command = shlex.split(profile.split("credential_process = ")[1])
            p = subprocess.run(command, env=self.env, stdout=f, stderr=subprocess.PIPE, timeout=10)
        self.assertEqual(p.returncode, 1)
        self.assertFalse((self.root / "refused").read_bytes())
        self.clean(p.stderr)
        path.chmod(0o644)
        self.process(profile, fail=True)
        path.chmod(0o600)
        (path.parent / "client.key").chmod(0o644)
        self.process(profile, fail=True)
        self.assertEqual(self.cmd("audit", "--home", self.home), [])

    def test_bad_vault_identity_never_calls_sts(self):
        self.setup_gateway()
        _, profile = self.profile("laptop")
        file = self.root / "item"
        write(file, dict(json.loads(file.read_bytes()), projectId=str(uuid.uuid4())))
        self.process(profile, fail=True)
        self.assertFalse((self.root / "session").exists())
        self.assertEqual(self.cmd("audit", "--home", self.home)[0]["result"], "unavailable")
