"""Local forecasting, admission, routing, and accounting.

The estimate is descriptive. Reservation uses limits imposed on all enclosing
scopes and never takes a spending authorization from a forecast.
"""

import math
import economy_routes
import os
import shutil
from statistics import mean, median

from core import canonical, digest, now, require, uid

OPS = {
    "quote": "project,title,[scope,profile] — forecast without implementation",
    "cost.policy": "id (factory/project),[mode,limits,prices,estimator,expected]",
    "cost.list": "[ticket] — attempts with quotas, route and settlement",
    "cost.usage": "attempt,source,usage — append unique measured receipt or correction",
    "cost.routes": "project,baseline,candidate,[ticket] — matched first-route sequences through acceptance",
    "cost.results": "ticket,[family] — actual coverage, forecast and variance",
    "capacity.measure": "id,rows,demand,expected — measure floor, throughput and startup on local inventory jobs",
    "capacity.import": "id,job,rows — run local bounded deduplicating product import",
    "capacity.set": "id,project,floor,max,rate,startup,cooldown — local import controller",
    "capacity.sample": "id,[arrival,remaining,deadline,saturation,healthy] — adjust capacity",
}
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


def forecast(c, ticket):
    policy = _policy(c, ticket["project"])
    rates = _rates(c, ticket, policy)
    profile = _options(ticket)[0]
    model = ticket.get("model") or c.get("profile", profile, {}).get("model") or "default"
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


def _available(c, t, policy):
    tid = t["id"]
    scopes = [
        ("factory", policy["ceilings"][0]),
        ("project:" + t["project"], policy["ceilings"][1]),
        ("ticket:" + tid, {**LIMITS, **t.get("budget", {})}),
    ]
    parent = t.get("parent")
    while parent:
        p = c.need("ticket", parent)
        require(p["project"] == t["project"] and len(scopes) < 20, "invalid_parent")
        scopes.append(("ticket:" + parent, {**LIMITS, **p.get("budget", {})}))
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
    """Reject work before cloning if tracked blobs alone exceed the storage allowance."""
    from knowledge import git
    if t.get("role") in ("evaluation", "foreman"):
        return 0
    p = c.need("project", t["project"])
    size = 0
    for mirror in p.get("mirrors", {}).values():
        tree = git(mirror, "ls-tree", "-rzl", "refs/heads/" + p["branch"], binary=True)
        for line in tree.split(b"\0"):
            if line:
                length = line.split(b"\t", 1)[0].split()[-1]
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


def confirm_lessons(c, ticket, supplied, used=None):
    economy_learn.lessons(c, ticket, supplied, used)


def reserve(c, ticket, attempt_id):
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
    rank = []
    options = {}
    learned = c.get("choice", digest([_class(t), role]), {})
    learned = economy_routes.monitor(c, learned)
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
        cap = p.get("enforced_cash") if p.get("metered") else 0
        reasons = []
        if not p.get("enabled") or role not in p.get("roles", [role]):
            reasons.append("authority")
        if p.get("projects") and t["project"] not in p["projects"]:
            reasons.append("project")
        if p.get("expires", now() + 1) <= now() or p.get("blocked_until", 0) > now():
            reasons.append("unavailable")
        if t.get("mandatory") and mismatch:
            reasons.append("mandatory")
        if not numeric(cap) or cap > left["cash"] or p.get("metered") and not p.get("hard_cap_reference"):
            reasons.append("cash")
        if p.get("quota", 1e12) <= used:
            reasons.append("quota")
        if p.get("quality", 1) < t.get("min_quality", 0) or not set(t.get("tools", [])) <= set(
            p.get("tools", [])
        ):
            reasons.append("capability")
        if p.get("identity", name) in t.get("exclude_identities", []):
            reasons.append("independence")
        if c.get("restriction", digest([name, _class(t)]), {}).get("active"):
            reasons.append("drift")
        score = None
        if not reasons:
            cost = p.get("expected_cost", cap)
            duration = p.get("expected_seconds", 60)
            score = (
                weights[0] * cost + weights[1] * duration + weights[2] * used / max(1, p.get("quota", 1e12))
            ) / p.get("acceptance", 1)
            if t.get("risk") in ("high", "critical") or mode == "high-assurance":
                score /= p.get("acceptance", 1)
            rank.append(
                (
                    0
                    if learned.get("profile") == name
                    and learned.get("revision") == p["rev"]
                    and learned.get("until", 0) > now()
                    else 1,
                    score,
                    len(rank),
                    name,
                )
            )
        options[name] = dict(excluded=reasons, score=score, acceptance=p.get("acceptance"),
                             risk=t.get("risk"), confidence="configured" if "acceptance" in p else "unknown")
    require(rank, "no_eligible_profile", str(options))
    name = min(rank)[-1]
    p = c.need("profile", name)
    bound = int(min(left["seconds"], left["compute"], p.get("timeout", 900)))
    require(bound > 0, "budget_exhausted")
    debit = dict(
        cash=p["enforced_cash"] if p.get("metered") else 0,
        seconds=bound,
        compute=bound,
        quota=1,
        experiments=exp,
        storage=min(left["storage"], free),
    )
    estimate = t.get("frozen") or forecast(c, t)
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
            requested={k: t.get(k) for k in ("model", "effort", "mandatory")},
            profile_revision=p["rev"],
            policy=mode,
            policy_digest=digest(policy),
            ticket_revision=t.get("rev"),
            reason="eligible paired winner or minimum expected cost through acceptance",
            alternatives=options,
            scopes=scopes,
            debit=debit,
            limits=debit,
            at=now(),
            status="reserved",
            forecast=estimate,
            metered=bool(p.get("metered")),
            comparable=_class(t),
            stratum=digest([_class(t), len(t["acceptance"]), sorted(t.get("tools", [])),
                            t.get("scenario"), t.get("min_quality"), t.get("mandatory"),
                            sorted(k for k,v in options.items() if not v["excluded"]),
                            digest(estimate["pricing"])]),
            choice_evaluation=(learned.get("evaluation") if learned.get("profile") == name else None),
        ),
    )


def settle(c, ticket, attempt_id, usage):
    r = c.need("reservation", attempt_id)
    if r["status"] != "reserved":
        return r
    w = c.get("workspace", attempt_id, {})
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
    if usage.get("replaces"):
        prior = c.need("receipt", digest([r["id"], usage["replaces"]]))
        require(prior["attempt"] == r["id"], "correction_scope")
        require(not any(x["attempt"] == r["id"] and x["usage"].get("replaces") == usage["replaces"]
                        for x in c.all("receipt")), "superseded_receipt")
    for k in (*KINDS, "seconds", "compute", "cash", "fee", "storage", "quota", "sequence", "ci", "services"):
        if k in usage and usage[k] is not None:
            require(numeric(usage[k]), "invalid_usage", k)
    c.put("receipt", key, dict(attempt=r["id"], source=source, usage=usage, actor=c.actor))
    if not terminal and r["status"] == "reserved":
        return r
    receipts = [x for x in c.all("receipt") if x["attempt"] == r["id"]]
    removed = {x["usage"].get("replaces") for x in receipts}
    lines = {}
    known = {x["source"] for x in receipts}
    unresolved = set()
    for row in receipts:
        u = row["usage"]
        if u.get("included_in") and u["included_in"] not in known:
            unresolved.add(u["included_in"])
        if u.get("included_in") or row["source"] in removed:
            continue
        model = u.get("model") or r["model"]
        if "sequence" in u:
            stream = (u.get("stream", "session"), model)
            if stream in lines and lines[stream]["sequence"] == u["sequence"]:
                require(lines[stream] == u, "cumulative_conflict")
            if stream in lines and lines[stream]["sequence"] >= u["sequence"]:
                continue
        else:
            stream = row["source"]
        lines[stream] = u
    sums, inferred = {}, {}
    subtotal, unpriced = 0, []
    total = {}
    complete = False
    gaps = 0
    for u in lines.values():
        if u.get("inferred"):
            for k in KINDS:
                if numeric(u.get(k)):
                    inferred[k] = inferred.get(k, 0) + u[k]
            gaps += 1
        counts = {k: u[k] for k in KINDS if numeric(u.get(k)) and not u.get("inferred")}
        if u.get("includes_read") and "input" in counts:
            counts["input"] -= counts.get("read", 0)
            require(counts["input"] >= 0, "cache_overlap")
        if counts:
            charge = equivalent(counts, u.get("model") or r["model"], r["forecast"]["pricing"])
            if charge is None:
                unpriced.append(u.get("model") or r["model"])
            else:
                subtotal += charge
            full = {"input", "output"} <= counts.keys()
            complete |= full
            gaps += int(not full)
            for k, n in counts.items():
                sums[k] = sums.get(k, 0) + n
        for k in ("cash", "fee", "seconds", "compute", "storage", "quota", "ci", "services"):
            if numeric(u.get(k)):
                total[k] = total.get(k, 0) + u[k]
    if terminal:
        r["elapsed"] = max(0, now() - r["at"])
        r["observed"] = {k: usage.get(k) for k in ("model", "effort", "version", "outcome")}
        r["mismatch"] = bool(
            r["requested"]["mandatory"]
            and any(r["requested"].get(k) and usage.get(k) != r["requested"][k] for k in ("model", "effort"))
        )
    elapsed = max(total.get("seconds", 0), r["elapsed"])
    debit = dict(
        cash=total.get("cash", r["limits"]["cash"]),
        seconds=elapsed,
        compute=total.get("compute", elapsed),
        storage=max(total.get("storage", 0), r.get("peak_storage", 0)),
        quota=max(1, total.get("quota", 1)),
        experiments=r["limits"]["experiments"],
    )
    r.update(
        status="settled",
        debit=debit,
        usage=sums,
        inferred=inferred,
        category_coverage={k: ("mixed" if k in inferred and k in sums else "inferred" if k in inferred
                               else "reported" if k in sums else "unknown") for k in KINDS},
        actual=total,
        equivalent=subtotal,
        unpriced=unpriced,
        missing_sources=sorted(unresolved),
        coverage="reported" if complete and not gaps and not unresolved else "partial" if sums else "unknown",
        overrun=[k for k in debit if debit[k] > r["limits"][k]],
    )
    result = c.put("reservation", r["id"], r)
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
    t = c.need("ticket", a["ticket"])
    group = [
        x
        for x in c.all("reservation")
        if x["ticket"] == t["id"] or (a.get("family") and "ticket:" + t["id"] in x["scopes"])
    ]
    unknown = [x["id"] for x in group if x.get("coverage") != "reported" or x.get("unpriced")]
    usd = sum(x.get("equivalent", 0) for x in group)
    original = t.get("forecast", {})
    plan = t.get("frozen") or t.get("reforecast") or original
    intake = original.get("api_equivalent")
    family = [t]
    if a.get("family"):
        tickets = c.all("ticket")
        for member in family:
            family.extend(x for x in tickets if x.get("parent") == member["id"])
    remaining = []
    for member in family:
        if member["state"] in ("completed", "closed", "cancelled", "rejected"):
            continue
        estimate = member.get("reforecast") or member.get("frozen") or member.get("forecast", {})
        if a.get("family") and any(x.get("parent") == member["id"] for x in family):
            continue  # Scope of a split feature is represented by the leaf plans.
        remaining.append(estimate.get("api_equivalent"))
    to_go = None if None in remaining else sum(remaining)
    estimate = plan.get("api_equivalent")
    return dict(
        ticket=t["id"],
        attempts=len(group),
        forecast=plan,
        intake=original,
        intake_variance=None if unknown or not intake or not group else round(usd / intake - 1, 8),
        remaining_usd=to_go,
        projected_usd=None if unknown or to_go is None else usd + to_go,
        projection_basis="measured plus full remaining scope of each unfinished leaf",
        measured_subtotal=usd,
        unknown=unknown,
        variance=None if unknown or not estimate or not group else round(usd / estimate - 1, 8),
        tallies={
            k: sum(x.get("actual", {}).get(k, 0) for x in group) for k in ("fee", "cash", "ci", "services")
        },
        unconfirmed_cash=[x["id"] for x in group if x["metered"] and "cash" not in x.get("actual", {})],
        committed={k: sum(x["debit"][k] for x in group) for k in LIMITS},
    )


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
    require(state.get("action") not in ("freeze_missing_measurement", "admission_control"), "import_deferred")
    size = min(state["current"], len(rows))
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
            1 <= a["floor"] <= a["max"] <= 32 and a["rate"] > 0 and a["startup"] >= 0 and a["cooldown"] > 0,
            "invalid_floor",
        )
        return c.put(
            "capacity", key, dict(a, current=a["floor"], changed=0, low=0, cost=0), a.get("expected", 0)
        )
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
        for count in range(state.get("minimum", state["floor"]), min(state["max"], len(a["rows"]))+1):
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
                floor = count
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
                         startup=measured["startup"], rate=rate/floor, prior=max(floor,n))
            if n < floor:
                state["changed"] = now()
        return c.put("capacity", key, dict(state, measured=measured), a["expected"])
    sampled = a.get("at", now())
    require(type(sampled) is int and sampled <= now() and sampled >= state.get("sampled", 0),
            "out_of_order_sample")
    state["sampled"] = sampled
    target, action = n, "freeze_missing_measurement"
    if now() - sampled > state["cooldown"]:
        action = "freeze_missing_measurement"
    elif a.get("healthy") is False:
        target, action = state.get("prior", n), "restore"
        state["low"] = 0
    elif all(numeric(a.get(k)) for k in ("arrival", "saturation")) and a.get("healthy"):
        demand = a["arrival"]
        if a.get("remaining"):
            demand += a["remaining"] / max(1, a["deadline"] - now() - state["startup"])
        load = demand / (state["rate"] * n)
        state["low"] = state["low"] + 1 if load < 0.3 else 0
        if a["saturation"] > 0.8:
            action = "admission_control"
        elif now() - state["changed"] < state["cooldown"]:
            action = "cooldown"
        elif load > 0.8:
            if n < state["max"] and state.get("splittable", True):
                target, action = n + 1, "expand"
            else:
                action = "admission_control"
        elif state["low"] >= 3 and n > state["floor"]:
            target, action = n - 1, "reduce"
        else:
            action = "hold"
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
            a.get("mode", "economical") in MODES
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
        return economy_replay.handle(c, op, a)
    return economy_learn.handle(c, op, a)


def maintain(c):
    return economy_learn.maintain(c)


def lessons(c, ticket):
    return economy_learn.lessons(c, ticket)


import economy_learn
import economy_replay

OPS.update(economy_replay.OPS)
OPS.update(economy_learn.OPS)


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
