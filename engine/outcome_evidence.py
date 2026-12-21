"""Project-scoped external observations. No imported ticket, grant or promotion authority."""

import json
import re
from collections import Counter

from core import digest, now, require, safe

METRICS = {
    "release.verified": ("fraction", "Independent releases with matching verification and readback, net of reversals"),
    "release.recovered": ("fraction", "Independent releases needing unplanned recovery, including reversals"),
    "release.human_assisted": ("fraction", "Independent releases with confirmed human help, unknown excluded"),
    "decision.caught": ("fraction", "Defective cases blocked by the decision method"),
    "decision.unsafe": ("fraction", "Defective cases allowed by the decision method"),
    "decision.wrong_hold": ("fraction", "Valid cases blocked by the decision method"),
    "decision.deferred": ("fraction", "Cases referred for investigation by the decision method"),
}
KINDS = {"delivery": "observed_delivery", "decision": "observed_decision"}


def fingerprint(value):
    return isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value)


def delivery(row):
    require(set(row) == {"work", "release", "verify", "readback", "recovery", "actor", "human", "cause", "state"}
            and fingerprint(row["work"]) and safe(row["release"])
            and row["state"] in ("delivered", "reversed"), "invalid_delivery")
    v, r = row["verify"], row["readback"]
    for receipt in (v, r):
        require(isinstance(receipt, dict) and set(receipt) == {"tree", "artifact", "proof"}
                and isinstance(receipt["tree"], str) and re.fullmatch("[a-f0-9]{40}([a-f0-9]{24})?", receipt["tree"])
                and fingerprint(receipt["artifact"]) and fingerprint(receipt["proof"]), "invalid_delivery")
    require(v["tree"] == r["tree"] and v["artifact"] == r["artifact"] and v["proof"] != r["proof"],
            "unmatched_delivery")
    recovered, actor, cause = row["recovery"], row["actor"], row["cause"]
    require(type(row["human"]) in (bool, type(None)) and type(recovered) in (bool, type(None)), "invalid_assistance")
    require(row["state"] != "reversed" or recovered is True, "reversal_requires_recovery")
    if recovered:
        require(actor in ("agent", "human", "unknown") and safe(cause)
                and (actor != "human" or row["human"] is True), "invalid_assistance")
    else:
        require(actor is None and cause is None, "invalid_assistance")
    return row["work"]


def decision(row):
    require(set(row) == {"study", "design", "case", "truth", "baseline", "candidate"}
            and safe(row["study"]) and fingerprint(row["case"])
            and row["design"] in ("agent", "control") and row["truth"] in ("defective", "valid")
            and all(row[k] in ("allow", "block", "investigate") for k in ("baseline", "candidate")),
            "invalid_decision")
    return [row["study"], row["case"]]


def parse(item, stamp):
    require(isinstance(item, dict), "invalid_evidence")
    data = item.copy()
    kind, at, proof = (data.pop(k, None) for k in ("kind", "at", "proof"))
    prior = data.pop("supersedes", None)
    require(kind in ("delivery", "decision") and type(at) is int and 0 < at <= stamp
            and fingerprint(proof) and (prior is None or fingerprint(prior)), "invalid_evidence")
    identity = delivery(data) if kind == "delivery" else decision(data)
    return kind, at, proof, prior, identity, data


def ingest(c, page, reference):
    """The exchange has checked the signer, scope, recipient and page sequence."""
    project, peer = page["project"], page["producer"]
    require(len(page["events"]) <= 100, "evidence_page_size")
    accepted = 0
    for item in page["events"]:
        kind, at, proof, prior, identity, data = parse(item, page["at"])
        key = digest([project, identity])
        record = KINDS[kind]
        old = c.get(record, key)
        if kind == "delivery" and not old:
            claimed = c.db.execute(
                """SELECT 1 FROM records WHERE kind=? AND json_extract(data,'$.project')=?
                   AND json_extract(data,'$.release')=? LIMIT 1""", (record, project, data["release"])
            ).fetchone()
            require(not claimed, "duplicate_release")
        body = dict(data, project=project, producer=peer, proof=proof, at=at)
        if old and all(old[k] == v for k, v in body.items()):
            continue
        require(not old and prior is None or old and old["producer"] == peer and old["at"] == at
                and prior == old["proof"] != proof, "evidence_conflict")
        if old and kind == "delivery":
            require(old["state"] != "reversed" and all(old[k] == data[k] for k in ("release", "verify", "readback")),
                    "delivery_changed")
        if old and kind == "decision":
            require(old["design"] == data["design"] and old["truth"] == data["truth"], "changed_cohort")
        c.put(record, key, dict(body, envelope=reference))
        accepted += 1
    return dict(accepted=accepted, duplicates=len(page["events"]) - accepted, expired=0, complete=page["complete"])


def facts(event):
    item = event.body
    tags = dict(proof=item["proof"], provider=item["producer"])
    if event.kind == KINDS["delivery"]:
        tags.update(release=item["release"], tree=item["verify"]["tree"], actor=item["actor"], cause=item["cause"])
        for key, flag in (("verified", item["state"] == "delivered"), ("recovered", item["recovery"]),
                          ("human_assisted", item["human"])):
            yield event.fact("release." + key, None if flag is None else int(flag), at=item["at"], **tags)
    else:
        cohort = digest([item[k] for k in ("design", "truth", "baseline", "candidate")])
        tags.update(trial=item["study"], method=item["design"], case=item["case"], cohort=cohort)
        for arm in ("baseline", "candidate"):
            values = grades(item, arm)
            # Exchange identity even outside the denominator. Otherwise opposite
            # labels on two hosts can appear to be two clean, disjoint samples.
            for metric in ("deferred", "caught", "unsafe", "wrong_hold"):
                amount = int(values[metric]) if metric in values else None
                state = "outside_cohort" if amount is None else None
                yield event.fact("decision." + metric, amount, at=item["at"], key=[event.id, arm],
                                 role=arm, state=state, **tags)


def release_conflicts(db, project, metric, origins, unique):
    """A release can correspond to only one work identity, even across time slices."""
    # Local release labels are hashed on export. Incoming labels are already opaque.
    aliases = {}
    conflicts = set()
    rows = db.execute(
        """SELECT ref,origin,json_extract(tags,'$.release') AS label FROM facts
           WHERE project=? AND metric=? AND origin IN (SELECT value FROM json_each(?)) LIMIT 10001""",
        (project, metric, json.dumps(origins)),
    )
    for i, row in enumerate(rows):
        if i == 10000:
            return set(unique), True
        label, ref = row["label"], row["ref"]
        if not label:
            conflicts.add(ref)
            continue
        alias = label if row["origin"] else digest([project, "release", label])
        other = aliases.setdefault(alias, ref)
        if ref != other:
            conflicts.update((ref, other))
    return conflicts.intersection(unique), False


def grades(row, arm):
    action = row[arm]
    flags = dict(deferred=action == "investigate")
    if row["truth"] == "defective":
        flags.update(caught=action == "block", unsafe=action == "allow")
    else:
        flags.update(wrong_hold=action == "block")
    return flags


def summary(c, project, since=0, native=None):
    """Bound each family separately. Revoked producers cannot establish present readiness."""
    pins = {p["peer"]: p for p in c.all("metric_peer")
            if p["source"] == "evidence" and p["project"] == project and p["enabled"]}
    current = {k for k, p in pins.items() if p.get("complete") and p["observed"] + p["freshness"] >= now()}
    truncated = []

    def observed(kind):
        if not pins:
            return []
        data = c.db.execute("""SELECT data FROM records WHERE kind=? AND json_extract(data,'$.project')=?
                AND json_extract(data,'$.producer') IN (SELECT value FROM json_each(?))
                AND json_extract(data,'$.at')>=? ORDER BY json_extract(data,'$.at') DESC, rowid DESC LIMIT 501""",
                (KINDS[kind], project, json.dumps(list(pins)), since)).fetchall()
        if len(data) > 500:
            truncated.append(kind)
        return [json.loads(x[0]) for x in data[:500]]

    rows = observed("delivery")
    delivered = [r for r in rows if r["state"] == "delivered"]
    known = [r for r in rows if r["recovery"] is not None]
    recovered = [r for r in known if r["recovery"]]
    human = [r for r in rows if r["human"] is not None]
    if native is None:
        native = (t["id"] for t in c.all("ticket") if t["project"] == project) if delivered else ()
    local = {digest([project, ticket]) for ticket in native}
    distinct = [r for r in delivered if r["producer"] in current and r["work"] not in local]
    releases = dict(additional_verified=len(distinct), observed=len(rows), verified=len(delivered),
                    reversed=len(rows) - len(delivered),
                    current_verified=sum(r["producer"] in current for r in delivered),
                    recovered=len(recovered), recovery_unknown=len(rows) - len(known),
                    recovery_fraction=len(recovered) / len(known) if known else None,
                    actors=dict(Counter(r["actor"] for r in recovered)),
                    causes=dict(Counter(r["cause"] for r in recovered).most_common(10)),
                    human_assisted=sum(r["human"] for r in human) if human else None,
                    human_unknown=len(rows) - len(human))
    studies = {}
    for item in observed("decision"):
        key = item["producer"], item["study"], item["design"]
        if key not in studies:
            studies[key] = dict(producer=key[0], study=key[1], design=key[2], defective=0, valid=0,
                                baseline=Counter(), candidate=Counter())
        trial = studies[key]
        trial[item["truth"]] += 1
        trial["current"] = item["producer"] in current
        for arm in ("baseline", "candidate"):
            trial[arm].update(grades(item, arm))
            trial[arm]["deferred_" + item["truth"]] += item[arm] == "investigate"
            if item["truth"] == "valid":
                trial[arm]["allowed_valid"] += item[arm] == "allow"
    return dict(deliveries=releases, studies=list(studies.values())[:20], omitted_studies=max(0, len(studies) - 20),
                truncated=truncated, incomplete_sources=len(pins) - len(current))
