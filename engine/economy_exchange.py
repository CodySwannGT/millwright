"""Signed route recommendations with separate publisher and subscriber qualifications."""

import base64
import json
import re
import subprocess
import tempfile
from pathlib import Path

import economy_trials
from core import canonical, digest, now, require, uid
from delivery_checks import cmd

OPS = {
    "learning.publisher": "Get dedicated public key for route endorsements",
    "learning.pin": "public,enabled,expected — grant or withdraw subscriber trust",
    "learning.approve": "proposal,evaluation,expected — approve independently evaluated generic improvement",
    "learning.export": "proposal,expected — sign a minimal route recommendation",
    "learning.qualify": "envelope,ticket,baseline,candidate,cases — validate and run new local trials",
}


def publisher(c):
    key = c.home / "keys" / "endorsement.pem"
    if not key.exists():
        cmd("openssl", "genpkey", "-algorithm", "ed25519", "-out", str(key))
        key.chmod(0o600)
    return key, cmd("openssl", "pkey", "-in", str(key), "-pubout")[1]


def fingerprint(c, alias):
    p = economy_trials.profile(c, alias)
    return digest({k: p.get(k) for k in ("provider", "image", "argv", "model", "effort")})


def approve(c, a):
    p = c.need("proposal", a["proposal"])
    require(p["state"] == "untrusted" and p["payload"]["topic"] == "routing", "not_route_proposal")
    e = c.need("evaluation", a["evaluation"])
    s = c.need("suite", e["suite"])
    require(
        e["target"] == p["ticket"] == s["ticket"]
        and s["kind"] == "route" and s["batch"] == e["id"] and s["state"] == "finished"
        and s["metric"] == "distance" and e["pairs"] >= 8 and e["result"]["verdict"] == "accepted"
        and e["evaluator"] == economy_trials.fingerprint() and s["until"] > now(),
        "independent_evaluation_required",
    )
    for name, revision in e["profiles"].items():
        require(economy_trials.profile(c, name)["rev"] == revision, "profile_changed")
    # Recheck paired statistics against the protected casebook at approval time.
    import economy_learn

    rows = json.loads(c.read(e["evidence"][0]))
    cases = json.loads(c.read(e["casebook"]))
    require({digest(x["input"]) for x in cases} == {r["case"] for r in rows}
            and economy_learn.paired(c, rows)["verdict"] == "accepted", "invalid_proof")
    binding = {k: fingerprint(c, s[k]) for k in ("baseline", "candidate")}
    require(binding["baseline"] != binding["candidate"], "same_method")
    return c.put("proposal", p["id"], dict(p, state="approved", evaluation=e["id"],
                 approved_by=c.actor, binding=binding, expires=min(s["until"], now()+604800)), a["expected"])


def export(c, a):
    require(c.get("preference", "sharing", {}).get("enabled"), "sharing_denied")
    p = c.need("proposal", a["proposal"])
    require(p["state"] == "approved" and p["expires"] > now(), "approval_required")
    e = c.need("evaluation", p["evaluation"])
    s = c.need("suite", e["suite"])
    require(s["batch"] == e["id"] and e["evaluator"] == economy_trials.fingerprint()
            and all(fingerprint(c, s[k]) == v for k, v in p["binding"].items()),
            "stale_evaluation")
    for h in e["evidence"]:
        c.read(h)
    key, public = publisher(c)
    require(digest(public) != p.get("contributor"), "independent_publisher_required")
    data = dict(schema=1, purpose="route-distance", issued=now(), expires=p["expires"], **p["binding"])
    with tempfile.NamedTemporaryFile() as tmp:
        tmp.write(canonical(data).encode())
        tmp.flush()
        raw = subprocess.check_output(
            ["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", key, "-in", tmp.name], timeout=10
        )
    envelope = dict(data=data, signature=base64.b64encode(raw).decode(), signer=digest(public))
    reference = c.blob(canonical(envelope).encode())
    c.put("proposal", p["id"], dict(p, state="signed", envelope=reference), a["expected"])
    return envelope


def verify(c, envelope):
    require(set(envelope) == {"data","signer","signature"}, "invalid_envelope")
    pin = c.get("publisher", envelope["signer"])
    require(pin and pin["enabled"], "untrusted_publisher")
    data = envelope["data"]
    require(set(data) == {"schema","purpose","issued","expires","baseline","candidate"}
            and data["schema"] == 1 and data["purpose"] == "route-distance"
            and data["issued"] <= now() < data["expires"] <= data["issued"]+604800,
            "invalid_endorsement")
    with tempfile.TemporaryDirectory() as tmp:
        pub, message, sig = [Path(tmp) / name for name in ("key","message","signature")]
        pub.write_text(pin["public"])
        message.write_text(canonical(data))
        sig.write_bytes(base64.b64decode(envelope["signature"], validate=True))
        rc, _ = cmd("openssl","pkeyutl","-verify","-pubin","-rawin","-inkey",str(pub),
                    "-sigfile",str(sig),"-in",str(message),check=False)
        require(rc == 0, "bad_signature")
    return pin


def qualify(c, a):
    import economy

    require(set(a) == {"ticket","envelope","baseline","candidate","cases"}, "protected_evaluation")
    envelope = a["envelope"]
    pin = verify(c, envelope)
    data = envelope["data"]
    ticket = c.need("ticket", a["ticket"])
    key = digest([economy._class(ticket),ticket.get("role","implementation")])
    token = digest([envelope, key])
    if prior := c.get("qualification", token):
        return prior
    for k in ("baseline","candidate"):
        require(a[k] in economy._options(ticket) and fingerprint(c, a[k]) == data[k], "incompatible_profile")
    current = c.get("choice",key,{})
    require(data["issued"] > current.get("endorsed",-1), "older_recommendation")
    s = economy_trials.register(c, dict(id=uid(), ticket=ticket["id"], baseline=a["baseline"],
        candidate=a["candidate"], cases=a["cases"], kind="route", metric="distance", until=data["expires"]))
    c.put("qualification",token,dict(state="running",suite=s["id"],ticket=ticket["id"]))
    result = economy_trials.run(c,s,judge_only=True)
    winner = result["result"]["verdict"] == "accepted"
    fresh = (c.need("publisher",pin["id"])["rev"] == pin["rev"] and now()<data["expires"]
             and c.get("choice",key,{}).get("rev") == current.get("rev"))
    state = "superseded" if not fresh else "accepted" if winner else result["result"]["verdict"]
    if state == "accepted":
        c.put("choice", key, dict(profile=a["candidate"], revision=s["profiles"][a["candidate"]],
            until=data["expires"], publisher=pin["id"], trust=pin["rev"], endorsed=data["issued"],
            evaluation=result["id"], result=result["result"], project=ticket["project"],
            comparable=economy._class(ticket), baseline=a["baseline"], pins=s["profiles"], stage="pilot"))
    return c.put("qualification",token,dict(state=state,ticket=ticket["id"],suite=s["id"],
                 evaluation=result["id"],signer=pin["id"],choice=key,evidence=result["evidence"]))


def handle(c, op, a):
    require(c.role == "owner", "protected_evaluation")
    if op == "learning.publisher":
        return dict(public=publisher(c)[1])
    if op == "learning.pin":
        public = a["public"]
        require(re.fullmatch("-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEA[A-Za-z0-9+/=]{44}\n-----END PUBLIC KEY-----\n",
                             public), "invalid_public")
        require(not c.get("contributor", digest(public)),"contributor_key")
        return c.put("publisher",digest(public),dict(public=public,enabled=a["enabled"] is True),a["expected"])
    if op == "learning.approve":
        return approve(c,a)
    if op == "learning.export":
        return export(c,a)
    return qualify(c,a)
