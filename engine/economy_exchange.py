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
from operations import ECONOMY_EXCHANGE as OPS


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
        raw = base64.b64decode(envelope["signature"], validate=True)
        # Use the publisher's canonical wire representation for replay identity.
        require(base64.b64encode(raw).decode() == envelope["signature"], "invalid_envelope")
        sig.write_bytes(raw)
        rc, _ = cmd("openssl","pkeyutl","-verify","-pubin","-rawin","-inkey",str(pub),
                    "-sigfile",str(sig),"-in",str(message),check=False)
        require(rc == 0, "bad_signature")
    return pin


def reconcile(c, record):
    """Fence a lost caller with the same deadline as its protected comparison."""
    if record["state"] != "running":
        return record
    suite = c.get("suite", record["suite"])
    if not suite or suite["state"] not in ("running", "interrupted"):
        return c.put("qualification", record["id"],
                     dict(record, state="unavailable", reason="missing_trial", retry_remaining=0),
                     record["rev"])
    suite = economy_trials.reconcile_lease(c, suite)
    if suite["state"] == "interrupted":
        return c.put("qualification", record["id"],
                     dict(record, state="interrupted", reason="trial_lease_expired",
                          batch=suite["batch"], retry_remaining=0 if record.get("retry_suite") else 1),
                     record["rev"])
    return record


def qualify(c, a):
    import economy

    require(set(a) - {"retry_suite"} == {"ticket","envelope","baseline","candidate","cases"},
            "protected_evaluation")
    retry = a.get("retry_suite")
    require("retry_suite" not in a or isinstance(retry, str) and retry, "invalid_retry")
    envelope = a["envelope"]
    pin = verify(c, envelope)
    data = envelope["data"]
    ticket = c.need("ticket", a["ticket"])
    key = digest([economy._class(ticket),ticket.get("role","implementation")])
    token = digest([envelope, key])
    recommendation = digest(envelope)
    prior = c.get("qualification", token)
    if prior:
        prior = reconcile(c, prior)
        if retry is None or retry == prior.get("retry_suite"):
            return prior
        require(prior["state"] == "interrupted" and retry == prior["suite"], "stale_retry")
        require(not prior.get("retry_suite"), "retry_exhausted")
        old = c.need("suite", retry)
        require(old.get("batch") == prior["batch"], "changed_retry")
        # Legacy running records did not store the publisher revision. Never
        # resurrect one across a trust change or let a retry select a new book.
        require(prior.get("trust", 1) == pin["rev"], "publisher_changed")
        require(ticket["id"] == prior["ticket"] and old["casebook"] == digest(a["cases"])
                and all(a[k] == old[k] for k in ("baseline", "candidate")), "changed_retry")
    else:
        require(retry is None, "stale_retry")
        require(not any(q["ticket"] == ticket["id"] and q.get("recommendation") == recommendation
                        for q in c.all("qualification")), "changed_work_class")
    for k in ("baseline","candidate"):
        require(a[k] in economy._options(ticket) and fingerprint(c, a[k]) == data[k], "incompatible_profile")
    current = c.get("choice",key,{})
    require(data["issued"] > current.get("endorsed",-1), "older_recommendation")
    s = economy_trials.register(c, dict(id=uid(), ticket=ticket["id"], baseline=a["baseline"],
        candidate=a["candidate"], cases=a["cases"], kind="route", metric="distance", until=data["expires"]))
    running = c.put("qualification", token, dict(state="running", suite=s["id"], ticket=ticket["id"],
                    recommendation=recommendation, trust=pin["rev"], retry_suite=retry), prior["rev"] if prior else 0)

    def check_trust():
        require(c.need("publisher", pin["id"])["rev"] == pin["rev"], "publisher_changed")

    result = economy_trials.run(c, s, judge_only=True, before_launch=check_trust)
    # The evaluator releases the write lock around each child process.
    # A late caller may no longer own this qualification or its route.
    latest = c.need("qualification", token)
    if latest["rev"] != running["rev"]:
        return latest
    if c.need("suite", s["id"])["state"] == "interrupted":
        return reconcile(c, latest)
    winner = result["result"]["verdict"] == "accepted"
    fresh = (c.need("publisher",pin["id"])["rev"] == pin["rev"] and now()<data["expires"]
             and c.get("choice",key,{}).get("rev") == current.get("rev"))
    state = "superseded" if not fresh else "accepted" if winner else result["result"]["verdict"]
    if state == "accepted":
        c.put("choice", key, dict(profile=a["candidate"], revision=s["profiles"][a["candidate"]],
            until=data["expires"], publisher=pin["id"], trust=pin["rev"], endorsed=data["issued"],
            evaluation=result["id"], result=result["result"], project=ticket["project"],
            comparable=economy._class(ticket), baseline=a["baseline"], pins=s["profiles"], stage="pilot"))
    return c.put("qualification", token, dict(running, state=state, evaluation=result["id"],
                 signer=pin["id"], choice=key, evidence=result["evidence"]), running["rev"])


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
