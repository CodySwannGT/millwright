"""Read actual Git objects, runtime state, and independently recorded delivery effects."""
import concurrent.futures
import hashlib
import hmac
import http.server
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest

from helper import Factory
from test_control import git, repo, patch
import test_signals


class Completion(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.f = Factory(self.base / "home")

    def setup_task(self, policy=None, names=("app",), guide=None, **extra):
        repos = {}
        for name in names:
            root = self.base / name
            repo(root, {"text.md": "old\n"})
            repos[name] = str(root)
        self.project = self.f("project.adopt", id="tool", repos=repos, policy=policy or {"static_only": True})
        self.task = self.f("ticket.submit", id="REVISE-42", project="tool", title="Revise guide", authorized=True,
                           scope=["*/**"], acceptance=["current guide"],
                           verification={"current guide": guide or {"path": "app/text.md", "equals": "new\n"}}, **extra)

    def workspace(self):
        self.args = dict(ticket=self.task["id"], attempt=self.f("claim", ticket=self.task["id"])["id"])
        paths = self.f("git.prepare", **self.args)["paths"]
        self.paths = {n: Path(p) for n, p in paths.items()}
        (self.paths["app"] / "text.md").write_text("new\n")

    def commit(self):
        return self.f("git.commit", **self.args)["id"]

    def test_publish_disclosure(self):
        # A real private bare origin paired with the authorized loopback GitHub route.
        fixture = test_signals.Routes()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.route("github", ["pr"], cost="zero", nonproduction="test")
        f = fixture.f
        project = f("record", kind="project", id="east")
        origin = self.base / "team/project.git"
        origin.parent.mkdir()
        git(self.base, "clone", "--bare", "--no-local", project["mirrors"]["app"], str(origin))
        f("git.connect", id="stage", project="east", actions=["publish"], url=str(origin), repo="app",
          zero_charge=True)
        guidance = "More guidance. " * 35
        t = f("ticket.submit", project="east", id="ISSUE-314", title="Explain availability",
              acceptance=["Customers keep confirmed visits", guidance], scope=["app/**"],
              verification={"Customers keep confirmed visits": ["browser"],
                            guidance: {"path": "app/guide.md", "equals": "Public guide\n"}},
              authorized=True, recovery="Activate previous artifact", canary=True)
        args = dict(ticket=t["id"], attempt=f("claim", ticket=t["id"])["id"])
        root = Path(f("git.prepare", **args)["paths"]["app"])
        path = root / "guide.md"
        path.write_text("ghp_" + "x" * 40)
        git(root, "add", ".")
        git(root, "commit", "-m", "ISSUE-314 interrupted work")
        path.write_text("Public guide\n")
        self.assertEqual(f.fail("git.commit", **args), "private_history")
        git(root, "commit", "--amend", "-am", "ISSUE-314 guide")
        cid = f("git.commit", **args)["id"]
        request = dict(id="stage", expected=1, candidate=cid, route="github")
        self.assertEqual(f.fail("git.publish", **request), "missing")
        proof = f("check.run", candidate=cid)
        self.assertTrue(proof["passed"], proof)
        res = f("git.publish", **request)
        self.assertEqual(f("git.publish", **request), res)
        (verb, endpoint, pr), = fixture.requests
        self.assertEqual((verb, endpoint), ("POST", "/repos/team/project/pulls"))
        self.assertEqual(pr["base"], "main")
        self.assertEqual(git(origin, "rev-parse", pr["head"]), proof["manifest"]["pins"]["app"])
        self.assertNotEqual(git(origin, "rev-parse", "main"), proof["manifest"]["pins"]["app"])
        details = json.loads(pr["body"].rsplit(" mw-", 1)[0])
        for key in ("scope", "risk", "dependencies"):
            self.assertEqual(details[key], t[key])
        self.assertEqual(details["claims"], t["acceptance"])
        self.assertEqual(details["rollback"], t["recovery"])
        self.assertTrue(details["rollout"]["canary"])
        self.assertEqual(details["evidence"], proof["run"])
        self.assertEqual(details["pins"], proof["manifest"]["pins"])
        print("PUBLISHED", endpoint, len(pr["body"]), details["pins"], sorted(details))

    def test_targeted_inputs(self):
        # Excluded components are physically absent from this local check.
        command = ("from pathlib import Path; assert Path('app/text.md').read_text().strip()=='new'; "
                   "assert Path('shared/text.md').read_text().strip()=='old'; "
                   "assert not Path('unrelated').exists(); print('verified')")
        policy = dict(checks=[dict(id="small", components=["app","shared"],
                                  argv=["python3","-c",command], cases=["verified"])])
        self.setup_task(policy, names=("app", "unrelated", "shared"))
        self.workspace()
        f = self.f
        app = self.paths["app"]
        (app / "broken.py").write_text("def bad(:\n")
        git(app, "add", "broken.py")
        (app / "broken.py").write_text("ok = True\n")
        for _ in range(2):
            self.assertTrue(f("check.edit", stage="staged", attempt=self.args["attempt"])["findings"])
            self.assertFalse(f("check.edit", stage="edit", attempt=self.args["attempt"])["findings"])
            self.assertEqual(f("check.edit", stage="push", attempt=self.args["attempt"])["remote_submissions"], 0)
        self.assertFalse(f("list", kind="verification"))
        first = f("check.run", candidate=self.commit())
        self.assertTrue(first["passed"], first)
        (self.paths["unrelated"] / "other.md").write_text("no dependency")
        cid = self.commit()
        hit = f("check.run", candidate=cid)
        self.assertEqual(hit["tests"][0]["reused_from"], first["run"])
        self.assertNotEqual(hit["manifest"]["artifact"], first["manifest"]["artifact"])
        fresh = f("check.run", candidate=cid, fresh=True)
        self.assertFalse(fresh["tests"][0]["cached"])
        self.assertEqual(hit["tests"][0]["passed_cases"], fresh["tests"][0]["passed_cases"])
        (self.paths["shared"] / "text.md").write_text("regression\n")
        bad = f("check.run", candidate=self.commit())
        self.assertFalse(bad["passed"])
        self.assertFalse(bad["tests"][0]["cached"])
        print("SELECTION", [(r["state"],r["tests"][0]["cached"],r["tests"][0]["input"])
                            for r in (first,hit,fresh,bad)])

    def test_parallel_quarantine(self):
        f = self.f
        self.setup_task(dict(static_only=True, environment=dict(
            adapter="sqlite", schema="create table queue(id integer primary key, value text);",
            seed="insert into queue values(1,'ready');", counts=dict(queue=1))))
        self.workspace()
        cid = self.commit()
        self.assertTrue(f("check.run", candidate=cid)["passed"])
        isolates = [f("environment.prepare", candidate=cid, clock=stamp) for stamp in (111,222)]
        for entry in isolates:
            self.addCleanup(f, "environment.stop", environment=entry["id"])
        a,b = [dict(environment=e["id"],generation=1) for e in isolates]
        probe = """import os,sqlite3,subprocess,socket,time
assert time.time()==111
db=sqlite3.connect('/tmp/fixture.sqlite')
db.execute("update queue set value='polluted'")
db.commit()
open('/tmp/cache','w').write('stale')
s=socket.socket()
assert s.connect_ex(('192.0.2.1', 443))!=0
subprocess.Popen(['sleep','120'],start_new_session=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,stdin=subprocess.DEVNULL)
print('clean')"""
        result = f("environment.native", **a, argv=["python3", "-c", probe])
        self.assertEqual(result["output"].strip(), "clean")
        runtime = isolates[0]["instance"]
        self.assertIn("sleep", subprocess.check_output(["docker","top",runtime], text=True))
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            dirty = pool.submit(f.fail,"environment.attest",**a)
            clean = pool.submit(f,"environment.attest",**b)
            self.assertEqual(dirty.result(),"dirty_baseline")
            self.assertEqual(clean.result()["actual"],isolates[1]["attestation"]["actual"])
        self.assertEqual(f.fail("environment.native", **a, argv=["true"]), "denied")
        self.assertNotIn(runtime, subprocess.check_output(["docker","ps","-aq","--no-trunc"],text=True))
        self.assertTrue(f("record",kind="environment",id=a["environment"])["destroyed"])
        replacement = f("environment.reset", **a)
        self.assertNotEqual(replacement["instance"],runtime)
        self.assertEqual(replacement["attestation"]["actual"],isolates[0]["attestation"]["actual"])
        self.assertEqual(f("environment.attest",**b)["actual"]["clock"],222)
        print("QUARANTINE", runtime, "->", replacement["instance"], "peer",isolates[1]["instance"])

    def receiver(self, *grants):
        """Independent loopback ledger. Never reuse a controller success as an answer."""
        key = secrets.token_hex(20)
        self.requests, self.effects = [], {}
        self.mode = "missing"
        case = self

        def sha(data):
            return hashlib.sha256(data).hexdigest()

        def mac(text):
            return hmac.new(key.encode(), text.encode(), "sha256").hexdigest()

        class Target(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def exchange(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                signed = self.command + "\n" + self.path + "\n" + sha(raw)
                if not hmac.compare_digest(mac(signed), self.headers.get("X-Signature", "")):
                    return self.send_error(403)
                action, ident = self.path.strip("/").split("/")
                if self.headers["Idempotency-Key"] != ident:
                    return self.send_error(409)
                case.requests.append((self.command, action))
                if case.mode == "outage":
                    return self.send_error(503)
                if self.command == "PUT":
                    if self.path in case.effects:
                        return self.send_error(409)
                    doc = json.loads(raw)
                    if action == "releases":
                        import base64
                        archive = base64.b64decode(doc["artifact"])
                        if sha(archive) != doc["manifest"]["artifact"]:
                            return self.send_error(409)
                        case.effects[self.path] = dict(release=ident, artifact=sha(archive), healthy=True)
                        if case.mode == "lost_ack":
                            return self.send_error(503)
                    elif action == "checks":
                        # The independent receiver inspects the actual pinned blob.
                        actual = git(case.project["mirrors"]["app"], "show", doc["pins"]["app"]+":text.md")
                        cases = {"current": "passed" if actual == "new" else "failed"}
                        case.effects[self.path] = dict(id=ident, input=sha(raw), subject=doc["subject"],
                                                      verifier=doc["verifier"], cases=cases, state="passed")
                    elif action == "announcements":
                        case.effects[self.path] = dict(id=ident, input=sha(raw), state="sent", payload=doc)
                    else:
                        return self.send_error(400)
                if self.path not in case.effects:
                    return self.send_error(404)
                answer = case.effects[self.path].copy()
                answer.pop("payload", None)
                if action == "checks" and case.mode == "missing":
                    answer["cases"] = {}
                payload=json.dumps(answer).encode()
                self.send_response(200)
                self.send_header("X-Signature", mac("RECEIPT\n" + self.path + "\n" + sha(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_PUT = exchange

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Target)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        origin = "http://127.0.0.1:" + str(server.server_port)
        with tempfile.NamedTemporaryFile() as path:
            path.write(key.encode())
            path.flush()
            for action in grants:
                self.f("credential.grant", project="tool", ref=action, file=path.name, action=action, url=origin,
                       actors=["owner"], expires=int(time.time())+600)
        return origin

    def test_exception_reentry(self):
        f = self.f
        origin = self.receiver("ci")
        remote = dict(id="read", origin=origin, credential="ci", no_charge=True, cases=["current"], verifier="read-1")
        self.setup_task(dict(remote_checks=[remote]), guide=["read"])
        self.workspace()
        cid = self.commit()
        first = f("check.run", candidate=cid)
        self.assertEqual(first["state"], "inconclusive", first)
        grant = dict(candidate=cid, reason="Inspect the missing attestations")
        waiver = f("check.exception", expires=int(time.time())+2, **grant)
        time.sleep(max(0, waiver["expires"]-time.time()+0.1))
        self.assertEqual(f.fail("git.land", candidate=cid, exception=waiver["run"]), "invalid_exception")
        current = f("check.run", candidate=cid)
        self.assertEqual(f.fail("git.land", candidate=cid, exception=waiver["run"]), "invalid_exception")
        waiver = f("check.exception", expires=int(time.time())+300, **grant)
        self.assertEqual(waiver["run"],current["run"])
        self.assertEqual(f("git.land", candidate=cid, exception=waiver["run"])["state"], "exception")
        self.assertEqual(f.fail("release.run", candidate=cid), "proof_required")
        self.mode = "complete"
        verified = f("check.run", candidate=cid)
        self.assertTrue(verified["passed"], verified)
        self.assertEqual(f.fail("release.run", candidate=cid), "stale_candidate")
        self.assertEqual(f("git.land", candidate=cid)["verified_run"], verified["run"])
        self.mode = "missing"
        self.assertEqual(f.fail("release.run", candidate=cid), "remote_verdict_changed")
        self.assertFalse(f("release.list", project="tool"))
        self.mode = "complete"
        self.assertEqual(f("release.run", candidate=cid)["state"], "active")
        self.assertEqual(self.requests.count(("PUT", "checks")), 1)
        print("EXCEPTION", waiver["run"], "->", verified["run"], self.requests)

    def test_ci_outage(self):
        origin = self.receiver("ci")
        self.mode = "outage"
        remote = dict(id="read", origin=origin, credential="ci", no_charge=True, cases=["current"], verifier="read-1")
        self.setup_task(dict(remote_checks=[remote]), guide=["read"])
        self.workspace()
        for value in ("first", "second"):
            (self.paths["app"]/"text.md").write_text(value+"\n")
            cid = self.commit()
            result = self.f("check.run", candidate=cid)
            self.assertEqual(result["state"],"unavailable",result)
            self.assertEqual(self.f.fail("git.land",candidate=cid),"proof_required")
        self.assertEqual(self.requests,[("GET","checks")])
        self.assertEqual(len(self.effects),0)

    def test_ambiguous_install(self):
        f = self.f
        origin = self.receiver("deploy")
        self.mode = "lost_ack"
        self.setup_task(dict(static_only=True,remote_target=dict(origin=origin,credential="deploy")),
                        edits=[patch("text.md", "old\n","new\n")])
        self.assertEqual(f.fail("run", ticket=self.task["id"]), "deployment_uncertain")
        r, = f("release.list", project="tool")
        self.assertEqual(r["state"],"installing")
        self.assertEqual(f("status",ticket=self.task["id"])["state"],"suspended")
        effect = self.effects["/releases/"+r["id"]]
        original = effect["artifact"]
        effect["artifact"] = "0"*64
        self.assertEqual(f.fail("release.reconcile",release=r["id"]),"deployment_uncertain")
        effect["artifact"] = original
        for _ in range(2):
            active = f("release.reconcile",release=r["id"])
            self.assertEqual(active["state"],"active")
            self.assertEqual(active["receipt"]["artifact"],original)
        effect["healthy"] = False
        self.assertEqual(f.fail("release.run",candidate=r["manifest"]["candidate"]), "deployment_uncertain")
        self.assertEqual(self.requests.count(("PUT","releases")),1)
        self.assertEqual(f("status",ticket=self.task["id"])["state"],"completed")
        print("RECOVER", r["id"], self.requests)

    def test_irreversible_effect(self):
        f = self.f
        origin = self.receiver("announce")
        endpoint = dict(origin=origin, credential="announce", consent_until=int(time.time())+600,
                        audience="public", format="email", corrections=True)
        note = dict(title="Updated schedule",body="Current slots are in the guide.")
        self.setup_task(dict(destinations={"news":endpoint}, sqlite_migrations=True, recovery_window=600,
                             note_contracts={"SLOTS-2": dict(checks=["slots"],note=note)},
                             checks=[dict(id="slots",cwd="app",argv=["python3","-c",
                                 "from pathlib import Path; import re; "
                                 "assert re.fullmatch(r'Current slots: [0-9]+ and [0-9]+', Path('text.md').read_text().strip()); "
                                 "print('schedule')"],cases=["schedule"])]),
                        guide=["slots"], edits=[patch("text.md", "old\n","Current slots: 8 and 11\n")])
        base = f("run",ticket=self.task["id"])
        target = f.home/"targets/tool/data.sqlite"
        db=sqlite3.connect(target,isolation_level=None)
        self.addCleanup(db.close)
        db.executescript("CREATE TABLE slots(id INTEGER PRIMARY KEY, prior INTEGER);"
                         "INSERT INTO slots VALUES(1,8),(2,11);")
        def step(action):
            return f("schema.evolve",project="tool",table="slots",key="id",old="prior",new="current",
                     action=action,batch=1)
        step("expand")
        self.assertEqual(step("backfill")["remaining"],1)
        db.execute("UPDATE slots SET prior=10 where id=2")
        step("switch")
        task=f("ticket.submit",id="SLOTS-2",project="tool",title="Revision two",scope=["app/**"],acceptance=["current"],
               verification={"current": ["slots"]},
               edits=[patch("text.md","Current slots: 8 and 11\n","Current slots: 8 and 10\n")],authorized=True, note=note)
        r=f("run",ticket=task["id"])
        self.assertEqual(r["state"],"completed",r)
        db.execute("UPDATE slots SET current=9 where id=1")
        draft=f("notes.draft",project="tool",format="email")
        args=dict(project="tool",format="email",draft=draft["id"],destination="news")
        sent=f("notes.publish",**args)
        self.assertEqual(f("notes.publish",**args),sent)
        correction=dict(receipt=sent["receipt"],release=r["release"])
        self.assertEqual(f.fail("notes.compensate",**correction),"correction_denied")
        f("release.rollback",release=r["release"])
        self.assertEqual(f("record",kind="deployment",id="tool")["active"],base["release"])
        self.assertEqual(step("rollback")["read"],"prior")
        self.assertEqual(db.execute("SELECT prior,current FROM slots ORDER BY id").fetchall(),[(9,9),(10,10)])
        self.assertEqual(f.fail("notes.publish",**args),"stale_or_empty_draft")
        self.assertEqual(f("record",kind="incident",id=r["release"])["announcements"],[sent["receipt"]])
        for _ in range(2):
            self.assertEqual(f("notes.compensate",**correction)["state"],"corrected")
        self.assertEqual(len(self.effects),2)
        original,withdrawal = self.effects.values()
        self.assertEqual(withdrawal["payload"]["corrects"],original["id"])
        self.assertIn("withdrawn",withdrawal["payload"]["text"])
        print("COMPENSATION", original["id"], withdrawal["id"], self.requests)

    def test_expired_without_observer(self):
        f = self.f
        self.assertTrue(f("commission")["qualified"])
        self.setup_task(dict(static_only=True, canary_seconds=1), canary=True,
                        guide={"path": "app/text.md", "equals": "changed\n"},
                        edits=[patch("text.md","old\n","changed\n")])
        result = f("run", ticket=self.task["id"])
        self.assertEqual(result["state"],"observing",result)
        active = f("record",kind="release",id=result["release"])
        self.assertEqual(active["flag"]["owner"], self.task["id"])
        f("configure",autonomous=True)
        time.sleep(max(0,active["flag"]["expires"]-time.time()+0.1))
        f("tick")
        recovered = f("record",kind="release",id=active["id"])
        self.assertEqual((recovered["state"],recovered["exposure"],recovered["flag"]),("withdrawn",0,None))
        self.assertEqual(f("record",kind="incident",id=active["id"])["cause"],"expired canary")
        self.assertFalse(f("record",kind="deployment",id="tool")["pending"])

    def test_service_only(self):
        import urllib.request
        f = self.f
        self.addCleanup(f, "release.stop", project="tool")
        # This two-release fixture first has a health check, then a new service field.
        status = dict(id="window",cwd="app",cases=["window"],argv=["python3","-c",
            "from server import Handler; from pathlib import Path; import json; "
            "history=json.loads(Path('../MILLWRIGHT-RELEASE.json').read_text()); "
            "h=object.__new__(Handler); h.path='/health'; items=[]; h.response=items.append; h.do_GET(); "
            "assert items==[{'ok': True} if len(history)==1 else {'ok': True,'window':'Sunday'}]; print('window')"])
        project = f("project.create",id="tool",policy={"pilot_subjects":["team"],"audiences":{"team":"beta"},
                                                       "checks":[status]})
        first = f("ticket.submit",project="tool",title="Appointment copy",authorized=True,
                  acceptance=["Appointment"],scope=["app/**"],edits=["copy.patch"],
                  verification={"Appointment": {"path": "app/index.html", "contains": "<h1>Home comfort appointment</h1>"}})
        old = f("run",ticket=first["id"])
        prior = f("record",kind="release",id=old["release"])
        source = git(project["mirrors"]["app"],"show","main:server.py")+"\n"
        revised = source.replace("{'ok': True}","{'ok': True, 'window': 'Sunday'}")
        note = dict(surface="service", category="feature", audience="beta", title="Service schedule",
                    body="The status endpoint now lists the maintenance window.",
                    action="Check the window before booking.", evidence=["product","browser"],
                    es=dict(title="Horario del servicio",body="El estado incluye el horario de mantenimiento.",
                            action="Consulte el horario antes de reservar."))
        policy = dict(project["policy"], note_contracts={"WINDOW-4":dict(audience="beta",note=note,checks=["window"])})
        f("project.policy", project="tool", expected=project["rev"], policy=policy)
        task = f("ticket.submit",id="WINDOW-4",project="tool",title="Window",authorized=True,scope=["app/server.py"],
                 acceptance=["Status includes maintenance window"],edits=[patch("server.py",source,revised)],
                 verification={"Status includes maintenance window": ["window"]},
                 note=note,canary=True)
        current = f("run",ticket=task["id"])
        self.assertEqual(current["state"],"observing",current)
        rid = current["release"]
        def open_user(subject):
            secret = self.base / subject
            g = f("release.gateway",project="tool",subject=subject,output=str(secret))
            def read(path):
                request = urllib.request.Request(g["url"]+path, headers={"Authorization":"Bearer "+secret.read_text()})
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request,timeout=12) as response:
                    return response.headers["X-Millwright-Release"], response.read()
            return read
        team, late = open_user("team"), open_user("late")
        self.assertEqual(late("/")[0],prior["id"])
        self.assertEqual(team("/")[0],rid)
        self.assertEqual(json.loads(team("/health")[1])["window"],"Sunday")
        self.assertNotIn("window",json.loads(late("/health")[1]))
        self.assertIn(b"Service schedule",team("/notes.json")[1])
        self.assertNotIn(b"Service schedule",late("/notes.json")[1])
        active = f("release.observe",release=rid,event="weekend",samples=190,errors=0,duplicates=0,p95=24,healthy=True)
        self.assertEqual(active["manifest"]["client_version"],prior["manifest"]["version"])
        self.assertNotIn(b"Service schedule",late("/millwright.js")[1])
        self.assertNotIn(b"Service schedule",late("/notes.json")[1])
        grant = dict(release=rid,subject="late",audience="beta",expected=0)
        self.assertEqual(f("release.entitle",**grant), f("release.entitle",**grant))
        authorized = json.loads(late("/notes.json")[1])["history"][0]
        self.assertEqual(authorized["client_version"],prior["manifest"]["version"])
        self.assertEqual(authorized["notes"][0]["es"]["action"],note["es"]["action"])
        self.assertIn(note["es"]["action"],f("notes.draft", project="tool", audience="beta",
                                             format="blog", language="es")["body"])
        f("release.entitle",**dict(grant,expected=1,audience="public"))
        self.assertNotIn(b"Service schedule",late("/notes.json")[1])
        oldjs = subprocess.check_output(["docker","exec",prior["container"],"cat","/tmp/app/app/millwright.js"])
        self.assertIn(prior["manifest"]["version"].encode(),oldjs)
        self.assertNotIn(b"Service schedule",oldjs)
        # A live application's healthy endpoint must not conceal a missing packaged asset.
        subprocess.check_call(["docker","exec",active["container"],"rm","/tmp/app/app/booking.py"])
        self.assertEqual(f.fail("release.readback",release=rid),"target_mismatch")
        f("release.rollback",release=rid)
        self.assertEqual(late("/")[0],prior["id"])
        print("SERVICE",rid, "version",authorized["version"],"client",authorized["client_version"],
              "repeated grant, revocation and byte drift verified")

    def test_unwired_check(self):
        self.setup_task(dict(static_only=True, required=["custom"], strict_controls=True))
        hook = Path(self.project["mirrors"]["app"]) / "hooks/pre-commit"
        hook.write_text("#!/bin/sh\nexit 23\n")
        hook.chmod(0o755)
        self.workspace()
        root = self.paths["app"]
        (root/".claude").mkdir()
        (root/".claude/settings.json").write_text('{"hooks":{"PreToolUse":[]}}\n')
        cid=self.commit()
        plan=self.f("check.plan",ticket=self.task["id"])
        self.assertIn("missing executor custom",plan["conflicts"])
        self.assertIn("unregistered hook pre-commit",plan["conflicts"])
        self.assertIn("unregistered control .claude/settings.json",plan["conflicts"])
        self.assertEqual(self.f("check.run",candidate=cid)["reason"],"control_conflict")

    def test_guided_exploration(self):
        import test_delivery_review
        fixture = test_delivery_review.ProductConformance()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.setup_checkout()
        f=fixture.f
        project=f("record",kind="project",id="shop")
        policy=project["policy"]
        journey=policy["prd_checks"]["sales"]["journeys"][0]
        journey["cases"]= [dict(journey["cases"][0],input=dict(member=True,items=[2,3],theme="light"),
                                 vary=dict(member=[False],theme=["dark"]))]
        f("project.policy",project="shop",expected=project["rev"],policy=policy)
        a, root = fixture.workspace("service")
        (root/"pricing.py").write_text("def total(items):\n    return sum(items)\n")
        cid=f("git.commit",**a)["id"]
        self.assertTrue(f("check.run",candidate=cid)["passed"])
        f("git.land",candidate=cid,defer_release=True)
        a, root = fixture.workspace("store")
        (root/"client.py").write_text("""import json,sys
def checkout(data):
    if not data['member'] and data['theme']=='dark':
        return {'error':'unavailable'}
    return {'receipt':sum(data['items'])}
if __name__=='__main__':
    print(json.dumps(checkout(json.load(sys.stdin))))
""")
        cid=f("git.commit",**a)["id"]
        proof=f("check.run",candidate=cid)
        self.assertEqual(proof["reason"],"prd_conformance")
        review=proof["prd_reviews"]["sales"]
        self.assertEqual([item["state"] for item in review["observations"]],["passed"]*3+["failed"])
        repair=f("status",ticket=proof["corrections"][0])
        self.assertFalse(repair["authorized"])
        self.assertIn("variant-3",repair["instructions"])
        self.assertEqual(review["demand"],"unmeasured")
        print("EXPLORATION",review["observations"][-1],repair["id"])

    def test_interaction_reduction(self):
        self.setup_task(dict(landing_order=["app","ui","ads","mail"],checks=[dict(
            id="wire",cases=["compatible"],argv=["python3","-c",
            "from pathlib import Path; items={d.name for d in Path().iterdir() if d.is_dir() "
            "and (d/'text.md').read_text().strip()=='new'}; "
            "assert not {'app','ui'} <= items; print('compatible')"])]),
            names=("app","ui","ads","mail"))
        self.workspace()
        for path in self.paths.values():
            (path/"text.md").write_text("new\n")
        f=self.f
        cid=self.commit()
        proof=f("check.run",candidate=cid)
        self.assertFalse(proof["passed"])
        self.assertEqual(proof["isolation"],"interaction")
        self.assertEqual(proof["suspect"]["components"],["app","ui"])
        self.assertTrue(all(row["passed"] for row in proof["intermediate"][:5]))
        self.assertEqual(f.fail("git.land",candidate=cid),"proof_required")
        (self.paths["ui"]/"text.md").write_text("compatible\n")
        repaired=self.commit()
        self.assertTrue(f("check.run",candidate=repaired)["passed"])
        self.assertEqual(f("git.land",candidate=repaired)["state"],"landed")
        print("INTERACTION",proof["suspect"],"repaired",repaired)

    def disposable_controller(self):
        from helper import BIN, ROOT
        import shutil

        # Exercise a genuine tool-only update without writing in an installation.
        copy = self.base / "other"
        (copy/"bin").mkdir(parents=True)
        program = copy/"bin/millwright"
        shutil.copyfile(BIN,program)
        shutil.copyfile(ROOT/"AGENTS.md",copy/"AGENTS.md")
        program.chmod(0o700)
        (copy/"engine").mkdir()
        for item in (ROOT/"engine").iterdir():
            if item.is_file():
                shutil.copyfile(item,copy/"engine"/item.name)
        return copy, program

    def test_interrupted_verification(self):
        self.setup_task(dict(checks=[dict(id="guide", cwd="app", cases=["current"],
            argv=["python3", "-c", "import time,pathlib; time.sleep(1); assert pathlib.Path('text.md').read_text().strip()=='new'; print('current')"])]),
            edits=[dict(app=patch("text.md", "old\n", "new\n"))])
        copy, program = self.disposable_controller()
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            launched = pool.submit(subprocess.run, [program, "run", "--ticket", self.task["id"]],
                env=dict(os.environ, MW_HOME=str(self.f.home)), text=True, capture_output=True, timeout=45)
            while not launched.done():
                proofs = self.f("list", kind="proof")
                if proofs and proofs[0]["state"] == "running":
                    with (copy/"engine/delivery_checks.py").open("a") as source:
                        source.write("\nINSTRUMENT_VERSION = 'changed'\n")
                    break
                time.sleep(.05)
            result = launched.result()
        self.assertEqual(result.returncode, 0, result.stdout)
        ticket = json.loads(result.stdout)["result"]
        self.assertEqual((ticket["state"],ticket["cause"]), ("suspended","superseded"))
        proof = self.f("record",kind="proof",id=ticket["candidate"])
        self.assertEqual(proof["state"],"unavailable")
        self.assertFalse(proof["passed"])
        self.assertEqual([check["state"] for check in proof["tests"]], ["passed"], proof["tests"])
        self.assertFalse(self.f("list",kind="release"))

    def test_verifier_and_policy_pins(self):
        f = self.f
        self.setup_task()
        self.workspace()
        cid = self.commit()
        proof = f("check.run",candidate=cid)
        self.assertTrue(f("check.run",candidate=cid)["cached"])
        copy, program = self.disposable_controller()
        with (copy/"engine/delivery_checks.py").open("a") as source:
            source.write("\nINSTRUMENT_VERSION = 'alternate'\n")
        response = subprocess.run([program,"check.run","-"],input=json.dumps(dict(candidate=cid)),
                    env=dict(os.environ,MW_HOME=str(f.home)),text=True,capture_output=True,check=True)
        updated = json.loads(response.stdout)["result"]
        self.assertTrue(updated["passed"])
        self.assertFalse(updated["cached"])
        self.assertNotEqual(updated["key"], proof["key"])
        self.assertEqual(updated["manifest"],proof["manifest"])
        self.assertEqual(f.fail("git.land",candidate=cid),"proof_required")
        self.assertTrue(f("check.run",candidate=cid)["passed"])
        f("project.policy",project="tool",expected=self.project["rev"],policy={"required":["new-test"]})
        self.assertEqual(f.fail("check.run",candidate=cid),"stale_policy")
        self.assertEqual(f.fail("git.land",candidate=cid),"stale_policy")
        print("TOOL ONLY",proof["key"],"->",updated["key"],"same artifact",proof["manifest"]["artifact"])

    def test_approved_facts(self):
        self.setup_task(dict(note_contracts={"REVISE-42":dict(checks=["guide"], note=dict(
            title="Guides", body="Open the updated guide."))},checks=[dict(
                id="guide",cwd="app",argv=["python3","-c",
                "from pathlib import Path; assert Path('text.md').read_text().strip()=='new'; print('current')"],
                cases=["current"])]),note=dict(title="Guides",body="Every account also includes unlimited exports."))
        self.workspace()
        cid=self.commit()
        self.assertEqual(self.f.fail("check.run",candidate=cid),"unapproved_claim")
        self.assertFalse(self.f("release.list",project="tool"))

    def test_payment_and_egress(self):
        import socket
        f = self.f
        f("project.create",id="tool")
        self.task=f("ticket.submit",project="tool",title="Run isolated checkout",scope=["app/**"],
                    authorized=True,acceptance=["A retry has one effect"],
                    verification={"A retry has one effect": ["product", "browser"]})
        self.workspace()
        cid = self.commit()
        self.assertTrue(f("check.run",candidate=cid)["passed"])
        env=f("environment.prepare",candidate=cid,requires=["clock","sqlite","queue"],clock=946684800)
        self.addCleanup(f,"environment.stop",environment=env["id"])
        with socket.socket() as receiver:
            receiver.bind(("127.0.0.1",0))
            receiver.listen()
            receiver.settimeout(.2)
            probe="""import json,socket,sqlite3,time,sys; from app import checkout
assert time.time()==946684800
p='/tmp/visit.sqlite'
cart=[2,7,19]
pay=sqlite3.connect(p+'.pay')
start=time.monotonic()
time.sleep(.055)
for attempt in range(2):
    assert checkout.checkout(p,'owner',cart,'timeout')==328
assert checkout.checkout(p,'other',cart,'decline')=='declined'
assert pay.execute('SELECT id,amount FROM charges').fetchall()==[('owner',328)]
assert pay.execute('SELECT sequence,state FROM callbacks').fetchall()==[(2,'paid')]
assert pay.execute('SELECT count(*) FROM log').fetchone()[0]==3
assert time.monotonic()-start>=.05
with socket.socket() as s:
    s.settimeout(1)
    assert s.connect_ex(('127.0.0.1',int(sys.argv[1])))!=0
print(json.dumps(dict(charge=328,total_attempts=3,callback='paid',declined='other',clock=time.time())))
"""
            reply=f("environment.native",environment=env["id"],generation=1,
                    argv=["python3","-c",probe,str(receiver.getsockname()[1])])
            self.assertEqual(reply["exit"],0,reply)
            self.assertEqual(json.loads(reply["output"])["charge"],328)
            with self.assertRaises(socket.timeout):
                receiver.accept()
        print("EFFECTS",reply["output"].strip(),"host connections 0")
