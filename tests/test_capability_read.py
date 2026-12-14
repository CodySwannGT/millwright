"""Only explicit broker calls can establish fixed-read readiness."""

import base64
import hashlib
import json
import os
import secrets
import shutil
import socket
import sys
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

from helper import Factory, ROOT

sys.path.insert(0, str(ROOT / "engine"))
from readiness_operations import _read_verdict


class BrokerRead(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.project = self.f("project.create", id="garden")
        self.use = dict(project="garden", action="read", ref="private-ref")
        self.secret = self.f.home / "bootstrap"
        self.secret.write_text(secrets.token_hex(24))
        self.secret.chmod(0o600)
        self.payload = secrets.token_bytes(24)

        class Receiver(BaseHTTPRequestHandler):
            def do_GET(handler):
                self.server.calls.append(handler.path)
                if handler.headers.get("Authorization") != "Bearer " + self.secret.read_text():
                    return handler.send_error(403)
                handler.send_response(self.server.status)
                if self.server.status == 302:
                    handler.send_header("Location", "/do-not-follow")
                handler.end_headers()
                handler.wfile.write(self.payload)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Receiver)
        self.addCleanup(self.server.server_close)
        self.server.calls, self.server.status = [], 200
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}/private-path"
        self.f("capability.bind", project="garden", id="billing.read", environment="test",
               source=dict(kind="read", ref=self.use["ref"]))
        self.f("mission.set", project="garden", id="billing", title="Read billing",
               needs=[dict(kind="capability", id="billing.read", environment="test")])

    def grant(self, **changes):
        args = dict(self.use, file=str(self.secret), url=self.url, actors=["owner"],
                    expires=int(time.time()) + 900)
        self.f("credential.grant", **dict(args, **changes))

    def check(self, state, reason, owner):
        calls = self.server.calls.copy()
        report = self.f("mission.status", project="garden", id="billing")
        inventory = self.f("capability.inventory", project="garden")
        self.assertEqual(inventory["uses"][0]["via"], "read")
        self.assertEqual(calls, self.server.calls)
        for private in [self.url, "private-path", self.use["ref"], self.secret.read_text(),
                        hashlib.sha256(self.payload).hexdigest()]:
            self.assertNotIn(private, json.dumps([report, inventory]))
        row = report["missions"][0]["checks"][0]
        self.assertEqual((row["state"], row["reason"], row["owner"]), (state, reason, owner))
        return row["evidence"]

    def success(self):
        self.server.status = 200
        self.assertEqual(self.f("credential.use", **self.use),
                         dict(status=200, digest=hashlib.sha256(self.payload).hexdigest()))
        return self.check("ready", "broker_read_observed", "none")

    def test_failure_replaces_success_and_recovers(self):
        self.grant()
        self.check("unknown", "broker_read_unverified", "agent")
        for code, reason, owner in [(401, "broker_read_denied", "human"),
                                     (403, "broker_read_denied", "human"),
                                     (302, "broker_read_redirect", "human"),
                                     (503, "broker_read_failed", "agent")]:
            self.success()
            self.server.status = code
            self.assertEqual(self.f.fail("credential.use", **self.use),
                             "REDIRECT_DENIED" if code == 302 else "BROKER_UNAVAILABLE")
            evidence = self.check("blocked", reason, owner)
            if code != 302:
                self.assertEqual(evidence["status"], code)
        self.success()
        self.assertEqual(self.server.calls, ["/private-path"] * 9)

    def test_replay_and_freshness_boundary(self):
        self.grant()
        request = dict(op="credential.use", request="read-once", args=self.use)
        response = self.f.rpc(request)
        self.assertTrue(response["ok"])
        read, = self.f("list", kind="broker_read")
        for age, expected in [(-1, "partial"), (300, "ready"), (301, "partial")]:
            self.assertEqual(_read_verdict(read, read["updated"] + age)["state"], expected)
        self.server.status = 503
        self.assertEqual(self.f.fail("credential.use", **self.use), "BROKER_UNAVAILABLE")
        self.assertEqual(self.f.rpc(request), response)
        self.assertEqual(self.server.calls, ["/private-path"] * 2)
        self.check("blocked", "broker_read_failed", "agent")

    def test_scope_and_revision(self):
        self.check("blocked", "credential_missing", "human")
        for change in [dict(actors=["guest"]), dict(ticket="other"), dict(url=None), dict(action="deploy")]:
            self.grant(**change)
            self.check("blocked", "credential_scope", "human")
        self.grant()
        success = self.success()
        for change in [dict(project="other"), dict(action="ci"), dict(ticket="restricted")]:
            self.assertEqual(self.f.fail("credential.use", **dict(self.use, **change)), "CREDENTIAL_SCOPE")
            self.assertEqual(self.check("ready", "broker_read_observed", "none"), success)
        self.assertEqual(self.server.calls, ["/private-path"])
        self.grant()
        self.check("partial", "broker_read_changed", "agent")
        self.success()
        self.f("project.policy", project="garden", expected=self.project["rev"],
               policy=dict(product=True, required=["product"]))
        self.check("partial", "broker_read_changed", "agent")
        self.success()
        self.f("credential.revoke", ref=self.use["ref"])
        self.check("blocked", "credential_disabled", "human")

    @unittest.skipUnless(shutil.which("bws"), "requires optional Bitwarden CLI")
    def test_vault_unavailable(self):
        self.secret.write_text(f"0.{uuid.uuid4()}.{secrets.token_urlsafe(16)}:"
                               + base64.b64encode(os.urandom(16)).decode())
        # Keep a loopback port reserved without accepting connections.
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            self.grant(bitwarden=str(uuid.uuid4()), vault_url=f"https://127.0.0.1:{closed.getsockname()[1]}")
            self.assertEqual(self.f.fail("credential.use", **self.use), "VAULT_UNAVAILABLE")
            self.check("blocked", "broker_vault_unavailable", "agent")
            self.assertFalse(self.server.calls)
