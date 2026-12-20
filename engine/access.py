"""Revocable inspection grants. Bind immutable attempt identity, service and environment generation."""

from pathlib import Path

import ops
from core import digest, now, require, safe, uid

OPS = {
    "access.grant": "Write private credential for {actor,ticket,attempt,actions,output,expires,environment?}",
    "access.revoke": "Disable diagnostic access {id,expected}",
}
SCOPES = {"logs", "status", "workspace.list", "preview", "evidence", "context", "explain", "history"}


def handle(c, op, a):
    if op == "access.revoke":
        g = c.need("access", a["id"])
        return c.put("access", g["id"], dict(g, enabled=False), a["expected"])
    x = c.need("attempt", a["attempt"])
    t = c.need("ticket", a["ticket"])
    require(
        x["ticket"] == t["id"] and 0 < a["expires"] - now() <= 86400 and set(a["actions"]) <= SCOPES,
        "invalid_scope",
    )
    service = a.get("service", "web")
    require(service == "web", "unsupported")
    meta = dict(
        project=t["project"],
        ticket=t["id"],
        attempt=x["id"],
        generation=x["generation"],
        actor=safe(a["actor"]),
        actions=a["actions"],
        service=service,
        expires=a["expires"],
        enabled=True,
    )
    if "preview" in a["actions"]:
        e = c.need("environment", a["environment"])
        require(
            e["state"] == "ready" and c.need("candidate", e["candidate"])["attempt"] == x["id"],
            "wrong_attempt",
        )
        meta.update(environment=e["id"], env_generation=e["generation"])
    secret = "inspect:" + uid() + uid()
    ops.write(Path(a["output"]), secret + "\n", True)
    return c.put("access", digest(secret), meta, 0)


def evidence(proof):
    """Inspection excludes source archives and cached command records."""
    private = {proof.get("manifest", {}).get("artifact"), *proof.get("private_evidence", [])}
    for section in (proof, *proof.get("intermediate", [])):
        for test in section.get("tests", section.get("checks", [])):
            private.add(test.get("artifact"))
    return [ref for ref in proof.get("evidence", []) if ref not in private]


def authorize(c, token, op, a):
    grant = c.need("access", digest(token))
    require(grant["enabled"] and now() < grant["expires"] and op in grant["actions"], "denied")
    require(
        a.get("ticket") == grant["ticket"]
        and a.get("attempt") == grant["attempt"]
        and a.get("service", "web") == grant["service"],
        "denied",
    )
    slot = c.need("attempt", grant["attempt"])
    w = c.need("worker", slot["worker"])
    require(w["generation"] == grant["generation"] and w["enabled"], "revoked")
    c.actor = "inspector." + grant["actor"]
    c.role = "inspector"
    c.grant = grant
    if op == "preview":
        require(
            a.get("environment") == grant["environment"] and a.get("generation") == grant["env_generation"],
            "wrong_generation",
        )
        a["ttl"] = min(grant["expires"] - now(), a.get("ttl", 120))
    if op == "evidence":
        workspace = c.need("workspace", grant["attempt"])
        proof = c.get("proof", workspace.get("candidate"), {})
        require(a["hash"] in evidence(proof), "denied")
    if op == "context":
        a["role"] = "diagnostic"
    c.event("inspection", grant["id"], dict(op=op, ticket=grant["ticket"], attempt=slot["id"]))


def filter_result(c, op, r):
    grant = c.grant
    if op == "status":
        return {k: r[k] for k in ("id", "title", "state", "updated", "rev", "project")}
    if op == "workspace.list":
        return [
            {k: w[k] for k in ("id", "ticket", "project", "bases", "created")}
            for w in r
            if w["id"] == grant["attempt"]
        ]
    if op == "history":
        return [
            dict(seq=e["seq"], at=e["at"], kind=e["kind"], state=e["data"]["body"].get("state"))
            for e in r
            if e["kind"] == "ticket" and e["data"]["body"].get("attempt") == grant["attempt"]
        ]
    if op == "logs":
        x = r["attempt"]
        p = r["proof"] or {}
        tests = [{k: v for k, v in test.items() if k not in ("argv", "artifact", "comparison")}
                 for test in p.get("tests", [])]
        return dict(
            attempt={k: x[k] for k in ("id", "state", "worker", "started", "generation")},
            verification=dict({k: p.get(k) for k in ("state", "reason", "message")},
                              tests=tests, evidence=evidence(p)),
        )
    return r
