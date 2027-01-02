"""Exercise controller-only installation token issuance without real provider credentials."""

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from helper import ROOT

sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "engine")]
from factory_common import Invalid, encode, save
import gateway_github as github
import gateway_host as host
import gateway_remote as remote

APP = dict(app_id=123, installation_id=234, repository_id=345, repository="garden/api",
           permissions=dict(contents="write", issues="read", pull_requests="write", checks="read"))
SCOPE = dict(purpose="millwright-capability-v1", subject="controller", project="garden",
             binding="a"*32, instance="b"*32, environment="production", operation="source")
REQUEST = dict(op="github-token", operation="source", instance="b"*32, project="garden",
               github=APP, permissions=dict(contents="read"))


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


class GithubGateway(unittest.TestCase):
    def setUp(self):
        self.end = int(time.time()) + 3600
        self.token = "ghs_" + secrets.token_urlsafe(410)
        self.op = dict(auth="github-app", fields={}, scope=SCOPE, github=APP, secret=str(uuid.uuid4()))
        self.policy = dict(schema=2, operations=[self.op], expires=self.end + 3600,
                           provider=dict(kind="bitwarden", project=str(uuid.uuid4()), organization=str(uuid.uuid4())),
                           remote=dict(clients=dict(controller=dict(kind="mtls"))))
        owner = dict(login="garden", id=456)
        self.installation = dict(account=owner, app_id=123, id=234, suspended_at=None, repository_selection="selected",
                                 permissions=dict(APP["permissions"], metadata="read"))
        self.repo = dict(id=345, full_name="garden/api", owner=owner)
        self.minted = dict(token=self.token, expires_at=stamp(self.end), repository_selection="selected",
                           permissions=REQUEST["permissions"], repositories=[self.repo])

    def test_policy_rejects_shared_and_overbroad_signers(self):
        host.validate(self.policy)
        for change in (dict(installation_id=True), dict(repository_id="345"), dict(repository="garden/.."),
                       dict(repository="garden/api?"), dict(origin="https://other.example"),
                       *[dict(permissions=p) for p in ({}, {"contents": "admin"}, {"checks": "write"},
                                                       {"workflows": "write"}, {"administration": "read"})]):
            with self.assertRaises(Invalid):
                host.validate(dict(self.policy, operations=[dict(self.op, github=dict(APP, **change))]))
        for change in (dict(fields=dict(key=["token"])), dict(url="https://other.example")):
            with self.assertRaises(Invalid):
                host.validate(dict(self.policy, operations=[dict(self.op, **change)]))
        with self.assertRaises(Invalid):
            host.validate(dict(self.policy, remote=dict(clients=dict(controller=dict(kind="github")))))
        for actor in (None, "github:345:123:1", "mtls:"):
            self.assertFalse(github.allowed(REQUEST, self.op, actor))
        with self.assertRaises(Invalid):
            local = {k: v for k, v in self.policy.items() if k != "remote"}
            host.validate(dict(local, schema=1, socket="/tmp/mw"))
        for subject in ("controller", "reader"):
            other = dict(auth="bearer", url="https://example.test", fields={},
                         scope=dict(SCOPE, operation="report", subject=subject),
                         secret=self.op["secret"] if subject == "reader" else str(uuid.uuid4()))
            clients = {k: dict(kind="mtls") for k in (subject, "controller")}
            with self.assertRaises(Invalid):
                host.validate(dict(self.policy, remote=dict(clients=clients), operations=[self.op, other]))

    def test_the_right_for_pipeline_files_only_where_changes_are_sent_out(self):
        for more, fine in ((dict(contents="write", pull_requests="write"), True), (dict(contents="write"), False),
                           (dict(contents="read", pull_requests="write"), False), (dict(contents="write", pull_requests="read"), False), ({}, False)):
            with self.subTest(more=more):
                app = dict(APP, permissions=dict(more, workflows="write"))
                op = dict(self.op, github=app)
                if not fine:
                    with self.assertRaises(Invalid):
                        host.validate(dict(self.policy, operations=[op]))
                    continue
                host.validate(dict(self.policy, operations=[op]))
                # A push without such a file gets a key that cannot do it.
                for asked in (dict(contents="write"), dict(contents="write", workflows="write")):
                    self.assertTrue(github.allowed(dict(REQUEST, github=app, permissions=asked), op, "mtls:" + "b" * 64))
                self.assertFalse(github.allowed(dict(REQUEST, github=APP, permissions=dict(contents="write", workflows="write")), self.op, "mtls:" + "b" * 64))

    def test_read_only_binding_on_write_installation(self):
        self.enterContext(patch.object(github, "_jwt", return_value="app-jwt"))
        permitted = dict(contents="read", issues="read")
        narrow = dict(APP, permissions=permitted, installation_permissions=APP["permissions"])
        op = dict(self.op, github=narrow)
        host.validate(dict(self.policy, operations=[op]))
        req = dict(REQUEST, github=narrow)
        actor = "mtls:" + "b"*64
        self.assertTrue(github.allowed(req, op, actor))
        for bad in (dict(github=APP), dict(permissions=APP["permissions"]),
                    dict(permissions=dict(contents="write")), dict(permissions=dict(checks="read"))):
            self.assertFalse(github.allowed(dict(req, **bad), op, actor))
        for bad in (None, {}, "write", {"contents": "write"}, dict(permitted, administration="read"),
                    dict(permitted, workflows="write")):
            with self.assertRaises(Invalid):
                github.validate(dict(narrow, installation_permissions=bad))
        with self.assertRaises(Invalid):
            github.validate(dict(APP, installation_permissions=permitted))
        with patch.object(github, "_api", side_effect=[self.installation, self.minted]) as api:
            self.assertEqual(github.issue(narrow, req["permissions"], "key", self.end + 3600)["token"], self.token)
            self.assertEqual(api.call_args.args[-1], dict(repository_ids=[345], permissions={"contents": "read"}))
        with patch.object(github, "_api") as api, self.assertRaises(Invalid):
            github.issue(narrow, dict(issues="write"), "key", self.end + 3600)
        api.assert_not_called()
        for grants in (permitted, dict(APP["permissions"], issues="write")):
            with patch.object(github, "_api", return_value=dict(self.installation, permissions=grants)) as api:
                with self.assertRaises(Invalid):
                    github.issue(narrow, req["permissions"], "key", self.end + 3600)
                self.assertEqual(api.call_count, 1)
        with patch.object(github, "_api", side_effect=[self.installation, dict(self.minted, permissions=permitted)]):
            with self.assertRaises(Invalid):
                github.issue(narrow, req["permissions"], "key", self.end + 3600)

    def test_installation_and_issued_scope_must_match(self):
        self.enterContext(patch.object(github, "_jwt", return_value="app-jwt"))
        checks = [dict(id=456), dict(app_id=234), dict(account=dict(login="other", id=456)),
                  dict(suspended_at=stamp(self.end)), dict(repository_selection="all"),
                  dict(permissions=dict(APP["permissions"], administration="write"))]
        failures = [dict(repositories=[]), dict(repositories=[self.repo]*2), dict(repository_selection="all"),
                    dict(permissions=dict(contents="write")), dict(permissions=dict(contents="read", metadata="write")),
                    dict(token="x\ny"), dict(expires_at=stamp(self.end - 3600)), dict(expires_at=stamp(self.end + 600))]
        for change in (dict(id=346), dict(full_name="garden/db"), dict(owner=dict(login="garden", id=457)),
                       dict(disabled=True), dict(archived=True)):
            failures.append(dict(repositories=[dict(self.repo, **change)]))
        for first, last in ([(x, {}) for x in checks] + [({}, x) for x in failures]):
            with patch.object(github, "_api", side_effect=[dict(self.installation, **first),
                                                             dict(self.minted, **last)]) as api:
                with self.assertRaises(Invalid):
                    github.issue(APP, REQUEST["permissions"], "key", self.end + 3600)
                self.assertEqual(api.call_count, 1 if first else 2)
        with patch.object(github, "_api") as api, self.assertRaises(Invalid):
            github.issue(APP, {"contents": "read"}, "key", self.end - 60)
        api.assert_not_called()

    def test_issuance_boundary_is_strict(self):
        with patch.object(time, "time", return_value=1000):
            github.require_window(4601)
            for expiry in (4599, 4600):
                with patch.object(github, "_jwt") as signer, self.assertRaises(github.PolicyExpiring):
                    github.issue(APP, {"contents": "read"}, "key", expiry)
                signer.assert_not_called()

    def test_https_rejects_redirects_and_invalid_responses(self):
        for status, response in [(302, b"{}"), (200, b'{"token":0,"token":1}'), (200, b"{}" + b" " * 262144)]:
            with patch.object(github.http.client, "HTTPSConnection") as client:
                obj = client.return_value.getresponse.return_value.__enter__.return_value
                obj.status = status
                obj.read.return_value = response
                with self.assertRaises(Invalid):
                    github._api("/repos/garden/api/installation", "jwt")
                client.assert_called_once_with("api.github.com", timeout=6)
                client.return_value.close.assert_called_once()

    def test_only_mutual_tls_controller_can_receive_verified_downscope(self):
        self.exchange(False)

    def test_separate_signer_never_uses_the_read_gateway_token(self):
        self.exchange(True)

    def exchange(self, separate):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home = root / "gateway"
        host.init(home)
        identity = remote.identity(root / "controller")
        cert, key = home / "tls.pem", home / "tls.key"
        subprocess.run(["openssl", "req", "-newkey", "rsa:2048", "-x509", "-nodes", "-subj", "/CN=gateway",
                        "-days", "1", "-addext", "subjectAltName=IP:127.0.0.1", "-addext", "extendedKeyUsage=serverAuth",
                        "-addext", "basicConstraints=critical,CA:FALSE", "-keyout", key, "-out", cert],
                       check=True, capture_output=True)
        cert.chmod(0o600)
        listener = self.enterContext(socket.socket())
        listener.settimeout(5)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        target = dict(address="127.0.0.1", port=listener.getsockname()[1])
        self.policy["remote"] = descriptor = dict(target, clients=dict(controller=identity))
        path = root / "controller" / "remote.json"
        save(path, dict(target, kind="mtls", certificate=cert.read_text(), subject="controller"))
        provider = self.policy["provider"]
        slot = "access-token"
        if separate:
            self.policy["github_provider"] = provider
            with self.assertRaises(Invalid):
                host.validate(self.policy)
            self.policy["provider"] = {"kind":"public"}
            slot = "github-access-token"
            save(home / "access-token", secrets.token_urlsafe(60).encode())
        save(home / "policy.json", self.policy)
        machine = secrets.token_urlsafe(100)
        save(home / slot, machine.encode())
        db = host.ledger(home)
        self.addCleanup(db.close)
        worker = host.Workload(home, host.plan(home), db)
        pem = subprocess.check_output(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt",
                                       "rsa_keygen_bits:2048"], stderr=subprocess.DEVNULL)
        vault = self.enterContext(patch.object(host.bitwarden, "resolve", return_value=base64.b64encode(pem).decode()))
        ctx, _ = remote.server(home, descriptor)
        with ThreadPoolExecutor() as pool:
            reply = pool.submit(remote.exchange, path, REQUEST)
            with ctx.wrap_socket(listener.accept()[0], server_side=True) as channel:
                with channel.makefile("rb") as stream:
                    frame = json.loads(stream.readline(4096))
                worker.subject, worker.actor = remote.authorize(descriptor, frame, channel.getpeercert(True), db)
                self.assertEqual(worker.handle(dict(op="list")), dict(ok=True, result=[]))
                for req in [dict(op="call", operation="source"), dict(REQUEST, project="other"),
                            dict(REQUEST, instance="c"*32), dict(REQUEST, github=dict(APP, repository_id=999)),
                            dict(REQUEST, permissions={}), dict(REQUEST, permissions=dict(issues="write")),
                            dict(REQUEST, permissions=dict(actions="read")), dict(REQUEST, extra=1)]:
                    self.assertEqual(worker.handle(req), dict(ok=False, reason="gateway_denied"))
                vault.assert_not_called()
                # A valid policy can no longer cover another installation token.
                with patch.object(time, "time", return_value=self.end):
                    self.assertEqual(worker.handle(REQUEST), dict(ok=False, reason="gateway_github_policy_expiring"))
                    self.assertEqual(worker.handle(dict(REQUEST, project="other")),
                                     dict(ok=False, reason="gateway_denied"))
                    self.assertEqual(host.inspect(home, "source")["data"]["result"], "unavailable")
                    vault.assert_not_called()
                with patch.object(github, "_api", side_effect=[self.installation, self.minted]) as api:
                    channel.sendall(encode(worker.handle(frame["request"])) + b"\n")
            self.assertEqual(reply.result(), dict(ok=True, result=dict(token=self.token, expires=self.end)))
        vault.assert_called_once_with(provider, self.op["secret"], machine)
        first, last = api.call_args_list
        jwt = first.args[1]
        self.assertEqual(first.args[0], "/repos/garden/api/installation")
        self.assertEqual(last.args, ("/app/installations/234/access_tokens", jwt,
                                     dict(repository_ids=[345], permissions={"contents": "read"})))
        header, claims, signature = [base64.urlsafe_b64decode(part + "==") for part in jwt.split(".")]
        self.assertEqual(json.loads(header), dict(alg="RS256", typ="JWT"))
        payload = json.loads(claims)
        self.assertEqual(payload["iss"], "123")
        self.assertLess(payload["iat"], time.time())
        self.assertLessEqual(payload["exp"], time.time() + 600)
        public, sig = root / "public", root / "signature"
        sig.write_bytes(signature)
        subprocess.run(["openssl", "pkey", "-pubout", "-out", public], input=pem, check=True)
        subprocess.run(["openssl", "dgst", "-sha256", "-verify", public, "-signature", sig],
                       input=jwt.rsplit(".", 1)[0].encode(), capture_output=True, check=True)
        audit = host.inspect(home, None)
        self.assertEqual(audit[0]["result"], "succeeded")
        self.assertTrue(audit[0]["actor"].startswith("mtls:"))
        receipt = host.inspect(home, "source")
        self.assertEqual({k: receipt["data"][k] for k in SCOPE}, SCOPE)
        # Do not forward even an otherwise valid token if custody changed during issuance.
        def rotate(*args):
            save(home / slot, secrets.token_urlsafe(64).encode())
            return dict(token=self.token, expires=self.end)
        with patch.object(github, "issue", side_effect=rotate):
            self.assertEqual(worker.handle(REQUEST), dict(ok=False, reason="gateway_unavailable"))
        self.assertEqual(host.inspect(home, None)[0]["result"], "unavailable")
        for private in (jwt.encode(), self.token.encode(), machine.encode(), base64.b64encode(pem)):
            self.assertNotIn(private, (home / "audit.sqlite").read_bytes() + encode(receipt))
