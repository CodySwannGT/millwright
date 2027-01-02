"""Matched observational diagnostics and probation for protected routing wins.

A row represents one opportunity, assigned to the first route. Later recovery
attempts are costs of that decision even when performed by another provider.
Observational history can reject a policy. It cannot confer routing authority.
"""
from collections import defaultdict
from statistics import mean, median
import math

import upstream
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
        # A review request and a completed release have different endpoints.
        # Keep every debit, but never match either review outcome to release work.
        review = bool(t.get("review_target"))
        complete = not review and t["state"] == "completed" and not adverse
        pending = review or not adverse and (upstream.waiting(t) or t["state"] not in ("completed", "cancelled", "rejected", "suspended"))
        known = all(r.get("coverage") == "reported" and not r.get("unpriced") for r in group)
        repairs = defaultdict(float)
        for attempt in group[1:]:
            if attempt["profile"] != first["profile"]:
                repairs[attempt["profile"]] += attempt.get("equivalent", 0)
        yield dict(
            ticket=tid, profile=first["profile"], revision=first["profile_revision"],
            comparable=first["comparable"], stratum=None if review else first.get("stratum"), attempts=len(group),
            started=first["at"], peers=first.get("peers"),
            slot=first.get("slot_elapsed"),
            confirmed=bool(first.get("settings")) and all(
                s["status"] in ("default", "confirmed") for s in first.get("settings", {}).values()),
            sequence=[x["profile"] for x in group],
            revisions=[(x["profile"], x["profile_revision"]) for x in group],
            unused=len(group) == 1 and first.get("unused_claim", False) and not adverse,
            first_cost=first.get("equivalent", 0), cost=sum(x.get("equivalent", 0) for x in group),
            seconds=sum(x["debit"]["seconds"] for x in group),
            cash=sum(x["debit"]["cash"] for x in group),
            quota=sum(x["debit"]["quota"] for x in group),
            tokens=sum(sum(x.get("usage", {}).values()) for x in group),
            accepted=complete, pending=pending, known=known, corrected=adverse,
            choice=first.get("choice_evaluation"),
            inherited=bool(repairs), repairs=dict(repairs),
        )


def history(c, project, ledger=None):
    tickets = {t["id"]: t for t in c.all("ticket") if t["project"] == project}
    return list(episodes(
        [r for r in (ledger if ledger is not None else c.all("reservation")) if r["project"] == project], tickets,
        {r["id"] for r in c.all("correction")},
        {r.get("ticket") for r in c.all("incident")},
    ))


def compare(rows, left, right, *, windows=False):
    """Estimate costs under the same mix of observed pre-assignment strata.

    Restrict to common support. Equalize the populations with overlap weights.
    Do not impute incomplete usage or a final outcome for open work.
    """
    require(left != right, "same_method")
    result = _matched(rows, (left, right), windows=windows)
    decision = "uncertain" if result["overlap"] else "no_overlap"
    baseline, candidate = [result["arms"][arm].get("cost_interval") for arm in (left, right)]
    if baseline and candidate:
        if candidate[0] > baseline[1]:
            decision = "cost_regression"
        elif candidate[1] < baseline[0]:
            decision = "paired_trial_required"
    return dict(result, status=decision)


def _reservation_windows(overlap, weights):
    """Describe the time support behind each matched stratum without changing its weight."""
    counts = {k: dict(strata=0, matched_per_arm=0)
              for k in ("overlapping", "single_time", "disjoint", "unknown")}
    for key, groups in overlap.items():
        periods = [[row.get("started") for row in group] for group in groups.values()]
        if any(type(at) is not int or at < 0 for starts in periods for at in starts):
            kind = "unknown"
        else:
            start = max(map(min, periods))
            end = min(map(max, periods))
            kind = "overlapping" if start < end else "single_time" if start == end else "disjoint"
        counts[kind]["strata"] += 1
        counts[kind]["matched_per_arm"] += weights[key]
    return counts


def _matched(rows, arms, *, windows=False):
    strata = defaultdict(lambda: {name: [] for name in arms})
    totals = {}
    samples = defaultdict(list)
    for row in rows:
        samples[row["profile"]].append(row)
    for name in arms:
        sample = samples[name]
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
    report = dict(arms=totals, matched_per_arm=support, strata=len(strata), overlap=len(overlap),
                  evidence=sorted(evidence), unit="USD API equivalent at frozen rates")
    if windows:
        report["reservation_windows"] = _reservation_windows(overlap, weights)
    return report


def time_floors(rows, profiles):
    """Charge for repeatable excess occupancy only after an out-of-sample check."""
    pins = {name: p["rev"] for name, p in profiles.items()}
    samples = {name: [] for name in profiles}
    for row in rows:
        if row["peers"] != pins:
            continue
        if (not row["accepted"] or not row["known"] or not row["confirmed"]
                or row["attempts"] != 1 or not row["slot"] or row["slot"] <= 0):
            return {}
        samples[row["profile"]].append(row)
    if any(len(group) < 4 for group in samples.values()):
        return {}
    # Split at a shared time boundary. A later task on one arm must never
    # supply training data for an earlier holdout on another arm.
    cutoff = min(max(r["started"] for r in group) for group in samples.values())
    forecasts = {}
    for name, group in samples.items():
        train = [r["slot"] for r in group if r["started"] < cutoff]
        test = [r["slot"] for r in group if r["started"] >= cutoff]
        if len(train) < 3 or not test:
            return {}
        prior = profiles[name].get("expected_seconds", 60)
        estimate = median(train)
        values = train + test
        forecasts[name] = dict(prior=prior, estimate=estimate, range=[min(values), max(values)],
                               training=len(train), held_out=len(test), cutoff=cutoff,
                               error=mean(abs(v-estimate) for v in test),
                               prior_error=mean(abs(v-prior) for v in test))
    # Penalize only a dominated profile. Do not reward a faster, more
    # expensive rival or change ranking among unsupported alternatives.
    def dominates(fast, slow):
        a, b = forecasts[fast], forecasts[slow]
        if a["range"][1] >= b["range"][0] or a["error"] >= a["prior_error"] or b["error"] >= b["prior_error"]:
            return False
        return (all(max(r[k] for r in samples[fast]) <= min(r[k] for r in samples[slow])
                    for k in ("cost", "cash", "quota"))
                and all(profiles[fast].get(k, 1) >= profiles[slow].get(k, 1)
                        for k in ("quality", "acceptance")))
    evidence = digest(sorted((r["ticket"], r["started"], r["slot"], r["cost"], r["cash"], r["quota"])
                             for group in samples.values() for r in group))
    floors = {}
    for name, slow in forecasts.items():
        better = [k for k in profiles if dominates(k, name)]
        # A third arm could inherit the lead. Every alternative must
        # independently dominate before pushing the current arm down.
        if better and len(better) == len(profiles) - 1:
            ref = min(better, key=lambda k: (forecasts[k]["estimate"], k))
            fast = forecasts[ref]
            floors[name] = dict(reference=ref, baseline=fast, observed=slow, evidence=evidence,
                                floor=fast["prior"] + slow["estimate"] - fast["estimate"])
    return floors


def adjustments(c, project, ledger, stratum, priors, reverted=None, profiles=None):
    """Only charge for a demonstrated disadvantage. Never confer a new preference."""
    pins = {name: c.need("profile", name)["rev"] for name in priors}
    if reverted:
        import economy_trials
        evaluation = c.get("evaluation", reverted["evaluation"], {})
        if (reverted["pins"] != pins or reverted["until"] <= now()
                or evaluation.get("evaluator") != economy_trials.fingerprint()):
            return {}, {}
    rows = [r for r in history(c, project, ledger) if r["stratum"] == stratum
            and not r["unused"] and pins.get(r["profile"]) == r["revision"]]
    # A repair might have used another authorized profile. Do not silently
    # drop the difficult tickets if that repair path has since changed.
    for row in rows:
        for name, revision in row["revisions"][1:]:
            if name not in pins:
                pins[name] = c.get("profile", name, {}).get("rev")
            if pins[name] != revision:
                return {}, {}
    result = _matched(rows, priors)
    arms = result["arms"]
    # Require at least as many separate tickets per arm as independent cases
    # in a protected comparison. No unsupported alternative can benefit.
    if result["matched_per_arm"] < 4 or any(not a.get("cost_interval") for a in arms.values()):
        return {}, {}
    # A rival's own repair reports must not buy it a better ranking outside
    # the costs observed on its independent starts. Keep every actual in the
    # ledger and comparison. Sum by ticket so splitting a repair cannot help.
    direct = defaultdict(float)
    for row in rows:
        name = row["profile"]
        direct[name] = max(direct[name], row["first_cost"])
    if any(cost > direct[name] for row in rows for name, cost in row["repairs"].items() if name in arms):
        return {}, {}
    reference = min(arms, key=lambda k: (arms[k]["cost_interval"][1], priors[k], k))
    if reverted and reference != reverted["baseline"]:
        return {}, {}
    upper = arms[reference]["cost_interval"][1]
    floors = {}
    evidence = digest(sorted((r["ticket"], r["accepted"], r["cost"]) for r in rows))
    for name, arm in arms.items():
        gap = arm["cost_interval"][0] - upper
        if gap > 0:
            # Preserve any existing disadvantage. Do not count it twice.
            floors[name] = dict(reference=reference, reference_interval=arms[reference]["cost_interval"],
                                interval=arm["cost_interval"], cost_per_acceptance=arm["cost_per_acceptance"],
                                matched_per_arm=result["matched_per_arm"], prior=priors[name],
                                floor=priors[reference] + gap, evidence=evidence)
    return floors, time_floors(rows, profiles) if profiles else {}


def report(c, project, baseline, candidate, comparable=None):
    c.need("project", project)
    revisions = {name: c.need("profile", name)["rev"] for name in (baseline, candidate)}
    rows = [r for r in history(c, project) if revisions.get(r["profile"]) == r["revision"]
            and (not comparable or r["comparable"] == comparable)]
    return compare(rows, baseline, candidate, windows=True)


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
