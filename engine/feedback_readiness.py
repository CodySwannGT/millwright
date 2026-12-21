"""Find gaps in the path from observation to work to measured product effect."""
from collections import Counter

import capabilities
import readiness_operations as operations
import readiness_outcomes as outcomes
import standing
from core import digest
from readiness_operations import result


def pathway(c, p, need):
    tracker = p.get("tracker")
    if not tracker:
        return result("blocked", "tracker_required", "human",
                      "Select the authorized tracker for this path or retain local intake only.")
    sync, = operations.integration(c, p, tracker, "sync")
    if sync["state"] != "ready":
        return sync
    key = capabilities.key(p["id"], need["id"], need["environment"])
    binding = c.get("capability", key)
    if not binding or binding["source"]["kind"] != "gateway":
        return result("unknown", "path_unverified", "agent",
                      "Find an independent observer for this path. Escalate missing provider consent to its owner.")
    observation = capabilities.gateway(c, binding)
    if observation["state"] != "ready":
        return observation
    witness = c.need("capability_receipt", key)["data"].get("delivery")
    if not witness:
        return result("unknown", "path_unverified", "agent",
                      "Verify source correlation, tracker readback, replay and a negative control.")
    route = c.need("route", tracker)
    if witness["tracker"] != tracker or witness["revision"] != route["rev"]:
        return result("partial", "path_changed", "agent", "Verify the current tracker and revision.")
    if witness["matches"] != 1 or not witness["deduplicated"] or not witness["filtered"]:
        return result("blocked", "path_control_failed", "agent",
                      "Investigate missed, duplicate or below-threshold issues before relying on this path.")
    source = c.get("source", witness["source"], {})
    t = c.get("ticket", source.get("ticket"), {})
    if (source.get("route") != tracker or t.get("project") != p["id"] or t.get("dispute")
            or t.get("external") != source.get("external") or t.get("tracker_revision") != source.get("revision")
            or witness["source"] != digest([p["id"], source.get("external")])):
        return result("partial", "path_unlinked", "agent",
                      "Trace the witnessed tracker issue to a current imported ticket in this project.")
    return result("ready", "path_observed", "none", "Check again after a configuration change.",
                  event=witness["event"], linked_ticket=t["id"], source=source["id"],
                  tracker=tracker, revision=route["rev"], **observation["evidence"])


def population(c, o, measurement):
    period = measurement["standing"]
    start, end = period["start_exclusive"], period["end_inclusive"]
    rows = [r for r in standing.rows(c, o, start) if r["cohort"] == o["cohort"]
            and not r.get("experiment")]
    if standing.numeric(o):
        kind = o["metric"]
    else:
        rows, _, _ = standing.rate_window(o, rows, start, end)
        kind = "exposure"
    return {(r["release"], r["subject"]) for r in rows if r["kind"] == kind}


def proxy(c, p, need, observe):
    pair = [c.get("objective", name, {}) for name in (need["id"], need["outcome"])]
    if not all(o.get("project") == p["id"] and o.get("standing") for o in pair):
        return result("unknown", "proxy_undefined", "agent",
                      "Define both standing measures with a baseline, population and harm checks.")
    left, right = pair
    if left["cohort"] != right["cohort"] or left["metric"] == right["metric"]:
        return result("partial", "proxy_incomparable", "agent",
                      "Identify distinct measures for the same eligible cohort.")
    rows = [observe(o) for o in pair]
    data = dict(revisions=[o["rev"] for o in pair], states=[r["state"] for r in rows])
    if "guardrail" in data["states"]:
        return result("blocked", "proxy_harm", "agent", "Investigate the guardrail before further optimization.", **data)
    if data["states"] != ["measured", "measured"]:
        return result("partial", "proxy_incomplete", "agent",
                      "Check source freshness, missing exposures, denominators and maturation.", **data)
    a, b = [population(c, o, r) for o, r in zip(pair, rows)]
    data.update(only_proxy=len(a-b), only_outcome=len(b-a), overlap=len(a & b),
                gains=[outcomes.gain(o, r["estimate"], o["baseline"]) for o, r in zip(pair, rows)])
    if not a or a != b:
        return result("partial", "proxy_population_gap", "agent",
                      "Compare the missing people and releases. Include abandonments and check window boundaries.",
                      **data)
    if data["gains"][0] > 0 and data["gains"][1] <= 0:
        return result("blocked", "proxy_divergence", "agent",
                      "The proxy improved without a better product result. Challenge it with a protected comparison.",
                      **data)
    return result("ready", "proxy_observed", "none",
                  "Continue checking alignment. This observation cannot establish causation.", **data)


def instrumentation(c, p, need, observe):
    o = c.get("objective", need["id"])
    if not o or o["project"] != p["id"] or not o.get("standing"):
        return result("unknown", "instrumentation_missing", "agent",
                      "Propose a standing outcome for the intended population, denominator and harms.")
    if (o["source"], o["metric"]) != (need["route"], need["metric"]):
        return result("partial", "instrumentation_mismatch", "agent",
                      "Trace the source and metric to this objective before trusting coverage.")
    check, = outcomes.assess(c, p, dict(kind="objective", id=o["id"]), observe)
    if check["reason"] == "objective_drift":
        return result("ready", "instrumentation_observed", "none",
                      "Investigate the missed target through the objective mission.")
    if check["state"] != "ready":
        # The existing objective mission owns the repair and any harm investigation.
        return dict(check, owner="none")
    return check


def discover(c, p, observe):
    project = p["id"]
    signals = Counter((s["route"], s.get("metric"), s.get("disposition")) for s in c.all("signal")
                      if s.get("project") == project)
    needs = [n for m in c.all("mission") if m["project"] == project and m["active"] for n in m["needs"]]
    objectives = []
    for o in c.all("objective"):
        if o["project"] != project:
            continue
        check, = outcomes.assess(c, p, dict(kind="objective", id=o["id"]), observe)
        objectives.append(dict(id=o["id"], revision=o["rev"], metric=o["metric"], source=o["source"],
                               denominator=o["denominator"], state=check["state"], reason=check["reason"],
                               next=check["next"], standing=bool(o.get("standing"))))
    known = {(o["source"], o["metric"]) for o in objectives if o["standing"]}
    candidates = [
        dict(route=route, metric=metric, events=count,
             same_metric=[o["id"] for o in objectives if o["metric"] == metric],
             next="Verify who is eligible and compare with an independent product result before adoption.")
        for (route, metric, disposition), count in signals.most_common()
        if metric and (route, metric) not in known and disposition == "observation"
    ]
    return dict(project=project, tracker=p.get("tracker"), objectives=objectives,
                candidates=candidates[:50],
                instrumentation=[dict(n, **instrumentation(c, p, n, observe))
                                 for n in needs if n["kind"] == "instrumentation"],
                signals=[dict(route=k, metric=m, disposition=d, events=n) for (k,m,d), n in signals.most_common(50)],
                truncated=len(signals) > 50, paths=[n for n in needs if n["kind"] == "path"],
                comparisons=[dict(n, **proxy(c, p, n, observe)) for n in needs if n["kind"] == "proxy"],
                next="Review uncovered populations and potential proxies. Validate intent before setting a target."
                if objectives else "Inventory sources and propose a product outcome, denominator and harm check.",
                grants_execution=False)
