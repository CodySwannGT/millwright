"""Public-CLI delivery and fault tests. All target effects stay local."""
import base64
import hashlib
import hmac
import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path

from helper import Factory


def git(root,*args):
    return subprocess.check_output(["git","-C",root,*args],text=True).strip()


class Delivery(unittest.TestCase):
    def setUp(self):
        self.f=Factory()
        self.addCleanup(self.f.close)
        self.addCleanup(self.f,"release.stop",project="orchard")

    def candidate(self,filename,content):
        f=self.f
        t=f("ticket.submit",project="orchard",title=filename,scope=["app/**"],acceptance=["serve"],authorized=True)
        attempt=f("claim",ticket=t["id"])["id"]
        w=f("git.prepare",ticket=t["id"],attempt=attempt)
        root=Path(w["paths"]["app"])
        (root/filename).write_text(content)
        return f("git.commit",ticket=t["id"],attempt=attempt)["id"],root

    def test_J1(self):
        f=self.f
        p=f("project.create",id="orchard")
        root=p["mirrors"]["app"]
        before=git(root,"show-ref")
        quote=f("quote",project="orchard",title="Earlier appointment waitlist",scope=["app/**"])
        self.assertIn("id",quote)
        self.assertEqual(before,git(root,"show-ref"))
        self.assertEqual(f("list",kind="ticket"),[])
        t=f("ticket.submit",project="orchard",title="Earlier appointment waitlist",scope=["app/**"],
            authorized=True,scenario="waitlist",edits=["waitlist-broken.patch","waitlist.patch"],
            acceptance=["keep original through decline","accept only once","one notice despite retry"])
        self.assertTrue(f("explain",ticket=t["id"])["eligible"])
        broken=f("run",ticket=t["id"])
        self.assertEqual(broken["state"],"repair",broken)
        rejected=f("check.show",candidate=broken["candidate"])[0]
        self.assertFalse(rejected["passed"])
        self.assertEqual(f("release.list",project="orchard"),[])
        done=f("run",ticket=t["id"])
        self.assertEqual(done["state"],"completed",done)
        self.assertIn(done["id"],git(root,"log","-1","--format=%s","main"))
        proof=f("check.show",candidate=done["candidate"])[0]
        self.assertTrue(proof["passed"])
        self.assertIn("one simulated notice after retry",proof["integrated"]["driver"])
        self.assertEqual(len(proof["integrated"]["ui"]["evidence"][0]["journey"]),6)
        self.assertTrue(proof["integrated"]["ui"]["evidence"][1]["es"])
        rel=f("release.list",project="orchard")[0]
        self.assertEqual(rel["manifest"]["artifact"],proof["manifest"]["artifact"])
        self.assertEqual(rel["receipt"],f("release.readback",release=done["release"]))
        js=f("release.preview",release=done["release"],path="/millwright.js")
        self.assertIn(rel["manifest"]["version"].encode(),base64.b64decode(js["content"]))
        draft=f("notes.draft",project="orchard")
        self.assertIn("Join the waitlist",draft["body"])
        self.assertFalse(draft["sent"])
        other=f("ticket.submit",project="orchard",title="Match sign in colors",scope=["app/index.html"],
            authorized=True,edits=["red.patch"],acceptance=["match both modes"],
            design=[dict(selector=".sign-in",property="background-color",light="rgb(179, 38, 30)",dark="rgb(179, 38, 30)")],
            note=dict(title="Sign in update",body="The button now uses the same color in both themes.",audience="beta"),
            canary=True)
        next_release=f("run",ticket=other["id"])
        self.assertEqual(next_release["state"],"observing",next_release)
        rid=next_release["release"]
        self.assertEqual("paused",f("release.observe",release=rid,event="empty",samples=0)["state"])
        active=f("release.observe",release=rid,event="exposure",samples=240,healthy=True,errors=0,p95=80,duplicates=0)
        self.assertEqual("active",active["state"])
        self.assertEqual(active["staging"]["ui"]["evidence"][0]["browsed"],2)
        self.assertNotIn("Sign in update",json.dumps(f("notes.feed",project="orchard")))
        self.assertIn("Sign in update",json.dumps(f("notes.feed",project="orchard",audience="beta")))
        self.assertEqual(f.fail("release.correct",release=rid,expected=0,note=dict(title="Private",body="MW-22")),"unsafe_note")
        f("release.correct",release=rid,expected=0,note=dict(title="Sign in",body="Updated colors"))
        self.assertIn("Updated colors",f("notes.draft",project="orchard",audience="beta")["body"])
        f("release.rollback",release=rid)
        self.assertEqual(f("release.readback",release=done["release"]),rel["receipt"])
        self.assertEqual(f("release.run",candidate=next_release["candidate"])["state"],"withdrawn")
        self.assertEqual(f.fail("release.observe",release=rid,event="late",samples=100),"stale_release")
        print("J1",json.dumps(dict(first_failure=rejected["state"],version=rel["manifest"]["version"],
                    sha=rel["manifest"]["pins"],artifact=rel["manifest"]["artifact"],ui=proof["integrated"]["ui"],
                    draft=draft,subsequent=active["manifest"]["version"],rollback=rel["id"])))

    def test_activation_controls(self):
        f=self.f
        f("project.create",id="orchard")
        cid,root=self.candidate("index.html","<!doctype html><h1>Lost version control</h1>")
        run=f("check.run",candidate=cid)
        self.assertFalse(run["passed"])
        self.assertEqual(run["tests"][0]["state"],"passed")
        self.assertEqual(f.fail("git.land",candidate=cid),"proof_required")
        (root/"draft.txt").write_text("unverified draft")
        self.assertEqual(f.fail("check.run",candidate=cid),"uncommitted_changes")

    def test_green_wrapper(self):
        f=self.f
        f("project.create",id="orchard",policy={"checks":[dict(id="required suite",argv=["true"],cases=["test_required"])]})
        cid,_=self.candidate("readme","description")
        run=f("check.run",candidate=cid)
        self.assertEqual(run["state"],"inconclusive")
        self.assertEqual(run["tests"][0]["missing"],["test_required"])

    def test_schema(self):
        f=self.f
        f("project.create",id="orchard",policy=dict(sqlite_migrations=True))
        root=f.home/"targets"/"orchard"
        root.mkdir(parents=True,exist_ok=True)
        # Seed an external application database. No writes to factory records.
        with sqlite3.connect(root/"data.sqlite") as db:
            db.executescript("create table slots(id INTEGER PRIMARY KEY,time INTEGER);insert into slots VALUES(1,14),(2,16);")
            args=dict(project="orchard",table="slots",old="time",new="arrival",key="id")
            f("schema.evolve",action="expand",**args)
            self.assertEqual(f("schema.evolve",action="backfill",batch=1,**args)["remaining"],1)
            self.assertEqual(f.fail("schema.evolve",action="switch",**args),"unreconciled")
            db.execute("update slots set time=5 where id=1")
            db.commit()
            f("schema.evolve",action="backfill",**args)
            self.assertEqual(f("schema.evolve",action="switch",**args)["read"],"arrival")
            self.assertEqual(db.execute("select arrival from slots where id=1").fetchone()[0],5)
            self.assertEqual(f.fail("schema.evolve",action="retire",irreversible=True,**args),"recovery_window")
            self.assertEqual(f("schema.evolve",action="rollback",**args)["read"],"time")

    def test_remote(self):
        f=self.f
        effects={}
        credential=os.urandom(16).hex()
        class Target(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def request(self):
                data=self.rfile.read(int(self.headers.get("Content-Length",0)))
                string=self.command+"\n"+self.path+"\n"+hashlib.sha256(data).hexdigest()
                sig=hmac.new(credential.encode(),string.encode(),"sha256").hexdigest()
                if not hmac.compare_digest(sig,self.headers.get("X-Signature","")):
                    return self.send_error(403)
                if self.command=="PUT":
                    doc=json.loads(data)
                    rid=self.path.split("/")[-1]
                    art=hashlib.sha256(base64.b64decode(doc["artifact"])).hexdigest()
                    if self.path in effects or self.headers.get("Idempotency-Key")!=rid or doc["manifest"]["artifact"]!=art:
                        return self.send_error(409)
                    effects[self.path]=dict(release=rid,artifact=art,healthy=True)
                if self.path not in effects:return self.send_error(404)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(effects[self.path]).encode())
            do_GET=do_PUT=request
        service=ThreadingHTTPServer(("127.0.0.1",0),Target)
        self.addCleanup(service.server_close)
        self.addCleanup(service.shutdown)
        threading.Thread(target=service.serve_forever,daemon=True).start()
        origin="http://127.0.0.1:"+str(service.server_port)
        with tempfile.NamedTemporaryFile() as key:
            key.write(credential.encode()); key.flush()
            f("credential.grant",ref="deploy",action="deploy",file=key.name,url=origin,project="orchard",
              actors=["owner"],expires=int(time.time())+300)
        f("project.create",id="orchard",policy=dict(remote_target=dict(origin=origin,credential="deploy")))
        cid,_=self.candidate("docs.md","Help")
        self.assertTrue(f("check.run",candidate=cid)["passed"])
        f("git.land",candidate=cid)
        r=f("release.run",candidate=cid)
        self.assertEqual(r["receipt"],f("release.readback",release=r["id"]))
        self.assertEqual(r["id"],f("release.run",candidate=cid)["id"])
        self.assertEqual(len(effects),1)
