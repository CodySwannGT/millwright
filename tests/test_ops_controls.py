"""Independent receiver, migration drift, scoped rollback and storage admission."""
import hashlib
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from helper import Factory, ROOT


def synthetic():
    return dict(writer="lisa", generation=7, checks=["privacy","lisa","lint"],
                schedules=["daily","lisa","shipping"], leases=[], callbacks=[], routes=[], pending_releases=[])


class ControlTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.p = Path(tmp.name).resolve()
        self.f = Factory(self.p/"home")

    def plan(self, kind, authority=None):
        subprocess.run([sys.executable,ROOT/"examples/lisa/generate.py",self.p],check=True)
        self.repo = self.p/kind
        self.file = self.p/(kind+".controls")
        self.file.write_text(json.dumps(synthetic()))
        if kind == "rails":
            (self.repo/"checks/extra.rb").write_text('puts "ok"\n')
            with (self.repo/"checks/push").open("a") as file:
                file.write("ruby checks/extra.rb\n")
            (self.repo/".lisa/apply-receipt.json").write_text('{"lisaVersion":"8.10.17"}')
        return self.f("project.migrate",paths=[str(self.repo)],
                      controls={str(self.repo):authority or str(self.file)},**{"from":"lisa"})[0]

    def test_resolution(self):
        plan = self.plan("rails")
        obs = plan["observed"]
        self.assertIn("conflicting receipts",obs["unknown"])
        self.assertEqual(obs["calls"]["checks/push"][-1],"checks/extra.rb")
        self.assertEqual(self.f.fail("project.migrate",apply=plan["id"]), "UNRESOLVED_CONTROLS")

    def test_unrelated(self):
        self.plan("typescript")
        mid = self.f("project.migrate", paths=[str(self.repo)], controls={str(self.repo):str(self.file)},
                     issue_ownership="shared", **{"from":"lisa"})[0]["id"]
        fenced = self.f("project.migrate",apply=mid,stop_after_fence=True)
        self.assertEqual(self.f("record", kind="project", id=fenced["project"])["issue_ownership"], "shared")
        read = lambda: json.loads(self.file.read_bytes())
        fence = read()
        self.assertEqual(fence["checks"],["privacy","lisa","millwright","lint"])
        self.assertEqual(fence["schedules"],["daily","shipping"])
        self.file.write_text(json.dumps(dict(fence,checks=["drift"])))
        self.assertEqual(self.f.fail("project.migrate",resume=mid), "WRITER_DRIFT")
        self.file.write_text(json.dumps(fence))
        self.f("project.migrate",resume=mid)
        self.assertEqual(read()["checks"],["privacy","millwright","lint"])
        self.assertEqual(read()["schedules"],["daily","millwright","shipping"])
        self.f("project.migrate",rollback=mid)
        self.assertEqual(read(),dict(synthetic(),plan=mid,generation=11))
        # A retry after rollback is a new explicit plan anchored to the new generation.
        root = str(self.repo)
        retry = self.f("project.migrate",paths=[root],controls={root:str(self.file)},**{"from":"lisa"})[0]
        self.assertNotEqual(retry["id"],mid)
        self.assertEqual(self.f("project.migrate",apply=retry["id"])["phase"],"active")
        self.assertEqual(self.f.fail("migration.callback", id=mid, source="lisa", generation=11, key="stale"),
                         "STALE_CALLBACK")

    def test_remote_fencing(self):
        state = synthetic()
        updates = []
        class Receiver(http.server.BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass
            def do_GET(self):
                self.send_response(200)
                self.send_header("ETag", '"%d"' % state["generation"])
                self.send_header("Millwright-Fence", "generation")
                self.end_headers()
                self.wfile.write(json.dumps(state).encode())
            def do_PUT(self):
                if self.headers.get("If-Match") != '"%d"' % state["generation"]:
                    return self.send_error(412)
                if self.headers.get("Authorization") != "Bearer synthetic":
                    return self.send_error(403)
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if request["generation"] != state["generation"] + 1:
                    return self.send_error(409)
                state.update(request)
                updates.append(request["writer"])
                self.send_response(204)
                self.end_headers()
        server = http.server.HTTPServer(("127.0.0.1",0),Receiver)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.shutdown)
        source = self.p/"test"
        source.write_text("synthetic")
        source.chmod(0o600)
        authority = dict(ref="secret://migration/alpha",project="alpha")
        self.f("credential.grant",**authority,file=str(source),actors=["owner"],
               expires=int(time.time())+300,action="migration.control",
               url="http://127.0.0.1:%d/controls"%server.server_port)
        mid = self.plan("typescript",authority)["id"]
        self.assertEqual(updates,[])
        self.f("project.migrate",apply=mid,stop_after_fence=True)
        self.assertEqual(state["writer"],"none")
        self.f("project.migrate",resume=mid)
        self.f("project.migrate",resume=mid)
        self.f("project.migrate",rollback=mid)
        self.assertEqual(updates,["none","millwright","none","lisa"])
        self.assertEqual(state,dict(synthetic(),generation=11,plan=mid))

    def test_missing_telemetry_and_held(self):
        f = self.f
        f("tick")
        ring = f.home/"logs/scheduler.jsonl"
        ring.rename(self.p/"saved")
        ring.mkdir()
        f("tick")
        ring.rmdir()
        (self.p/"saved").rename(ring)
        self.assertIn(["missing_or_changed_telemetry"],f("health")["alerts"])
        f("tick")
        self.assertNotIn(["missing_or_changed_telemetry"],f("health")["alerts"])
        f("health.configure",max_bytes=1)
        f("tick")
        before = f("audit.verify")["count"]
        for i in range(4):
            self.assertEqual(f("tick")["state"],"held")
        self.assertEqual(before, f("audit.verify")["count"])
        f("health.configure",max_bytes=0,expected=1)
        self.assertEqual(f("tick")["state"],"idle")
        self.assertFalse(f("health")["storage"]["paused"])

    def test_denial_audit(self):
        attempted = dict(ref="secret://missing",project="alpha",action="write",ticket="T1")
        self.assertEqual(self.f.fail("credential.use",**attempted),"CREDENTIAL_SCOPE")
        events = [e for e in self.f("history") if e["kind"]=="credential.audit"]
        self.assertEqual(len(events),1)
        body = events[0]["data"]["body"]
        self.assertFalse(body["permitted"])
        self.assertEqual(body["ticket"],"T1")
        self.assertEqual(body["action"],"write")
