"""Owner-only, non-actuating comparison of one busy worker and a qualified spare."""
from collections import defaultdict
from statistics import mean, stdev

import agents
from core import Error, digest, now, require, safe, uid
import delivery
import delivery_inputs
import economy
import ops_health
from operations import WORKER_CAPACITY as OPS
import work
import worker_chunks


def number(n, low=0):
    require(type(n) is int and low <= n <= 10**15, "invalid_measurement")
    return n


def compare(rows):
    """Apply the improvement evaluator's paired margin to verified batch time.

    Observations are supplied by the operator. They never grant dispatch rights
    or earn held-out evaluation credit. Charge failed attempts and setup in full.
    """
    require(isinstance(rows, list) and len(rows) <= 200, "invalid_measurement")
    cases = defaultdict(dict)
    limits = {}
    spend = [0, 0]
    elapsed = [0, 0]
    accepted = 0
    for row in rows:
        case = safe(row["case"])
        first = row["first"]
        require(first in ("one", "two") and first not in cases[case], "duplicate_case")
        old, new = row["one"], row["two"]
        if row.get("guards") is not True or row.get("regression") is not False:
            return dict(reason="unsafe_comparison")
        cap = number(row["budget_micros"])
        config = (number(row["jobs"], 2), cap)
        if limits.setdefault(case, config) != config:
            return dict(reason="unmatched_limits")
        for i, run in enumerate((old, new)):
            require(number(run["first_ms"], 1) <= number(run["elapsed_ms"], 1), "invalid_measurement")
            if number(run["cost_micros"]) > cap:
                return dict(reason="over_budget")
            spend[i] += run["cost_micros"]
            elapsed[i] += run["elapsed_ms"]
        if (number(old["accepted"], 1) != number(new["accepted"], 1)
                or old["accepted"] != number(row["jobs"], 2)):
            return dict(reason="incomplete_results")
        if new["first_ms"] > old["first_ms"]:
            return dict(reason="first_result_slower")
        cases[case][first] = 1 - new["elapsed_ms"] / old["elapsed_ms"]
        accepted += old["accepted"]
    report = dict(cases=len(cases), accepted_per_arm=accepted, costs_micros=spend, elapsed_ms=elapsed)
    if len(cases) < 4 or any(len(pair) != 2 for pair in cases.values()):
        return dict(report, reason="insufficient_pairs")
    # Treat each distinct input as one draw, even when order is reversed.
    gains = [mean(pair.values()) for pair in cases.values()]
    lower = mean(gains) - 2 * stdev(gains) / len(gains)**0.5
    # The same number of verified jobs ran in each arm. Compare total time
    # per accepted job too, so many short cases cannot hide one slow batch.
    if spend[1] > spend[0]:
        reason = "higher_cost"
    elif lower < 0.05:
        reason = "weak_gain"
    elif 100 * elapsed[1] > 95 * elapsed[0]:
        reason = "weak_total_gain"
    else:
        reason = "measured_gain"
    return dict(report, reason=reason, relative_gain=mean(gains), lower=lower,
                total_gain=(elapsed[0] - elapsed[1]) / elapsed[0])


def worker(c, project, ticket, name):
    row = c.need("worker", name)
    agents.qualified(c, name)
    if name != "local":
        require(name in project["policy"].get("workers", []) and ticket["role"] in row["roles"], "worker_scope")
        require(any(b["worker"] == name and b["generation"] == row["generation"] and b["expires"] > now()
                    for b in c.all("binding")), "worker_binding_missing")
    return row["fingerprint"]


def observe(c, a):
    primary, spare = safe(a["primary"]), safe(a["spare"])
    require(primary != spare and spare != "local", "worker_scope")
    ticket = c.need("ticket", safe(a["ticket"]))
    require(type(a["expected"]) is int and ticket["rev"] == a["expected"], "stale_revision")
    require(ticket["profile"] == "offline" and not ticket.get("checkpoint"), "requires_fresh_offline_job")
    p = c.need("project", ticket["project"])
    fingerprints = [worker(c, p, ticket, key) for key in (primary, spare)]
    require(not ops_health.pressure(c, ops_health.limits(c, {}))["alerts"], "storage_pressure")
    reasons = work.blockers(c, ticket, worker=spare)
    if reasons:
        raise Error(reasons[0])
    # A spare cannot relieve a system slot limit, a conflict or CI backpressure.
    require(work.blockers(c, ticket, worker=primary) == ["worker_busy"], "no_worker_bottleneck")
    active = [x for x in c.all("attempt") if x["worker"] == primary and x["state"] == "active"]
    require(active and all(work.current(c, x["ticket"])["id"] == x["id"] for x in active), "stale_attempt")
    require(not any(r["state"] == "running" for r in c.all("proof")), "verification_busy")
    pins = delivery.heads(p)
    limit = worker_chunks.ceiling(p, a["mib"])
    # Like explain, simulate the real reservation and roll back all writes.
    c.db.execute("SAVEPOINT worker_capacity")
    try:
        route = economy.reserve(c, ticket, uid())
        require(route["provider"] == "offline", "route_unavailable")
        size = worker_chunks.preflight(delivery_inputs.entries(p, pins, delivery.git),
                                       limit, route["limits"]["storage"])
    finally:
        c.db.execute("ROLLBACK TO worker_capacity")
        c.db.execute("RELEASE worker_capacity")
    scope = digest([c.instance, p["id"], p["rev"], pins, ticket["role"], ticket["profile"], limit,
                    primary, spare, fingerprints, route["profile"], route["profile_revision"],
                    route["policy_digest"], ticket["budget"]])
    queue = digest([scope, ticket["id"], ticket["rev"], sorted(x["id"] for x in active)])
    return dict(at=now(), queue=queue, scope=scope, source_bytes=size)


def handle(c, op, a):
    require(c.role == "owner", "denied")
    result = dict(action="keep", preview=True, authority=False)
    try:
        sample = observe(c, a)
    except Error as error:
        return dict(result, reason=error.code)
    result.update(sample=sample)
    prior = a.get("prior") or {}
    if not (prior.get("queue") == sample["queue"] and type(prior.get("at")) is int
            and 60 <= sample["at"] - prior["at"] < 300):
        return dict(result, reason="observe_again")
    study = a.get("study") or {}
    if not (study.get("scope") == sample["scope"] and type(study.get("at")) is int
            and 0 <= sample["at"] - study["at"] < 86400):
        return dict(result, reason="need_matched_study")
    verdict = compare(study.get("pairs", []))
    if verdict["reason"] == "measured_gain":
        result["action"] = "review_one_worker_trial"
    return dict(result, **verdict)
