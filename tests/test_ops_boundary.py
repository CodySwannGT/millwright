"""Faults at actual archival, migration authority and credential boundaries."""
import hashlib
import http.server
import io
import json
import os
import secrets
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from helper import BIN, ROOT, Factory
from test_control import git
from test_ops import hashes
from test_ops_controls import synthetic


def sha(b):
    return hashlib.sha256(b).hexdigest()


def detail(**record):
    """Measurements for offline acceptance. No secrets, absolute paths or user inputs."""
    print(json.dumps(record, sort_keys=True), flush=True)


class Boundary(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.p = Path(tmp.name).resolve()
        self.f = Factory(self.p / "a")

    def listen(self, handler):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:%d" % server.server_port

    def grant(self, factory, name, token, **kw):
        path = self.p / ("test-" + secrets.token_hex(8))
        path.touch(mode=0o600)
        path.write_text(token)
        return factory("credential.grant", ref=name, file=str(path), project="site", actors=["owner"],
                       expires=int(time.time()) + 300, **kw)

    def test_archive_race(self):
        sys.path.insert(0, str(ROOT / "engine"))
        self.addCleanup(sys.path.remove, str(ROOT / "engine"))
        from core import Context, uid

        f = self.f
        f("project.create", id="site")

        class Concurrent(Context):
            def commit(self):
                self.unlock()
                # This is the real gap between publishing the cold copy and
                # reacquiring the database writer lock to reclaim hot bytes.
                self.assert_cold()
                f("ticket.submit", project="site", title="Inspect new evidence", acceptance=[h])
                self.lock()

        c = Concurrent(f.home, uid())
        self.addCleanup(c.db.close)
        self.addCleanup(c._writer_lock.close)
        original = os.urandom(400)
        h = c.blob(original)
        c.assert_cold = lambda: self.assertEqual((f.home / "archive" / h).read_bytes(), original)
        result = c.call("archive", dict(hash=h, apply=True))
        c.unlock()
        self.assertTrue(result["hot"])
        self.assertIn("records", result["protected_by"])
        self.assertEqual(c.read(h), original)
        self.assertEqual(f("archive", hash=h, restore=True)["restored"], h)
        self.assertEqual(c.read(h), original)
        detail(archive=result)

    def fixtures(self):
        subprocess.run([sys.executable, "-IB", ROOT / "examples/lisa/generate.py", self.p], check=True)

    def test_sources(self):
        self.fixtures()
        p = self.p / "typescript"
        hook = p / ".husky/pre-push"
        old = hook.read_bytes().replace(b"8.10.23", b"8.10.10")
        hook.write_bytes(old)
        history = self.p / "history"
        history.write_bytes(old)
        git(p, "add", ".husky/pre-push")
        git(p, "commit", "-m", "Previous template")
        global_git = self.p / "global"
        global_git.write_text("[core]\n    hooksPath = /not-active\n")
        plugins = self.p / "registrations"
        plugins.write_text('{"shared":["global-lisa"],"scoped":[]}')
        machine = self.p / "machine"
        machine.write_text('{"lisaVersion":"8.10.23"}')
        sources = dict(plugins=str(plugins), global_git=str(global_git), receipt=str(machine),
                       templates={".husky/pre-push": str(history)})
        opts = dict(paths=[str(p)], controls={str(p): str(p) + ".controls"},
                    sources={str(p): sources}, **{"from": "lisa"})
        local = p / ".husky/pre-push.local"
        original = local.read_text()
        local.write_text(original + 'BOOT=boot.ts\nnode "$BOOT"\nsh "$UNKNOWN"\n')
        before = hashes(p)
        plan = self.f("project.migrate", **opts)[0]
        self.assertEqual(hashes(p), before)
        obs = plan["observed"]
        self.assertEqual(obs["plugins"]["global"]["shared"], ["global-lisa"])
        self.assertEqual(obs["hooks"], ".husky")
        self.assertEqual(obs["receipts"]["machine"], "8.10.23")
        self.assertEqual(obs["files"][".husky/pre-push"]["ownership"], "managed")
        self.assertEqual(obs["calls"][".husky/pre-push.local"].count("boot.ts"), 2)
        self.assertTrue(any("dynamic caller" in s for s in obs["unknown"]))
        self.assertEqual(self.f.fail("project.migrate", apply=plan["id"]), "UNRESOLVED_CONTROLS")
        local.write_text(original)
        plugins.write_text('{"shared":["global-lisa"],"scoped":["another"]}')
        blocked = self.f("project.migrate", **opts)[0]["observed"]["unknown"]
        self.assertIn("active project plugin registration", blocked)
        root = str(self.p / "rails")
        other = self.f("project.migrate", paths=[root], controls={root: root + ".controls"},
                       sources={root: dict(global_git=str(global_git))}, **{"from": "lisa"})[0]
        self.assertIn("external hooks path", other["observed"]["unknown"])
        detail(exports=obs["source_hashes"], calls=obs["calls"][".husky/pre-push.local"],
               unknown=obs["unknown"], inherited=other["observed"]["unknown"])

    def test_effect_fence(self):
        """Conditional authority also enforces generations on an independent external action."""
        self.fixtures()
        p = self.p / "typescript"
        state = synthetic()
        token = secrets.token_hex(32)
        updates, pipeline = [], {}
        submissions, launched = [], []
        receipts = self.p / "effects"
        receipts.mkdir()

        class Receiver(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.headers.get("Authorization") != "Bearer " + token:
                    return self.send_error(403)
                self.send_response(200)
                self.send_header("ETag", '"%d"' % state["generation"])
                self.send_header("Millwright-Fence", "generation")
                self.end_headers()
                self.wfile.write(json.dumps(state).encode())

            def do_PUT(self):
                if self.headers.get("Authorization") != "Bearer " + token:
                    return self.send_error(403)
                if self.headers.get("If-Match") != '"%d"' % state["generation"]:
                    return self.send_error(412)
                data = self.rfile.read(int(self.headers["Content-Length"]))
                if self.headers.get("Idempotency-Key") != sha(data):
                    return self.send_error(400)
                row = json.loads(data)
                if row["generation"] != state["generation"] + 1:
                    return self.send_error(409)
                state.update(row)
                updates.append([state["writer"], state["generation"]])
                if len(updates) in (1, 2):
                    # Receipt lost twice, once at each boundary.
                    self.close_connection = True
                    return
                self.send_response(204)
                self.end_headers()

            def do_POST(self):
                r = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                submissions.append((r["key"], r["source"], r["generation"]))
                if (r["source"] != state["writer"] or r["generation"] != state["generation"]
                        or r["source"] == "none" or r["source"] not in state["schedules"]):
                    return self.send_error(409)
                key = r["key"]
                if key not in pipeline:
                    launched.append(submissions[-1])
                    # A real offline process writes one independent receipt per job.
                    result = subprocess.run([sys.executable, "-ISc",
                        "from pathlib import Path;import sys;Path(sys.argv[1]).open('x').write(sys.argv[2])",
                        receipts / key, r["source"]], check=True)
                    pipeline[key] = result.returncode
                self.send_response(204)
                self.end_headers()

        origin = self.listen(Receiver)
        authority = dict(ref="migrate", project="site")
        self.grant(self.f, "migrate", token, action="migration.control", url=origin + "/writer")

        def dispatch(source, generation, key="deploy"):
            body = json.dumps(dict(source=source, generation=generation, key=key)).encode()
            try:
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                        origin + "/job", data=body, timeout=10) as response:
                    return response.status
            except urllib.error.HTTPError as err:
                err.close()
                return err.code

        templates = {}
        for source in (".husky/pre-push", ".github/workflows/lisa.yml"):
            path = self.p / ("saved-" + Path(source).name)
            path.write_bytes((p / source).read_bytes())
            templates[source] = str(path)
        opts = dict(paths=[str(p)], controls={str(p): authority},
                    sources={str(p): dict(templates=templates)}, **{"from": "lisa"})
        mid = self.f("project.migrate", **opts)[0]["id"]
        self.assertFalse(updates or pipeline)
        self.assertEqual(self.f.fail("project.migrate", apply=mid), "AUTHORITY_UNAVAILABLE")
        self.assertEqual(state["writer"], "none")
        self.assertEqual(dispatch("lisa", 7), 409)
        self.assertEqual(dispatch("none", 8), 409)
        # Three concurrent changes against one plan, restored independently.
        package = p / "package.json"
        original = package.read_bytes()
        package.write_bytes(original + b" ")
        hook = p / ".husky/pre-commit"
        hook.write_text("#!/bin/sh\necho extra\n")
        hook.chmod(0o755)
        state["checks"].append("new-required")
        edited = hashes(p)
        self.assertEqual(self.f.fail("project.migrate", resume=mid), "WRITER_DRIFT")
        state["checks"].pop()
        self.assertEqual(self.f.fail("project.migrate", resume=mid), "CONTROL_DRIFT")
        self.assertEqual(hashes(p), edited)
        package.write_bytes(original)
        self.assertEqual(self.f.fail("project.migrate", resume=mid), "CONTROL_DRIFT")
        hook.unlink()
        package.write_bytes(original + b" ")
        self.assertEqual(self.f.fail("project.migrate", resume=mid), "CONTROL_DRIFT")
        self.assertEqual(package.read_bytes(), original + b" ")
        package.write_bytes(original)
        installed = p / "node_modules/lisa/package.json"
        previous = installed.read_bytes()
        installed.write_bytes(previous + b" ")
        self.assertEqual(self.f.fail("project.migrate", resume=mid), "VERSION_DRIFT")
        installed.write_bytes(previous)
        self.assertEqual(updates, [["none", 8]])
        self.assertFalse(pipeline or launched)
        self.assertEqual(self.f.fail("project.migrate", resume=mid), "AUTHORITY_UNAVAILABLE")
        self.assertEqual(dispatch("millwright", 9), 204)
        self.assertEqual(dispatch("lisa", 7), 409)
        package = p / "package.json"
        original = package.read_bytes()
        package.write_bytes(original + b" ")
        self.assertEqual(self.f.fail("project.migrate", resume=mid), "CONCURRENT_EDIT")
        self.assertEqual(package.read_bytes(), original + b" ")
        package.write_bytes(original)
        active = self.f("project.migrate", resume=mid)
        self.assertEqual(self.f("project.migrate", resume=mid), active)
        self.assertEqual(dispatch("millwright", 9), 204)
        installed.write_bytes(previous + b" ")
        self.assertEqual(self.f.fail("project.migrate", rollback=mid), "VERSION_DRIFT")
        self.assertEqual(state["writer"], "millwright")
        installed.write_bytes(previous)
        reverted = self.f("project.migrate", rollback=mid)
        self.assertEqual(reverted["phase"], "rolled_back")
        self.assertEqual(self.f("project.migrate", rollback=mid), reverted)
        self.assertEqual(self.f("project.migrate", apply=mid), reverted)
        self.assertEqual(dispatch("millwright", 9), 409)
        self.assertEqual(dispatch("lisa", 11), 204)
        self.assertEqual(dispatch("lisa", 11, "after"), 204)
        self.assertEqual(updates, [["none", 8], ["millwright", 9], ["none", 10], ["lisa", 11]])
        self.assertEqual({p.name: p.read_text() for p in receipts.iterdir()}, dict(deploy="millwright", after="lisa"))
        # Retry from the restored generation, including a stale submission
        # and a replay of a job that finished before the rollback.
        new = self.f("project.migrate", **opts)[0]["id"]
        self.assertNotEqual(new, mid)
        again = self.f("project.migrate", apply=new)
        self.assertEqual(again["phase"], "active")
        self.assertEqual(dispatch("lisa", 11, "retired"), 409)
        self.assertEqual(dispatch("millwright", 13), 204)
        self.assertEqual(dispatch("millwright", 13, "fresh"), 204)
        self.assertEqual(self.f("project.migrate", resume=new), again)
        self.assertEqual(updates[4:], [["none", 12], ["millwright", 13]])
        self.assertEqual(len(submissions), 11)
        self.assertEqual(launched, [("deploy", "millwright", 9), ("after", "lisa", 11),
                                    ("fresh", "millwright", 13)])
        self.assertEqual({p.name: p.read_text() for p in receipts.iterdir()},
                         dict(deploy="millwright", after="lisa", fresh="millwright"))
        detail(writers=updates, jobs=pipeline, submissions=submissions, launched=launched,
               reinstall=active["shadow"]["reinstall"])

    def test_two_factories(self):
        f, other = self.f, Factory(self.p / "b")
        names = ["orchid", "tulip"]
        delivered = {k: [] for k in names}
        keys = {k: secrets.token_hex(32) for k in names}
        addresses, backups, credentials = {}, {}, {}

        def receiver(name):
            class Receiver(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_POST(self):
                    if self.headers.get("Authorization") != "Bearer " + keys[name]:
                        return self.send_error(403)
                    delivered[name].append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"ok":true,"ts":"time"}')

            return self.listen(Receiver)

        for factory, name in zip([f, other], names):
            addresses[name] = receiver(name)
            factory("project.create", id="site", policy=dict(allowed_scope=["app/common" if name == "orchid" else "app/restricted"]))
            self.grant(factory, "chat", keys[name], action="integration:alerts")
            factory("integrations.configure", id="alerts", project="site", actions=["notify"], consent=True,
                    provider="slack", credential="chat", target="room", members={"alice": "owner"},
                    channel=name, origin=addresses[name])
            ticket = factory("ticket.submit", project="site", id="SAME", title=name, scope=["app/common"],
                             acceptance=["subject"], authorized=True,
                             verification={"subject": {"path": "app/common", "equals": name}})
            self.assertEqual("scope_denied" in factory("explain", ticket=ticket["id"])["reasons"],
                             name != "orchid")
            question = factory("decision.ask", project="site", rule="timing", scope=name, tickets=["SAME"],
                               audience=["owner"], question="Approve " + name + "?", fields=["accepted"],
                               options=[True, False], recommendation="approve", evidence=["example"])
            sent = factory("chat.notify", route="alerts", question=question["id"])
            self.assertEqual(sent["state"], "delivered")
            self.assertEqual(len(delivered[name]), 1)
            self.assertEqual(delivered[name][0]["channel"], name)
            invite, credential = self.p / ("invite-" + name), self.p / ("binding-" + name)
            factory("invite", id="same", output=str(invite))
            factory("join", file=str(invite), output=str(credential))
            self.assertEqual(factory.fail("join", file=str(invite), output=str(credential)), "EXPIRED_INVITATION")
            credentials[name] = credential.read_text().strip()
            self.assertEqual(factory.fail("commission", worker="same"), "worker_heartbeat_required")
            factory("tick")
            identity = self.p / ("key-" + name)
            subprocess.run(["age-keygen", "-o", identity], check=True, capture_output=True)
            recipient = subprocess.check_output(["age-keygen", "-y", identity]).decode().strip()
            backup = self.p / (name + ".age")
            report = factory("backup", output=str(backup), recipient=recipient)
            unpacked = subprocess.check_output(["age", "-d", "-i", identity, backup])
            with tarfile.open(fileobj=io.BytesIO(unpacked), mode="r:gz") as archive:
                files = {m.name: archive.extractfile(m).read() for m in archive if m.isfile()}
            self.assertIn("state.db", files)
            self.assertFalse(any(k.startswith("keys/") for k in files))
            for secret in [*keys.values(), *credentials.values()]:
                self.assertFalse(any(secret.encode() in b for b in files.values()))
            backups[name] = dict(sha256=report["sha256"], files=len(files))
            # Both installations have a separate artifact store even for byte-identical content.
            self.assertFalse(any(p.stat().st_nlink != 1 for p in (factory.home / "artifacts").iterdir()))
        before = hashes(other.home)
        token = credentials["orchid"]
        q = dict(op="worker.heartbeat", token=token, args=dict(fingerprint="hash"))
        self.assertTrue(f.rpc(q)["ok"])
        self.assertEqual(other.rpc(q)["reason"], "UNAUTHENTICATED")
        self.assertEqual(other.rpc(dict(q, op="list", args=dict(kind="project")))["reason"], "UNAUTHENTICATED")
        f("worker.revoke", id="same")
        self.assertEqual(f.rpc(q)["reason"], "WORKER_REVOKED")
        self.assertEqual(self.f.fail("credential.use", ref="chat", project="site", action="read"), "CREDENTIAL_SCOPE")
        self.assertEqual(hashes(other.home), before)
        self.assertTrue(other.rpc(dict(q, token=credentials["tulip"]))["ok"])
        wrong = subprocess.run(["age", "-d", "-i", self.p / "key-orchid", self.p / "tulip.age"],
                               capture_output=True)
        self.assertNotEqual(wrong.returncode, 0)
        for source, name, unrelated in ((f, "orchid", "tulip"), (other, "tulip", "orchid")):
            self.assertEqual(len(delivered[name]), 1)
            self.assertNotIn(unrelated, json.dumps(delivered[name]))
            for path in source.home.rglob("*"):
                if not path.is_file() or path.is_relative_to(source.home / "keys"):
                    continue
                data = path.read_bytes()
                self.assertFalse(unrelated.encode() in data)
                self.assertFalse(any(k.encode() in data for k in keys.values()))
            self.assertFalse(any(k in json.dumps(delivered[name]) for k in keys.values()))
        detail(instances=[factory("setup")["uuid"] for factory in (f, other)], backups=backups,
               unchanged=len(before), chat={k: len(v) for k, v in delivered.items()},
               wrong_recipient=wrong.returncode)

    def test_credential_isolation(self):
        from test_runtime import IMAGE

        f = self.f
        f("project.create", id="site")
        ticket = f("ticket.submit", project="site", title="Check isolation", profile="observer",
                   acceptance=["no credentials"], scope=["app/**"], authorized=True,
                   verification={"no credentials": {"path": "app/isolation.txt", "contains": "checked "}})
        token = secrets.token_hex(32)
        calls = []

        class Receiver(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.headers.get("Authorization") != "Bearer " + token:
                    return self.send_error(403)
                calls.append(self.path)
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/disallowed")
                else:
                    self.send_response(200)
                self.end_headers()
                self.wfile.write(token.encode())

        origin = self.listen(Receiver)
        args = dict(ref="read", action="read", project="site", ticket=ticket["id"])
        self.grant(f, "read", token, action="read", ticket=ticket["id"], url=origin + "/redirect")
        self.assertEqual(f.fail("credential.use", **args), "REDIRECT_DENIED")
        self.grant(f, "read", token, action="read", ticket=ticket["id"], url=origin + "/read")
        for change in [dict(ticket=None), dict(ticket="another"), dict(action="release"), dict(project="other")]:
            self.assertEqual(f.fail("credential.use", **dict(args, **change)), "CREDENTIAL_SCOPE")
        self.assertEqual(f("credential.use", **args), dict(status=200, digest=sha(token.encode())))
        self.assertEqual(calls, ["/redirect", "/read"])
        # Only a one-way comparison value goes into the approved program.
        script = """import hashlib,json,os,pathlib,sys
task=json.load(sys.stdin)
assert "MW_HOME" not in os.environ and "BWS_ACCESS_TOKEN" not in os.environ
assert not any(hashlib.sha256(v.encode()).hexdigest()==sys.argv[1] for v in os.environ.values())
pathlib.Path("app/isolation.txt").write_text("checked "+str(len(os.environ))+" variables")
print(json.dumps(dict(outcome="edited", model="local", usage=dict(input=0,output=0))))"""
        f("profile.put", id="observer", provider="external", image=IMAGE, projects=["site"], model="local",
          expires=int(time.time()) + 200, authorized=True, argv=["python3", "-ISc", script, sha(token.encode())])
        candidate = f("run", ticket=ticket["id"], until="commit")
        workspace = Path(f("workspace.list", ticket=ticket["id"])[0]["paths"]["app"])
        observed = (workspace / "isolation.txt").read_text()
        self.assertTrue(observed.startswith("checked "))
        f("credential.revoke", ref="read")
        self.assertEqual(f.fail("credential.use", **args), "CREDENTIAL_SCOPE")
        self.assertFalse(any(token.encode() in p.read_bytes() for p in f.home.rglob("*") if p.is_file()))
        events = f("history")
        failures = [r["data"]["body"]["reason"] for r in events if r["kind"] == "credential.failure"]
        self.assertEqual(failures, ["REDIRECT_DENIED"])
        audit = [r["data"]["body"] for r in events if r["kind"] == "credential.audit"]
        self.assertEqual(sum(r["permitted"] for r in audit), 2)
        self.assertEqual(len(audit), 7)
        detail(calls=calls, isolation=observed, candidate=candidate["candidate"], failures=failures, audits=len(audit))

    def test_detached_preview(self):
        from http.cookiejar import CookieJar

        f = self.f
        f("project.create", id="site")
        ticket = f("ticket.submit", project="site", title="Reset access", acceptance=["preview"],
                   verification={"preview": ["browser"]},
                   scope=["app/**"], authorized=True, edits=["copy.patch"])
        verified = f("run", ticket=ticket["id"], until="verify")
        item = f("environment.prepare", candidate=verified["candidate"])
        self.assertEqual(item["state"], "ready")
        # The original authority is deliberately lost below. Remove only this
        # synthetic environment by immutable container identity at teardown.
        self.addCleanup(subprocess.run, ["docker", "rm", "-f", item["instance"]], capture_output=True, check=True)
        ident = dict(environment=item["id"], generation=item["generation"], attempt=verified["attempt"],
                     ticket=ticket["id"])
        self.assertEqual(f.fail("preview", **dict(ident, service="another")), "unsupported")
        self.assertEqual(f.fail("preview", **dict(ident, attempt="other")), "ambiguous_environment")
        preview = f("preview", **ident, ttl=40)
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()),
                                             urllib.request.ProxyHandler({}))
        with opener.open(preview["url"], timeout=10) as r:
            self.assertEqual(r.status, 200)
            endpoint = r.url
        key = self.p / "identity"
        subprocess.run(["age-keygen", "-o", key], capture_output=True, check=True)
        recipient = subprocess.check_output(["age-keygen", "-y", key]).decode().strip()
        backup = f("backup", output=str(self.p / "encrypted"), recipient=recipient)
        replacement = Factory(self.p / "replacement")
        report = replacement("restore", file=backup["output"], sha256=backup["sha256"], identity=str(key))
        self.assertEqual(report["detached"], [item["id"]])
        self.assertEqual(replacement.fail("preview", **ident), "ambiguous_environment")
        with self.assertRaises(urllib.error.HTTPError) as gone:
            opener.open(endpoint, timeout=10)
        self.assertEqual(gone.exception.code, 410)
        gone.exception.close()
        detail(reset=report["detached"], previous=410, initial=200)
