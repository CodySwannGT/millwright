"""Synthetic projects, bindings and signed gateway receipts for engine-rs/shadow/capabilities.

A throwaway Ed25519 key, made here with openssl, signs each receipt; records of kind "fixture"
hold the signed data and signature so that requests can quote them with "<<N:result.data>>".
Clock: the comparison runs request N at 1767000000 + 10 * N.
"""
import base64
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, canonical  # noqa: E402
import capabilities  # noqa: E402

T0 = 1767000000
c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
policy = {"checks": [{"id": "lint"}, "plain", {"id": 3}], "remote_checks": [{"id": "remote-ci"}]}
c.put("project", "demo", dict(project="demo", policy=policy, gaps=[], repos={}, mirrors={}))
c.put("project", "other", dict(project="other", policy={}, gaps=["x"], repos={}, mirrors={}))
c.put("project", "oddpolicy", dict(project="oddpolicy", policy={"checks": "ab", "remote_checks": None},
                                   gaps=[], repos={}, mirrors={}))
c.put("mission", "m1", dict(name="ship", project="demo", active=True, needs=[
    dict(kind="capability", id="deploy", environment="prod"),
    dict(kind="path", id="read-db", environment="prod", expect="restricted"),
    dict(kind="check", id="lint", environment="ci")]))
c.put("mission", "m2", dict(name="old", project="demo", active=False, needs=[]))
c.put("route", "r-demo", dict(project="demo", actions=["sync"], enabled=True))
c.put("route", "r-other", dict(project="other", actions=[], enabled=False))
c.put("grant", "g1", dict(project="demo", action="read", actors=["owner"], enabled=True, expires=T0 + 999))
c.put("grant", "g2", dict(project="demo", action="read", actors=["owner"], enabled=True, expires=T0 - 1))
c.put("grant", "g3", dict(project="demo", action="read", actors=["agent"], enabled=True, expires=T0 + 999))
c.put("grant", "g4", dict(project="demo", action="read", actors="owner", enabled=False, expires=T0 + 999,
                          ticket=None))

with tempfile.TemporaryDirectory() as tmp:
    key = Path(tmp) / "key.pem"
    subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", key], check=True,
                   capture_output=True)
    der = subprocess.run(["openssl", "pkey", "-in", key, "-pubout", "-outform", "DER"], check=True,
                         capture_output=True).stdout
    public = base64.b64encode(der).decode()

    def sign(data):
        msg = Path(tmp) / "msg"
        msg.write_text(canonical(data))
        sig = subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", key, "-in", msg],
                             check=True, capture_output=True).stdout
        return base64.b64encode(sig).decode()

    source = dict(kind="gateway", subject="gw-1", public=public)
    ref = capabilities.key("demo", "deploy", "prod")
    c.put("capability", ref, dict(project="demo", operation="deploy", environment="prod", source=source,
                                  nonce="nonce-gw-1"))
    c.put("capability", capabilities.key("demo", "db", "prod"),
          dict(project="demo", operation="db", environment="prod", source=dict(kind="read", ref="secret://db"),
               nonce="nonce-read"))
    # Bound for the delivery receipts.
    c.put("capability", capabilities.key("other", "deploy", "prod"),
          dict(project="other", operation="deploy", environment="prod", source=source, nonce="nonce-gw-2"))
    c.put("fixture", "public", dict(public=public))

    def receipt(name, project="demo", nonce="nonce-gw-1", **k):
        data = dict(purpose="millwright-capability-v1", instance=c.instance, project=project, operation="deploy",
                    environment="prod", subject="gw-1", binding=nonce, sequence=1, observed=T0,
                    expires=T0 + 300, result="succeeded")
        data.update(k)
        c.put("fixture", name, dict(data=data, signature=sign(data)))
        return data

    receipt("r1")
    receipt("r1b", observed=T0 + 1)
    receipt("r2", sequence=2, observed=T0 + 50, expires=T0 + 350, result="denied")
    receipt("r0", sequence=3, observed=T0 - 10, expires=T0 + 290)
    receipt("unavailable", sequence=4, observed=T0 + 60, expires=T0 + 360, result="unavailable")
    forged = receipt("forged", sequence=5, observed=T0 + 60, expires=T0 + 360)
    c.put("fixture", "forged", dict(data=dict(forged, sequence=6), signature=sign(forged)))
    delivery = dict(tracker="tr-1", revision=3, source="a" * 64, event="b" * 64, matches=2, deduplicated=False,
                    filtered=True)
    receipt("delivery", project="other", nonce="nonce-gw-2", delivery=delivery)
    receipt("big", sequence=2**63 - 1, observed=T0 + 60, expires=T0 + 360)
c.unlock()
c.close()
