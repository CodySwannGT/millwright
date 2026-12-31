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
from test_control import commit_index_files, git, repo, patch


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

    def prepared_worker(self, directory):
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
        return f, send

    def count_ticket(self, f, repos, **policy):
        policy["checks"] = [dict(id="probe", cwd="app", argv=["python3", "-c", "print('count')"], cases=["count"])]
        project = f("project.adopt", id="site", repos=repos, policy=policy)
        ticket = f("ticket.submit", project="site", title="Count", scope=["app/**"], authorized=True,
                   acceptance=["count 2"], verification={"count 2": {"path": "app/count.txt", "equals": "2\n"}})
        return project, ticket

    def test_legacy_name_blocks_reservations_for_full_and_sparse_checkout(self):
        for sparse in (False, True):
            with self.subTest(sparse=sparse), tempfile.TemporaryDirectory() as tmp:
                src = Path(tmp) / "source"
                repo(src, {"count.txt": "1\n", ".env.stage": "private\n"})
                commit_index_files(src, {b"caf\xe9.txt": b"legacy\n"})
                f = Factory(Path(tmp) / "factory")
                policy = dict(omit_private={"app/.env.stage": git(src, "rev-parse", "HEAD:.env.stage")}) if sparse else {}
                _, ticket = self.count_ticket(f, dict(app=str(src)), **policy)
                self.assertEqual(f.fail("claim", ticket=ticket["id"]), "unsupported_path_encoding")
                for kind in ("reservation", "attempt"):
                    self.assertFalse(f("list", kind=kind))

    def test_legacy_name_blocks_both_worker_transfers(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            f, send = self.prepared_worker(directory)
            src, plain = directory / "source", directory / "plain"
            for path in (src, plain):
                repo(path, {"count.txt": "1\n"})
            commit_index_files(src, {b"caf\xe9.txt": b"legacy\n"})
            project, ticket = self.count_ticket(f, dict(app=str(plain), data=str(src)),
                                                workers=["line"], worker_transfer_mib=16)

            def branches():
                return [(git(m, "worktree", "list", "--porcelain"), git(m, "branch", "--list"))
                        for m in project["mirrors"].values()]

            before = branches()
            attempts = f("list", kind="attempt")
            reservations = f("list", kind="reservation")
            for name, opts in [("ordinary", []), ("chunked", ["--chunked-mib", "16"])]:
                work = directory / name
                result = send("pull", "--ticket", ticket["id"], "--expected", str(ticket["rev"]),
                              "--workspace", work, *opts, ok=False)
                self.assertEqual(result["error"], "unsupported_path_encoding")
                self.assertFalse((work / "source").exists())
                self.assertEqual(f("list", kind="attempt"), attempts)
                self.assertEqual(branches(), before)
            self.assertEqual(f("list", kind="reservation"), reservations)
            self.assertEqual(f("list", kind="attempt"), attempts)
            self.assertEqual(branches(), before)

    def test_refresh_after_claim_blocks_checkout_before_the_first_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            plain, src = Path(tmp) / "plain", Path(tmp) / "source"
            for path in (plain, src):
                repo(path, {"count.txt": "1\n"})
            f = Factory(Path(tmp) / "factory")
            project, ticket = self.count_ticket(f, dict(app=str(plain), data=str(src)))
            lease = f("claim", ticket=ticket["id"], expected=ticket["rev"])
            commit_index_files(src, {b"caf\xe9.txt": b"legacy\n"})
            # Moving just the second mirror between claim and checkout
            # exercises the pin check independently of the project revision.
            git(project["mirrors"]["data"], "fetch", "-q", str(src), "main:refs/heads/main")
            mirror = project["mirrors"]["app"]
            before = git(mirror, "worktree", "list", "--porcelain")
            self.assertEqual(f.fail("git.prepare", ticket=ticket["id"], attempt=lease["id"]), "unsupported_path_encoding")
            self.assertEqual(git(mirror, "worktree", "list", "--porcelain"), before)
            self.assertFalse((f.home / "workspaces" / lease["id"]).exists())
            f("project.refresh", project="site", expected=project["rev"])
            self.assertEqual(f.fail("git.prepare", ticket=ticket["id"], attempt=lease["id"]), "stale_policy")
            self.assertEqual(git(mirror, "worktree", "list", "--porcelain"), before)
            self.assertFalse((f.home / "workspaces" / lease["id"]).exists())

    def test_remote_limit_precedes_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            f, send = self.prepared_worker(directory)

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

    def test_legacy_name_staged_only_in_index_survives_a_refused_return(self):
        from test_control import stage_index_files

        with tempfile.TemporaryDirectory() as tmp:
            src, data = Path(tmp) / "start", Path(tmp) / "data"
            for path in (src, data):
                repo(path, {"count.txt": "1\n"})
            f = Factory(Path(tmp) / "factory")
            _, ticket = self.count_ticket(f, dict(app=str(src), data=str(data)))
            lease = f("claim", ticket=ticket["id"], expected=ticket["rev"])
            args = dict(ticket=ticket["id"], attempt=lease["id"])
            paths = f("git.prepare", **args)["paths"]
            (Path(paths["app"]) / "count.txt").write_text("2\n")
            stage_index_files(paths["data"], {b"menu\xe9.txt": b"menu\n"})
            # Neither drop the second entry nor stage the first component.
            before = {name: git(path, "write-tree") for name, path in paths.items()}
            self.assertEqual(f.fail("git.commit", **args), "unsupported_path_encoding")
            self.assertEqual({name: git(path, "write-tree") for name, path in paths.items()}, before)
            self.assertFalse(f("list", kind="candidate"))

    def test_legacy_path_in_intermediate_history_cannot_disappear_on_return(self):
        for merges in (False, True):
            with self.subTest(merges=merges), tempfile.TemporaryDirectory() as tmp:
                src = Path(tmp) / "start"
                repo(src, {"count.txt": "1\n"})
                f = Factory(Path(tmp) / "factory")
                _, ticket = self.count_ticket(f, dict(app=str(src)))
                lease = f("claim", ticket=ticket["id"], expected=ticket["rev"])
                args = dict(ticket=ticket["id"], attempt=lease["id"])
                work = Path(f("git.prepare", **args)["paths"]["app"])
                base = git(work, "rev-parse", "HEAD")
                added = commit_index_files(work, {b"caf\xe9.txt": b"legacy\n"})
                git(work, "read-tree", base)
                if merges:
                    # Only the two merge commits add and remove the name. A
                    # history walk that skips merge diffs sees a clean tree.
                    clean = base + "^{tree}"
                    side = git(work, "commit-tree", clean, "-p", base, "-m", "side")
                    intro = git(work, "commit-tree", added + "^{tree}", "-p", base, "-p", side, "-m", "add")
                    later = git(work, "commit-tree", clean, "-p", side, "-m", "later")
                    drop = git(work, "commit-tree", clean, "-p", intro, "-p", later, "-m", "remove")
                    git(work, "update-ref", "HEAD", drop, added)
                (work / "count.txt").write_text("2\n")
                git(work, "add", "count.txt")
                git(work, "commit", "-qm", "ordinary final tree")
                self.assertEqual(f.fail("git.commit", **args), "unsupported_path_encoding")
                self.assertFalse(f("list", kind="candidate"))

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

    @staticmethod
    def worker_client():
        import importlib.util

        spec = importlib.util.spec_from_file_location("worker_client", ROOT / "scripts/worker.py")
        client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(client)
        return client

    def test_worker_keeps_staged_name_and_sends_no_partial_return(self):
        from unittest.mock import patch as replace

        client = self.worker_client()
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp) / "job"
            job.mkdir()
            bases = {"app": "start"}
            client.checkout(job, dict(bases=bases, files={"app/count.txt": "MQo="}, context={}))
            client.atomic(job / "lease", dict(instance="test", bases=bases, expires=client.time.time() + 300,
                                              attempt="example", fence="fixture"))
            oid = client.git(job, "app", "hash-object", "-w", "--stdin", data=b"menu\n").strip()
            client.git(job, "app", "update-index", "--add", "-z", "--index-info",
                       data=b"100644 " + oid.encode() + b"\tmenu\xe9.txt\0")
            (job / "source/app/count.txt").write_text("2\n")
            before = client.git(job, "app", "write-tree")
            args = client.parser().parse_args(["return", "--local", "unused", "--instance", "test",
                                               "--workspace", str(job), "--credential", str(Path(tmp) / "unused")])
            with replace.object(client, "rpc", return_value={}) as send:
                with self.assertRaisesRegex(RuntimeError, "unsupported_path_encoding"):
                    client.work(args)
            self.assertEqual([call.args[1] for call in send.call_args_list], ["worker.heartbeat"])
            self.assertEqual(client.git(job, "app", "write-tree"), before)
            self.assertFalse((job / "receipt").exists())

    def test_unencodable_worker_entry_stops_before_reading_its_contents(self):
        from unittest.mock import patch as replace

        client = self.worker_client()
        with replace.object(sys, "path", [str(ROOT / "engine"), *sys.path]):
            import agents
            import core

        # Model a byte filename exposed by the local Python filesystem API.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "source" / "caf\udce9.txt"
            with (replace.object(Path, "rglob", return_value=[path]),
                  replace.object(Path, "read_bytes", side_effect=AssertionError("unexpected file read"))):
                with self.assertRaisesRegex(RuntimeError, "unsupported_path_encoding"):
                    client.inventory(root)
                with self.assertRaises(core.Error) as stopped:
                    agents.tree({"app": root / "source"})
                self.assertEqual(stopped.exception.code, "unsupported_path_encoding")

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
