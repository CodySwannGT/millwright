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
            send(2, "pull", "--ticket", a["id"], "--expected", str(revision), "--workspace", newer)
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
