"""J5 across private homes and signed platform builds. No external accounts."""

import hashlib
import http.server
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path

from helper import BIN, ROOT, Factory


def hashes(p):
    return {
        str(x.relative_to(p)): hashlib.sha256(x.read_bytes()).hexdigest() for x in p.rglob("*") if x.is_file()
    }


def run(*args, cwd=ROOT):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.p = Path(tmp.name).resolve()
        self.f = Factory(self.p / "alpha")

    def test_broker(self):
        f, p = self.f, self.p
        secret = p / "secret"
        values = []

        class Receiver(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                values.append(self.headers["Authorization"])
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a):
                pass

        httpd = http.server.HTTPServer(("127.0.0.1", 0), Receiver)
        self.addCleanup(httpd.server_close)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        op = dict(ref="secret://ci/test", action="read", project="Portal")
        for _ in range(2):
            secret.write_text(secrets.token_hex(32))
            secret.chmod(0o600)
            f(
                "credential.grant",
                **op,
                file=str(secret),
                actors=["owner"],
                expires=int(time.time() + 300),
                url="http://127.0.0.1:%i/test" % httpd.server_port,
            )
            self.assertEqual(f.fail("credential.use", **dict(op, project="Other")), "CREDENTIAL_SCOPE")
            self.assertEqual(f("credential.use", **op)["status"], 200)
            self.assertEqual(values[-1], "Bearer " + secret.read_text())
            self.assertNotIn(secret.read_bytes(), (f.home / "state.db").read_bytes())
        self.assertEqual(len(values), 2)
        self.assertNotEqual(*values)
        f("credential.revoke", ref=op["ref"])
        self.assertEqual(f.fail("credential.use", **op), "CREDENTIAL_SCOPE")
        self.assertFalse(any((f.home / "keys").iterdir()))
        f("schedule.record", id="missing", stage="expected", due=int(time.time() - 1))
        self.assertEqual(f.fail("schedule.record", id="missing", stage="started", time="?"), "INVALID_TIME")
        for stage in ["expected", "started", "empty"]:
            f("schedule.record", id="other", stage=stage, due=int(time.time()))
        report = f("health", disk_floor=2**62)
        self.assertIn(["missed_or_failed", "missing"], report["alerts"])
        self.assertIn(["low_disk"], report["alerts"])

    @unittest.skipUnless(shutil.which("bws"), "requires optional Bitwarden CLI")
    def test_bitwarden_tls(self):
        import base64
        import ssl
        import uuid

        p, f = self.p, self.f
        cert, key = p / "cert", p / "key"
        run(
            "openssl",
            "req",
            "-new",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            key,
            "-out",
            cert,
            "-subj",
            "/CN=localhost",
            "-days",
            "1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        )
        observed = []

        class TLS(http.server.HTTPServer):
            def get_request(self):
                sock, addr = super().get_request()
                observed.append("connection")
                try:
                    return ctx.wrap_socket(sock, server_side=True), addr
                except ssl.SSLError:
                    observed.append("rejected")
                    raise

        srv = TLS(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
        self.addCleanup(srv.server_close)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        boot = p / "bootstrap"
        boot.write_text(
            "0."
            + str(uuid.uuid4())
            + "."
            + secrets.token_urlsafe(16)
            + ":"
            + base64.b64encode(os.urandom(16)).decode()
        )
        boot.chmod(0o600)
        grant = dict(project="portal", ref="test", action="read")
        f(
            "credential.grant",
            **grant,
            file=str(boot),
            actors=["owner"],
            expires=int(time.time() + 100),
            bitwarden=str(uuid.uuid4()),
            vault_url="https://127.0.0.1:%i" % srv.server_port,
            url="https://127.0.0.1:1",
        )
        self.assertEqual(f.fail("credential.use", **grant), "VAULT_UNAVAILABLE")
        self.assertIn("rejected", observed)
        self.assertNotIn(boot.read_bytes(), (f.home / "state.db").read_bytes())

    def test_enrollment(self):
        f, p = self.f, self.p
        other = Factory(p / "beta")
        invite = p / "invite"
        f("invite", id="builder", output=str(invite))
        token = secrets.token_hex(32)
        q = dict(op="join", token="invite:" + invite.read_text().strip() + ":" + token)
        self.assertFalse(other.rpc(q)["ok"])
        self.assertTrue(f.rpc(q)["ok"])
        self.assertEqual(f.rpc(q)["reason"], "EXPIRED_INVITATION")
        self.assertEqual(f.rpc(dict(op="setup", token=token))["reason"], "denied")
        self.assertEqual(f.rpc(dict(op="list", token=token))["reason"], "denied")
        f("worker.revoke", id="builder")
        self.assertEqual(f.rpc(dict(op="list", token=token))["reason"], "WORKER_REVOKED")
        self.assertEqual(other.rpc(dict(op="list", token=token))["reason"], "UNAUTHENTICATED")

    def test_j5(self):
        f, p = self.f, self.p
        other = Factory(p / "beta")
        other("project.create", id="portal")
        guard = hashes(other.home)
        run(sys.executable, ROOT / "examples/lisa/generate.py", p)
        paths = [str(p / k) for k in ("typescript", "rails", "mixed")]
        controls = {path: path + ".controls" for path in paths}
        baseline = [hashes(Path(path)) for path in paths]
        plans = f("project.migrate", paths=paths, controls=controls, **{"from": "lisa"})
        self.assertEqual(baseline, [hashes(Path(path)) for path in paths])
        self.assertIsNone(plans[-1]["observed"]["receipt"])
        self.assertIn("withdrawn", [r["state"] for r in plans[-1]["observed"]["records"]])
        for path, plan in zip(paths, plans):
            m = plan["id"]
            self.assertFalse(plan["observed"]["unknown"])
            result = f("project.migrate", apply=m, stop_after_fence=True)
            self.assertEqual(result["phase"], "fenced")
            self.assertEqual(json.loads(Path(controls[path]).read_text())["writer"], "none")
            self.assertEqual(
                f.fail("migration.callback", id=m, source="lisa", generation=1, key="late"), "STALE_CALLBACK"
            )
            root = Path(path)
            if root.name == "mixed":
                hook = root / ".husky/pre-push.local"
                original = hook.read_bytes()
                hook.write_bytes(original + b"# changed concurrently")
                self.assertEqual(f.fail("project.migrate", resume=m), "CONTROL_DRIFT")
                self.assertTrue(hook.read_bytes().endswith(b"concurrently"))
                hook.write_bytes(original)
            concurrent = root / "notes.md"
            concurrent.write_text("new draft")
            result = f("project.migrate", resume=m)
            self.assertEqual(f("project.migrate", resume=m), result)
            self.assertEqual(result["phase"], "active")
            # A clean clone of the client alone missed stale install hooks in the worker mirror.
            project = f("record", kind="project", id=result["project"])
            self.assertEqual(result["worker_source"], result["commit"])
            self.assertEqual(run("git", "rev-parse", "main", cwd=project["mirrors"]["app"]).strip(),
                             result["commit"])
            self.assertEqual(f("record", kind="index", id=project["id"])["sources"], {"app": result["commit"]})
            self.assertTrue(len(result["shadow"]["replacement"]["cases"]) >= 3)
            clean = p / ("clean-" + root.name)
            run("git", "-c", "core.hooksPath=/dev/null", "clone", "--no-local", path, clean)
            self.assertNotIn("postinstall", json.loads((clean / "package.json").read_text())["scripts"])
            # Exercise the fresh checkout even with umask 077. The offline installer
            # runs as another uid and needs only these files, never the clone itself.
            bundle = io.BytesIO()
            with tarfile.open(fileobj=bundle, mode="w") as archive:
                for name in ("package.json", "package-lock.json", "lisa-install.js"):
                    source = clean / name
                    self.assertTrue(source.is_file() and not source.is_symlink(), name)
                    archive.add(source, arcname=name, recursive=False)
            subprocess.run(
                [
                    "docker",
                    "run",
                    "--pull=never",
                    "--rm",
                    "-i",
                    "--network=none",
                    "--user=65534:65534",
                    "-e",
                    "HOME=/tmp",
                    "node@sha256:5ec23b7c622b00547753bc6ffd78085dd868a68aeb41c8e0a1418f033e13d96d",
                    "sh",
                    "-ec",
                    "cd /tmp; tar xf -; npm install --offline --no-audit; test ! -e REAWAKENED",
                ],
                input=bundle.getvalue(),
                stdout=subprocess.DEVNULL,
                check=True,
            )
            args = dict(id=m, source="millwright", generation=result["generation"], key="check")
            self.assertEqual(f("migration.callback", **args), f("migration.callback", **args))
            self.assertEqual(f("project.migrate", rollback=m)["phase"], "rolled_back")
            self.assertEqual(concurrent.read_text(), "new draft")
            self.assertEqual(run("git", "rev-parse", "HEAD", cwd=path).strip(), plan["observed"]["head"])
        self.assertEqual(guard, hashes(other.home))
        ref = f("list", kind="index")[0]["blob"]
        archived = f("archive", hash=ref, apply=True)
        self.assertTrue(archived["hot"])
        self.assertIn("records", archived["protected_by"])
        self.assertEqual(f("archive", hash=ref, restore=True)["restored"], ref)
        self.updates()
        f("invite", id="ci", output=str(p / "invite"))
        f("join", file=str(p / "invite"), output=str(p / "worker"))
        identity = p / "identity"
        run("age-keygen", "-o", identity)
        recipient = run("age-keygen", "-y", identity).strip()
        dest = p / "backup.age"
        f(
            "access.grant",
            actor="qa",
            ticket=self.lease["ticket"],
            attempt=self.lease["id"],
            actions=["status"],
            output=str(p / "qa"),
            expires=int(time.time() + 600),
        )
        access = dict(
            token=(p / "qa").read_text().strip(),
            op="status",
            args=dict(ticket=self.lease["ticket"], attempt=self.lease["id"]),
        )
        self.assertTrue(f.rpc(access)["ok"])
        private_file = Path(f("record", kind="workspace", id=self.lease["id"])["paths"]["app"]) / ".env"
        private_file.write_text("SYNTHETIC=must-not-export")
        self.assertEqual(f.fail("backup", recipient=recipient, output=str(dest)), "private_file")
        self.assertFalse(dest.exists())
        private_file.unlink()
        b = f("backup", recipient=recipient, output=str(dest))
        new = Factory(p / "restored")
        opts = dict(file=str(dest), identity=str(identity), sha256=b["sha256"])
        self.assertEqual(new.fail("restore", **dict(opts, sha256="bad")), "BACKUP_MISMATCH")
        new("restore", **opts)
        self.assertEqual(
            new.rpc(dict(op="list", token=(p / "worker").read_text().strip()))["reason"], "UNAUTHENTICATED"
        )
        self.assertEqual(f.fail("list", kind="ticket"), "WRITER_FENCED")
        self.assertTrue(new("audit.verify")["count"] > 5)
        self.assertEqual(len(new("list", kind="project")), 4)
        self.assertTrue(new("setup")["paused"])
        attempt = self.lease["id"]
        recovered = new("record", kind="workspace", id=attempt)
        checkout = Path(recovered["paths"]["app"])
        self.assertTrue(checkout.is_relative_to(new.home))
        self.assertEqual((checkout / "new_test.py").read_text(), "assert True\n")
        self.assertEqual((checkout / "draft.py").read_text(), "VALUE = 18\n")
        self.assertEqual(run("git", "show", ":draft.py", cwd=checkout), "VALUE = 17\n")
        self.assertTrue(run("git", "rev-parse", "--git-common-dir", cwd=checkout).startswith(str(new.home)))
        self.assertEqual(new("record", kind="reservation", id=attempt)["status"], "settled")
        ticket = new("status", ticket=self.lease["ticket"])
        self.assertTrue(ticket["hold"])
        self.assertTrue(ticket["checkpoint"])
        self.assertFalse(ticket["attempt"])
        self.assertFalse(new("list", kind="access"))
        self.assertFalse(new.rpc(access)["ok"])
        self.assertEqual(guard, hashes(other.home))
        from test_ops_retirement import inspect
        instance = new("setup")["uuid"]
        receipt = new("offboard", recipient=recipient, output=str(p / "exit.age"),
                      instance=instance, retain_until=0)
        self.assertEqual(new.fail("list", kind="ticket"), "WRITER_FENCED")
        self.assertEqual(inspect(new.home,receipt,instance)["reason"],"CUSTODY_REQUIRED")
        successor = Factory(p / "new-owner")
        successor("restore",file=receipt["output"],sha256=receipt["sha256"],identity=str(identity))
        self.assertEqual(successor("setup")["uuid"],instance)
        transferred = Path(successor("record",kind="workspace",id=attempt)["paths"]["app"])
        self.assertEqual((transferred/"draft.py").read_text(), "VALUE = 18\n")
        self.assertEqual(run("git","show",":draft.py",cwd=transferred),"VALUE = 17\n")
        preview = inspect(new.home,receipt,instance)
        self.assertEqual(preview["status"],"eligible",preview)
        proof = inspect(new.home,receipt,instance,preview["confirmation"])
        self.assertEqual(proof["status"],"removed",proof)
        self.assertFalse(new.home.exists())
        self.assertEqual(guard,hashes(other.home))
        self.assertEqual(other("list", kind="project")[0]["id"], "portal")

    def updates(self):
        p = self.p
        src = p / "source"
        src.mkdir()
        for d in ("engine", "scripts", "examples", "docs", "node_modules/@babel", "node_modules/playwright", "node_modules/playwright-core"):
            shutil.copytree(ROOT / d, src / d)
        for name in ("AGENTS.md", "CLAUDE.md", "package.json", "package-lock.json"):
            shutil.copy2(ROOT / name, src / name)
        exe = src / "target/release/millwright"
        exe.parent.mkdir(parents=True)
        shutil.copy2(BIN, exe)
        run("git", "init", "-b", "main", cwd=src)
        run(
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "commit.gpgSign=false",
            "commit",
            "-m",
            "Synthetic",
            "--allow-empty",
            cwd=src,
        )
        prefix = str(p / "platform")
        feed = p / "feed"

        def build(seq, key="dev"):
            (src / "docs/version").write_text(str(seq))
            return json.loads(
                run(
                    sys.executable,
                    src / "scripts/release.py",
                    "build",
                    "--sequence",
                    str(seq),
                    "--out",
                    feed,
                    "--key",
                    p / key,
                    cwd=src,
                )
            )

        # The update probe creates a project. A package without its native
        # skill must be rejected before it can become a signed update.
        with self.assertRaises(subprocess.CalledProcessError) as rejected:
            build(1)
        self.assertIn("missing embedded project skill", rejected.exception.stderr)
        self.assertFalse((feed / "stable.sig").exists())
        shutil.copytree(ROOT / "skills", src / "skills")
        first = build(1)
        run(
            sys.executable,
            src / "scripts/release.py",
            "install",
            "--prefix",
            prefix,
            "--trust",
            feed / "trust.pem",
            "--feed",
            feed,
        )
        f = self.f
        f("project.create", id="portal")
        ticket = f(
            "ticket.submit",
            project="portal",
            title="verify update continuity",
            acceptance=["healthy"],
            verification={"healthy": ["product"]},
            scope=["app.py"],
            authorized=True,
        )
        lease = f("claim", ticket=ticket["id"])
        ws = f("git.prepare", ticket=ticket["id"], attempt=lease["id"])
        root = Path(ws["paths"]["app"])
        (root / "draft.py").write_text("VALUE = 17\n")
        run("git", "-c", "core.hooksPath=/dev/null", "add", "draft.py", cwd=root)
        (root / "draft.py").write_text("VALUE = 18\n")
        (root / "new_test.py").write_text("assert True\n")
        self.lease = lease
        initial = hashes(f.home / "repos")
        args = dict(feed=str(feed), prefix=prefix)
        self.assertEqual(f.fail("update", prefix=prefix, feed=str(p / "offline")), "UPDATE_HELD")
        second = build(4)
        self.assertEqual(f("update", **args, stage_only=True)["active"], first["sha256"])
        update = f("update", **args)
        self.assertEqual(update["active"], second["sha256"])
        self.assertIn("commission", update["validation"][second["sha256"]])
        self.assertEqual(f("platform.rollback", prefix=prefix)["active"], first["sha256"])
        self.assertEqual(f("update", **args)["active"], second["sha256"])
        build(3)
        self.assertEqual(f.fail("update", **args), "UPDATE_HELD")
        third = build(5)
        (feed / (third["sha256"] + ".tar.gz")).write_bytes(b"bad")
        self.assertEqual(f.fail("update", **args), "UPDATE_HELD")
        worker = src / "engine/work.py"
        worker.chmod(0o600)
        original = worker.read_text()
        worker.write_text(original.replace('if op == "tick":','if op == "tick":\n        raise Error("late_fault")'))
        build(6)
        self.assertEqual(f.fail("update", **args), "UPDATE_HELD")
        self.assertEqual(f("platform.status", prefix=prefix)["active"], second["sha256"])
        worker.write_text(original)
        (src / "engine/controller.py").chmod(0o600)
        (src / "engine/controller.py").write_text("raise SystemExit(4)\n")
        build(7)
        self.assertEqual(f.fail("update", **args), "UPDATE_HELD")
        self.assertEqual(f("platform.status", prefix=prefix)["active"], second["sha256"])
        self.assertEqual(initial, hashes(f.home / "repos"))
        self.assertEqual(f("record", kind="attempt", id=lease["id"]), lease)


class HealthFaults(unittest.TestCase):
    def test_fault_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            f = Factory(root / "health")
            f("project.create", id="probe")
            index = f("record", kind="index", id="probe")
            evidence = f.home / "artifacts" / index["blob"]
            saved = evidence.read_bytes()
            heartbeat = root / "heartbeat"
            baseline = f("health", controller=True, heartbeat=str(heartbeat))
            self.assertIn(["controller_disconnected"], baseline["alerts"])
            self.assertIn(["missing_scheduler_proof"], baseline["alerts"])
            self.assertEqual(json.loads(heartbeat.read_text())["alert_count"], len(baseline["alerts"]))
            f("health.configure", expected=0, log_bytes=256, max_bytes=baseline["storage"]["bytes"] + 4_000_000)
            pressure = f.home / "logs" / "operator-owned.log"
            pressure.write_bytes(b"x" * 5_000_000)
            f("tick")
            full = f("health")
            self.assertIn(["storage_ceiling"], full["alerts"])
            self.assertTrue(full["storage"]["automatic"])
            self.assertEqual(pressure.stat().st_size, 5_000_000)
            pressure.unlink()
            f("tick")
            self.assertFalse(f("health")["storage"]["paused"])
            f("health.configure", expected=1, max_bytes=1)
            f("health.refresh")
            f("pause")
            f("health.configure", expected=2, max_bytes=0)
            self.assertTrue(f("health.refresh")["storage"]["paused"])
            f("resume")
            f("tick")
            ring = f.home / "logs" / "scheduler.jsonl"
            self.assertLessEqual(ring.stat().st_size, 256)
            self.assertEqual(json.loads(ring.read_text().splitlines()[-1])["stage"], "empty")
            ring.unlink()
            self.assertIn(["missing_or_changed_telemetry"], f("health")["alerts"])
            f("tick")
            self.assertNotIn(["missing_or_changed_telemetry"], f("health")["alerts"])
            f("archive", hash=index["blob"])
            evidence.write_bytes(b"corrupt")
            alert = ["changed_instrument_output", "index", "probe", index["blob"]]
            self.assertIn(alert, f("health", deep=True)["alerts"])
            f("archive", hash=index["blob"], restore=True)
            self.assertEqual(evidence.read_bytes(), saved)
            self.assertNotIn(alert, f("health", deep=True)["alerts"])
            self.assertGreater(f("audit.verify")["count"], 15)

    def test_controller_loss(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Factory(Path(tmp) / "service")
            proc = subprocess.Popen([BIN, "serve"], env=dict(os.environ, MW_HOME=str(f.home)))
            try:
                for _ in range(30):
                    if (f.home / "logs/scheduler.jsonl").exists():
                        break
                    time.sleep(0.1)
                report = f("health", controller=True)
                self.assertNotIn(["controller_disconnected"], report["alerts"])
                self.assertEqual(report["last_scheduler_cycle"]["stage"], "empty")
            finally:
                proc.terminate()
                proc.wait(timeout=10)
            self.assertIn(["controller_disconnected"], f("health", controller=True)["alerts"])
