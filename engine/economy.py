"""Local forecasting, admission, routing, and accounting.

The estimate is descriptive. Reservation uses limits imposed on all enclosing
scopes and never takes a spending authorization from a forecast.
"""

import math
import time
import cut_off
import economy_routes
import spend_cap
import worker_policy
import os
import shutil
from statistics import mean, median

from core import canonical, digest, now, require, uid
from operations import ECONOMY as OPS

MODES = {
    "economical": (1, 0.05, 0.2),
    "balanced": (1, 0.2, 0.2),
    "performance": (0.2, 1, 0.1),
    "high-assurance": (1, 0.25, 0.1),
    "adaptive": (1, 0.15, 0.15),
    "custom": (1, 0.1, 0.1),
}
KINDS = ("input", "output", "read", "write")
LIMITS = dict(cash=0, seconds=900, compute=900, quota=16, storage=4 << 30, experiments=6)
GLOBAL = dict(cash=0, seconds=10**9, compute=10**9, quota=10**9, storage=1 << 42, experiments=1000)


def numeric(x):
    return type(x) in (int, float) and math.isfinite(x) and x >= 0


def _policy(c, project):
    factory = c.get("allowance", "factory", {})
    local = c.get("allowance", "project-" + project, {})
    base = {**factory, **local}
    base["ceilings"] = [{**GLOBAL, **p.get("limits", {})} for p in (factory, local)]
    return base


def _class(t):
    return digest(
        [
            t["project"],
            t.get("area"),
            t.get("risk"),
            t.get("kind"),
            t.get("role", "implementation"),
            sorted(t.get("scope", [])),
            len(t.get("dependencies", [])),
        ]
    )


def _rates(c, t, policy):
    table = dict(policy.get("prices", {}))
    for profile in _options(t):
        p = c.get("profile", profile, {})
        if (
            p.get("price")
            and p.get("model")
            and isinstance(p["price"], dict)
            and all(numeric(p["price"][k]) for k in KINDS if k in p["price"])
        ):
            table.setdefault(p["model"], p["price"])
    return table


def equivalent(tokens, model, rates):
    price = rates.get(model, {})
    if not tokens or any(n and not numeric(price.get(k)) for k, n in tokens.items()):
        return None
    return sum(price.get(k, 0) * n for k, n in tokens.items()) / 1_000_000


def _options(t):
    return t.get("profiles") or [t.get("profile") or "offline"]


def forecast(c, ticket, selected=None):
    policy = _policy(c, ticket["project"])
    rates = _rates(c, ticket, policy)
    profile = selected or _options(ticket)[0]
    deployed = c.get("profile", profile, {}).get("model")
    model = ((deployed if selected else ticket.get("model")) or deployed or ticket.get("model") or "default")
    # One setup, then incremental effort per acceptance boundary. No recursive inference.
    units = max(1, len(ticket.get("acceptance", []))) + len(ticket.get("dependencies", []))
    size = 10_000 + 5_000 * units
    default = policy.get("templates", {}).get(ticket.get("kind"), {"input": size, "output": size // 10})
    case = _class(ticket)
    previous = c.get("calibration", digest([case, profile]), {})
    enabled = (policy.get("estimator", True) and previous.get("adopt")
               and previous.get("profile_revision") == c.get("profile", profile, {}).get("rev"))
    expected = previous["median"] if enabled else default
    exposure = equivalent(expected, model, rates)
    broad = not enabled and ticket.get("kind") not in policy.get("templates", {})
    setup = equivalent({"input": 10000, "output": 1000}, model, rates) if broad else None
    return dict(
        estimator="historical/1" if enabled else "broad/1",
        comparable=case,
        pricing=rates,
        currency="USD",
        priced_at=now(),
        profile=profile,
        model=model,
        tokens=expected,
        baseline=default,
        api_equivalent=exposure,
        shared_setup_usd=setup,
        setup_group=digest([profile, model, sorted({v.split("/")[0] for v in ticket.get("scope", [])}), rates]),

        upper_usd=None if exposure is None else exposure * (previous["factor"] if enabled else 1.6),
        range_factor=[0.45, previous["factor"] if enabled else 1.6],
        confidence="limited" if enabled else "low",
        status="unpriced" if exposure is None else "priced",
        scope=ticket.get("scope", []),
        objective=ticket.get("title"),
        assumptions={
            "shared_setup": "one per feature",
            "risk": "one review and repair allowance",
            "operating_cost": "unknown",
            "stage_weights": {
                "investigate": 0.1,
                "implement": 0.35,
                "test": 0.2,
                "review": 0.1,
                "repair": 0.15,
                "deploy": 0.05,
                "observe": 0.05,
            },
        },
        alternatives=["leave unchanged", "measure demand", "deliver scope"],
        cash_cap=ticket.get("budget", {}).get("cash", 0),
        capacity_seconds=ticket.get("budget", {}).get("seconds", 900),
    )


def most(t):
    """What a ticket may use. `compute` counts the same seconds a second time. Whoever chose only `seconds` can use all of them."""
    budget = t.get("budget", {})
    seconds = budget.get("seconds", LIMITS["seconds"])
    return {**LIMITS, "compute": max(LIMITS["compute"], seconds) if numeric(seconds) else LIMITS["compute"], **budget}


def _available(c, t, policy):
    tid = t["id"]
    scopes = [
        ("factory", policy["ceilings"][0]),
        ("project:" + t["project"], policy["ceilings"][1]),
        ("ticket:" + tid, most(t)),
    ]
    parent = t.get("parent")
    while parent:
        p = c.need("ticket", parent)
        require(p["project"] == t["project"] and len(scopes) < 20, "invalid_parent")
        scopes.append(("ticket:" + parent, most(p)))
        parent = p.get("parent")
    left = policy["ceilings"][0].copy()
    ledger = c.all("reservation")
    for scope, limits in scopes:
        for k in LIMITS:
            require(numeric(limits[k]), "invalid_budget", k)
            used = sum(x["debit"][k] for x in ledger if scope in x["scopes"])
            left[k] = min(left[k], limits[k] - used)
    return left, [s for s, _ in scopes], ledger


def _checkout_floor(c, t):
    """Estimate the minimum size of files materialized for this attempt."""
    from knowledge import git
    import delivery_inputs

    if t.get("role") in ("evaluation", "foreman"):
        return 0
    p = c.need("project", t["project"])
    if p.get("preserved_assets") or p.get("policy", {}).get("omit_private"):
        # Use the same path, mode and object checks as sparse checkout. Measure
        # the actual workspace separately after preparation and after edits.
        pins = {name: "refs/heads/" + p["branch"] for name in p["mirrors"]}
        return sum(size for *_, size in delivery_inputs.entries(p, pins, git))
    size = 0
    for mirror in p.get("mirrors", {}).values():
        tree = git(mirror, "ls-tree", "-rzl", "refs/heads/" + p["branch"], binary=True)
        for line in tree.split(b"\0"):
            if line:
                meta, path = line.split(b"\t", 1)
                # A reservation is only useful if checkout can represent the whole tree.
                delivery_inputs.path_text(path)
                length = meta.split()[-1]
                if length.isdigit():
                    size += int(length)
    return size


def _bytes(paths):
    total = 0
    for path in paths.values():
        for root, dirs, files in os.walk(path, followlinks=False):
            for name in files:
                try:
                    total += os.lstat(os.path.join(root, name)).st_size
                except FileNotFoundError:
                    continue
    return total


def check_storage(c, attempt_id, paths):
    r = c.need("reservation", attempt_id)
    measured = _bytes(paths)
    peak = max(measured, r.get("peak_storage", 0))
    if peak != r.get("peak_storage"):
        c.put("reservation", attempt_id, dict(r, peak_storage=peak))
    require(peak <= r["limits"]["storage"], "storage_budget", str(peak))
    return peak


# What an agent can be ahead of the next best with, in this order.
AHEAD = ("it could also work on the change if that is needed", "the chosen routing puts it first",
         "another agent could not finish this ticket", "it did better in a comparison",
         "the numbers entered for the agents favor it", "nothing else sets them apart, and its last start was longest ago",
         "nothing else sets them apart, and the ticket lists it first")


def _starts(c, t, ledger):
    """When each agent last got work where this ticket goes. Another machine has a login of its own."""
    last = {}
    for x in ledger:
        run = c.get("attempt", x["id"], {})
        # Moving a finished change, or stopping before the agent began, was no work for it.
        began = run.get("state") == "active" or run.get("launch_budget") or run.get("transfer_budget")
        if began and run.get("place") == t.get("place"):
            last[x["profile"]] = max(last.get(x["profile"], 0), x["at"])
    return last


def _because(rank):
    """Why this agent and no other, in one sentence for people."""
    first, *others = sorted(rank)
    if not others:
        return "no other agent can take it now"
    return next((why for why, a, b in zip(AHEAD, first, others[0]) if a != b), "nothing sets them apart")


def _affords(p, cash):
    """Whether this much money is enough for one run of this agent."""
    cap = p.get("enforced_cash") if p.get("metered") else 0
    return numeric(cap) and cap <= cash and bool(not p.get("metered") or p.get("hard_cap_reference"))


def reserve(c, ticket, attempt_id, moves=False):
    """`moves` is for a run that only moves a finished change. No agent starts for that, so it needs no money. See book."""
    import feedback
    t = ticket
    require(not c.get("reservation", attempt_id), "duplicate_reservation")
    policy = _policy(c, t["project"])
    left, scopes, ledger = _available(c, t, policy)
    mode = policy.get("mode", "economical")
    weights = policy.get("weights", MODES[mode])
    role = t.get("role", "implementation")
    exp = int(bool(t.get("experiment")))
    optional = exp or role == "maintenance"
    free = shutil.disk_usage(c.home).free
    require(free > policy.get("reserve_disk", 256 << 20) * (2 if optional else 1), "storage_pressure")
    require(
        left["experiments"] >= exp and min(left[k] for k in ("quota", "storage", "seconds", "compute")) >= 1,
        "budget_exhausted",
    )
    require(_checkout_floor(c, t) <= min(free, left["storage"]), "storage_budget")
    eligible, unpaid = {}, {}
    options = {}
    learned = c.get("choice", digest([_class(t), role]), {})
    learned = economy_routes.monitor(c, learned)
    independent = not (learned or exp or t.get("mandatory"))
    if learned.get("stage") == "observing" or t["tries"]:
        learned = {}
    if learned.get("publisher"):
        trust = c.get("publisher", learned["publisher"], {})
        if not trust.get("enabled") or trust["rev"] != learned["trust"]:
            learned = {}
    for name in _options(t):
        p = c.get("profile", name, {})
        mismatch = any(t.get(k) and p.get(k) != t[k] for k in ("model", "effort"))
        used = sum(
            x["debit"]["quota"] for x in ledger if x["profile"] == name and x["at"] >= p.get("quota_start", 0)
        )
        reasons = []
        preference = worker_policy.rank(c, t, p, reasons)
        if not p.get("enabled") or role not in p.get("roles", [role]):
            reasons.append("authority")
        if p.get("projects") and t["project"] not in p["projects"]:
            reasons.append("project")
        if "expires" in p and p["expires"] <= now() or p.get("blocked_until", 0) > now():
            reasons.append("unavailable")
        if t.get("mandatory") and mismatch:
            reasons.append("mandatory")
        unpaid[name] = ([] if _affords(p, left["cash"]) else ["cash"]) + ([] if spend_cap.enforced(p) else [spend_cap.CAUSE])
        reasons += [] if moves else unpaid[name]
        if used + 1 > p.get("quota", 1e12):
            reasons.append("quota")
        if p.get("quality", 1) < t.get("min_quality", 0) or not set(t.get("tools", [])) <= set(
            p.get("tools", [])
        ):
            reasons.append("capability")
        if p.get("identity", name) in t.get("exclude_identities", []):
            reasons.append("independence")
        if c.get("restriction", digest([name, _class(t)]), {}).get("active"):
            reasons.append("drift")
        if not reasons:
            eligible[name] = p
        options[name] = dict(excluded=reasons, score=None, acceptance=p.get("acceptance"),
                             quota_used=used, quota=p.get("quota"), window_start=p.get("quota_start"),
                             preference=preference, risk=t.get("risk"),
                             confidence="configured" if "acceptance" in p else "unknown")
    alone = [spend_cap.CAUSE] in [x["excluded"] for x in options.values()]  # Nothing else keeps one of them from working.
    require(eligible, spend_cap.CAUSE if alone else "no_eligible_profile", str(options))
    baseline = c.get("feature_baseline", t["id"], {})
    frozen = t.get("frozen") or baseline.get("forecast")
    pricing = frozen["pricing"] if frozen else _rates(c, t, policy)
    stratum = digest([_class(t), len(t["acceptance"]), sorted(t.get("tools", [])),
                      t.get("scenario"), t.get("min_quality"), t.get("mandatory"),
                      sorted(eligible), digest(pricing)])
    priors = {name: p.get("expected_cost", p["enforced_cash"] if p.get("metered") else 0)
              / p.get("acceptance", 1) for name, p in eligible.items()}
    floors, times = {}, {}
    reverted = learned.get("stage") == "reverted" and learned.get("reason") == "cost_regression"
    if (not t["tries"] and weights[0] and len(eligible) > 1 and (mode == "adaptive" or reverted)
            and len({(options[n]["preference"], bool(p.get("metered"))) for n, p in eligible.items()}) == 1):
        floors, times = economy_routes.adjustments(
            c, t["project"], ledger, stratum, priors, None if mode == "adaptive" else learned,
            eligible if mode == "adaptive" and independent and weights[1] else None)
    rank = []
    listed = bool(c.get("ticket", t["id"], t).get("profiles"))  # Whoever lists the agents on the ticket has given an order.
    ended, starts = cut_off.runs(c, t), {} if listed else _starts(c, t, ledger)
    for name, p in eligible.items():
        option = options[name]
        cost = priors[name]
        if name in floors:
            option["acceptance_cost"] = floors[name]
            cost = max(cost, floors[name]["floor"])
        seconds = p.get("expected_seconds", 60)
        if name in times:
            option["slot_time"] = times[name]
            seconds = max(seconds, times[name]["floor"])
        pressure = option["quota_used"] / p["quota"] if p.get("quota") else 0
        score = weights[0] * cost + (
            weights[1] * seconds + weights[2] * pressure
        ) / p.get("acceptance", 1)
        if t.get("risk") in ("high", "critical") or mode == "high-assurance":
            score /= p.get("acceptance", 1)
        option["score"] = score
        preferred = (learned.get("profile") == name and learned.get("revision") == p["rev"]
                     and learned.get("until", 0) > now())
        if name in ended:
            option["not_finished"] = ended[name]
        # Should the change need an agent after all, one that may start then is at hand.
        rank.append((bool(unpaid[name]), option["preference"], ended.get(name, 0), not preferred, score, starts.get(name, 0),
                     len(rank) if listed else 0, len(rank), name))
    name = min(rank)[-1]
    p = c.need("profile", name)
    bound = int(min(left["seconds"], left["compute"], p.get("timeout", 900)))
    require(bound > 0, "budget_exhausted")
    debit = dict(
        cash=p["enforced_cash"] if p.get("metered") and not moves else 0,
        seconds=bound,
        compute=bound,
        quota=1,
        experiments=exp,
        storage=min(left["storage"], free),
    )
    # A child can start before its feature has ever been assigned. Preserve
    # the agreed parent scope without mutating that ticket's edit revision.
    for scope in scopes[3:]:
        parent = c.need("ticket", scope.removeprefix("ticket:"))
        if not c.get("feature_baseline", parent["id"]):
            agreed = parent.get("frozen") or parent.get("reforecast") or parent["forecast"]
            c.put("feature_baseline", parent["id"], dict(project=t["project"], forecast=agreed,
                  revision=parent["rev"], child=t["id"], attempt=attempt_id), 0)
    estimate = frozen or forecast(c, t, name)
    routing = worker_policy.resolve(c, t)
    return c.put(
        "reservation",
        attempt_id,
        dict(
            project=t["project"],
            ticket=t["id"],
            role=role,
            profile=name,
            provider=p.get("provider"),
            model=p.get("model"),
            effort=p.get("effort"),
            recommendation=t.get("profile"),
            prediction=feedback.prediction(c, t),
            requested={k: t.get(k) for k in ("model", "effort", "mandatory")},
            profile_revision=p["rev"],
            policy=mode,
            policy_digest=digest(policy),
            ticket_revision=t.get("rev"),
            routing=routing,
            because=_because(rank),
            reason=("funding constraints and routing preference, then " if routing else "")
                   + "eligible paired winner or minimum expected cost through acceptance"
                   + (" with matched cost floors" if floors else "")
                   + (" with validated slot time floors" if times else ""),
            alternatives=options,
            scopes=scopes,
            debit=debit,
            limits=debit,
            at=now(),
            started_ns=time.monotonic_ns(),
            status="reserved",
            forecast=estimate,
            metered=bool(p.get("metered")),
            comparable=_class(t),
            stratum=stratum, peers={k: profile["rev"] for k, profile in eligible.items()},
            choice_evaluation=(learned.get("evaluation") if learned.get("profile") == name else None),
        ),
    )


def book(c, t, attempt_id):
    """This change was finished and only had to move, but now an agent has to work on it. Whether there is money for that."""
    r = c.need("reservation", attempt_id)
    p = c.need("profile", r["profile"])
    if p.get("metered") and spend_cap.enforced(p):  # Any other one that costs money does not start at all.
        if not _affords(p, _available(c, t, _policy(c, t["project"]))[0]["cash"]):
            return False
        booked = {k: dict(r[k], cash=p["enforced_cash"]) for k in ("debit", "limits")}
        c.put("reservation", attempt_id, dict(r, **booked))
        x = c.need("attempt", attempt_id)  # It names what was booked as well, and the agent starts only if both agree.
        c.put("attempt", attempt_id, dict(x, route=dict(x["route"], **booked)))
    return True


def settle(c, ticket, attempt_id, usage):
    r = c.need("reservation", attempt_id)
    if r["status"] != "reserved":
        return r
    w = c.get("workspace", attempt_id, {})
    if (usage or {}).get("outcome") == "cancelled" and ticket["state"] == "planning" and not w:
        x = c.need("attempt", attempt_id)
        if x["worker"] == "local" and not x.get("launch_budget") and not r["metered"]:
            r["unused_claim"] = True
    r["peak_storage"] = max(_bytes(w.get("paths", {})), r.get("peak_storage", 0))
    return _receipt(c, r, "terminal", usage or {}, True)


def _receipt(c, r, source, usage, terminal=False):
    require(terminal or source != "terminal", "reserved_source")
    key = digest([r["id"], source])
    prior = c.get("receipt", key)
    if prior:
        require(prior["usage"] == usage, "receipt_conflict")
        return r
    require(isinstance(source, str) and source and isinstance(usage, dict), "invalid_source")
    for k in ("included_in", "replaces", "stream", "model"):
        if usage.get(k) is not None:
            require(isinstance(usage[k], str) and usage[k], "invalid_usage", k)
    if "sequence" in usage:
        require(type(usage["sequence"]) is int, "invalid_usage", "sequence")
    for k in ("includes_read", "includes_write", "inferred"):
        if k in usage:
            require(type(usage[k]) is bool, "invalid_usage", k)
    if usage.get("replaces"):
        prior = c.need("receipt", digest([r["id"], usage["replaces"]]))
        require(prior["attempt"] == r["id"], "correction_scope")
        require(not any(x["attempt"] == r["id"] and x["usage"].get("replaces") == usage["replaces"]
                        for x in c.all("receipt")), "superseded_receipt")
    for k in (*KINDS, "seconds", "compute", "cash", "credit", "fee", "storage", "quota", "sequence", "ci", "services"):
        if k in usage and usage[k] is not None:
            require(numeric(usage[k]), "invalid_usage", k)
    c.put("receipt", key, dict(attempt=r["id"], source=source, usage=usage, actor=c.actor))
    running = not terminal and r["status"] == "reserved"
    receipts = [x for x in c.all("receipt") if x["attempt"] == r["id"]]
    # Ignore only a cancelled local reservation with no workspace or worker activity.
    # Any separate receipt (including an inferred or late one) invalidates that exemption.
    if len(receipts) > 1:
        r.pop("unused_claim", None)
    removed = {x["usage"].get("replaces") for x in receipts}
    lines = {}
    known = {x["source"] for x in receipts}
    unresolved = set()
    links = {x["source"]: x["usage"]["included_in"] for x in receipts if x["usage"].get("included_in")}
    links.update({x["usage"]["replaces"]: x["source"] for x in receipts if x["usage"].get("replaces")})
    for start in list(links):
        node, visited = start, set()
        while node in links:
            require(node not in visited, "receipt_cycle")
            visited.add(node)
            node = links[node]
        if node not in known:
            unresolved.add(node)
        for entry in visited:
            links[entry] = node
    sequence_values = {}
    for row in receipts:
        u = row["usage"]
        if u.get("included_in") or row["source"] in removed:
            continue
        model = u.get("model") or r["model"]
        if "sequence" in u:
            stream = (u.get("stream", "session"), model, bool(u.get("inferred")))
            event = (stream, u["sequence"])
            require(sequence_values.setdefault(event, u) == u, "cumulative_conflict")
            if stream in lines and lines[stream]["sequence"] >= u["sequence"]:
                continue
        else:
            stream = row["source"]
        lines[stream] = u
    sums, inferred, by_model = {}, {}, {}
    subtotal, unpriced = 0, []
    total, inferred_costs = {}, {}
    complete = False
    gaps = 0
    for u in lines.values():
        if u.get("inferred"):
            for k in KINDS:
                if numeric(u.get(k)):
                    inferred[k] = inferred.get(k, 0) + u[k]
            gaps += 1
        counts = {k: u[k] for k in KINDS if numeric(u.get(k)) and not u.get("inferred")}
        for category in ("read", "write"):
            if u.get("includes_" + category) and "input" in counts:
                if category not in counts:
                    # The gross count cannot be priced as uncached input.
                    counts.pop("input")
                    gaps += 1
                else:
                    counts["input"] -= counts[category]
                    require(counts["input"] >= 0, "cache_overlap")
        if counts:
            model = u.get("model") or r["model"] or "unreported"
            if u.get("model") is None and r["provider"] in ("claude", "codex"):
                model = "unreported"
            allocation = by_model.setdefault(model, {})
            for k, n in counts.items():
                allocation[k] = allocation.get(k, 0) + n
            charge = equivalent(counts, model, r["forecast"]["pricing"])
            if charge is None:
                unpriced.append(model)
            else:
                subtotal += charge
            full = {"input", "output"} <= counts.keys()
            complete |= full
            gaps += int(not full)
            for k, n in counts.items():
                sums[k] = sums.get(k, 0) + n
        account = inferred_costs if u.get("inferred") else total
        for k in ("cash", "credit", "fee", "seconds", "compute", "storage", "quota", "ci", "services"):
            if numeric(u.get(k)):
                account[k] = account.get(k, 0) + u[k]
    if terminal:
        r["elapsed"] = max(0, now() - r["at"] - r.get("waited", 0))
        # Preserve policy debits in whole seconds. Keep measured subsecond slot
        # occupancy when the monotonic and ledger clocks still agree.
        if "started_ns" in r:
            measured = (time.monotonic_ns() - r["started_ns"]) / 1e9
            if measured >= 0 and abs(measured - r["elapsed"]) <= 1:
                r["slot_elapsed"] = measured
        r["observed"] = {k: usage.get(k) for k in ("model", "effort", "version", "outcome")}
        r["settings"] = {}
        for k in ("model", "effort"):
            requested = r["requested"].get(k) or r.get(k)
            observed = usage.get(k)
            r["settings"][k] = dict(requested=requested, observed=observed, status=(
                "default" if not requested else "unknown" if not observed else
                "confirmed" if requested == observed else "substituted"))
        r["mismatch"] = bool(
            r["requested"]["mandatory"]
            and any(r["requested"].get(k) and usage.get(k) != r["requested"][k] for k in ("model", "effort"))
        )
    elapsed = max(total.get("seconds", 0), r.get("elapsed", now() - r["at"] - r.get("waited", 0)))
    # Credits only release funds against a confirmed gross charge on this attempt.
    net = max(0, total["cash"] - total.get("credit", 0)) if "cash" in total else None
    debit = dict(
        cash=net if net is not None else r["limits"]["cash"],
        seconds=elapsed,
        compute=total.get("compute", elapsed),
        storage=max(total.get("storage", 0), r.get("peak_storage", 0)),
        quota=max(1, total.get("quota", 1)),
        experiments=r["limits"]["experiments"],
    )
    r.update(
        status="reserved" if running else "settled",
        debit={k: max(v, r["limits"][k]) for k, v in debit.items()} if running else debit,
        usage=sums,
        by_model=by_model,
        net_cash=net,
        inferred_costs=inferred_costs,
        inferred=inferred,
        category_coverage={k: ("mixed" if k in inferred and k in sums else "inferred" if k in inferred
                               else "reported" if k in sums else "unknown") for k in KINDS},
        actual=total,
        equivalent=subtotal,
        unpriced=unpriced,
        missing_sources=sorted(unresolved),
        coverage="reported" if not running and complete and not gaps and not unresolved else "partial" if sums else "unknown",
        overrun=[k for k in debit if debit[k] > r["limits"][k]],
    )
    result = c.put("reservation", r["id"], r)
    if not running:
        calibrate(c, r)
    return result


def calibrate(c, r):
    # Group retries by ticket and evaluate the estimator on chronologically later outcomes.
    tickets = {}
    for x in c.all("reservation"):
        if x["project"] == r["project"]:
            tickets.setdefault(x["ticket"], []).append(x)
    tickets = {tid: sorted(group, key=lambda v: v["ticket_revision"]) for tid, group in tickets.items()}
    tickets = {tid: group for tid, group in tickets.items() if group[0]["comparable"] == r["comparable"]}
    cases = []
    profile_revision = c.get("profile", r["profile"], {}).get("rev")
    incidents = {incident.get("ticket") for incident in c.all("incident")}
    for tid, group in tickets.items():
        t = c.get("ticket", tid, {})
        if (
            group[0]["profile"] != r["profile"]
            or group[0]["profile_revision"] != profile_revision
            or tid in incidents
            or any(x.get("coverage") != "reported" for x in group)
            or t.get("state") not in ("done", "closed", "completed", "complete")
            or c.get("correction", tid)
        ):
            continue
        cases.append(
            (
                group[0]["at"],
                {k: sum(x["usage"].get(k, 0) for x in group) for k in KINDS},
                sum(group[0]["forecast"]["baseline"].values()),
            )
        )
    cases.sort(key=lambda v: v[0])
    if len(cases) < 8:
        key = digest([r["comparable"], r["profile"]])
        old = c.get("calibration", key, {})
        if old.get("adopt"):
            c.put(
                "calibration",
                key,
                dict(old, n=len(cases), adopt=False, reason="insufficient_after_correction"),
            )
        return
    train, test = cases[: len(cases) * 2 // 3], cases[len(cases) * 2 // 3 :]
    predictor = {k: round(median(x[1][k] for x in train)) for k in KINDS}
    actual = [sum(x[1].values()) for x in test]
    fit = sum(predictor.values())
    baseline = mean(abs(y - x[2]) for y, x in zip(actual, test))
    mae = mean(abs(y - fit) for y in actual)
    upper = sorted(sum(x[1].values()) for x in train)[math.ceil(0.9 * len(train)) - 1]
    data = dict(
        n=len(cases),
        profile_revision=profile_revision,
        excluded=len(tickets)-len(cases),
        held_out=len(test),
        baseline_mae=baseline,
        mae=mae,
        median=predictor,
        coverage=mean(y <= upper for y in actual),
        width=upper - min(x[1]["input"] + x[1]["output"] for x in train),
        bias=mean(fit-y for y in actual),
        factor=max(1, upper / max(1, fit), max(actual)/max(1,fit)),
        adopt=mae < baseline * 0.9 and fit > 0,
    )
    key = digest([r["comparable"], r["profile"]])
    old = c.get("calibration", key, {})
    if any(old.get(k) != v for k, v in data.items()):
        c.put("calibration", key, data)


def _summary(c, a):
    import feedback
    t = c.need("ticket", a["ticket"])
    group = [
        x
        for x in c.all("reservation")
        if x["ticket"] == t["id"] or (a.get("family") and "ticket:" + t["id"] in x["scopes"])
    ]
    unknown = [x["id"] for x in group if x.get("coverage") != "reported" or x.get("unpriced")]
    usd = sum(x.get("equivalent", 0) for x in group)
    original = t.get("forecast", {})
    baseline = c.get("feature_baseline", t["id"])
    plan = t.get("frozen") or (baseline and baseline["forecast"]) or t.get("reforecast") or original
    family = [t]
    if a.get("family"):
        tickets = c.all("ticket")
        for member in family:
            family.extend(x for x in tickets if x.get("parent") == member["id"])
    def variance_against(snapshot):
        target = snapshot.get("api_equivalent")
        if not target or not group or any(x.get("coverage") != "reported" for x in group):
            return None
        charges = []
        for attempt in group:
            if "by_model" not in attempt:  # Reservations from earlier installations.
                if attempt["forecast"]["pricing"] != snapshot["pricing"] or attempt.get("unpriced"):
                    return None
                charges.append(attempt["equivalent"])
            else:
                charges.extend(equivalent(counts, model, snapshot["pricing"])
                               for model, counts in attempt["by_model"].items())
        return None if None in charges else round(sum(charges) / target - 1, 8)

    remaining, setups, allocations = [], set(), []
    for member in family:
        if member["state"] in ("completed", "closed", "cancelled", "rejected"):
            continue
        estimate = member.get("reforecast") or member.get("frozen") or member.get("forecast", {})
        if a.get("family") and any(x.get("parent") == member["id"] for x in family):
            continue  # Scope of a split feature is represented by the leaf plans.
        amount = estimate.get("api_equivalent")
        key = estimate.get("setup_group")
        shared = estimate.get("shared_setup_usd") or 0
        saved = shared if key in setups else 0
        setups.add(key)
        remaining.append(amount - saved if amount is not None else None)
        allocations.append(dict(ticket=member["id"], planned=amount, setup_already_allocated=saved,
                                remaining=remaining[-1], factor=estimate.get("range_factor", [0, 1])[1]))
    to_go = None if None in remaining else sum(remaining)
    upper = None if to_go is None else sum(x["remaining"] * x["factor"] for x in allocations)
    return dict(
        ticket=t["id"],
        attempts=len(group),
        external=feedback.external(c, {member['id'] for member in family}),
        forecast=plan,
        intake=original,
        feature_baseline=baseline,
        intake_variance=variance_against(original),
        allocations=allocations,
        high_scenario_usd=None if unknown or upper is None else usd + upper,
        remaining_usd=to_go,
        projected_usd=None if unknown or to_go is None else usd + to_go,
        projection_basis="measured plus unfinished leaf plans sharing broad setup within the same repo and route",
        measured_subtotal=usd,
        unknown=unknown,
        variance=variance_against(plan),
        tallies={
            k: sum(x.get("actual", {}).get(k, 0) for x in group) for k in ("fee", "cash", "credit", "ci", "services")
        },
        unconfirmed_cash=[x["id"] for x in group if x["metered"] and "cash" not in x.get("actual", {})],
        committed={k: sum(x["debit"][k] for x in group) for k in LIMITS},
    )


def import_workers(state, slots):
    """A reserved pool can be larger than the safe parallelism of one import."""
    return slots if state.get("splittable", True) else 1


def run_import(c, state, a):
    """Partition a local product import across measured ephemeral execution slots."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, current_thread
    from time import perf_counter

    rows = a["rows"]
    require(
        0 < len(rows) <= 10000
        and all(
            set(r) == {"sku", "quantity"}
            and type(r["sku"]) is int
            and type(r["quantity"]) is int
            and 0 <= r["quantity"] <= 10**6
            and 0 <= r["sku"] < 10**9
            for r in rows
        ),
        "invalid_inventory",
    )
    key = digest([state["project"], state["id"], a["job"]])
    previous = c.get("import", key)
    if previous:
        require(previous["source"] == digest(rows), "import_conflict")
        return previous
    require(state.get("action") not in ("freeze_missing_measurement", "admission_control", "restore")
            and (not state.get("sampled") or now() - state["sampled"] <= state.get("freshness", state["cooldown"])),
            "import_deferred")
    size = min(import_workers(state, state["current"]), len(rows))
    start = perf_counter()
    wait = Barrier(size, timeout=5)

    def partition(index):
        wait.wait()
        slots = {}
        for item in rows[index::size]:
            k = item["sku"]
            slots[k] = slots.get(k, 0) + item["quantity"]
        return current_thread(), perf_counter() - start, slots

    with ThreadPoolExecutor(size) as pool:
        parts = list(pool.map(partition, range(size)))
    require(not any(t.is_alive() for t, _, _ in parts), "cleanup_failed")
    merged = {}
    for _, _, group in parts:
        for sku, quantity in group.items():
            merged[sku] = merged.get(sku, 0) + quantity
    ref = c.blob(canonical(sorted(merged.items())).encode())
    seconds = perf_counter() - start
    return c.put(
        "import",
        key,
        dict(
            project=state["project"],
            capacity=state["id"],
            revision=state["rev"],
            workers=size,
            source=digest(rows),
            snapshot=ref,
            lines=len(rows),
            distinct=len(merged),
            started_in=min(t for _, t, _ in parts),
            wall=seconds,
            throughput=len(rows) / seconds,
            slot_seconds=seconds * size,
            cash=0,
            cleaned=True,
        ),
    )


def capacity(c, op, a):
    key = a["id"]
    if op == "capacity.set":
        c.need("project", a["project"])
        require(
            type(a["floor"]) is type(a["max"]) is int and 1 <= a["floor"] <= a["max"] <= 32
            and numeric(a["rate"]) and a["rate"] > 0 and numeric(a["startup"])
            and type(a["cooldown"]) is int and a["cooldown"] > 0
            and type(a.get("freshness", 1)) is int and a.get("freshness", 1) > 0
            and type(a.get("splittable", True)) is bool, "invalid_floor",
        )
        prior = c.get("capacity", key)
        require(not prior or prior["project"] == a["project"], "wrong_project")
        saved = {k: a[k] for k in ("project", "floor", "max", "rate", "startup", "cooldown", "splittable") if k in a}
        return c.put("capacity", key, dict(saved, current=a["floor"], changed=0, low=0, cost=0,
                     freshness=a.get("freshness", a["cooldown"])), a.get("expected", 0))
    state = c.need("capacity", key)
    n = state["current"]
    if op == "capacity.import":
        return run_import(c, state, a)
    if op == "capacity.measure":
        require(a["expected"] == state["rev"], "stale_revision")
        require(numeric(a["demand"]) and a["demand"] > 0, "invalid_demand")
        require(state.get("action") not in ("freeze_missing_measurement", "admission_control")
                and state.get("sample", {}).get("healthy") is not False, "import_deferred")
        # Measure actual slots with the production import and read back both
        # the resulting inventory and thread termination on each repeat.
        receipts = []
        floor = None
        minimum = state.get("minimum", state["floor"])
        maximum = min(import_workers(state, state["max"]), len(a["rows"]))
        for count in range(import_workers(state, minimum), maximum + 1):
            trials = [
                run_import(c, dict(state, current=count), dict(job=uid(), rows=a["rows"]))
                for _ in range(3)
            ]
            receipts.extend(trials)
            require(all(x["workers"] == count and x["cleaned"] and
                    x["snapshot"] == receipts[0]["snapshot"] for x in trials), "capacity_readback")
            for x in trials:
                c.read(x["snapshot"])
            rate = min(x["throughput"] for x in trials)
            if rate >= a["demand"]:
                floor = max(minimum, count)
                break
        require(receipts, "insufficient_sample")
        measured = dict(floor=floor, demand=a["demand"], receipts=[x["id"] for x in receipts],
                        startup=max(x["started_in"] for x in receipts), minimum_throughput=rate,
                        slot_seconds=sum(x["slot_seconds"] for x in receipts), at=now())
        state.setdefault("minimum", state["floor"])
        if floor is None or (floor > n and now()-state["changed"] < state["cooldown"]):
            state.update(action="admission_control")
        else:
            state.update(action="measured", floor=floor, current=max(n, floor),
                         startup=measured["startup"], rate=rate / import_workers(state, floor), prior=max(floor,n))
            if n < floor:
                state["changed"] = now()
        return c.put("capacity", key, dict(state, measured=measured), a["expected"])
    sampled = a.get("at", now())
    require(type(sampled) is int and sampled <= now() and sampled >= state.get("sampled", 0),
            "out_of_order_sample")
    tied = "at" in a and sampled == state.get("sampled")
    if tied and canonical(a) == canonical(state.get("sample")):
        return state
    state["sampled"] = sampled
    state.pop("comparison", None)
    state.pop("conflict_at", None)
    target, action = n, "freeze_missing_measurement"
    if now() - sampled > state.get("freshness", state["cooldown"]):
        state["low"] = 0
    elif a.get("healthy") is False:
        target, action = state.get("prior", n), "restore"
        state["low"] = 0
    elif tied:
        # Delayed samples in the same second have no reliable order. Keep the
        # existing freeze action so older controllers also defer new imports.
        state["conflict_at"] = sampled
    elif all(numeric(a.get(k)) for k in ("arrival", "saturation")) and a.get("healthy") is True:
        demand = a["arrival"]
        require(numeric(a.get("remaining", 0)), "invalid_remaining")
        window = None
        if a.get("remaining"):
            require(type(a.get("deadline")) is int, "invalid_deadline")
            window = a["deadline"] - now() - state["startup"]
            demand += a["remaining"] / max(1, window)
        workers = import_workers(state, n)
        available = import_workers(state, min(state["max"], n + 1))
        load = demand / (state["rate"] * workers)
        state["comparison"] = dict(
            required_per_second=demand, service_seconds=window,
            current_per_second=state["rate"] * workers, expanded_per_second=state["rate"] * available,
            extra_slots=available - workers, database_limited=a["saturation"] > 0.8,
            admission_shortfall=max(0, demand - state["rate"] * workers),
            expansion_shortfall=max(0, demand - state["rate"] * available),
        )
        if a["saturation"] > 0.8 or (window is not None and window <= 0):
            action = "admission_control"
        elif now() - state["changed"] < state["cooldown"]:
            action = "cooldown"
        elif load > 0.8:
            if available > workers:
                target, action = n + 1, "expand"
            else:
                action = "admission_control"
        else:
            state["low"] = state["low"] + 1 if load < 0.3 else 0
            if state["low"] >= 3 and n > state["floor"]:
                target, action = n - 1, "reduce"
            else:
                action = "hold"
    if action != "hold":
        state["low"] = 0
    if target != n:
        state.update(prior=target if action == "restore" else n, current=target, changed=now(), low=0)
    state.update(action=action, sample=a)
    return c.put("capacity", key, state)


def handle(c, op, a):
    if op == "quote":
        c.need("project", a["project"])
        return c.put("quote", uid(), forecast(c, a))
    if op == "cost.policy":
        key = a["id"]
        if key != "factory":
            c.need("project", key)
            key = "project-" + key
        require(
            a.get("mode", "economical") in MODES and numeric(a.get("reserve_disk", 0))
            and all(k in LIMITS and numeric(n) for k, n in a.get("limits", {}).items()),
            "invalid_policy",
        )
        for value in a.get("templates", {}).values():
            require(
                set(value) == {"input", "output"} and all(numeric(v) for v in value.values()),
                "invalid_template",
            )
        require(
            all(numeric(v) for v in a.get("weights", [1, 1, 1])) and len(a.get("weights", [1, 1, 1])) == 3,
            "invalid_weights",
        )
        for rate in a.get("prices", {}).values():
            require(
                all(numeric(rate[k]) for k in KINDS if k in rate) and rate.get("source") and rate.get("date"),
                "invalid_price",
            )
        return c.put("allowance", key, a, a.get("expected", 0))
    if op == "cost.list":
        return {
            "attempts": [
                x for x in c.all("reservation") if not a.get("ticket") or x["ticket"] == a["ticket"]
            ],
            "calibration": c.all("calibration"),
        }
    if op == "cost.routes":
        comparable = None
        if a.get("ticket"):
            ticket = c.need("ticket", a["ticket"])
            require(ticket["project"] == a["project"], "wrong_project")
            comparable = _class(ticket)
        return economy_routes.report(c, a["project"], a["baseline"], a["candidate"], comparable)
    if op == "cost.results":
        return _summary(c, a)
    if op == "cost.usage":
        return _receipt(c, c.need("reservation", a["attempt"]), a["source"], a["usage"])
    if op.startswith("capacity."):
        return capacity(c, op, a)
    if op == "reproduce" or op.startswith("diagnostic."):
        import economy_replay
        return economy_replay.handle(c, op, a)
    import economy_learn
    return economy_learn.handle(c, op, a)


def maintain(c):
    import economy_learn
    return economy_learn.maintain(c)


def replay_pending(c, t):
    """Automatic replay only for bounded, approved checkout diagnostics."""
    for d in c.all("diagnostic"):
        if d["ticket"] != t["id"]:
            continue
        cand = c.need("candidate", t["candidate"])
        project = c.need("project", t["project"])
        if not project.get("managed") or "app" not in cand["pins"]:
            continue
        pins = cand["pins"]["app"]
        if any(
            r["spec"]["diagnostic"]["id"] == d["id"] and r["spec"]["refs"]["candidate"] == pins
            for r in c.all("comparison")
        ):
            continue
        sizes = sorted({1, 10, 17, 40, d["size"]})
        c.call("reproduce", dict(diagnostic=d["id"], base=cand["bases"]["app"], candidate=pins, sizes=sizes))
