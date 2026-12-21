"""Exercise scoped readiness over real Ed25519 signatures with no provider account."""

import base64
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

from helper import Factory
import test_quality_mcp


class Capabilities(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.f = f = Factory(self.root / "controller")
        self.need = dict(kind="capability", id="ledger.read", environment="test")
        self.mission = dict(id="audit", title="Review the ledger", needs=[self.need])
        self.scope = dict(project="garden", id="ledger.read", environment="test")
        f("project.create", id="garden", missions=[self.mission])
        self.signer = self.root / "signer"
        subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519", "-out", self.signer], check=True)
        der = subprocess.check_output(["openssl", "pkey", "-in", self.signer, "-pubout", "-outform", "DER"])
        self.src = dict(kind="gateway", subject="private-operator", public=base64.b64encode(der).decode())

    def bind(self, rev=0, **kw):
        return self.f("capability.bind", **self.scope, source=dict(self.src, **kw), expected=rev)

    def observation(self, bound, sequence=1, result="succeeded", **kw):
        t = int(time.time())
        data = dict(bound["scope"], sequence=sequence, observed=t, expires=t+180, result=result)
        data.update(kw)
        msg = self.root / "message"
        msg.write_text(json.dumps(data, sort_keys=True, separators=(",", ":")))
        signature = subprocess.check_output(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey",
                                             self.signer, "-in", msg])
        return dict(data=data, signature=base64.b64encode(signature).decode())

    def report(self):
        return self.f("mission.status", project="garden", id="audit")

    def row(self):
        return self.report()["missions"][0]["checks"][0]

    def test_proof_scope_rotation_and_replay(self):
        f = self.f
        self.assertEqual(self.row()["reason"], "capability_unbound")
        b = self.bind()
        self.assertEqual(self.row()["reason"], "gateway_unobserved")
        self.assertEqual(f.fail("capability.bind", **self.scope, source=self.src), "stale_revision")
        receipt = self.observation(b)
        for key in ("subject", "instance", "purpose", "binding", "operation", "environment", "project"):
            modified = self.observation(b, **{key: "other"})
            self.assertIn(f.fail("capability.observe", **modified), {"wrong_scope", "missing"})
        expired = self.observation(b, observed=int(time.time())-11, expires=int(time.time())-1)
        self.assertEqual(f.fail("capability.observe", **expired), "stale_receipt")
        for start, offset in ((30, 60), (0, 301), (-1, -2)):
            invalid = self.observation(b, observed=int(time.time())+start, expires=int(time.time())+offset)
            self.assertEqual(f.fail("capability.observe", **invalid), "stale_receipt")
        tampered = dict(receipt, data=dict(receipt["data"], result="denied"))
        self.assertEqual(f.fail("capability.observe", **tampered), "bad_signature")
        self.assertEqual(f.fail("capability.observe", **self.observation(b, extra="bad")), "wrong_scope")
        self.assertEqual(f.fail("capability.observe", **dict(receipt, signature="!")), "invalid_encoding")
        self.assertEqual(self.row()["state"], "unknown")
        observed = f("capability.observe", **receipt)
        self.assertEqual(observed, f("capability.observe", **receipt))
        self.assertEqual(self.report()["state"], "ready")
        f("capability.observe", **self.observation(b, 2, "denied"))
        self.assertEqual(f.fail("capability.observe", **receipt), "stale_receipt")
        self.assertEqual(self.report()["human"][0]["reason"], "gateway_denied")
        self.assertEqual(self.bind(1)["rev"], 2)
        self.assertEqual(f.fail("capability.observe", **receipt), "wrong_scope")
        self.assertEqual(self.row()["reason"], "gateway_unobserved")
        f("capability.bind", **self.scope, source=dict(kind="none"), expected=2)
        self.assertEqual(self.row()["reason"], "capability_unbound")
        self.assertFalse(list((f.home / "keys").iterdir()))

    def test_intentional_restriction(self):
        f = self.f
        def restricted():
            return dict(self.need, expect="restricted")
        f("mission.set", project="garden", expected=1, **dict(self.mission, needs=[restricted(),dict(kind="intake")]))
        self.assertEqual(self.report()["state"], "ready")
        self.assertEqual(self.row()["reason"], "restriction_declared")
        self.assertFalse(self.report()["human"] + self.report()["agent"])
        b = self.bind()
        f("capability.observe", **self.observation(b, result="denied"))
        self.assertEqual(self.row()["reason"], "restriction_observed")
        self.assertEqual(self.row()["state"], "restricted")
        self.assertFalse([g for g in f("mission.scan", project="garden")["agent"] if g["kind"]=="capability"])
        f("capability.observe", **self.observation(b, 2))
        self.assertEqual(self.report()["human"][0]["reason"], "restriction_conflict")
        f("mission.set", project="garden", **dict(self.mission, id="other"))
        other = f("mission.status", project="garden", id="other")
        self.assertEqual(other["human"][0]["reason"], "conflicting_expectations")
        self.assertEqual(other["agent"], [])

    def test_shared_evidence_and_privacy(self):
        f = self.f
        b = self.bind()
        f("mission.set", project="garden", **dict(self.mission, id="review"))
        f("mission.set", project="garden", **dict(self.mission, id="prod", needs=[dict(self.need, environment="prod")]))
        f("capability.bind", **dict(self.scope, environment="prod"), source=self.src)
        def gaps():
            return {g["environment"]:g for g in f("mission.scan", project="garden")["agent"]
                    if g["kind"] == "capability"}
        both = gaps()
        self.assertCountEqual(both["test"]["missions"], ["audit","review"])
        ticket = both["test"]["ticket"]
        self.assertNotEqual(ticket, both["prod"]["ticket"])
        self.assertEqual(gaps(), both)
        proof = self.observation(b)
        f("capability.observe", **proof)
        self.assertEqual(list(gaps()), ["prod"])
        self.assertEqual(f("status", ticket=ticket)["state"], "cancelled")
        f("capability.observe", **self.observation(b, 2, "unavailable"))
        self.assertEqual(self.report()["agent"][0]["reason"], "gateway_unavailable")
        before = f("audit.verify")
        calls = [("tools/call",dict(name="mission_status",arguments={"project":"garden","id":"audit"}))]
        response = test_quality_mcp.QualityTools().exchange(f, calls)[3]["result"]["structuredContent"]
        self.assertEqual(response["agent"], self.report()["agent"])
        self.assertEqual(response["agent"][0]["via"], "gateway")
        for value in [self.src["subject"], self.src["public"], proof["signature"], b["scope"]["binding"]]:
            self.assertNotIn(value,json.dumps(response))
        self.assertEqual(f("audit.verify"),before)

    def test_real_source_expiry(self):
        f = self.f
        b = self.bind()
        # Signing and two real CLI calls can take over two seconds under emulation.
        receipt = self.observation(b, expires=int(time.time())+6)
        f("capability.observe", **receipt)
        self.assertEqual(self.row()["state"], "ready")
        time.sleep(max(0,receipt["data"]["expires"] - time.time())+.05)
        self.assertEqual(self.row()["reason"], "gateway_stale")
        self.assertEqual(f.fail("capability.observe", **receipt), "stale_receipt")

    def test_bindings(self):
        f = self.f
        for source in [dict(self.src,public="!"),dict(self.src,private="any"),dict(kind="read",ref=""),
                       dict(kind="integration",id="test"),dict(kind="http",url="x"),dict(kind="check",id="..")]:
            f.fail("capability.bind",**self.scope,source=source)
        f("capability.bind", **self.scope,source=dict(kind="check",id="ledger-proof"))
        self.assertEqual(self.row()["reason"],"check_unverified")
        f("capability.bind", **self.scope,source=dict(kind="integration",id="desk",action="sync"),expected=1)
        self.assertEqual(self.row()["reason"],"integration_missing")
        for bad in [dict(self.need,expect="optional"),dict(self.need,environment="../bad"),dict(self.need,raw=True)]:
            f.fail("mission.set",project="garden",expected=1,**dict(self.mission,needs=[bad]))
