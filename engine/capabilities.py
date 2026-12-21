"""Resolve an operation to scoped evidence. A binding is never an execution grant."""

import base64
import re
import subprocess
import tempfile
from pathlib import Path

from core import Error, canonical, digest, now, require, safe, uid
from readiness_operations import result

OPS = {
    "capability.inventory": "Review operation coverage and possible sources {project}",
    "capability.bind": "Choose evidence {project,id,environment,source,expected?}. Use kind none to disconnect",
    "capability.observe": "Verify an external gateway's signed operation receipt {data,signature}",
}


def key(project, operation, environment):
    return digest([safe(project), safe(operation), safe(environment)])


def decode(value, length):
    require(isinstance(value, str) and len(value) <= 128, "invalid_encoding")
    try:
        raw = base64.b64decode(value, validate=True)
    except ValueError:
        raise Error("invalid_encoding") from None
    require(len(raw) == length, "invalid_encoding")
    return raw


def validate(source):
    require(isinstance(source, dict), "invalid_source")
    kind = source.get("kind")
    if kind == "gateway":
        require(set(source) == {"kind", "subject", "public"}, "invalid_source")
        safe(source["subject"])
        # RFC 8410 Ed25519 SubjectPublicKeyInfo. Never accept private key material.
        require(decode(source["public"], 44)[:12] == bytes.fromhex("302a300506032b6570032100"), "invalid_key")
    elif kind == "read":
        require(set(source) == {"kind", "ref"} and isinstance(source["ref"], str)
                and re.fullmatch(r"(secret://)?[a-zA-Z0-9_./:-]{1,200}", source["ref"]), "invalid_source")
    elif kind in ("check", "integration"):
        safe(source.get("id"))
        if kind == "integration":
            safe(source.get("action"))
        require(set(source) == ({"kind", "id", "action"} if kind == "integration" else {"kind", "id"}),
                "invalid_source")
    else:
        require(source == {"kind": "none"}, "invalid_source")


def describe(c, binding):
    src = binding["source"]
    item = dict(id=binding["operation"], environment=binding["environment"], rev=binding["rev"], via=src["kind"])
    if src["kind"] == "gateway":
        item["scope"] = dict(purpose="millwright-capability-v1", instance=c.instance,
                             project=binding["project"], operation=item["id"], environment=item["environment"],
                             subject=src["subject"], binding=binding["nonce"])
    if src["kind"] in ("check", "integration"):
        item["source"] = src
    return item


def observe(c, a):
    data = a.get("data")
    require(set(a) == {"data", "signature"} and isinstance(data, dict), "invalid_receipt")
    ref = key(data.get("project"), data.get("operation"), data.get("environment"))
    binding = c.need("capability", ref)
    scope = describe(c, binding).get("scope")
    if "delivery" in data:
        w = data["delivery"]
        require(isinstance(w, dict) and set(w) == {"tracker", "revision", "source", "event",
                                                   "matches", "deduplicated", "filtered"}
                and safe(w["tracker"]) and type(w["revision"]) is int and w["revision"] > 0
                and all(isinstance(w[k], str) and re.fullmatch("[a-f0-9]{64}", w[k]) for k in ("source", "event"))
                and type(w["matches"]) is int and w["matches"] >= 0
                and type(w["deduplicated"]) is type(w["filtered"]) is bool, "invalid_delivery")
    require(scope and set(data) - {"delivery"} == set(scope) | {"sequence", "observed", "expires", "result"}
            and all(data[k] == v for k, v in scope.items()), "wrong_scope")
    require(data["result"] in ("succeeded", "denied", "unavailable")
            and all(type(data[k]) is int for k in ("observed", "expires", "sequence"))
            and 0 < data["sequence"] < 2**63, "invalid_receipt")
    require(data["observed"] <= now() < data["expires"] <= data["observed"] + 300, "stale_receipt")
    signature = decode(a["signature"], 64)
    with tempfile.TemporaryDirectory() as tmp:
        pub, msg, sig = [Path(tmp) / name for name in ("public.der", "message", "signature")]
        pub.write_bytes(decode(binding["source"]["public"], 44))
        msg.write_text(canonical(data))
        sig.write_bytes(signature)
        try:
            proc = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-keyform", "DER", "-rawin",
                                   "-inkey", pub, "-in", msg, "-sigfile", sig], capture_output=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            raise Error("verifier_unavailable") from None
        require(proc.returncode == 0, "bad_signature")
    old = c.get("capability_receipt", ref)
    if old and old["data"]["binding"] == data["binding"]:
        if old["data"] == data:
            return old
        require(data["sequence"] > old["data"]["sequence"] and data["observed"] >= old["data"]["observed"],
                "stale_receipt")
    return c.put("capability_receipt", ref, dict(project=data["project"], data=data, signature=a["signature"]))


def gateway(c, binding):
    data = c.get("capability_receipt", binding["id"], {}).get("data", {})
    if data.get("binding") != binding["nonce"]:
        return result("unknown", "gateway_unobserved", "agent",
                      "Obtain a signed result for this operation from the approved gateway.")
    info = {k: data[k] for k in ("observed", "expires", "sequence")}
    if not data["observed"] <= now() < data["expires"]:
        return result("partial", "gateway_stale", "agent", "Refresh the scoped gateway evidence.", **info)
    if data["result"] == "denied":
        return result("blocked", "gateway_denied", "human",
                      "Review the intended access boundary or revise the mission.", **info)
    if data["result"] == "unavailable":
        return result("blocked", "gateway_unavailable", "agent",
                      "Investigate gateway availability and recover a fresh observation.", **info)
    return result("ready", "gateway_observed", "none", "Monitor the next authorized observation.", **info)


def assess(c, p, need):
    binding = c.get("capability", key(p["id"], need["id"], need["environment"]))
    src = binding["source"] if binding else {"kind": "none"}
    kind = src["kind"]
    if kind == "gateway":
        row = gateway(c, binding)
    elif kind == "read":
        from readiness_operations import broker_read
        row = broker_read(c, p, src["ref"])
    elif kind == "integration":
        from readiness_operations import integration
        row, = integration(c, p, src["id"], src["action"])
    elif kind == "check":
        from readiness import assess as check
        row, = check(c, p, src, None)
    else:
        row = result("unknown", "capability_unbound", "agent",
                     "Find existing evidence for the operation. Bind only a reviewed source within authority.")
    if need.get("expect") == "restricted":
        if row["state"] == "ready":
            row = result("blocked", "restriction_conflict", "human",
                         "Successful access contradicts the declared restriction. Review the boundary.",
                         observed_reason=row["reason"])
            if kind == "integration":
                row["evidence"]["route"] = src["id"]
        else:
            row = result("restricted", "restriction_observed" if row["reason"] == "gateway_denied"
                         else "restriction_declared", "none", "Keep this restriction. Never request broader access.",
                         observed_reason=row["reason"])
    return dict(row, via=kind)


def handle(c, op, a):
    require(c.role == "owner", "denied")
    if op == "capability.observe":
        return observe(c, a)
    p = c.need("project", safe(a.get("project")))
    if op == "capability.inventory":
        import readiness_inventory
        require(set(a) == {"project"}, "invalid_arguments")
        project = p["id"]
        bindings = [describe(c, b) for b in c.all("capability") if b["project"] == project]
        routes = [dict(id=r["id"], actions=r["actions"], enabled=r["enabled"])
                  for r in c.all("route") if r["project"] == project]
        modes = {(b["id"], b["environment"]): b["via"] for b in bindings}
        uses = [dict(id=n["id"], environment=n["environment"], mission=m["name"],
                     via=modes.get((n["id"], n["environment"]), "none"), expect=n.get("expect", "required"))
                for m in c.all("mission") if m["active"] and m["project"] == project
                for n in m["needs"] if n["kind"] in ("capability", "path")]
        reads = [g for g in c.all("grant") if g["project"] == project and g["action"] == "read"
                 and "owner" in g["actors"] and g.get("ticket") is None]
        checks = [x["id"] for k in ("checks", "remote_checks") for x in (p["policy"].get(k) or [])
                  if isinstance(x, dict) and isinstance(x.get("id"), str)]
        return dict(project=project, bindings=bindings, routes=routes, uses=uses, checks=checks,
                    reads=dict(configured=len(reads), enabled=sum(g["enabled"] and g["expires"] > now() for g in reads)),
                    sources=readiness_inventory.discovery(c, p))
    require(set(a) <= {"project", "id", "environment", "source", "expected"}
            and type(a.get("expected", 0)) is int, "invalid_arguments")
    ref = key(p["id"], a.get("id"), a.get("environment"))
    validate(a.get("source"))
    binding = c.put("capability", ref, dict(project=p["id"], operation=a["id"], environment=a["environment"],
                                            source=a["source"], nonce=uid()), a.get("expected", 0))
    return describe(c, binding)
