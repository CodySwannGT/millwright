"""Disposable CLI checks of operational evidence, including a real loopback tracker."""

import hmac
import json
import secrets
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from helper import Factory
from test_control import git, repo


class Operations(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.f = Factory(self.root / "state")
        repo(self.root / "app", {"instructions.txt": "initial\n"})
        self.p = self.f("project.adopt", id="tools", repos={"app": str(self.root / "app")},
                        policy=dict(static_only=True))

    def mission(self, *needs):
        self.f("mission.set", project="tools", id="ship", title="Ship a change", needs=needs)

    def checks(self):
        m = self.f("mission.status", project="tools", id="ship")["missions"][0]
        self.assertEqual(m["id"], "ship")
        return m["checks"]

    def reasons(self):
        return [x["reason"] for x in self.checks()]

    def grant(self, **options):
        path = self.root / "synthetic"
        path.write_text(secrets.token_hex(24))
        path.chmod(0o600)
        args = dict(ref="private-ref", project="tools", action="integration:desk",
                    actors=["owner"], expires=int(time.time()) + 180, file=str(path))
        self.f("credential.grant", **dict(args, **options))

    def test_qualification_inventory(self):
        f = self.f
        f("project.create", id="probe-0123456789")
        expected = {"tools", "probe-0123456789"}
        before = f("mission.portfolio", owner="agent")
        for _ in range(2):
            w = f("commission", fresh=True)
            self.assertTrue(w["qualified"])
        self.assertEqual(len(f("list", kind="project")), 4)
        self.assertEqual({p["id"] for p in f("list", kind="project", workloads=True)}, expected)
        self.assertEqual(f("mission.portfolio", owner="agent"), before)
        ticket = f("record", kind="ticket", id=w["probe"])
        self.assertEqual(f("mission.status", project=ticket["project"])["project"], ticket["project"])

    def test_scheduler_evidence(self):
        f = self.f
        self.mission(dict(kind="automation"), dict(kind="worker", id="local"),
                     dict(kind="worker", id="other"))
        self.assertEqual(self.reasons(), ["automation_manual", "worker_unqualified", "worker_scope"])
        self.assertEqual(self.checks()[0]["owner"], "human")
        f("commission")
        s = f("configure", autonomous=True)
        self.assertEqual(self.reasons()[:2], ["worker_qualified", "scheduler_unobserved"])
        f("tick")
        self.assertEqual(self.reasons()[:2], ["worker_qualified", "scheduler_observed"])
        f("schedule.record", id="scheduler-next", stage="expected", due=int(time.time()) + 30)
        self.assertEqual(self.checks()[1]["owner"], "none")
        f("configure", slots=s["slots"] + 1)
        self.assertEqual(self.reasons()[0], "worker_capacity_changed")

    def test_receipt_and_policy(self):
        f = self.f
        self.mission(dict(kind="intake"), dict(kind="delivery"))
        self.assertEqual(self.reasons(), ["local_intake", "delivery_unproven"])
        t = f("ticket.submit", project="tools", title="Update documentation", scope=["app/**"],
              authorized=True, acceptance=["Update the instructions"],
              verification={"Update the instructions": {"path": "app/instructions.txt", "equals": "updated\n"}})
        a = f("claim", ticket=t["id"])["id"]
        w = f("git.prepare", ticket=t["id"], attempt=a)
        (Path(w["paths"]["app"]) / "instructions.txt").write_text("updated\n")
        cid = f("git.commit", ticket=t["id"], attempt=a)["id"]
        self.assertTrue(f("check.run", candidate=cid)["passed"])
        f("git.land", candidate=cid)
        r = f("release.run", candidate=cid)
        self.assertEqual(f("release.readback", release=r["id"]), r["receipt"])
        self.assertEqual(self.reasons()[-1], "delivery_observed")
        signature = f.home / "artifacts" / r["signature"]
        original = signature.read_bytes()
        signature.write_bytes(original[::-1])
        self.assertEqual(self.reasons()[-1], "delivery_evidence_missing")
        signature.write_bytes(original)
        mirror = self.p["mirrors"]["app"]
        git(mirror, "update-ref", "refs/heads/main", "HEAD~1")
        self.assertEqual(self.reasons()[-1], "delivery_changed")
        git(mirror, "update-ref", "refs/heads/main", r["manifest"]["pins"]["app"])
        self.assertEqual(self.reasons()[-1], "delivery_observed")
        p = f("project.policy", project="tools", expected=self.p["rev"],
              policy=dict(static_only=True, known_hooks=["pre-commit"]))
        self.assertEqual(self.reasons()[-1], "delivery_changed")
        f("project.policy", project="tools", expected=p["rev"], policy=dict(required=["missing"]))
        self.assertEqual(self.reasons()[-1], "delivery_checks_missing")

    def test_tracker_receipts_and_scoped_credentials(self):
        class Tracker(BaseHTTPRequestHandler):
            def do_GET(self):
                self.server.calls += 1
                self.send_response(self.server.code)
                self.end_headers()
                self.wfile.write(b"[]")

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Tracker)
        self.addCleanup(server.server_close)
        server.calls, server.code = 0, 200
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        f = self.f
        self.mission(dict(kind="integration", id="desk"), dict(kind="intake"),
                     dict(kind="integration", id="desk", action="issue"))
        self.assertEqual(self.reasons()[0], "integration_missing")
        args = dict(project="tools", id="desk", hosted=True, provider="github", actions=["sync"],
                    origin="http://127.0.0.1:" + str(server.server_port), target="sample/repository",
                    credential="private-ref")
        r = f("integrations.configure", **args)
        self.assertEqual(self.reasons()[:2], ["integration_disabled"] * 2)
        r = f("integrations.configure", **args, expected=r["rev"], consent=True)
        self.assertEqual(self.reasons(), ["credential_missing"] * 2 + ["integration_action_missing"])
        self.grant(ticket="restricted")
        self.assertEqual(self.reasons()[0], "credential_scope")
        self.grant()
        self.assertEqual(self.reasons()[:2], ["integration_unverified"] * 2)
        self.assertEqual(server.calls, 0)
        f("integrations.sync", id="desk")
        self.assertEqual(self.reasons()[:2], ["integration_observed"] * 2)
        self.assertNotIn("private-ref", json.dumps(self.checks()))
        self.assertEqual(server.calls, 1)
        self.grant()
        self.assertEqual(self.reasons()[0], "integration_changed")
        server.code = 503
        f("integrations.sync", id="desk")
        self.assertEqual(self.reasons()[0], "integration_failed")
        server.code = 200
        f("integrations.sync", id="desk")
        self.assertEqual(self.reasons()[0], "integration_observed")
        f("integrations.configure", **args, expected=r["rev"], consent=True)
        self.assertEqual(self.reasons()[0], "integration_changed")
        f("credential.revoke", ref="private-ref")
        self.assertEqual(self.reasons()[0], "credential_disabled")
        self.assertEqual(server.calls, 3)

    def test_signed_intake_and_stale_evidence(self):
        f = self.f
        self.mission(dict(kind="integration", id="desk"))
        f("integrations.configure", id="desk", project="tools", provider="generic", signing="private-ref",
          actions=["intake", "evidence"], consent=True)
        self.grant(action="intake:desk")
        instance = f("setup")["uuid"]
        for age, reason in [(350, "integration_stale"), (0, "integration_observed")]:
            event = dict(project="tools", instance=instance, route="desk", id=secrets.token_hex(10),
                         at=int(time.time()) - age, payload=dict(subject="replica", state="ok"))
            body = json.dumps(event, sort_keys=True, separators=(",", ":")).encode()
            signature = hmac.digest((self.root / "synthetic").read_bytes(), body, "sha256").hex()
            f("signals.accept", route="desk", envelope=event, signature=signature)
            checks = {x["action"]: x["reason"] for x in self.checks()}
            self.assertEqual(checks, dict(intake=reason, evidence="integration_unverified"))
