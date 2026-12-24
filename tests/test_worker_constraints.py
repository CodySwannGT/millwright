"""Challenge actual worker boundaries and retry routes without paid inference."""

import time
import unittest
from pathlib import Path

from helper import Factory
from test_runtime import IMAGE


class WorkerConstraints(unittest.TestCase):
    def setUp(self):
        f = self.f = Factory()
        self.addCleanup(f.close)
        self.project = f("project.create", id="orchard")
        self.expires = int(time.time()) + 300

    def profile(self, name, program, **more):
        return self.f("profile.put", id=name, provider="external", image=IMAGE, expires=self.expires,
                      authorized=True, argv=["python3", "-ISc", program], **more)

    def ticket(self, name, scope="app/**", **fields):
        return self.f("ticket.submit", project="orchard", title=name, scope=[scope], authorized=True,
                      acceptance=["Original data retained"], verification={"Original data retained": ["product"]},
                      **fields)

    def test_transient_writes_and_host_isolation(self):
        self.profile("scratch", """import json,sys,os,pathlib,errno
spec=json.load(sys.stdin)
assert os.statvfs('.').f_blocks*os.statvfs('.').f_frsize<=spec['budget']['limits']['storage']
try:
    pathlib.Path('/seed/app/AGENTS.md').unlink()
except OSError as e:
    assert e.errno in (errno.EROFS,errno.EACCES)
else:
    raise AssertionError('writable input')
try:
    pathlib.Path('/tmp/transient').write_bytes(bytes(3<<20))
except OSError as e:
    assert e.errno==errno.ENOSPC
else:
    raise AssertionError('over budget')
pathlib.Path('/tmp/transient').unlink()
pathlib.Path('app/NOTICE').write_text('limited')
print(json.dumps(dict(outcome='edited')))""")
        t = self.ticket("transient", profile="scratch", budget=dict(storage=2 << 20))
        done = self.f("run", ticket=t["id"], until="commit")
        self.assertEqual(done["state"], "verifying")
        self.profile("link", """import os
os.symlink('/etc/hosts','app/new')
print('{"outcome":"edited"}')""")
        t = self.ticket("link", profile="link")
        self.f("ticket.cancel", ticket=done["id"], expected=done["rev"], reason="independent input")
        self.assertEqual(self.f.fail("run", ticket=t["id"]), "unsafe_file")
        attempt = self.f("status", ticket=t["id"])["last_attempt"]
        path = Path(self.f("record", kind="workspace", id=attempt)["paths"]["app"])
        self.assertFalse((path / "new").is_symlink())

    def test_funding_intersection_and_parallelism(self):
        f = self.f
        f("setup", routing="local-only", slots=2)
        self.profile("fast", "pass", expected_seconds=2, quality=0.4, concurrency=1)
        self.profile("accurate", "pass", expected_seconds=20, quality=0.9)
        f("profile.put", id="login", provider="codex", volume="test-grant", authorized=True,
          expires=self.expires, image=IMAGE)
        names = ["login", "fast", "accurate"]
        t = self.ticket("conflict", profiles=names, routing="subscription-only")
        self.assertEqual(f.fail("claim", ticket=t["id"]), "no_eligible_profile")
        t = self.ticket("priority", scope="app/first/**", profiles=names, routing="fastest")
        first = f("claim", ticket=t["id"])
        self.assertEqual(first["route"]["profile"], "fast")
        self.assertEqual(first["route"]["routing"], {"factory":"local-only", "ticket":"fastest"})
        self.assertIn("routing:factory", first["route"]["alternatives"]["login"]["excluded"])
        other = f("ticket.submit", project="orchard", title="second", scope=["app/other/**"], authorized=True,
                  acceptance=["Product checks pass"], verification={"Product checks pass": ["product"]},
                  profiles=names, routing="highest-quality")
        second = f("claim", ticket=other["id"])["route"]
        self.assertEqual(second["profile"], "accurate")
        self.assertIn("profile_capacity", second["alternatives"]["fast"]["excluded"])
        self.assertEqual(f.fail("configure", routing="api-only", expected=2), "active_assignments")

    def test_native_budget_and_identity(self):
        f = self.f
        f("setup", slots=2)
        f("cost.policy", id="factory", limits={"cash": 1})
        f("cost.policy", id="orchard", limits={"cash": 1})
        options = dict(image=IMAGE, authorized=True, expires=self.expires)
        profile = dict(id="login", provider="codex", volume="dedicated-test", **options)
        self.assertEqual(f.fail("profile.put", resume="foreign", **profile), "unsupported_resume")
        f("profile.put", **profile)
        f("profile.put", id="cap", provider="claude", metered=True, credential="disabled",
          enforced_cash=.25, hard_cap_reference="reservation-only", **options)
        # Exercise the real scheduler without invoking either account.
        opts = dict(profiles=["offline", "cap", "login"], budget={"cash": .25})
        first = self.ticket("subscription", scope="app/first/**", routing="subscription-preferred", **opts)
        self.assertEqual(f("claim", ticket=first["id"])["route"]["profile"], "login")
        second = f("ticket.submit", project="orchard", title="api", scope=["app/other/**"], authorized=True,
                   acceptance=["Product checks pass"], verification={"Product checks pass": ["product"]},
                   routing="api-only", **opts)
        route = f("claim", ticket=second["id"])["route"]
        self.assertEqual(route["profile"], "cap")
        self.assertEqual(route["limits"]["cash"], .25)
        for key in ["login", "offline"]:
            self.assertIn("routing:ticket", route["alternatives"][key]["excluded"])

    def test_quota_and_rejected_usage(self):
        f = self.f
        self.profile("first", "import sys,pathlib;pathlib.Path('app/unfinished').write_text('draft');sys.exit('quota')",
                     expected_seconds=1)
        t = self.ticket("fallback", profiles=["first", "offline"], routing="fastest", edits=["copy.patch"])
        self.assertEqual(f.fail("run", ticket=t["id"]), "quota")
        queued = f("status", ticket=t["id"])
        self.assertEqual(queued["state"], "ready")
        self.assertTrue(queued["checkpoint"])
        cp = f("record", kind="checkpoint", id=queued["checkpoint"])
        self.assertIn("app/unfinished", cp["files"])
        retry = f("run", ticket=t["id"], until="commit")
        self.assertEqual(retry["route"]["profile"], "offline")
        self.assertIn("unfinished", f("record", kind="candidate", id=retry["candidate"])["changed"]["app"])
        self.assertIn("quota", retry["route"]["alternatives"]["first"]["excluded"])
        f("ticket.cancel", ticket=t["id"], expected=retry["rev"], reason="usage verified")
        self.profile("mismatch", """import json
print(json.dumps(dict(outcome='edited',model='different',usage=dict(input=32,output=9))))""", model="chosen")
        t = self.ticket("usage", profile="mismatch", mandatory=True, model="chosen")
        self.assertEqual(f.fail("run", ticket=t["id"]), "unconfirmed_settings")
        attempt = f("status", ticket=t["id"])["last_attempt"]
        self.assertEqual(f("record", kind="attempt", id=attempt)["usage"]["input"], 32)
        self.assertEqual(f("record", kind="reservation", id=attempt)["settings"]["model"]["status"], "substituted")

    def test_native_streams(self):
        import sys
        from helper import ROOT
        sys.path.insert(0, str(ROOT / "engine"))
        try:
            import agents
        finally:
            sys.path.pop(0)
        codex = b'{"type":"thread.started","thread_id":"r1"}\n{"type":"turn.completed","usage":{"input_tokens":12,"cached_input_tokens":5}}'
        claude = b'{"type":"result","session_id":"r2","modelUsage":{"engine":{}},"is_error":false,"usage":{"cache_read_input_tokens":42}}'
        for name, stream, session, cached in (("codex",codex,"r1",5),("claude",claude,"r2",42)):
            self.assertIsNone(agents.reported_error(name, stream))
            parsed = agents.parse(name, stream)
            self.assertEqual((parsed["session"],parsed["usage"]["read"]), (session,cached))
            with self.assertRaises(agents.Error):
                agents.parse(name, stream[:-1])
        self.assertEqual(agents.reported_error("codex", b'{"type":"turn.failed","error":{"message":"usage limit"}}'), "quota")
        self.assertEqual(agents.reported_error("claude", b'{"type":"result","is_error":true,"result":"login required"}'), "reauthenticate")

    def test_lost_launch(self):
        import json
        import os
        import signal
        import subprocess
        from helper import BIN

        f = self.f
        self.profile("slow", "import time;time.sleep(30)", timeout=60)
        task = self.ticket("unknown", profile="slow")
        body = dict(schema=1, op="run", request="lost-launch", args={"ticket":task["id"]})
        with subprocess.Popen([BIN, "rpc"], stdin=subprocess.PIPE, env=dict(os.environ, MW_HOME=str(f.home)),
                              start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
            proc.stdin.write(json.dumps(body).encode())
            proc.stdin.close()
            end = time.monotonic()+20
            running = False
            try:
                while time.monotonic() < end:
                    attempts = f("list", kind="attempt")
                    if attempts and attempts[0].get("launching"):
                        name = attempts[0]["container"]
                        running = name in subprocess.check_output(["docker","ps","--format","{{.Names}}"],
                                                                  text=True).splitlines()
                        if running:
                            break
                    time.sleep(0.1)
            finally:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=10)
            self.assertTrue(running)
        recovered, = f("recover")
        self.assertEqual((recovered["state"],recovered["cause"]),("suspended","launch_reconcile"))
        self.assertTrue(recovered["checkpoint"])
        self.assertEqual(f.rpc(body)["reason"],"reconcile")
        self.assertEqual(f("recover"), [])
        self.assertNotIn(name, subprocess.check_output(["docker","ps","--format","{{.Names}}"],text=True).splitlines())
        self.assertEqual(len(f("list", kind="attempt")), 1)
        self.assertFalse(f("list", kind="candidate"))
