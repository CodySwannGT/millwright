"""Mission readiness is a current evidence query. Only reconciliation creates work."""

from collections import Counter

import blind_checks
import delivery_readiness
import guardrail_outcome
import knowledge
import machine_room
import standing
from core import Error, canonical, digest, now, require, safe, uid
from operations import READINESS as OPS

OPERATIONS = {"intake", "delivery", "automation", "worker", "integration"}
OUTCOMES = {"objective", "experiment", "factory"}
NAMED = {"instrumentation", "effort", "feedback", "path", "proxy", "capability", "worker", "integration", "objective", "experiment", "decision", "check", "measurement", "guardrail"}


def validate(a):
    require(set(a) <= {"project", "id", "title", "needs", "expected"}, "invalid_mission")
    key = safe(a.get("id"))
    require(not key.startswith("auto-") and isinstance(a.get("title"), str)
            and a["title"].strip() and len(a["title"]) <= 300, "invalid_mission")
    needs = a.get("needs")
    require(isinstance(needs, list) and 1 <= len(needs) <= 32, "invalid_needs")
    for item in needs:
        require(isinstance(item, dict) and isinstance(item.get("kind"), str), "invalid_need")
        kind = item["kind"]
        require(kind in OPERATIONS | OUTCOMES | NAMED | {"embedded", "environment"}, "invalid_need")
        keys = {"kind"}
        if kind in NAMED:
            safe(item.get("id"))
            keys.add("id")
        if kind == "instrumentation":
            safe(item.get("route"))
            safe(item.get("metric"))
            keys.update(("route", "metric"))
        if kind == "effort":
            require(item["id"] in ("measured", "scored") and type(item.get("sample")) is int
                    and 1 <= item["sample"] <= 500, "invalid_need")
            keys.add("sample")
        if kind == "feedback":
            require(item["id"] in ("predicted", "measured", "priced", "handoff", "external", "confirmed")
                    and type(item.get("sample")) is int and 1 <= item["sample"] <= 500, "invalid_need")
            keys.add("sample")
        if kind == "proxy":
            require(safe(item.get("outcome")) != item["id"], "invalid_need")
            keys.add("outcome")
        if kind in ("capability", "path"):
            safe(item.get("environment"))
            keys.add("environment")
            if kind == "capability" and "expect" in item:
                require(item["expect"] in ("required", "restricted"), "invalid_need")
                keys.add("expect")
        if kind == "guardrail":
            from guardrail_questions import AREAS

            require(item["id"] in AREAS, "invalid_need")
        if kind == "measurement":
            import metrics
            import metric_events

            require(
                item["id"] in metrics.catalog()
                and item["id"] not in metric_events.INSTALLATION
                and item.get("scope", "local") in ("local", "client"),
                "invalid_measure",
            )
            for field in ("freshness", "min_sample"):
                require(type(item.get(field, 1)) is int and item.get(field, 1) > 0, "invalid_measure")
            if "producers" in item:
                producers = item["producers"]
                require(
                    item.get("scope") == "client"
                    and isinstance(producers, list)
                    and 1 <= len(producers) <= 32
                    and all(safe(value) for value in producers)
                    and len(set(producers)) == len(producers),
                    "invalid_measure",
                )
            if "unit" in item:
                require(item["unit"] == metrics.catalog()[item["id"]][0], "invalid_measure")
            if "filters" in item:
                filters = item["filters"]
                require(
                    isinstance(filters, dict)
                    and len(filters) <= 10
                    and all(safe(k) and safe(v) for k, v in filters.items()),
                    "invalid_measure",
                )
            keys.update(item.keys() & {"scope","freshness","min_sample","unit","producers","filters"})
        if kind == "integration" and "action" in item:
            safe(item["action"])
            keys.add("action")
        require(set(item) == keys, "invalid_need")
    require(len(set(map(canonical, needs))) == len(needs), "duplicate_need")
    require(type(a.get("expected", 0)) is int and a.get("expected", 0) >= 0, "stale_revision")


def definitions(c, p):
    project = p["id"]
    declared = [m for m in c.all("mission") if m["project"] == project and m["active"]]
    result = [dict(m, id=m["name"]) for m in declared]
    measured = {n["id"] for m in declared for n in m["needs"] if n["kind"] in ("objective", "experiment")}
    direct = {n["id"] for m in declared for n in m["needs"] if n["kind"] == "objective"}
    for obj in c.all("objective"):
        if obj["project"] == project and obj["id"] not in (direct if obj.get("standing") else measured):
            result.append(dict(id="auto-" + digest(obj["id"])[:20], rev=obj["rev"],
                               title="Measure " + obj["id"], needs=[dict(kind="objective", id=obj["id"])]))
    decisions = {n["id"] for m in declared for n in m["needs"] if n["kind"] == "decision"}
    for q in c.all("question"):
        if q["project"] == project and q["state"] == "pending" and q["rule"] not in decisions:
            decisions.add(q["rule"])
            result.append(dict(id="auto-" + digest(["decision", q["rule"]])[:20], rev=q["rev"],
                               title="Resolve " + q["rule"], needs=[dict(kind="decision", id=q["rule"])]))
    if not declared:
        result.insert(0, dict(id="auto-project", rev=p["rev"], title="Receive work and deliver changes",
                              needs=[dict(kind="intake"), dict(kind="delivery")]))
    if not any(n["kind"] in OUTCOMES for m in result for n in m["needs"]):
        result.append(dict(id="auto-outcome", rev=0, title="Establish how to measure improvement",
                           needs=[dict(kind="discovery")]))
    return result


def row(state, reason, owner, action, **evidence):
    return dict(state=state, reason=reason, owner=owner, next=action, evidence=evidence)


def assess(c, p, n, observations):
    kind = n["kind"]
    if kind == "effort":
        import prospective
        summary = prospective.report(c, p["id"])
        evidence = {k: summary[k] for k in ("started", "measured", "scored", "states")}
        if summary[n["id"]] < n["sample"]:
            return [row("partial", "effort_gap", "agent",
                        "Inspect effort.report for gaps. Enroll future work before coding and verify delivery.",
                        **evidence)]
        return [row("ready", "effort_sample", "none", "Check for missing and abandoned work.", **evidence)]
    if kind == "feedback":
        import feedback
        record = feedback.coverage(c, p["id"], n["sample"])
        if record["sample"] < n["sample"]:
            return [row("unknown", "feedback_sample", "none",
                        "Wait for more completed work before inferring coverage.", **record)]
        if record[n["id"]] != record["sample"]:
            return [row("partial", "feedback_missing", "agent",
                        "Inspect feedback.report and the original receipts. Repair future collection without guessing.",
                        **record)]
        return [row("ready", "feedback_present", "none", "Audit quality on independent cases.", **record)]
    if kind in ("path", "proxy", "instrumentation"):
        import feedback_readiness
        if kind == "instrumentation":
            return [feedback_readiness.instrumentation(c, p, n, observations)]
        if kind == "path":
            return [feedback_readiness.pathway(c, p, n)]
        return [feedback_readiness.proxy(c, p, n, observations)]
    if kind == "measurement":
        import metrics
        return [metrics.check(c,p,n)]
    if kind == "environment":
        return [delivery_readiness.assess(c, p)]
    if kind == "embedded":
        import readiness_inventory
        return readiness_inventory.embedded(c, p)
    if kind == "capability":
        import capabilities
        return [capabilities.assess(c, p, n)]
    if kind in OPERATIONS:
        import readiness_operations
        return readiness_operations.assess(c, p, n)
    if kind in OUTCOMES:
        import readiness_outcomes
        return readiness_outcomes.assess(c, p, n, observations)
    if kind == "discovery":
        inventory = c.get("index", p["id"], {})
        return [row("unknown", "outcomes_undefined", "agent",
                    "Inventory existing signals, propose a meaningful outcome and verify its source and baseline.",
                    managed=p["managed"], repositories=len(p["mirrors"]), index=inventory.get("rev"))]
    if kind == "decision":
        import intent
        rule = n["id"]
        current = knowledge.governing(c, rule, p["id"])
        spec = p["policy"].get("intent", {}).get(rule)
        pending = intent.pending(c, p["id"], rule)
        if pending:
            return [row("blocked", "decision_pending", "human",
                        "Answer the pending decision through its authorized channel.", question=pending[0]["id"])]
        if current and (not spec or len(intent.known(spec, current)) == len(spec["fields"])):
            return [row("ready", "decision_current", "none", "", revision=current["rev"])]
        return [row("unknown", "decision_unresolved", "agent",
                    "Inspect governing sources and ask only for the missing material decision.")]
    # A project-specific capability can be established by an ordinary protected check.
    import delivery
    binding = c.get("verified", p["id"], {})
    proof = c.get("verification", binding.get("verification"), {})
    manifest = proof.get("manifest", {})
    try:
        current = bool(binding) and delivery.heads(p) == binding["pins"]
    except (Error, OSError):
        current = False
    if (current and proof.get("project") == p["id"] and proof.get("passed") and proof["verifier"] == c.instance
            and manifest.get("policy") == digest(p["policy"])
            and manifest["pins"] == binding["pins"]
            and manifest["intent"] == knowledge.pins(c, c.need("ticket", proof["ticket"]))
            and n["id"] in proof["review"]["accepted"]):
        return [row("ready", "verified_check", "none", "", run=proof["run"], pins=manifest["pins"])]
    return [row("unknown", "check_unverified", "agent",
                "Register or run the protected check on the current project revision and verify the result.")]


def state(rows):
    states = {x["state"] for x in rows}
    if states == {"restricted"}:
        return "restricted"
    states.discard("restricted")
    if "blocked" in states:
        return "blocked"
    if states == {"ready"}:
        return "ready"
    return "unknown" if not states or states == {"unknown"} else "partial"


def report(c, p, selected=None, observations=None, only=None):
    import readiness_outcomes
    observations = observations or readiness_outcomes.measurements(c)
    missions, cache, actions, references = [], {}, {}, {}
    covered = None
    declared = definitions(c, p)
    env = dict(kind="environment")
    if only is None:
        cache[canonical(env)] = [delivery_readiness.assess(c, p)]
    restricted = {(n["id"], n["environment"]) for m in declared for n in m["needs"]
                  if n["kind"] == "capability" and n.get("expect") == "restricted"}
    for m in declared:
        if selected and selected != m["id"]:
            continue
        checks = []
        needs = m["needs"]
        if (only is None and env not in needs and dict(kind="delivery") in needs
                and cache[canonical(env)][0]["reason"] != "environment_not_requested"):
            needs = [*needs, env]
        for need in needs:
            if only is not None and (need["kind"] != "objective" or need["id"] not in only):
                continue
            key = canonical(need)
            if key not in cache:
                if (need["kind"] in ("capability", "path") and need.get("expect") != "restricted"
                        and (need["id"], need["environment"]) in restricted):
                    cache[key] = [row("blocked", "conflicting_expectations", "human",
                                      "Resolve conflicting mission requirements. Keep the restriction in force.")]
                elif need["kind"] == "guardrail":
                    import guardrails
                    covered = covered or guardrails.coverage(c, p)
                    cache[key] = guardrails.mission(covered, need["id"])
                elif need["kind"] == "discovery" and guardrail_outcome.asked(c, p):
                    import guardrails
                    covered = covered or guardrails.coverage(c, p)
                    found = guardrail_outcome.mission(covered)
                    cache[key] = [found] if found else assess(c, p, need, observations)
                else:
                    cache[key] = assess(c, p, need, observations)
            for observation in cache[key]:
                check = dict(need, **observation)
                checks.append(check)
                if check["owner"] not in ("human", "agent"):
                    continue
                kind, name = need["kind"], need.get("id")
                if kind == "intake" and p.get("tracker"):
                    kind, name = "integration", check["evidence"].get("route", p["tracker"])
                if kind == "automation" and check["reason"].startswith("worker_"):
                    kind, name = "worker", "local"
                monitored = check["evidence"].get("measurement", {}).get("standing")
                if kind == "experiment" and "treatment" not in check["evidence"] and (
                        not monitored or check["evidence"].get("baseline_gap")):
                    # Missing experiment authority is a separate human decision.
                    kind = "objective"
                scope = need.get("environment") or need.get("outcome") or need.get("sample") or check.get("action")
                if kind == "embedded" and "proposal" in check["evidence"]:
                    # Retain a single episode per repository and reason, including
                    # across unrelated commits, holds and declined proposals.
                    scope = check["evidence"]["proposal"]["repository"]
                if kind == "instrumentation":
                    scope = [need["route"], need["metric"]]
                identity = digest([p["id"], kind, name, scope, check["reason"]])
                if kind == "objective" and monitored:
                    # Keep one investigation while the signal goes stale, until verified recovery.
                    identity = digest([p["id"], "standing", name, check["evidence"]["revision"]])
                if identity not in actions:
                    public = {k: v for k, v in check.items() if k != "evidence"}
                    if monitored:
                        public["kind"] = kind
                    if check["reason"] == "decision_pending":
                        public["question"] = check["evidence"]["question"]
                    actions[identity] = dict(public, missions=[])
                    references[identity] = []
                references[identity].append(check)
                action = actions[identity]
                if m["id"] not in action["missions"]:
                    action["missions"].append(m["id"])
                prior = c.get("mission_gap", identity)
                if prior and prior.get("active") and prior.get("ticket"):
                    check["ticket"] = action["ticket"] = prior["ticket"]
        if only is not None and not checks:
            continue
        missions.append(dict(id=m["id"], title=m["title"], rev=m["rev"], state=state(checks), checks=checks))
    require(missions or only is not None, "missing_mission")
    result = dict(project=p["id"], state=state(missions), missions=missions,
                  human=[x for x in actions.values() if x["owner"] == "human"],
                  agent=[x for x in actions.values() if x["owner"] == "agent"])
    if only is None:
        result["environment"] = cache[canonical(env)][0]
        if blind := blind_checks.of(p["policy"]):
            result["never_pass"] = blind
    return result, actions, references


def reconcile(c, p, *, create=True, only=None, ingest=False, observations=None):
    """Track one open episode per cause, even when several missions share it."""
    import work
    project = p["id"]
    active = {g["id"]: g for g in c.all("mission_gap") if g["project"] == project and g["active"]}
    if only is not None:
        active = {k: g for k, g in active.items() if g["action"]["kind"] == "objective"
                  and g["action"].get("id") in only}
    if not create and not active:
        return
    result, actions, references = report(c, p, only=only, observations=observations)
    # A stale or incomplete mirror is neither recovery nor a new proposal.
    # Preserve prior tickets (including holds and dismissals) until a complete
    # comparison or an explicit mission change resolves the episode.
    uncertain = any(action["kind"] == "embedded" and "proposal" not in references[key][0]["evidence"]
                    for key, action in actions.items())
    for key, gap in active.items():
        if key in actions or (uncertain and gap["action"]["kind"] == "embedded"):
            continue
        ticket = c.get("ticket", gap.get("ticket"))
        if ticket and ticket["rev"] == 1 and not ticket["authorized"] and ticket["state"] == "submitted":
            work.transition(c, ticket, "cancelled", "readiness gap no longer present")
        if gap.get("advice"):
            task = c.need("ticket", gap["advice"])
            if task["state"] == "submitted" and task["rev"] == 1:
                work.transition(c, task, "cancelled", "standing outcome recovered or replaced", authorized=False)
        c.put("mission_gap", key, dict(gap, active=False), gap["rev"])
    for key, action in actions.items():
        if uncertain and action["kind"] == "embedded":
            continue
        info = {k: v for k, v in action.items() if k != "ticket"}
        prior = active.get(key)
        check = next((r for r in references[key] if r["kind"] == "objective"), references[key][0])
        watched = (action["kind"] == "objective" and check["evidence"].get("measurement", {}).get("standing"))
        if watched and not prior and (action["reason"] == "sample_incomplete" or (
                ingest and action["reason"] == "measurements_missing")):
            continue
        if not create and not prior:
            continue
        ticket = (prior or {}).get("ticket")
        if not prior and action["owner"] == "agent":
            subject = action["kind"] + (" " + action["id"] if "id" in action else "")
            if action["kind"] in ("capability", "path"):
                subject += " in " + action["environment"]
            # No claim rights, write scope, tracker link or execution profile are delegated by a gap.
            title = ("Investigate standing " + subject if watched else
                     "Restore " + subject + " · " + action["reason"])
            request = dict(project=project, kind="readiness", source="mission.scan", dedup=uid(), title=title,
                           value="Unblock " + ", ".join(action["missions"]),
                           instructions=action["next"], scope=[], authorized=False,
                           acceptance=["Verify " + subject + " through mission.status",
                                       "Confirm the original evidence gap is closed"])
            if action["kind"] == "embedded" and "proposal" in check["evidence"]:
                import readiness_inventory
                request.update(readiness_inventory.upgrade_request(check))
            refresh = request.pop("embedded_refresh", None)
            task = work.submit(c, request, embedded_refresh=refresh)
            ticket = task["id"]
            action["ticket"] = ticket
            for check in references[key]:
                check["ticket"] = ticket
        advice = (prior or {}).get("advice")
        if create and watched and ticket and not advice:
            advice = standing.queue_advice(c, dict(id=key, ticket=ticket), check)
        if prior and prior["action"] == info and prior.get("advice") == advice:
            continue
        gap = dict(project=project, active=True, action=info, ticket=ticket)
        if advice:
            gap["advice"] = advice
        c.put("mission_gap", key, gap)
    return result


def schedule(c):
    """Reconcile at most one enrolled project per tick, without holding up dispatch on a failed probe."""
    watches = c.all("mission_watch")
    if not watches:
        return
    watch = min(watches, key=lambda w: w["due"])
    c.wake_by(watch["due"])
    if watch["due"] > now():
        return
    project = watch["id"]
    c.put("mission_watch", project, dict(due=now() + 300))
    c.db.execute("SAVEPOINT mission_watch")
    try:
        declared = any(m["project"] == project and m["active"] for m in c.all("mission"))
        only = None if declared else {o["id"] for o in c.all("objective")
                                     if o["project"] == project and o.get("standing")}
        reconcile(c, c.need("project", project), only=only)
    except (Error, OSError, ValueError, TypeError, KeyError) as exc:
        c.db.execute("ROLLBACK TO mission_watch")
        c.event("mission.deferred", project, dict(reason=exc.code if isinstance(exc, Error) else type(exc).__name__))
    finally:
        c.db.execute("RELEASE mission_watch")
    # A cohort can mature without new input even on ticks that dispatch work.
    # Rollback may commit, so it must run outside the mission savepoint.
    pending = c.get("deployment", project, {}).get("pending")
    if pending:
        import economy_learn
        try:
            economy_learn.protect_exposure(c, project)
        except Error as exc:
            c.db.rollback()
            c.lock()
            c.event("recovery.error", pending, dict(reason=exc.code))


def qualification_project(c, p):
    # Tie the disposable decision to the exact claim. Ticket causes change
    # during recovery and can also be supplied by an operator.
    if not p.get("managed") or p.get("tracker"):
        return False
    d = c.get("decision", p["id"], {})
    if d.get("scope") != "disposable" or d.get("project") != p["id"] or not isinstance(d.get("source"), str):
        return False
    q = c.get("question", d["source"], {})
    ids = q.get("tickets")
    if (q.get("evidence") != ["commission"] or not isinstance(ids, list)
            or len(ids) != 1 or not isinstance(ids[0], str)):
        return False
    t = c.get("ticket", ids[0], {})
    if (t.get("project") != p["id"] or t.get("state") not in ("completed", "suspended")
            or t.get("attempt") or t.get("tries") != 1 or not isinstance(t.get("last_attempt"), str)):
        return False
    a = c.get("attempt", t["last_attempt"], {})
    # Restore can change a project's revision when relocating its mirrors.
    if (a.get("ticket") != ids[0] or a.get("state") != t["state"]
            or a.get("version") != t.get("version", 0)):
        return False
    if "commission" in a:
        return a["commission"] is True
    # Older workers recorded their proof bundle only on qualification finish.
    proofs = t.get("proofs")
    return (t.get("cause") == a.get("reason") == "qualification"
            and isinstance(proofs, list) and bool(proofs)
            and all(isinstance(r, dict) and isinstance(r.get("candidate"), str)
                    and c.get("candidate", r["candidate"], {}).get("attempt") == a["id"] for r in proofs))


def workloads(c):
    projects = c.all("project")
    probes = {p["id"] for p in projects if qualification_project(c, p)}
    if not probes:
        return projects
    # A project that acquired real work must stay in the inventory.
    counts = Counter(t["project"] for t in c.all("ticket"))
    # An objective or a pending decision is itself a mission even without a declaration.
    for kind in ("mission", "objective"):
        probes.difference_update(m["project"] for m in c.all(kind))
    probes.difference_update(q["project"] for q in c.all("question") if q["state"] == "pending")
    return [p for p in projects if p["id"] not in probes or counts[p["id"]] != 1]


def handle(c, op, a):
    require(c.role == "owner", "denied")
    if op == "product.discover":
        import feedback_readiness
        import readiness_outcomes
        require(set(a) == {"project"}, "invalid_scope")
        project = c.need("project", safe(a["project"]))
        return feedback_readiness.discover(c, project, readiness_outcomes.measurements(c, as_of=now()))
    if op == "mission.portfolio":
        require(set(a) <= {"owner"} and a.get("owner", "human") in ("human", "agent"), "invalid_owner")
        owner = a.get("owner", "human")
        import readiness_outcomes
        observations = readiness_outcomes.measurements(c)
        return [dict(project=p["id"], **item) for p in workloads(c)
                for item in report(c, p, observations=observations)[0][owner]]
    p = c.need("project", safe(a.get("project")))
    project = p["id"]
    if op == "mission.status":
        require(set(a) <= {"project", "id", "guardrails"} and type(a.get("guardrails", False)) is bool,
                "invalid_mission")
        from delivery_transport import announcement_readbacks
        result = report(c, p, safe(a["id"]) if "id" in a else None)[0]
        if "id" not in a:
            result["announcement_readbacks"] = announcement_readbacks(c, project)
            result.update(machine_room.pointer(c))
        if a.get("guardrails"):
            import guardrails
            result["guardrails"] = guardrails.report(c, p)
        return result
    if op == "mission.scan":
        require(set(a) == {"project"}, "invalid_mission")
        return reconcile(c, p)
    name = safe(a.get("id"))
    key = digest([project, name])
    if op == "mission.set":
        validate(a)
        m = c.put("mission", key, dict(name=name, project=project, title=a["title"].strip(),
                                       active=True, needs=a["needs"]), a.get("expected", 0))
    else:
        require(set(a) == {"project", "id", "expected"} and type(a["expected"]) is int, "invalid_mission")
        prior = c.need("mission", key)
        m = c.put("mission", key, dict(prior, active=False), a["expected"])
    standing.watch(c, project)
    reconcile(c, p, create=False)
    return dict(m, id=name)
