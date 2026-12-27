"""Cross the actual restricted process boundary with a disposable enrolled worker."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helper import BIN, ROOT, Factory


class Enrolled(unittest.TestCase):
    def test_worker(self):
        self.exercise(False)

    def test_worker_can_propose_but_cannot_waive_a_product_check(self):
        self.exercise(True)

    def exercise(self, predict):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            f = Factory(p / "factory")
            instance = f("setup")["uuid"]
            worker = [
                sys.executable,
                ROOT / "scripts/worker.py",
                "--local",
                BIN,
                "--credential",
                p / "credential",
                "--instance",
                instance,
            ]

            def send(*args, ok=True):
                r = subprocess.run(
                    [*worker, *args],
                    env=dict(os.environ, MW_HOME=str(f.home)),
                    text=True,
                    capture_output=True,
                    timeout=120,
                )
                self.assertEqual(r.returncode, 0 if ok else 1, r.stdout + r.stderr)
                return json.loads(r.stdout)

            f("invite", id="remote", output=str(p / "invite"), roles=["implementation"])
            send("join", "--invitation", p / "invite")
            self.assertEqual(send("heartbeat")["generation"], 1)
            self.assertEqual(
                send("join", "--invitation", p / "invite", ok=False)["error"], "EXPIRED_INVITATION"
            )
            policy = dict(workers=["remote"])
            if predict:
                fields = dict(days=dict(type="integer", label="Days", sources=[
                    dict(repo="app", path="holds.json", pointer="/days")]))
                policy["intent"] = dict(hold=dict(scope="Reservations", audience=["owner"], fields=fields))
                policy["checks"] = [dict(id="duration", applies_to=["app/holds/**"],
                                         argv=["python3", "hold.py", dict(decision="hold", field="days")])]
            f("project.create", id="site", policy=policy)
            ticket = f(
                "ticket.submit",
                project="site",
                title="Improve appointment wording",
                scope=["app/index.html"],
                acceptance=["correct title"],
                verification={"correct title": {"path": "app/index.html",
                                                "contains": "<h1>Home comfort appointment</h1>"}},
                authorized=True,
            )
            cmd = [
                "run",
                "--ticket",
                ticket["id"],
                "--expected",
                str(ticket["rev"]),
                "--patch",
                ROOT / "examples/edits/copy.patch",
            ]
            self.assertEqual(
                send(*cmd, "--workspace", p / "rejected", ok=False)["error"], "commission_required"
            )
            f("commission", worker="remote")
            optional = []
            if predict:
                forecast = p / "forecast.json"
                forecast.write_text(json.dumps(dict(product=dict(mode="periodic", risk=0.1, uncertainty=0.3,
                                                                  seconds=20))))
                forecast.chmod(0o600)
                optional = ["--prediction", forecast]
            result = send(*cmd, "--workspace", p / "task", *optional)
            self.assertEqual(result["state"], "submitted")
            self.assertEqual(result, send("return", "--workspace", p / "task", *optional))
            if predict:
                self.assertEqual(result["prediction"], "recorded")
                prediction = f("record", kind="check_prediction", id=result["candidate"])
                self.assertEqual(prediction["actor"], "remote")
                self.assertEqual(prediction["effective"], {"product": "blocking"})
                self.assertEqual(f("check.calibration", project="site")["summary"]["measured"], 0)
            brief = json.loads((p / "task/context.json").read_text())
            self.assertEqual(brief["predictable_checks"], ["product"])
            if predict:
                self.assertEqual(set(brief["predictable_checks"]), json.loads(forecast.read_bytes()).keys())
            self.assertEqual(brief["agent_mandate"], (p / "task/source/app/AGENTS.md").read_text().strip())
            text = (p / "task/source/app/index.html").read_text()
            self.assertIn("Home comfort appointment", text)
            self.assertFalse((p / "task/source/app/.git").exists())
            for file in (p / "task/source").rglob("*"):
                if file.is_file():
                    self.assertNotIn((p / "credential").read_bytes().strip(), file.read_bytes())
            lease = json.loads((p / "task/lease").read_bytes())
            f("run", ticket=ticket["id"], until="verify", **{"continue": lease["fence"]})
            proof = f("record", kind="proof", id=result["candidate"])
            self.assertTrue(proof["passed"], proof)
            self.assertEqual(f("status", ticket=ticket["id"])["state"], "integrating")
            if predict:
                summary = f("check.calibration", project="site")["summary"]
                self.assertEqual((summary["measured"], summary["vetoed"]), (1, 1))
            drift = p / "drift.py"
            drift.write_text(Path(worker[1]).read_text() + "\n# replaced build\n")
            worker[1] = drift
            send("heartbeat")
            self.assertFalse(f("record", kind="worker", id="remote")["qualified"])
            f("worker.revoke", id="remote")
            self.assertEqual(send("heartbeat", ok=False)["error"], "WORKER_REVOKED")
