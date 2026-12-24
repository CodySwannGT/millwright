"""Separate age of a retired commissioning fixture from operational cache health."""


def historical(c, alerts):
    """Return only stale-cache notices proven to belong to retired, settled work."""
    eligible = [a for a in alerts if len(a) == 3 and a[0] == "stale_cache" and a[1] in ("index", "proof")]
    if not eligible:
        return []
    from readiness import workloads

    retired = {p["id"] for p in c.all("project")} - {p["id"] for p in workloads(c)}
    if not retired:
        return []
    workers = c.all("worker")
    used = set()
    retained = set()
    for w in workers:
        if "probe" in w:
            if not isinstance(w["probe"], str):
                return []
            used.add(w["probe"])
        proofs = w.get("proofs", [])
        if not isinstance(proofs, list) or any(
            not isinstance(x, dict) or not isinstance(x.get("candidate"), str) for x in proofs
        ):
            return []
        retained.update(x["candidate"] for x in proofs)
    for cid in retained:
        ref = c.get("candidate", cid, {}).get("ticket")
        if not isinstance(ref, str) or not c.get("ticket", ref):
            return []
        used.add(ref)
    # workloads already verified single-ticket provenance and ruled out mixed use.
    tickets = {}
    for t in c.all("ticket"):
        if t["project"] in retired and t["id"] not in used:
            d = c.get("decision", t["project"], {})
            q = c.get("question", d["source"], {})
            if not (q.get("state") == "answered" and q.get("project") == q.get("rule") == t["project"]
                    and q.get("scope") == "disposable" and d.get("withdrawn") is False
                    and d.get("answer") == {"isolated": True} and d["answer"]["isolated"] is True):
                continue
            account = c.get("reservation", t["last_attempt"], {})
            if account.get("ticket") == t["id"] and account.get("status") == "settled":
                tickets[t["project"]] = t

    def matches(row):
        _, kind, key = row
        if kind == "index":
            return key in tickets
        proof = c.get("proof", key, {})
        if not isinstance(proof.get("evidence"), list) or not proof["evidence"]:
            return False
        ticket = tickets.get(proof.get("project"))
        if not ticket or key in retained or proof.get("state") not in ("failed", "passed", "interrupted", "unavailable"):
            return False
        if proof.get("passed") is not (proof["state"] == "passed") or not isinstance(proof.get("run"), str):
            return False
        cand = c.get("candidate", key, {})
        if not (proof.get("candidate") == key and proof.get("ticket") == cand.get("ticket") == ticket["id"]
                and cand.get("project") == ticket["project"] and cand.get("attempt") == ticket["last_attempt"]):
            return False
        verdict = c.get("verification", proof["run"], {})
        def fields(data):
            import json
            return json.dumps({k: v for k, v in data.items() if k not in ("id", "rev", "updated")}, sort_keys=True)

        return fields(verdict) == fields(proof)

    return [row for row in eligible if matches(row)]
