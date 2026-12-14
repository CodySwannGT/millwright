"""Matched observational diagnostics and probation for protected routing wins.

A row represents one opportunity, assigned to the first route. Later recovery
attempts are costs of that decision even when performed by another provider.
Observational history can reject a policy. It cannot confer routing authority.
"""
from collections import defaultdict
from statistics import mean
import math

from core import digest, now, require


def episodes(reservations, tickets, corrections, incidents):
    grouped = defaultdict(list)
    for r in reservations:
        grouped[r["ticket"]].append(r)
    for tid, group in grouped.items():
        # Settlement can reorder storage rows. Prefer the monotonic ticket revision.
        group.sort(key=lambda x: (x["ticket_revision"], x["at"]))
        first = group[0]
        t = tickets[tid]
        adverse = tid in corrections or tid in incidents
        complete = t["state"] == "completed" and not adverse
        pending = not adverse and t["state"] not in ("completed", "cancelled", "rejected", "suspended")
        known = all(r.get("coverage") == "reported" and not r.get("unpriced") for r in group)
        yield dict(
            ticket=tid, profile=first["profile"], revision=first["profile_revision"],
            comparable=first["comparable"], stratum=first.get("stratum"), attempts=len(group),
            sequence=[x["profile"] for x in group],
            first_cost=first.get("equivalent", 0), cost=sum(x.get("equivalent", 0) for x in group),
            seconds=sum(x["debit"]["seconds"] for x in group),
            cash=sum(x["debit"]["cash"] for x in group),
            quota=sum(x["debit"]["quota"] for x in group),
            tokens=sum(sum(x.get("usage", {}).values()) for x in group),
            accepted=complete, pending=pending, known=known, corrected=adverse,
            choice=first.get("choice_evaluation"),
            inherited=any(r["profile"] != first["profile"] for r in group[1:]),
        )


def history(c, project):
    tickets = {t["id"]: t for t in c.all("ticket") if t["project"] == project}
    return list(episodes(
        [r for r in c.all("reservation") if r["project"] == project], tickets,
        {r["id"] for r in c.all("correction")},
        {r.get("ticket") for r in c.all("incident")},
    ))


def compare(rows, left, right):
    """Estimate costs under the same mix of observed pre-assignment strata.

    Restrict to common support. Equalize the populations with overlap weights.
    Do not impute incomplete usage or a final outcome for open work.
    """
    require(left != right, "same_method")
    arms = (left, right)
    strata = defaultdict(lambda: {left: [], right: []})
    totals = {}
    for name in arms:
        sample = [x for x in rows if x["profile"] == name]
        for r in sample:
            if r["stratum"]:
                strata[r["stratum"]][name].append(r)
        accepted = sum(r["accepted"] for r in sample)
        known = sum(r["known"] for r in sample)
        totals[name] = dict(
            tickets=len(sample), accepted=accepted, unknown=len(sample)-known,
            corrected=sum(r["corrected"] for r in sample),
            pending=sum(r["pending"] for r in sample),
            retries=sum(r["attempts"]-1 for r in sample),
            inherited=sum(r["inherited"] for r in sample),
            measured_first=sum(r["first_cost"] for r in sample),
            measured_total=sum(r["cost"] for r in sample),
        )
    overlap = {k: s for k, s in strata.items() if all(s.values())}
    weights = {k: min(map(len, s.values())) for k,s in overlap.items()}
    support = sum(weights.values())
    evidence = []
    for name in arms:
        result = totals[name]
        matched = [x for s in overlap.values() for x in s[name]]
        result["unmatched"] = result["tickets"] - len(matched)
        result["matched"] = len(matched)
        if not support:
            continue
        def average(field):
            return sum(weights[k] * mean(row[field] for row in s[name]) for k,s in overlap.items()) / support
        pending = average("pending")
        rate = average("accepted")
        evidence.extend(r["ticket"] for r in matched)
        result.update(
            observed_acceptance=rate, unresolved_fraction=pending, unknown_fraction=1-average("known"),
            seconds=average("seconds"), cash_committed=average("cash"), quota=average("quota"),
            measured_first_per_task=average("first_cost"), measured_per_task=average("cost"),
            cost_per_acceptance=None, cost_interval=None,
        )
        if rate and not pending and all(r["known"] for r in matched):
            ratio = average("cost") / rate
            result["cost_per_acceptance"] = ratio
            # Delta-method standard error of the ratio, clustered by ticket.
            if all(len(s[name]) > 1 for s in overlap.values()):
                variance = 0
                for key, s in overlap.items():
                    residual = [r["cost"] - ratio*r["accepted"] for r in s[name]]
                    n = len(residual)
                    center = mean(residual)
                    variance += (weights[key]/support)**2 * sum((x-center)**2 for x in residual)/(n*(n-1))
                margin = 2 * math.sqrt(variance) / rate
                result["cost_interval"] = [max(0, ratio-margin), ratio+margin]
    decision = "no_overlap" if not overlap else "uncertain"
    baseline, candidate = [totals[arm].get("cost_interval") for arm in arms]
    if baseline and candidate:
        if candidate[0] > baseline[1]:
            decision = "cost_regression"
        elif candidate[1] < baseline[0]:
            decision = "paired_trial_required"
    return dict(arms=totals, matched_per_arm=support, strata=len(strata), overlap=len(overlap),
                status=decision, evidence=sorted(evidence), unit="USD API equivalent at frozen rates")


def report(c, project, baseline, candidate, comparable=None):
    c.need("project", project)
    revisions = {name: c.need("profile", name)["rev"] for name in (baseline, candidate)}
    rows = [r for r in history(c, project) if revisions.get(r["profile"]) == r["revision"]
            and (not comparable or r["comparable"] == comparable)]
    return compare(rows, baseline, candidate)


def monitor(c, choice):
    """Limit a newly selected route to one independently observed pilot."""
    if not choice.get("baseline") or not choice.get("profile"):
        return choice
    baseline, profile = choice["baseline"], choice["profile"]
    rows = [r for r in history(c, choice["project"]) if r["comparable"] == choice["comparable"]]
    selected = [r for r in rows if r["choice"] == choice["evaluation"]]
    revisions = {name: c.need("profile", name)["rev"] for name in (baseline, profile)}
    matched = compare([r for r in rows if revisions.get(r["profile"]) == r["revision"]], baseline, profile)
    import economy_trials
    evaluation = c.get("evaluation", choice["evaluation"], {})
    reason = None
    if evaluation.get("evaluator") != economy_trials.fingerprint():
        reason = "changed_evaluator"
    elif revisions != choice["pins"]:
        reason = "changed_profile"
    elif any(r["corrected"] for r in selected):
        reason = "delayed_defect"
    elif any(not r["pending"] and not r["accepted"] for r in selected):
        reason = "failed_delivery"
    elif matched["status"] == "cost_regression":
        reason = "cost_regression"
    elif now() >= choice["until"]:
        reason = "expired"
    if reason:
        stage = "reverted"
    elif selected and all(r["accepted"] and r["known"] for r in selected):
        stage = "adopted"
    elif selected:
        stage = "observing"
    else:
        stage = "pilot"
    changes = dict(stage=stage, reason=reason, profile=None if reason else profile,
                   comparison=matched, watched=[r["ticket"] for r in selected])
    if any(choice.get(k) != v for k,v in changes.items()):
        return c.put("choice", choice["id"], dict(choice, **changes), choice["rev"])
    return choice
