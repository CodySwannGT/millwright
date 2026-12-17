"""Exercise both clients, a local TLS API and the existing controller receipt verifier."""

import http.server
import json
import os
from pathlib import Path
import secrets
import select
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
import uuid

from helper import BIN, Factory

# Offline CLI contract double. Real bws rejection of untrusted TLS is covered in test_ops.
CLI = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
base = Path(__file__).parent
assert os.environ["BWS_ACCESS_TOKEN"] == (base / "current").read_text()
assert "MW_HOME" not in os.environ and "UNRELATED" not in os.environ
# An emulator can populate ~/.cache before Python starts. Verify bws isolation directly.
assert Path.home().resolve() == Path.cwd() and not Path.home().stat().st_mode & 0o077
(Path.home() / ".config" / "bws").mkdir(parents=True, exist_ok=False)
item = json.loads((base / "item").read_text())
assert sys.argv[1:] == ["secret","get",item["id"],"--output","json","--server-url","https://vault.bitwarden.eu"]
with (base / "calls").open("a") as log:
    log.write(str(Path.home()) + "\\n")
print(item["value"], file=sys.stderr)
print(json.dumps(item))
"""


class Gateway(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name).resolve()
        self.home, self.sock = root / "private", root / "shared" / "api"
        self.sock.parent.mkdir(mode=0o700)
        self.secret = secrets.token_hex(28)
        self.token = secrets.token_hex(44)
        self.env = dict(os.environ, PATH=str(root) + os.pathsep + os.environ["PATH"],
                        MW_HOME=str(root / "forbidden"), UNRELATED="ambient")
        (root / "bws").write_text(CLI)
        (root / "bws").chmod(0o700)
        self.key = self.op("init")["public"]
        self.assertEqual(self.op("public")["public"], self.key)
        self.write(self.home / "access-token", self.token)
        self.write(root / "current", self.token)
        self.f = f = Factory(root / "owner")
        f("project.create", id="portal", missions=[
            dict(id="usage", title="Read page count", needs=[
                dict(kind="capability", id="views.read", environment="prod")])])
        src = dict(kind="gateway", subject="metrics-reader", public=self.key)
        scope = f("capability.bind", project="portal", id="views.read", environment="prod", source=src)["scope"]
        self.item = dict(id=str(uuid.uuid4()), organizationId=str(uuid.uuid4()),
                         projectId=str(uuid.uuid4()), value=self.secret)
        self.write(root / "item", self.item)
        self.status, self.hits, self.during = 200, [], None
        case = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                good = self.headers.get("Authorization") == "Bearer " + case.secret
                case.hits.append((self.path, good))
                if case.during:
                    case.during()
                self.send_response(case.status if good else 401)
                self.send_header("Location", "/must-not-follow")
                self.end_headers()
                self.wfile.write(json.dumps([dict(count=42, token=case.token, echo=case.secret)]).encode())

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(srv.server_close)
        key, cert = root / "tls.key", root / "cert"
        subprocess.run(["openssl", "req", "-new", "-newkey", "rsa:2048", "-x509", "-nodes",
                        "-subj", "/CN=localhost", "-days", "1", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", key, "-out", cert], check=True, capture_output=True)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(srv.shutdown)
        self.env["SSL_CERT_FILE"] = str(cert)
        provider = dict(kind="bitwarden", organization=self.item["organizationId"],
                        project=self.item["projectId"], server="https://vault.bitwarden.eu")
        self.route = dict(scope=scope, secret=self.item["id"], auth="bearer", fields={"views": [0, "count"]},
                          url="https://127.0.0.1:%s/stats" % srv.server_port)
        self.policy = dict(schema=1, socket=str(self.sock), operations=[self.route], ticket="DEMO-1",
                           provider=provider, expires=int(time.time()) + 300)
        self.configure()

    def write(self, path, value):
        path.write_text(json.dumps(value) if not isinstance(value, str) else value)
        path.chmod(0o600)

    def configure(self):
        self.write(self.home / "policy.json", self.policy)

    def clean(self, raw):
        for v in (self.secret, self.token):
            self.assertNotIn(v.encode(), raw)

    def op(self, cmd, *args, fail=False):
        path = ["--socket", self.sock] if cmd in ("call", "list") else ["--home", self.home]
        p = subprocess.run([BIN, "gateway", cmd, *path, *args], env=self.env, capture_output=True, timeout=15)
        self.clean(p.stdout + p.stderr)
        self.assertEqual(p.returncode, int(fail), p.stdout)
        doc = json.loads(p.stdout)
        if cmd == "receipt" and not fail:
            return doc
        return doc["reason" if fail else "result"]

    def start(self):
        approved = self.op("plan")["plan_sha256"]
        p = subprocess.Popen([BIN, "gateway", "serve", "--home", self.home, "--approve", approved],
                             env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def stop():
            if p.poll() is None:
                p.terminate()
            out, err = p.communicate(timeout=5)
            self.clean(out + err)
            self.assertFalse(err)

        self.addCleanup(stop)
        self.assertTrue(select.select([p.stdout], [], [], 6)[0])
        self.assertEqual(json.loads(p.stdout.readline())["result"], "listening")
        return p

    def call(self, fail=False):
        return self.op("call", "--operation", "views.read", fail=fail)

    def import_result(self, expected):
        receipt = self.op("receipt", "--operation", "views.read")
        self.f("capability.observe", **receipt)
        mission = self.f("mission.status", project="portal", id="usage")
        self.assertEqual(mission["missions"][0]["checks"][0]["reason"], expected)
        return receipt

    def test_scope_rotation_restart_and_receipts(self):
        p = self.start()
        self.assertEqual(self.op("list"), [dict(operation="views.read", fields=["views"])])
        self.assertEqual(self.op("call", "--operation", "delete", fail=True), "gateway_denied")
        self.assertFalse((self.root / "calls").exists())
        self.assertEqual(self.call()["fields"], {"views": 42})
        first = self.import_result("gateway_observed")
        self.item["value"] = self.secret = secrets.token_hex(25)
        self.write(self.root / "item", self.item)
        self.assertEqual(self.call()["fields"], {"views": 42})
        p.terminate()
        p.wait(timeout=4)
        self.status = 403
        self.start()
        self.assertEqual(self.call(True), "gateway_denied")
        denial = self.import_result("gateway_denied")
        self.assertGreater(denial["data"]["sequence"], first["data"]["sequence"])
        self.assertEqual(self.f.fail("capability.observe", **first), "stale_receipt")
        self.status = 302
        self.assertEqual(self.call(True), "gateway_unavailable")
        self.import_result("gateway_unavailable")
        self.assertEqual(self.hits, [("/stats", True)] * 4)
        homes = (self.root / "calls").read_text().splitlines()
        self.assertEqual(len(set(homes)), 4)
        self.assertFalse(any(Path(home).exists() for home in homes))
        self.assertEqual([r["result"] for r in self.op("audit")],
                         ["unavailable", "denied", "succeeded", "succeeded", "rejected"])
        self.assertFalse((self.root / "forbidden").exists())
        self.assertEqual(self.f("list", kind="grant"), [])
        for path in [self.home / "audit.sqlite", self.f.home / "state.db"]:
            self.clean(path.read_bytes())

    def test_policy_and_vault_boundary(self):
        digest = self.op("plan")["plan_sha256"]
        self.policy["expires"] = 1
        self.configure()
        self.assertEqual(self.op("plan", fail=True), "expired")
        self.policy["expires"] = int(time.time()) + 320
        for change in (dict(url="http://localhost/"), dict(url="https://user@service.test/"),
                       dict(auth="Host"), dict(method="POST"), dict(fields={"any": []})):
            self.policy["operations"] = [dict(self.route, **change)]
            self.configure()
            self.op("plan", fail=True)
        self.policy["operations"] = [self.route]
        self.configure()
        self.assertEqual(self.op("serve", "--approve", digest, fail=True), "plan_mismatch")
        self.start()
        for name in ("organizationId", "projectId", "value"):
            self.write(self.root / "item", dict(self.item, **{name: "wrong\nscope"}))
            self.assertEqual(self.call(True), "gateway_unavailable")
        self.write(self.root / "item", self.item)
        (self.home / "access-token").chmod(0o644)
        self.assertEqual(self.call(True), "gateway_unavailable")
        (self.home / "access-token").chmod(0o600)
        self.route["url"] += "/new"
        self.configure()
        self.assertEqual(self.call(True), "gateway_denied")
        self.assertFalse(self.hits)

    def test_projection_and_revocation(self):
        self.route["fields"]["extra"] = [0, "echo"]
        self.configure()
        p = self.start()
        self.assertEqual(self.call(True), "gateway_unavailable")
        p.terminate()
        p.wait(timeout=4)
        del self.route["fields"]["extra"]
        self.configure()
        self.start()
        self.during = lambda: (self.home / "access-token").unlink()
        self.assertEqual(self.call(True), "gateway_unavailable")
        self.assertEqual(len(self.hits), 2)
        (self.home / "signer.pem").unlink()
        self.assertEqual(self.call(True), "gateway_denied")
        self.assertEqual(len(self.hits), 2)

    def test_mcp_and_socket_reject_confused_requests(self):
        self.start()
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(4)
            s.connect(str(self.sock))
            s.sendall(b'{"op":"call","operation":"views.read","url":"https://other.invalid"}\n')
            self.assertFalse(json.loads(s.recv(1024))["ok"])
        messages = [
            ("initialize", dict(protocolVersion="2025-11-25", capabilities={}, clientInfo={})),
            ("notifications/initialized", {}), ("tools/list", {}),
            ("tools/call", dict(name="gateway_call", arguments=dict(operation="delete"))),
            ("tools/call", dict(name="gateway_call", arguments=dict(operation="views.read", secret="other"))),
            ("tools/call", dict(name="gateway_call", arguments=dict(operation="views.read"))),
        ]
        raw = "".join(json.dumps(dict(jsonrpc="2.0", method=m, params=v, **({} if i == 1 else {"id": i}))) + "\n"
                      for i, (m, v) in enumerate(messages))
        p = subprocess.run([BIN, "gateway", "mcp", "--socket", self.sock], env=self.env, input=raw.encode(),
                           capture_output=True, check=True, timeout=15)
        self.clean(p.stdout + p.stderr)
        self.assertNotIn(self.item["id"].encode(), p.stdout)
        results = {v["id"]: v["result"] for v in map(json.loads, p.stdout.splitlines())}
        self.assertEqual([t["name"] for t in results[2]["tools"]], ["gateway_list", "gateway_call"])
        self.assertTrue(results[3]["isError"] and results[4]["isError"])
        self.assertEqual(results[5]["structuredContent"]["fields"], {"views": 42})
        self.assertEqual(self.hits, [("/stats", True)])

    def remote(self):
        from test_gateway_oidc import POLICY
        folder = self.root / "factory"
        result = subprocess.check_output([BIN, "gateway", "identity", "--home", folder])
        client = json.loads(result)["result"]
        key, cert = self.home / "tls.key", self.home / "tls.pem"
        subprocess.run(["openssl", "req", "-new", "-newkey", "rsa:2048", "-x509", "-nodes",
                        "-subj", "/CN=gateway", "-days", "1", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-addext", "basicConstraints=critical,CA:FALSE", "-addext", "extendedKeyUsage=serverAuth",
                        "-keyout", key, "-out", cert], check=True, capture_output=True)
        key.chmod(0o600)
        cert.chmod(0o600)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            target = dict(address="127.0.0.1", port=s.getsockname()[1])
        self.settings = dict(target, kind="mtls", certificate=cert.read_text(), subject="metrics-reader")
        self.client = folder / "remote.json"
        self.write(self.client, self.settings)
        del self.policy["socket"]
        scope = dict(self.route["scope"], operation="ci.verify", subject="job")
        self.policy.update(schema=2, remote=dict(target, clients={"metrics-reader": client, "job": POLICY}))
        self.policy["operations"].append(dict(scope=scope, auth="verify", secret=self.item["id"], fields={}))
        self.configure()

    def client_op(self, operation=None, fail=False):
        args = ["list"] if operation is None else ["call", "--operation", operation]
        p = subprocess.run([BIN, "gateway", *args, "--remote", self.client], env=self.env,
                           capture_output=True, timeout=15)
        self.clean(p.stdout + p.stderr)
        self.assertEqual(p.returncode, int(fail), p.stdout)
        return json.loads(p.stdout)["reason" if fail else "result"]

    def test_remote_identity_and_pinning(self):
        self.remote()
        self.start()
        self.assertEqual(self.client_op(), [dict(operation="views.read", fields=["views"])])
        self.assertEqual(self.client_op("ci.verify", True), "gateway_denied")
        self.write(self.client, dict(self.settings, subject="job"))
        self.assertEqual(self.client_op("ci.verify", True), "gateway_denied")
        self.write(self.client, dict(self.settings, certificate=(self.root / "cert").read_text()))
        self.assertEqual(self.client_op("views.read", True), "gateway_unavailable")
        self.assertFalse((self.root / "calls").exists())
        self.write(self.client, self.settings)
        self.assertEqual(self.client_op("views.read")["fields"], {"views": 42})
        self.assertTrue(self.op("audit")[0]["actor"].startswith("mtls:"))
        self.import_result("gateway_observed")
        self.assertEqual(self.hits, [("/stats", True)])
        self.policy["expires"] -= 1
        self.configure()
        self.assertEqual(self.client_op(fail=True), "gateway_denied")

    def test_remote_rejects_invalid_policy_and_untrusted_jobs(self):
        self.remote()
        clients = self.policy["remote"]["clients"]
        job = clients["job"]
        clients["job"] = clients["metrics-reader"]
        self.configure()
        self.op("plan", fail=True)
        clients["job"] = job
        self.policy["remote"]["address"] = "0.0.0.0"
        self.configure()
        self.op("plan", fail=True)
        self.policy["remote"]["address"] = "127.0.0.1"
        self.configure()
        self.start()
        ctx = ssl.create_default_context(cadata=self.settings["certificate"])
        with socket.create_connection(("127.0.0.1", self.settings["port"]), timeout=4) as s:
            with ctx.wrap_socket(s, server_hostname="127.0.0.1") as t:
                msg = dict(subject="job", token=self.token, request=dict(op="call", operation="ci.verify"))
                t.sendall(json.dumps(msg).encode() + b"\n")
                self.assertEqual(json.loads(t.recv(4096)), dict(ok=False, reason="gateway_denied"))
        self.assertFalse((self.root / "calls").exists())
        self.clean((self.home / "audit.sqlite").read_bytes())
        self.assertEqual(self.op("audit")[0]["subject"], None)

    def test_vault_read_only_and_no_implicit_fallback(self):
        self.route.pop("url")
        self.route.update(auth="verify", fields={})
        self.configure()
        self.start()
        self.assertEqual(self.call()["fields"], {})
        self.import_result("gateway_observed")
        (self.home / "access-token").unlink()
        self.assertEqual(self.call(True), "gateway_unavailable")
        self.assertFalse(self.hits)

    def test_no_credentials_for_public_route(self):
        self.policy["provider"] = {"kind": "public"}
        self.route.update(auth="none")
        self.configure()
        self.op("plan", fail=True)
        self.route.pop("secret")
        self.configure()
        self.start()
        self.assertEqual(self.call(True), "gateway_denied")
        self.assertEqual(self.hits, [("/stats", False)])
        self.assertFalse((self.root / "calls").exists())
