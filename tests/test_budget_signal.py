"""Inspect actual producer stdin and transferred assignment bytes under distinct ceilings."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from helper import BIN, ROOT, Factory

IMAGE = "python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"
READER = """import json, pathlib, sys, time
spec=json.load(sys.stdin)
b=spec["budget"]
assert b["requested"]==spec["work"]["budget"]
assert b["expires"]-b["as_of"]==b["remaining_seconds"]>0
assert b["attempt"]==spec["request"]
assert b["started_at"]<=b["as_of"]<b["expires"]
assert b["limits"]["cash"]==0
assert b["limits"]["seconds"]<b["requested"]["seconds"]
if spec["role"]=="foreman":
    pathlib.Path("brief/advice.json").write_text(json.dumps(dict(recommendation=None,summary=json.dumps(b),
                                                              uncertainty="sample at dispatch")))
else:
    pathlib.Path("app/NOTICE").write_text(json.dumps(b))
print(json.dumps(dict(outcome="edited",usage=dict(input=0,output=0))))
"""


class BudgetSignal(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.f = Factory(self.root / "factory")
        self.f("project.create", id="site", policy=dict(workers=["remote"]))

    def ticket(self, **extra):
        probe = ({"path": "app/NOTICE", "contains": '"remaining_seconds"'} if extra.get("profile") == "reader"
                 else {"path": "app/index.html", "contains": "<h1>Home comfort appointment</h1>"})
        return self.f("ticket.submit", project="site", title="Signal probe", scope=["app/**"],
                      authorized=True, acceptance=["notice rendered"], verification={"notice rendered": probe},
                      **extra)

    def profile(self, seconds, script=READER):
        expires = int(time.time()) + 90
        self.f("profile.put", id="reader", provider="external", image=IMAGE, expires=expires,
               timeout=seconds, roles=["implementation", "foreman"], projects=["site"], authorized=True,
               argv=["python3", "-ISc", script])
        return expires

    def test_external_stdin_after_delayed_claim(self):
        expires = self.profile(200)
        budget = dict(seconds=450, cash=0, compute=300)
        ticket = self.ticket(profile="reader", budget=budget)
        slot = self.f("claim", ticket=ticket["id"])
        self.assertEqual(slot["expires"], expires)
        self.assertEqual(slot["reserved_until"], slot["started"] + 200)
        time.sleep(1.1)
        self.f("run", ticket=ticket["id"], until="commit", **{"continue": slot["fence"]})
        path = Path(self.f("record", kind="workspace", id=slot["id"])["paths"]["app"])
        seen = json.loads((path / "NOTICE").read_bytes())
        self.assertEqual(seen, self.f("record", kind="attempt", id=slot["id"])["launch_budget"])
        self.assertEqual(seen["requested"], budget)
        self.assertEqual(seen["limits"], slot["route"]["limits"])
        self.assertEqual(seen["expires"], expires)
        self.assertLess(seen["remaining_seconds"], expires - slot["started"] - 1)

    def test_advisory_stdin(self):
        self.profile(35)
        ticket = self.ticket()
        result = self.f("foreman", consult="Check constraints", project="site", tickets=[ticket["id"]],
                        profile="reader", budget={"seconds": 360, "compute": 29})
        seen = json.loads(result["output"]["summary"])
        self.assertEqual(seen["limits"]["seconds"], 29)
        self.assertEqual(seen, self.f("record", kind="attempt", id=result["id"])["launch_budget"])

    def test_offline_policy(self):
        self.f("cost.policy", id="factory", limits={"seconds": 75})
        result = self.f("run", ticket=self.ticket(edits=["copy.patch"])["id"], until="commit")
        seen = self.f("record", kind="attempt", id=result["attempt"])["launch_budget"]
        self.assertEqual(seen["requested"]["seconds"], 900)
        self.assertEqual(seen["limits"]["seconds"], 75)
        self.assertIsNone(seen["profile_expires"])
        self.assertLessEqual(seen["remaining_seconds"], 75)

    def test_hard_timeout(self):
        self.profile(4, "import sys,time;sys.stdin.read();time.sleep(30)")
        ticket = self.ticket(profile="reader")
        start = time.monotonic()
        self.assertEqual(self.f.fail("run", ticket=ticket["id"]), "agent_timeout")
        self.assertLess(time.monotonic() - start, 15)
        self.assertEqual(self.f("status", ticket=ticket["id"])["state"], "suspended")

    def test_transfer(self):
        f = self.f
        p = self.root
        cli = [sys.executable, ROOT/"scripts/worker.py", "--local", BIN, "--credential", p/"auth",
               "--instance", f("setup")["uuid"]]

        def send(*args):
            return subprocess.run([*cli, *args], env=dict(os.environ, MW_HOME=str(f.home)),
                                  check=True, capture_output=True, timeout=150)
        f("invite", id="remote", output=str(p/"invite"), roles=["implementation"])
        send("join", "--invitation", p/"invite")
        send("heartbeat")
        f("commission", worker="remote")
        ticket = self.ticket(budget={"seconds": 200, "compute": 68})
        send("run", "--workspace", p/"job", "--ticket", ticket["id"], "--expected", str(ticket["rev"]),
             "--patch", ROOT/"examples/edits/copy.patch")
        brief = json.loads((p/"job/context.json").read_bytes())
        lease = json.loads((p/"job/lease").read_bytes())
        attempt = f("record",kind="attempt",id=lease["attempt"])
        transfer = brief["budget"]
        self.assertEqual(transfer, attempt["transfer_budget"])
        self.assertEqual(transfer["limits"]["seconds"], 68)
        self.assertEqual(transfer["expires"], lease["expires"])
        self.assertEqual(transfer["expires"], attempt["launch_budget"]["expires"])
        self.assertGreater(transfer["remaining_seconds"],attempt["launch_budget"]["remaining_seconds"])
