"""Public-CLI delivery and fault tests. All target effects stay local."""

import base64
import contextlib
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
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from helper import Factory


def git(root, *args):
    return subprocess.check_output(["git", "-C", root, *args], text=True).strip()


class Delivery(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.addCleanup(self.f, "release.stop", project="orchard")

    def candidate(self, filename, content):
        f = self.f
        t = f(
            "ticket.submit",
            project="orchard",
            title=filename,
            scope=["app/**"],
            acceptance=["serve"],
            verification={"serve": {"path": "app/" + filename, "equals": content}},
            authorized=True,
        )
        attempt = f("claim", ticket=t["id"])["id"]
        w = f("git.prepare", ticket=t["id"], attempt=attempt)
        root = Path(w["paths"]["app"])
        (root / filename).write_text(content)
        return f("git.commit", ticket=t["id"], attempt=attempt)["id"], root

    def test_J1(self):
        f = self.f
        p = f(
            "project.create", id="orchard", policy=dict(pilot_subjects=["pilot", "guest-two"], audiences={"pilot": "beta"},
                    synthetic_waitlist=True, note_contracts={"THEME-67": dict(
                        audience="beta", checks=["browser"],
                        note=dict(title="Sign in update", body="The button now uses the same color in both themes."),
                        corrections=[dict(title="Sign in", body="Updated colors")])})
        )
        root = p["mirrors"]["app"]
        before = git(root, "show-ref")
        quote = f("quote", project="orchard", title="Earlier appointment waitlist", scope=["app/**"])
        self.assertIn("id", quote)
        self.assertEqual(before, git(root, "show-ref"))
        self.assertEqual(f("list", kind="ticket"), [])
        request = json.loads((Path(__file__).resolve().parents[1] / "examples/waitlist.json").read_text())
        t = f("ticket.submit", **dict(request, project="orchard", canary=True))
        self.assertTrue(f("explain", ticket=t["id"])["eligible"])
        broken = f("run", ticket=t["id"])
        self.assertEqual(broken["state"], "repair", broken)
        rejected = f("check.show", candidate=broken["candidate"])[0]
        self.assertFalse(rejected["passed"])
        self.assertEqual(f("release.list", project="orchard"), [])
        serving = f("run", ticket=t["id"])
        self.assertEqual(serving["state"], "observing", serving)
        exposure = dict(release=serving["release"], event="waitlist", from_gateway=True)
        self.assertEqual(f.fail("release.observe", **exposure), "missing_outcomes")
        for subject, decision in (("pilot", "accept"), ("guest-two", "decline")):
            key = f.home / "keys" / ("synthetic-" + subject)
            g = f("release.gateway", project="orchard", subject=subject, output=str(key),
                  synthetic_booking=True)
            def appointment(action):
                req = urllib.request.Request(
                    g["url"] + "/api/booking", json.dumps(dict(action=action)).encode(),
                    {"Authorization":"Bearer "+key.read_text(), "Content-Type":"application/json"})
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=15) as resp:
                    self.assertEqual(resp.headers["X-Millwright-Release"], serving["release"])
                    return json.load(resp)
            for _ in range(2):
                self.assertEqual(appointment("join")["slot"], 14)
                self.assertEqual(appointment("offer")["slot"], 14)
            for _ in range(10):
                if appointment("status")["attempts"] >= 2:
                    break
            for _ in range(2):
                observed = appointment(decision)
                self.assertEqual(observed["slot"], 10 if decision == "accept" else 14)
                self.assertEqual(observed["notices"], 1)
            f("release.revoke", gateway=g["id"])
        self.assertEqual(len(f("list", kind="pilot_outcome")), 2)
        self.assertEqual(f("release.observe", **exposure)["state"], "active")
        self.assertEqual(f("release.observe", **exposure)["state"], "active")
        done = f("status", ticket=t["id"])
        self.assertEqual(done["state"], "completed", done)
        self.assertIn(done["id"], git(root, "log", "-1", "--format=%s", "main"))
        proof = f("check.show", candidate=done["candidate"])[0]
        self.assertTrue(proof["passed"])
        self.assertIn("one simulated notice after retry", proof["integrated"]["driver"])
        self.assertEqual(len(proof["integrated"]["ui"]["evidence"][0]["journey"]), 6)
        self.assertTrue(proof["integrated"]["ui"]["evidence"][1]["es"])
        rel = f("release.list", project="orchard")[0]
        self.assertEqual(rel["manifest"]["artifact"], proof["manifest"]["artifact"])
        self.assertEqual(rel["receipt"], f("release.readback", release=done["release"]))
        js = f("release.preview", release=done["release"], path="/millwright.js")
        self.assertIn(rel["manifest"]["version"].encode(), base64.b64decode(js["content"]))
        draft = f("notes.draft", project="orchard")
        self.assertIn("Join the waitlist", draft["body"])
        self.assertFalse(draft["sent"])
        other = f(
            "ticket.submit",
            project="orchard",
            id="THEME-67", title="Match sign in colors",
            scope=["app/index.html"],
            authorized=True,
            edits=["red.patch"],
            acceptance=["match both modes"],
            verification={"match both modes": ["browser"]},
            design=[
                dict(
                    selector=".sign-in",
                    property="background-color",
                    light="rgb(179, 38, 30)",
                    dark="rgb(179, 38, 30)",
                )
            ],
            note=dict(
                title="Sign in update",
                body="The button now uses the same color in both themes.",
                audience="beta",
            ),
            canary=True,
        )
        next_release = f("run", ticket=other["id"])
        self.assertEqual(next_release["state"], "observing", next_release)
        rid = next_release["release"]

        def client(subject):
            loc = f.home / "keys" / subject
            gateway = f("release.gateway", project="orchard", subject=subject, output=str(loc))

            def fetch(path, authenticated=True):
                headers = {"Authorization": "Bearer " + loc.read_text()} if authenticated else {}
                request = urllib.request.Request(gateway["url"] + path, headers=headers)
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                    request, timeout=12
                ) as r:
                    return r.headers["X-Millwright-Release"], r.read()

            return gateway, fetch

        g1, pilot = client("pilot")
        g2, standard = client("standard")
        with self.assertRaises(urllib.error.HTTPError) as denied:
            standard("/", False)
        denied.exception.close()
        self.assertEqual(denied.exception.code, 403)
        self.assertEqual(pilot("/")[0], rid)
        self.assertEqual(standard("/")[0], done["release"])
        self.assertIn(b"Sign in update", pilot("/notes.json")[1])
        self.assertNotIn(b"Sign in update", standard("/notes.json")[1])
        self.assertEqual("paused", f("release.observe", release=rid, event="empty", samples=0)["state"])
        self.assertEqual(pilot("/")[0], done["release"])
        active = f(
            "release.observe",
            release=rid,
            event="exposure",
            samples=240,
            healthy=True,
            errors=0,
            p95=80,
            duplicates=0,
        )
        self.assertEqual("active", active["state"])
        self.assertEqual(standard("/")[0], rid)
        self.assertNotIn(b"Sign in update", standard("/notes.json")[1])
        self.assertEqual(active["staging"]["ui"]["evidence"][0]["browsed"], 2)
        proof = f("record", kind="verification", id=active["manifest"]["run"])
        checked = proof["integrated"]["baseline"]
        staged = active["staging"]["baseline"]
        self.assertNotEqual(checked["id"], staged["id"])
        self.assertEqual(checked["databases"], staged["databases"])
        self.assertNotIn("Sign in update", json.dumps(f("notes.feed", project="orchard")))
        self.assertIn("Sign in update", json.dumps(f("notes.feed", project="orchard", audience="beta")))
        self.assertEqual(
            f.fail("release.correct", release=rid, expected=0, note=dict(title="Private", body="MW-22")),
            "unsafe_note",
        )
        f("release.correct", release=rid, expected=0, note=dict(title="Sign in", body="Updated colors"))
        self.assertIn("Updated colors", f("notes.draft", project="orchard", audience="beta")["body"])
        # Exercise the browser on the actual serving gateway, including a
        # post-build correction and cleanup of restricted dialog contents.
        live = """
const {chromium}=require("playwright");
const env=process.platform==="linux" ? {...process.env,DBUS_SESSION_BUS_ADDRESS:"disabled:",DBUS_SYSTEM_BUS_ADDRESS:"disabled:",VK_ICD_FILENAMES:"/nonexistent"} : process.env; // See engine/delivery_ui.js.
const {url,key,version}=JSON.parse(require("fs").readFileSync(0));
let stage="launch";
(async()=>{
  const browser=await chromium.launch({env,chromiumSandbox:true});
  try{
    stage="page";
    const page=await browser.newPage({serviceWorkers:"block",locale:"en-US"});
    await page.route("**/*",route=>new URL(route.request().url()).origin===url ?
      route.continue({headers:{...route.request().headers(),authorization:"Bearer "+key}}) : route.abort());
    stage="navigation";
    await page.goto(url);
    const launch=page.getByRole("button",{name:"Version "+version+", view release notes",exact:true});
    const dialog=page.getByRole("dialog",{name:"Release history"});
    const current=page.getByText("Updated colors",{exact:true});
    const previous=page.getByText("Join the waitlist for an earlier visit",{exact:true});
    async function open(){
      stage="open";
      await launch.click();
      stage="correction";
      await current.waitFor({timeout:8000});
      await dialog.waitFor({state:"visible"});
    }
    async function dismiss(selected){
      stage="dismiss";
      await page.keyboard.press("Escape");
      await dialog.waitFor({state:"hidden",timeout:2500});
      stage="cleanup";
      await selected.waitFor({state:"detached",timeout:2500});
      stage="focus";
      if(!await launch.evaluate(button=>button.matches(":focus")))throw Error();
    }
    await open();
    stage="older";
    await page.getByRole("button",{name:"Older",exact:true}).click();
    await previous.waitFor({timeout:5000});
    await dismiss(previous);
    await open();
    await dismiss(current);
    stage="finish";
  }finally{await browser.close()}
})().then(()=>console.log("complete")).catch(error=>{
  const reason=error.name==="TimeoutError"?"timeout":String(error.message).includes("net::")?"network":"other";
  console.log(stage+" "+reason);
  process.exitCode=1;
});
"""
        result = subprocess.run(
            ["node", "-e", live], timeout=40, cwd=Path(__file__).resolve().parents[1],
            input=json.dumps(dict(url=g1["url"], key=(f.home/"keys/pilot").read_text(),
                                  version=active["manifest"]["version"])), text=True, capture_output=True,
        )
        if result.returncode or result.stdout.strip() != "complete":
            # Browser errors may contain headers or private page text. Accept only the fixed vocabulary.
            fields = result.stdout.split()
            phases = {"launch", "page", "navigation", "open", "correction", "older", "dismiss", "cleanup",
                      "focus", "finish"}
            if len(fields) == 2 and fields[0] in phases and fields[1] in {"timeout", "network", "other"}:
                self.fail(f"live history step={fields[0]} reason={fields[1]} exit={result.returncode}")
            self.fail(f"live history step=unknown reason=process exit={result.returncode}")
        f("release.rollback", release=rid)
        self.assertEqual(pilot("/")[0], done["release"])
        f("release.revoke", gateway=g1["id"])
        with self.assertRaises(urllib.error.HTTPError) as revoked:
            pilot("/")
        revoked.exception.close()
        self.assertEqual(f("release.readback", release=done["release"]), rel["receipt"])
        self.assertEqual(f("release.run", candidate=next_release["candidate"])["state"], "withdrawn")
        self.assertEqual(f.fail("release.observe", release=rid, event="late", samples=100), "stale_release")
        print(
            "J1",
            json.dumps(
                dict(
                    first_failure=rejected["state"],
                    version=rel["manifest"]["version"],
                    sha=rel["manifest"]["pins"],
                    artifact=rel["manifest"]["artifact"],
                    ui=proof["integrated"]["ui"],
                    draft=draft,
                    subsequent=active["manifest"]["version"],
                    rollback=rel["id"],
                )
            ),
        )

    def test_activation_controls(self):
        f = self.f
        f("project.create", id="orchard")
        cid, root = self.candidate("index.html", "<!doctype html><h1>Lost version control</h1>")
        run = f("check.run", candidate=cid)
        self.assertFalse(run["passed"])
        self.assertEqual(run["tests"][0]["state"], "passed")
        self.assertEqual(f.fail("git.land", candidate=cid), "proof_required")
        (root / "draft.txt").write_text("unverified draft")
        self.assertEqual(f.fail("check.run", candidate=cid), "uncommitted_changes")

    def test_green_wrapper(self):
        f = self.f
        f(
            "project.create",
            id="orchard",
            policy={"checks": [dict(id="required suite", argv=["true"], cases=["test_required"])]},
        )
        cid, _ = self.candidate("readme", "description")
        run = f("check.run", candidate=cid)
        self.assertEqual(run["state"], "inconclusive")
        self.assertEqual(run["tests"][0]["missing"], ["test_required"])

    def test_schema(self):
        f = self.f
        f("project.create", id="orchard", policy=dict(sqlite_migrations=True))
        root = f.home / "targets" / "orchard"
        root.mkdir(parents=True, exist_ok=True)
        # Seed an external application database. No writes to factory records.
        with contextlib.closing(sqlite3.connect(root / "data.sqlite")) as db:
            db.executescript(
                "create table slots(id INTEGER PRIMARY KEY,time INTEGER);insert into slots VALUES(1,14),(2,16);"
            )
            args = dict(project="orchard", table="slots", old="time", new="arrival", key="id")
            f("schema.evolve", action="expand", **args)
            self.assertEqual(f("schema.evolve", action="backfill", batch=1, **args)["remaining"], 1)
            self.assertEqual(f.fail("schema.evolve", action="switch", **args), "unreconciled")
            db.execute("update slots set time=5 where id=1")
            db.commit()
            f("schema.evolve", action="backfill", **args)
            self.assertEqual(f("schema.evolve", action="switch", **args)["read"], "arrival")
            self.assertEqual(db.execute("select arrival from slots where id=1").fetchone()[0], 5)
            self.assertEqual(
                f.fail("schema.evolve", action="retire", irreversible=True, **args), "recovery_window"
            )
            self.assertEqual(f("schema.evolve", action="rollback", **args)["read"], "time")

    def test_remote(self):
        f = self.f
        effects = {}
        credential = os.urandom(16).hex()

        class Target(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def request(self):
                data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                string = self.command + "\n" + self.path + "\n" + hashlib.sha256(data).hexdigest()
                sig = hmac.new(credential.encode(), string.encode(), "sha256").hexdigest()
                if not hmac.compare_digest(sig, self.headers.get("X-Signature", "")):
                    return self.send_error(403)
                if self.command == "PUT":
                    doc = json.loads(data)
                    rid = self.path.split("/")[-1]
                    if self.path in effects or self.headers.get("Idempotency-Key") != rid:
                        return self.send_error(409)
                    if self.path.startswith("/rollbacks/"):
                        previous = effects.get("/releases/" + doc["expected"])
                        if not previous or not previous["healthy"]:
                            return self.send_error(409)
                        previous["healthy"] = False
                        effects[self.path] = dict(
                            expected=doc["expected"],
                            active=doc["restore"],
                            artifact=doc["artifact"],
                            applied=True,
                        )
                    else:
                        art = hashlib.sha256(base64.b64decode(doc["artifact"])).hexdigest()
                        if doc["manifest"]["artifact"] != art:
                            return self.send_error(409)
                        effects[self.path] = dict(release=rid, artifact=art, healthy=True)
                if self.path not in effects:
                    return self.send_error(404)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(effects[self.path]).encode())

            do_GET = do_PUT = request

        service = ThreadingHTTPServer(("127.0.0.1", 0), Target)
        self.addCleanup(service.server_close)
        self.addCleanup(service.shutdown)
        threading.Thread(target=service.serve_forever, daemon=True).start()
        origin = "http://127.0.0.1:" + str(service.server_port)
        with tempfile.NamedTemporaryFile() as key:
            key.write(credential.encode())
            key.flush()
            f(
                "credential.grant",
                ref="deploy",
                action="deploy",
                file=key.name,
                url=origin,
                project="orchard",
                actors=["owner"],
                expires=int(time.time()) + 300,
            )
        f("project.create", id="orchard", policy=dict(remote_target=dict(origin=origin, credential="deploy")))
        cid, _ = self.candidate("docs.md", "Help")
        verdict = f("check.run", candidate=cid)
        self.assertTrue(verdict["passed"], verdict)
        f("git.land", candidate=cid)
        r = f("release.run", candidate=cid)
        self.assertEqual(r["receipt"], f("release.readback", release=r["id"]))
        self.assertEqual(r["id"], f("release.run", candidate=cid)["id"])
        self.assertEqual(len(effects), 1)
        self.assertEqual(f("release.rollback", release=r["id"])["state"], "withdrawn")
        self.assertEqual(len(effects), 2)
        self.assertEqual(f.fail("release.readback", release=r["id"]), "deployment_uncertain")
        self.assertEqual(f.fail("release.rollback", release=r["id"]), "stale_release")
        self.assertEqual(len(effects), 2)

    def test_attested_ci_and_publication(self):
        f = self.f
        effects = {}
        key = os.urandom(20).hex()

        def mac(s):
            return hmac.new(key.encode(), s.encode(), "sha256").hexdigest()

        def sha(data):
            return hashlib.sha256(data).hexdigest()

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def exchange(self):
                data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if mac(self.command + "\n" + self.path + "\n" + sha(data)) != self.headers["X-Signature"]:
                    return self.send_error(403)
                if self.command == "PUT":
                    if self.path in effects:
                        return self.send_error(409)
                    item = json.loads(data)
                    receipt = dict(input=sha(data), id=self.path.split("/")[-1])
                    if self.path.startswith("/checks/"):
                        receipt.update(
                            verifier=item["verifier"],
                            subject=item["subject"],
                            state="passed",
                            cases={case: "passed" for case in item["cases"]},
                        )
                    else:
                        assert "Sign in" in item["text"] and "ticket" not in item
                        receipt.update(state="sent")
                    effects[self.path] = json.dumps(receipt).encode()
                if self.path not in effects:
                    return self.send_error(404)
                payload = effects[self.path]
                self.send_response(200)
                self.send_header("X-Signature", mac("RECEIPT\n" + self.path + "\n" + sha(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_PUT = exchange

        service = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        self.addCleanup(service.server_close)
        self.addCleanup(service.shutdown)
        threading.Thread(target=service.serve_forever, daemon=True).start()
        origin = "http://127.0.0.1:" + str(service.server_port)
        expires = int(time.time()) + 600
        with tempfile.NamedTemporaryFile() as path:
            path.write(key.encode())
            path.flush()
            for ref in ("ci", "announce"):
                f(
                    "credential.grant",
                    ref=ref,
                    action=ref,
                    file=path.name,
                    url=origin,
                    project="orchard",
                    actors=["owner"],
                    expires=expires,
                )
        remote = dict(
            origin=origin, credential="ci", id="peer", verifier="verifier-1", cases=["theme"], no_charge=True
        )
        sink = dict(
            origin=origin, credential="announce", audience="public", format="email", consent_until=expires
        )
        f(
            "project.create",
            id="orchard",
            policy=dict(
                remote_checks=[remote],
                note_contracts={"THEME-73": dict(checks=["peer", "browser"],
                    note=dict(title="Sign in", body="Adjusted colors"),
                    corrections=[dict(title="Sign in", body="Updated sign-in colors")])},
                destinations={"local": sink},
                review=dict(require_bindings=True, bindings={"colors": ["browser", "peer"]}),
            ),
        )
        ticket = f(
            "ticket.submit",
            project="orchard",
            id="THEME-73", title="Match colors",
            scope=["app/index.html"],
            acceptance=["colors"],
            authorized=True,
            edits=["red.patch"],
            note=dict(title="Sign in", body="Adjusted colors"),
        )
        result = f("run", ticket=ticket["id"])
        self.assertEqual(result["state"], "completed", result)
        args = dict(project="orchard", format="email")
        draft = f("notes.draft", **args)
        self.assertEqual(
            f.fail("notes.publish", draft=draft["id"], destination="other", **args), "destination_denied"
        )
        send = dict(args, draft=draft["id"], destination="local")
        self.assertTrue(f("notes.publish", **send)["sent"])
        self.assertTrue(f("notes.publish", **send)["sent"])
        self.assertEqual(len(effects), 2)
        f(
            "release.correct",
            release=result["release"],
            expected=0,
            note=dict(title="Sign in", body="Updated sign-in colors"),
        )
        self.assertEqual(f.fail("notes.publish", **send), "stale_or_empty_draft")

    def test_combined_records(self):
        f = self.f
        with tempfile.TemporaryDirectory() as tmp:
            repos = {}
            for name in ["api", "client", "docs"]:
                root = Path(tmp) / name
                root.mkdir()
                git(root, "init", "-b", "main")
                git(
                    root,
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@localhost",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "commit",
                    "-m",
                    "initial",
                    "--allow-empty",
                )
                repos[name] = str(root)
            policy = dict(
                checks=[dict(id="guide", cases=["content"], argv=["python3", "-c",
                    "from pathlib import Path; pages=list(Path('.').glob('*/*.md')); "
                    "assert all(p.read_text().strip() for p in pages); "
                    "assert pages or not __import__('json').loads(Path('MILLWRIGHT-RELEASE.json').read_text())[0]['notes']; "
                    "print('content')"])],
                note_contracts={key:dict(checks=["guide"], note=dict(title=label,body="Help text revised"))
                                for key,label in (("HELP-1","Help"), ("HELP-2","Retracted"))},
            )
            f("project.adopt", id="orchard", repos=repos, policy=policy)
            parent = f("ticket.submit", id="HELP-1", title="Help documentation", project="orchard")["id"]
            old = f("ticket.submit", id="HELP-2", title="Old guide", project="orchard")["id"]
            submitted = []
            for i in range(7):
                name = ["api", "client", "docs"][i % 3] if i >= 2 else "client"
                title = "Retracted" if i < 2 else "Help"
                t = f(
                    "ticket.submit",
                    title="Doc " + str(i),
                    project="orchard",
                    parent=old if i < 2 else parent,
                    scope=[name + "/**"],
                    authorized=True,
                    acceptance=["Content " + str(i)],
                    verification={"Content " + str(i): ["guide"]},
                    note={"title": title, "body": "Help text revised"},
                )
                a = f("claim", ticket=t["id"])
                params = dict(ticket=t["id"], attempt=a["id"])
                w = f("git.prepare", **params)
                folder = Path(w["paths"][name])
                if i == 1:
                    (folder / "0.md").unlink()
                elif i == 4:
                    (folder / "0.md").write_text("new unrelated work on a reverted path")
                else:
                    (folder / (str(i) + ".md")).write_text("item " + str(i))
                cid = f("git.commit", **params)["id"]
                verdict = f("check.run", candidate=cid)
                self.assertTrue(verdict["passed"], verdict)
                f("git.land", candidate=cid, defer_release=i != 6)
                submitted.append(t["id"])
            manifest = f("release.run", candidate=cid)["manifest"]
            self.assertEqual(set(manifest["pins"]), set(repos))
            self.assertEqual(len(manifest["changes"]), 1)
            self.assertEqual(manifest["changes"][0]["tickets"], submitted[2:])
            self.assertEqual({name.split("/")[0] for name in manifest["changes"][0]["paths"]}, set(repos))
            self.assertEqual(manifest["reconciliation"]["cancelled"], submitted[:2])
            self.assertNotIn("Retracted", f("notes.draft", project="orchard")["body"])
            self.assertEqual(f("status", ticket=submitted[2])["state"], "completed")
            self.assertEqual(f("status", ticket=submitted[1])["state"], "superseded")

    def test_control_effectiveness(self):
        f = self.f
        policy = {
            "forbidden_imports": {"app/domain": ["os.path"]},
            "banned_licenses": ["UNLICENSED"],
            "dependency_pins": {"widget": {"version": "2.0", "checksum": "sha512-correct"}},
            "advisories": ["widget@1.0"],
        }
        f("project.create", id="orchard", policy=policy)
        cid, root = self.candidate("domain.py", "import os.path\ncount: int = 'wrong'\n")

        def lock(version, license_id, hash_value):
            (root / "package-lock.json").write_text(
                json.dumps(
                    {
                        "lockfileVersion": 3,
                        "packages": {
                            "node_modules/widget": dict(
                                version=version, license=license_id, integrity=hash_value
                            )
                        },
                    }
                )
            )

        lock("1.0", "UNLICENSED", "wrong")
        attempt = f("record", kind="candidate", id=cid)["attempt"]
        findings = f("check.edit", attempt=attempt)["findings"]
        self.assertEqual(
            {row["rule"] for row in findings},
            {"architecture", "type", "license", "dependency", "dependency_pin"},
        )
        w = f("record", kind="workspace", id=attempt)
        rejected = f("git.commit", attempt=attempt, ticket=w["ticket"])
        proof = f("check.run", candidate=rejected["id"])
        self.assertEqual(proof["reason"], "static_failure")
        self.assertEqual(f.fail("git.land", candidate=rejected["id"]), "proof_required")
        lock("2.0", "MIT", "sha512-correct")
        (root / "domain.py").write_text("import math\ncount: int = 8\n")
        self.assertFalse(f("check.edit", attempt=attempt)["findings"])

    def test_environment_capabilities(self):
        f = self.f
        f("project.create", id="orchard")
        plan = f("environment.plan", project="orchard", requires=["empty"])
        self.assertEqual(plan["outcome"], "unmet_requirements")
        self.assertEqual(plan["missing"], ["empty"])
        self.assertFalse(plan["executed"])
        self.assertEqual(f("list", kind="environment"), [])
        cid, root = self.candidate("instructions.txt", "appointment procedure")
        verdict = f("check.run", candidate=cid)
        self.assertTrue(verdict["passed"], verdict)
        self.assertEqual(verdict["manifest"]["environment"]["adapter"], "orchard")
        self.assertEqual(verdict["integrated"]["baseline"]["databases"]["visit.sqlite"]["counts"]["orders"], 0)
        ticket = f("record",kind="candidate",id=cid)["ticket"]
        for operation in ("check","test","verification","reproduction","delivery","unknown"):
            description=f("operation.plan",ticket=ticket,operation=operation)
            self.assertFalse(description["executed"])
            expected={"reproduction":"unmet_requirements","delivery":"unmet_requirements","unknown":"unsupported"}
            self.assertEqual(description["outcome"], expected.get(operation,"planned"))
        self.assertEqual(f.fail("environment.prepare", candidate=cid, empty=True), "unmet_requirements")
        self.assertEqual(f.fail("environment.prepare", candidate=cid, target="production"), "sandbox_only")
        first = f("environment.prepare", candidate=cid, requires=["queue", "sink"])
        self.addCleanup(f, "environment.stop", environment=first["id"])
        env = dict(environment=first["id"], generation=1)
        self.assertEqual(first["attestation"]["actual"]["interfaces"], ["lo"])
        self.assertEqual(first["attestation"]["actual"]["databases"]["visit.sqlite"]["counts"]["stock"], 256)
        (root / "draft.py").write_text("pending = True")
        mutate = (
            "import sqlite3,pathlib;"
            "db=sqlite3.connect('/tmp/visit.sqlite');"
            "db.execute('update stock set n=0 where sku=1');db.commit();"
            "pathlib.Path('/tmp/bad-cache').touch();print('clean')"
        )
        result = f("environment.native", argv=["python3","-c",mutate], **env)
        self.assertEqual(result["output"].strip(),"clean")
        self.assertEqual(f.fail("environment.attest", **env),"dirty_baseline")
        self.assertEqual(f("record",kind="environment",id=first["id"])["state"],"quarantined")
        self.assertEqual(f.fail("environment.reset", requires=["empty"], **env),"unmet_requirements")
        new = f("environment.reset", **env)
        self.assertNotEqual(new["instance"], first["instance"])
        self.assertEqual(new["attestation"]["actual"], first["attestation"]["actual"])
        self.assertEqual(f.fail("environment.attest", **env), "wrong_generation")
        self.assertEqual((root/"draft.py").read_text(), "pending = True")

    def test_sqlite_adapter(self):
        f = self.f
        with tempfile.TemporaryDirectory() as tmp:
            git(tmp, "init", "-b", "main")
            git(tmp, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost",
                "-c", "core.hooksPath=/dev/null", "commit", "-m", "initial", "--allow-empty")
            policy = dict(
                static_only=True,
                environment=dict(
                    adapter="sqlite", schema="CREATE TABLE schedule(id INTEGER PRIMARY KEY);",
                    seed="INSERT INTO schedule VALUES (1),(2);", counts={"schedule":2}
                )
            )
            f("project.adopt", id="orchard", repos={"app":tmp}, policy=policy)
            plan = f("environment.plan", project="orchard", baseline="empty")
            self.assertEqual(plan["outcome"], "planned")
            self.assertNotIn("seed", plan["capabilities"])
            cid,_ = self.candidate("notes.md", "Operating instructions")
            verdict=f("check.run",candidate=cid)
            self.assertTrue(verdict["passed"],verdict)
            e=f("environment.prepare",candidate=cid,baseline="empty")
            self.addCleanup(f,"environment.stop",environment=e["id"])
            def count(row):
                return row["attestation"]["actual"]["databases"]["fixture.sqlite"]["counts"]["schedule"]
            self.assertEqual(count(e),0)
            seeded=f("environment.reset",environment=e["id"],generation=1,baseline="ready")
            self.assertEqual(count(seeded),2)
            self.assertEqual(f("environment.stop",environment=e["id"])["state"],"stopped")
            self.assertEqual(f("environment.stop",environment=e["id"])["outcome"],"no_op")
