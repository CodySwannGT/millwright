"""A new worker edits the recovered draft before returning it to the controller."""

import os
import sys
import subprocess
import unittest
import tempfile
import json
import shutil
from pathlib import Path

from helper import Factory, BIN, ROOT
from test_control import git, repo, patch


class Transfer(unittest.TestCase):
    def test_remote_resume(self):
        self.recover_checkout(False)

    def test_chunked_resume_after_reassignment(self):
        self.recover_checkout(True)

    def recover_checkout(self, chunked):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f = Factory(root / "factory")
            instance = f("setup")["uuid"]
            addr = root / "start"
            repo(addr, {"count.py": "n=1\n", "label.txt": "One\n"})
            check = 'import count,pathlib; assert count.n in (1,2); assert count.n==1 or pathlib.Path("regression.py").exists(); print("invariants")'
            p = f(
                "project.adopt",
                id="site",
                repos=dict(app=str(addr)),
                policy=dict(
                    workers=["line"],
                    **({"worker_transfer_mib": 16} if chunked else {}),
                    checks=[dict(id="probe", cwd="app", argv=["python3", "-c", check], cases=["invariants"])],
                ),
            )

            def send(n, *args, ok=True):
                result = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        ROOT / "scripts/worker.py",
                        "--local",
                        BIN,
                        "--instance",
                        instance,
                        "--credential",
                        root / f"key{n}",
                        *args,
                    ],
                    text=True,
                    capture_output=True,
                    env=dict(os.environ, MW_HOME=str(f.home)),
                    timeout=100,
                )
                self.assertEqual(result.returncode, 0 if ok else 1, result.stdout)
                return json.loads(result.stdout)

            def enroll(n):
                invitation = root / f"invite{n}"
                f("invite", id="line", output=str(invitation), roles=["implementation"])
                worker = send(n, "join", "--invitation", invitation)
                self.assertFalse(worker["qualified"])
                self.assertIn("generation", send(n, "heartbeat"))
                verified = f("commission", worker="line")
                self.assertTrue(verified["qualified"])
                return verified

            one = enroll(1)
            a = f(
                "ticket.submit",
                title="Count",
                project="site",
                scope=["app/**"],
                authorized=True,
                acceptance=["count 2"],
                verification={"count 2": {"path": "app/count.py", "equals": "n=2\n"}},
            )
            b = f(
                "ticket.submit",
                title="Rename",
                project="site",
                scope=["app/**"],
                authorized=True,
                acceptance=["Two"],
                verification={"Two": {"path": "app/label.txt", "equals": "Two\n"}},
                edits=[patch("label.txt", "One\n", "Two\n")],
            )
            dest = root / "external"
            send(1, "pull", "--ticket", a["id"], "--expected", "1", "--workspace", dest)
            dest_brief = (dest / "context.json").read_bytes()
            (dest / "source/app/count.py").write_text("n=2\n")
            result = send(1, "return", "--workspace", dest)
            candidate = f("record", kind="candidate", id=result["candidate"])
            lease = json.loads((dest / "lease").read_bytes())
            ws = f("record", kind="workspace", id=lease["attempt"])
            local = Path(ws["paths"]["app"])
            (local / "regression.py").write_text("import count\nassert count.n==2\n")
            wait = dict(
                project="site",
                repo="app",
                run="verified",
                commit=candidate["pins"]["app"],
                number=1,
                check="status",
            )
            paused = f("suspend", attempt=lease["attempt"], fence=lease["fence"], wait=wait)
            f("worker.revoke", id="line")
            shutil.rmtree(dest)
            shutil.rmtree(local)
            self.assertEqual(f("run", ticket=b["id"])["state"], "completed")
            next_worker = enroll(2)
            self.assertNotEqual(one["generation"], next_worker["generation"])
            self.assertEqual(send(1, "heartbeat", ok=False)["error"], "WORKER_REVOKED")
            receipt = f("callback", result="success", **wait)
            self.assertEqual(receipt, f("callback", result="success", **wait))
            newer = root / "recovered"
            revision = f("status", ticket=a["id"])["rev"]
            send(2, "pull", "--ticket", a["id"], "--expected", str(revision), "--workspace", newer,
                 *(["--chunked-mib", "16"] if chunked else []))
            brief = json.loads((newer / "context.json").read_bytes())
            saved = brief["checkpoint"]
            self.assertEqual(saved["id"], paused["checkpoint"])
            self.assertEqual(saved["candidate"], candidate["id"])
            self.assertEqual(saved["prior_check"], dict(
                receipt=receipt["id"], commit=wait["commit"], number=1, result="success"))
            self.assertFalse(saved["intent_changed"])
            self.assertTrue(saved["verification_required"])
            self.assertNotIn("earlier_failure", saved)
            self.assertNotIn("checkpoint", json.loads(dest_brief))
            restored = newer / "source/app/regression.py"
            self.assertIn("count.n==2", restored.read_text())
            restored.write_text(restored.read_text() + "assert count.n > 0\n")
            returned = send(2, "return", "--workspace", newer)
            lease = json.loads((newer / "lease").read_bytes())
            current = f("run", ticket=a["id"], **{"continue": lease["fence"]})
            self.assertEqual(returned["candidate"], current["candidate"])
            self.assertEqual(current["state"], "completed")
            self.assertNotEqual(current["candidate"], candidate["id"])
            final = f("record", kind="attempt", id=current["last_attempt"])
            self.assertEqual(final["worker"], "line")
            mirror = p["mirrors"]["app"]
            self.assertEqual(git(mirror, "show", "main:label.txt"), "Two")
            self.assertEqual(git(mirror, "show", "main:count.py"), "n=2")
            self.assertIn("assert count.n==2", git(mirror, "show", "main:regression.py"))
            self.assertIn("assert count.n > 0", git(mirror, "show", "main:regression.py"))
            print(
                "revoked",
                one["generation"],
                "recommissioned",
                next_worker["generation"],
                "resumed by",
                final["worker"],
            )
            print("verified merged files at", git(mirror, "rev-parse", "main"), f("audit.verify"))

    def test_remote_limit_precedes_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            f = Factory(directory / "factory")
            instance = f("setup")["uuid"]
            client = [sys.executable, "-IB", ROOT / "scripts/worker.py", "--local", BIN,
                      "--instance", instance, "--credential", directory / "worker"]

            def send(*args, ok=True):
                result = subprocess.run([*client, *args], env=dict(os.environ, MW_HOME=str(f.home)),
                                        text=True, capture_output=True, timeout=100)
                self.assertEqual(result.returncode, 0 if ok else 1, result.stdout)
                return json.loads(result.stdout)

            invitation = directory / "invitation"
            f("invite", id="line", output=str(invitation), roles=["implementation"])
            send("join", "--invitation", invitation)
            send("heartbeat")
            self.assertTrue(f("commission", worker="line")["qualified"])

            addr = directory / "start"
            # Each file fits, the encoded map does not.
            repo(addr, {**{f"part-{i}.txt": "x" * (768 << 10) for i in range(12)}, "count.txt": "1\n"})
            project = f("project.adopt", id="large", repos=dict(app=str(addr)), policy=dict(
                workers=["line"], checks=[dict(id="probe", cwd="app",
                argv=["python3", "-c", "print('count')"], cases=["count"])]))
            ticket = f("ticket.submit", project="large", title="Count", scope=["app/**"], authorized=True,
                       acceptance=["count 2"], verification={"count 2": {"path": "app/count.txt", "equals": "2\n"}})
            tree = f.home / "workspaces"
            mirror = project["mirrors"]["app"]
            self.assertEqual(send("pull", "--ticket", ticket["id"], "--expected", str(ticket["rev"]),
                                  "--workspace", directory / "disabled", "--chunked-mib", "64",
                                  ok=False)["error"], "transfer_not_enabled")
            before = (sorted(tree.iterdir()), git(mirror, "worktree", "list", "--porcelain"),
                      git(mirror, "branch", "--list"), f("list", kind="attempt"))
            work = directory / "claim"
            for args in [("pull", "--ticket", ticket["id"], "--expected", str(ticket["rev"])), ("retry",)]:
                result = send(*args, "--workspace", work, ok=False)
                self.assertEqual(result["error"], "transfer_limit")
                self.assertEqual(f("status", ticket=ticket["id"])["rev"], ticket["rev"])
                self.assertEqual((sorted(tree.iterdir()), git(mirror, "worktree", "list", "--porcelain"),
                                  git(mirror, "branch", "--list"), f("list", kind="attempt")), before)

            # A local claim still has the project's full source budget.
            slot = f("claim", ticket=ticket["id"], expected=ticket["rev"])
            workspace = f("git.prepare", ticket=ticket["id"], attempt=slot["id"])
            self.assertEqual((Path(workspace["paths"]["app"]) / "part-0.txt").stat().st_size, 768 << 10)

    def test_transfer_budget_counts_escaped_names_and_base64_padding(self):
        from test_assurance import delivery, core

        # Compare to the real serializer without allocating 12 MiB per assertion.
        # Each base64 group occupies four bytes, including padding.
        import base64
        limit = 12 << 20
        seen = set()
        for path in ('app/x', 'app/xy', 'app/xyz', 'app/x"é', 'app/folder/k'):
            for pad in range(4):
                sample = {"app/zero": base64.b64encode(bytes(pad)).decode(), path: ""}
                header = len(core.canonical(sample))
                for groups in range((limit - header) // 4 - 1, (limit - header) // 4 + 2):
                    for extra in (0, 1, 2):
                        sizes = [("app/zero", pad), (path, groups * 3 - extra)]
                        delta = header + 4 * groups - limit
                        seen.add(delta)
                        if delta < 0:
                            delivery.check_transfer_size(sizes)
                        else:
                            with self.assertRaisesRegex(core.Error, "transfer_limit"):
                                delivery.check_transfer_size(sizes)
        self.assertTrue({-1, 0, 1} <= seen)

    def test_chunked_pull_resume_and_revoke(self):
        # The source stays private until completion and every read requires a live lease.
        import hashlib
        import importlib.util
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch as replace

        spec = importlib.util.spec_from_file_location("worker_client", ROOT / "scripts/worker.py")
        client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(client)
        with tempfile.TemporaryDirectory() as tmp, replace.dict(os.environ):
            root = Path(tmp)
            f = Factory(root / "controller")
            os.environ["MW_HOME"] = str(f.home)
            uuid = f("setup")["uuid"]
            common = ["--local", str(BIN), "--instance", uuid, "--credential", str(root / "key")]

            def send(*args, ok=True):
                cmd = [sys.executable, "-IB", ROOT / "scripts/worker.py", *common, *map(str, args)]
                p = subprocess.run(cmd, text=True, capture_output=True, timeout=120)
                self.assertEqual(p.returncode, 0 if ok else 1, p.stdout + p.stderr)
                return json.loads(p.stdout)

            inv = root / "invite"
            f("invite", id="line", output=str(inv), roles=["implementation"])
            send("join", "--invitation", inv)
            send("heartbeat")
            self.assertTrue(f("commission", worker="line")["qualified"])
            src = root / "repo"
            tree = {"count.txt": "1\n", "empty": "", "folder/launch": "#!/bin/sh\nexit 0\n"}
            tree.update({f"part-{i}.txt": "abcd" * 200000 for i in range(14)})
            repo(src, {k: v for k, v in tree.items() if "/" not in k})
            (src / "folder").mkdir()
            (src / "folder/launch").write_text(tree["folder/launch"])
            (src / "folder/launch").chmod(0o755)
            git(src, "add", ".")
            git(src, "commit", "-m", "Executable file")
            check = ('from pathlib import Path; assert Path("count.txt").read_text().strip() in ("1","2"); '
                     'assert not Path("empty").read_bytes(); assert Path("folder/launch").stat().st_mode & 0o111; '
                     'assert sum(p.stat().st_size for p in Path(".").glob("part-*")) == 11200000; print("source_ok")')
            policy = dict(workers=["line"], worker_transfer_mib=16, checks=[dict(id="probe", cwd="app",
                          argv=["python3", "-c", check], cases=["source_ok"])])
            project = f("project.adopt", id="site", repos=dict(app=str(src)), policy=policy)
            mirror = project["mirrors"]["app"]

            def ticket(title):
                t = f("ticket.submit", project="site", title=title, scope=["app/**"], authorized=True,
                      acceptance=[title], verification={title: {"path": "app/count.txt", "equals": "2\n"}})
                return ["--ticket", t["id"], "--expected", str(t["rev"])]

            args = ticket("Count two")
            before = git(mirror, "worktree", "list", "--porcelain")
            denial = send("pull", *args, "--chunked-mib", 8, "--workspace", root / "tiny", ok=False)
            self.assertEqual(denial["error"], "transfer_limit")
            self.assertEqual(before, git(mirror, "worktree", "list", "--porcelain"))
            job = root / "work"
            destination = ["--workspace", str(job)]
            rpc = client.rpc
            reads = []
            lost = []

            def interrupt(opts, action, params, *pos, **kw):
                result = rpc(opts, action, params, *pos, **kw)
                if action == "worker.chunk" and isinstance(params["index"], int):
                    reads.append(params["index"])
                    if params["index"] == 1 and not lost:
                        lost.append((opts, params))
                        raise RuntimeError("lost response")
                return result

            with replace.object(client, "rpc", interrupt):
                with self.assertRaisesRegex(RuntimeError, "lost response"):
                    client.work(client.parser().parse_args(["pull", *common, *args, *destination, "--chunked-mib", "16"]))
                self.assertFalse((job / "source").exists())
                self.assertTrue((job / "pending").exists())
                self.assertEqual(reads, [0, 1])
                opts, params = lost[0]
                with replace.object(client, "rpc", side_effect=AssertionError("unexpected request")):
                    with replace.object(opts, "instance", "other"), self.assertRaisesRegex(RuntimeError, "different worker"):
                        client.acquire(opts, job)
                    with replace.object(opts, "credential", job / "pending"), self.assertRaisesRegex(RuntimeError, "different worker"):
                        client.acquire(opts, job)
                for change in (dict(index=-1), dict(index=True), dict(index=999), dict(fence="other"),
                               dict(path="other"), dict(manifest="0"*64)):
                    with self.assertRaises(RuntimeError):
                        rpc(opts, "worker.chunk", dict(params, **change))
                result = client.work(client.parser().parse_args(["retry", *common, *destination]))
            self.assertEqual(reads, [0, 1, 1, 2, 3, 4, 5])
            self.assertFalse((job / "pending").exists())
            self.assertFalse((job / "parts").exists())
            # The process can exit after removing pending but before returning its reply.
            saved = (job / "lease").read_bytes()
            self.assertEqual(send("retry", *destination, *args), result)
            self.assertEqual((job / "lease").read_bytes(), saved)
            index = job / "git/app/index"
            tree_id = client.git(job, "app", "rev-parse", "HEAD^{tree}").strip()
            obj = job / "git/app/objects" / tree_id[:2] / tree_id[2:]
            blob_id = client.git(job, "app", "rev-parse", "HEAD:count.txt").strip()
            blob = job / "git/app/objects" / blob_id[:2] / blob_id[2:]
            for path in (index, obj, blob):
                backup = root / "saved-private-file"
                path.rename(backup)
                try:
                    if path in (index, blob):
                        path.write_bytes(b"broken")
                    self.assertEqual(send("retry", *destination, ok=False)["error"], "invalid checkout")
                finally:
                    backup.replace(path)
            self.assertEqual(send("retry", *destination), result)
            for key, bad in (("--ticket", "other"), ("--expected", "0")):
                self.assertEqual(send("retry", *destination, key, bad, ok=False)["error"],
                                 "different ticket or revision")
            source = job / "source/app"
            self.assertTrue((source / "folder/launch").stat().st_mode & 0o111)
            for name, text in tree.items():
                self.assertEqual(hashlib.sha256((source / name).read_bytes()).digest(),
                                 hashlib.sha256(text.encode()).digest())
            self.assertEqual(sum(r.get("ticket") == args[1] for r in f("list", kind="reservation")), 1)
            with closing(sqlite3.connect(f.home / "state.db")) as db:
                sizes = db.execute("SELECT length(response) FROM requests WHERE json_extract(response, "
                                   "'$.target') IN ('worker.checkout','worker.chunk')").fetchall()
            self.assertEqual(f("record", kind="workspace", id=result["attempt"])["source_limit"], 16 << 20)
            self.assertEqual(len(sizes), 1)
            self.assertLess(sizes[0][0], 65536)
            (source / "count.txt").write_text("2\n")
            self.assertEqual(send("retry", *destination, ok=False)["error"], "checkout changed")
            self.assertEqual((source / "count.txt").read_text(), "2\n")
            submitted = send("return", *destination)
            self.assertEqual(send("retry", *destination, ok=False)["error"], "already returned")
            self.assertEqual(submitted, send("return", *destination))
            with self.assertRaises(RuntimeError):
                rpc(opts, "worker.chunk", params)
            final = f("run", ticket=args[1], **{"continue": params["fence"]})
            self.assertEqual(final["state"], "completed")
            self.assertEqual(git(mirror, "show", "main:count.txt"), "2")

            next_job = root / "later"
            args = ticket("Another proof")
            lost.clear()
            with replace.object(client, "rpc", interrupt), self.assertRaisesRegex(RuntimeError, "lost response"):
                client.work(client.parser().parse_args(["pull", *common, *args, "--workspace", str(next_job),
                                                        "--chunked-mib", "16"]))
            opts, params = lost[0]
            original = json.loads((next_job / "pending").read_text())
            state = f("status", ticket=args[1])
            f("ticket.hold", ticket=args[1], expected=state["rev"], hold=True)
            with self.assertRaisesRegex(RuntimeError, "ineligible"):
                rpc(opts, "worker.chunk", params)
            with self.assertRaisesRegex(RuntimeError, "ineligible"):
                rpc(opts, "worker.checkout", original["args"], request=original["request"])
            f("worker.revoke", id="line")
            with self.assertRaisesRegex(RuntimeError, "WORKER_REVOKED"):
                rpc(opts, "worker.chunk", params)
            self.assertEqual(send("retry", "--workspace", next_job, ok=False)["error"], "WORKER_REVOKED")
            self.assertFalse((next_job / "source").exists())
