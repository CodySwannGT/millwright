"""Read-only operational evidence. No remote calls, probes, secret reads or admission grants."""

import json
import os
import stat

import project_extend
import trackers
from core import Error, digest, now


def result(state, reason, owner, step, **evidence):
    return dict(state=state, reason=reason, owner=owner, next=step, evidence=evidence)


def order(c, kind, key):
    # Context.put replaces records. Use its insertion order even for two
    # revisions in the same second, as Context.all and scheduler health do.
    row = c.db.execute("select rowid from records where kind=? and id=?", (kind, key)).fetchone()
    return row[0] if row else 0


def fresh(stamp, age):
    return type(stamp) is int and 0 <= now() - stamp <= age


def grant(c, p, ref, purpose, evidence, origin=None):
    g = c.get("grant", ref) if isinstance(ref, str) else None
    info = dict(evidence, purpose=purpose.split(":")[0])
    if not g or g["project"] != p["id"]:
        return result("blocked", "credential_missing", "human",
                      "Authorize a project-scoped credential with credential.grant.", **info)
    if not g["enabled"]:
        return result("blocked", "credential_disabled", "human",
                      "Review revocation before enrolling a replacement.", **info)
    if g["expires"] <= now():
        return result("blocked", "credential_expired", "human",
                      "Rotate the expired credential with credential.grant.", **info)
    if (g["action"] != purpose or "owner" not in g["actors"] or g.get("ticket") is not None
            or (origin is not None and origin != g.get("url"))):
        return result("blocked", "credential_scope", "human",
                      "Review the grant's actor, action, ticket and endpoint scope.", **info)
    try:
        meta = (c.home / "keys" / g["file"]).lstat()
        if (stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid() and meta.st_nlink == 1
                and not meta.st_mode & 0o077 and 0 < meta.st_size <= 65536):
            return None
    except OSError:
        pass
    return result("blocked", "credential_unavailable", "human",
                  "Re-enroll the missing or unsafe private file with credential.grant.", **info)


def broker_read(c, p, ref):
    problem = grant(c, p, ref, "read", {})
    if problem:
        return problem
    g = c.need("grant", ref)
    if not g.get("url"):
        return result("blocked", "credential_scope", "human",
                      "Approve a fixed endpoint for the project read grant.")
    read = c.get("broker_read", digest([p["id"], ref]))
    retry = "Run credential.use for the authorized project read and inspect the result."
    if not read or read["project"] != p["id"]:
        return result("unknown", "broker_read_unverified", "agent", retry)
    if read["grant_revision"] != g["rev"] or read["project_revision"] != p["rev"]:
        return result("partial", "broker_read_changed", "agent", retry)
    return _read_verdict(read, now())


def _read_verdict(read, at):
    status = read["status"]
    info = dict(observed=read["updated"], max_age=300, status=status)
    if not 0 <= at - read["updated"] <= info["max_age"]:
        return result("partial", "broker_read_stale", "agent",
                      "Refresh the authorized read with credential.use.", **info)
    if status in (401, 403):
        return result("blocked", "broker_read_denied", "human",
                      "Review endpoint authorization before retrying the read.", **info)
    if read["outcome"] == "redirect" or (status and 300 <= status < 400):
        return result("blocked", "broker_read_redirect", "human",
                      "Review the approved endpoint. Redirects are prohibited.", **info)
    if read["outcome"] == "vault":
        return result("blocked", "broker_vault_unavailable", "agent",
                      "Inspect local vault access and retry the authorized read after recovery.", **info)
    if read["outcome"] != "success" or not status or not 200 <= status < 300:
        return result("blocked", "broker_read_failed", "agent",
                      "Inspect service health and retry the authorized read after backoff.", **info)
    return result("ready", "broker_read_observed", "none", "Monitor the next authorized read.", **info)


def route_action(c, p, r, action):
    key = r["id"]
    info = dict(route=key, route_revision=r["rev"], action=action)
    if action == "notify" and r.get("preference") == "off":
        return result("blocked", "notifications_off", "human",
                      "Confirm notification consent before changing the route preference.", **info)
    if action in ("deployment", "actions") and (not r.get("nonproduction")
                                                or action == "actions" and r.get("cost") != "zero"):
        return result("blocked", "integration_authority", "human",
                      "Confirm the nonproduction target and any required zero-cost boundary.", **info)
    required = []
    if action in ("intake", "chat", "relay", "contain", "evidence"):
        required.append(("signing", "intake:"))
    if action not in ("intake", "chat", "contain", "evidence"):
        if not r.get("origin"):
            return result("blocked", "integration_origin_missing", "human",
                          "Confirm the endpoint and configure its origin.", **info)
        if r.get("github_app"):
            app = c.get("github_app", key)
            status = c.get("github_status", key, {})
            if not app or not app["enabled"] or not status.get("available") or status.get("binding_revision") != app["rev"]:
                return result("blocked", "github_unavailable", "agent",
                              "Inspect github.status and verify the gateway policy.", **info)
            if not fresh(status["updated"], 3600):
                return result("partial", "github_probe_stale", "agent",
                              "Check the current installation with github.status.", **info)
        elif r.get("auth") != "public":
            required.append(("credential", "integration:"))
    baseline = max(order(c, "project", p["id"]), order(c, "route", key))
    for name, prefix in required:
        problem = grant(c, p, r.get(name), prefix + key, info)
        if problem:
            return problem
        baseline = max(baseline, order(c, "grant", r[name]))
    poll = action in ("sync", "relay")
    retry = ("Run integrations.sync on the authorized route and inspect the result." if poll else
             "Inspect a new authorized delivery receipt for this action.")
    if poll:
        kind = "sync"
        receipt = c.get(kind, key)
        if receipt and receipt.get("complete") and (("count" in receipt) != (action == "sync")):
            receipt = None  # A relay poll is not a tracker snapshot.
    else:
        kind = "signal" if action == "intake" else "effect"
        rows = [x for x in c.all(kind) if x.get("route") == key and x["project"] == p["id"]
                and (kind == "signal" or x["action"] == action)]
        receipt = rows[-1] if rows else None
        if any(x["state"] == "uncertain" for x in rows if kind == "effect"):
            return result("blocked", "integration_uncertain", "agent",
                          "Reconcile unresolved effects before retrying any write.", **info)
    if not receipt:
        return result("unknown", "integration_unverified", "agent", retry, **info)
    info.update(observed=receipt["updated"], max_age=300)
    if kind == "signal":
        info.update(event_time=receipt.get("at"))
    if (order(c, kind, receipt["id"]) <= baseline
            or (kind == "effect" and receipt["revision"] != r["rev"])
            or (kind == "signal" and receipt["rev"] > 1)):
        return result("partial", "integration_changed", "agent", retry, **info)
    if ((poll and not receipt.get("complete")) or (kind == "effect" and receipt["state"] != "delivered")
            or (kind == "signal" and receipt["state"] == "poison")):
        if receipt.get("reason") in ("http_401", "http_403", "CREDENTIAL_SCOPE"):
            return result("blocked", "integration_denied", "human",
                          "Review provider authorization before another attempt.", **info)
        return result("blocked", "integration_failed", "agent",
                      "Inspect the failed operation and retry only after reconciliation and backoff.", **info)
    if not fresh(receipt["updated"], 300) or (kind == "signal" and not fresh(receipt.get("at"), 300)):
        return result("partial", "integration_stale", "agent", retry, **info)
    if receipt.get("quarantined"):
        return result("partial", "integration_quarantined", "agent",
                      "Inspect quarantined relay deliveries and repair the mapping.", **info)
    return result("ready", "integration_observed", "none", "Monitor the next authorized delivery.", **info)


def integration(c, p, key, action):
    route = c.get("route", key)
    if not route or route["project"] != p["id"]:
        return [result("blocked", "integration_missing", "human",
                       "Select and authorize a route belonging to this project.")]
    if not route["enabled"]:
        return [result("blocked", "integration_disabled", "human",
                       "Confirm consent before enabling the route with integrations.configure.", route=key)]
    if not route["actions"] or (action and action not in route["actions"]):
        return [result("blocked", "integration_action_missing", "human",
                       "Review the required action and authorize only its intended scope.", route=key)]
    actions = [action] if action else sorted(set(route["actions"]))
    return [dict(route_action(c, p, route, item), action=item) for item in actions]


def worker(c, p, key):
    if key != "local" and key not in p["policy"].get("workers", []):
        return result("blocked", "worker_scope", "human",
                      "Decide whether the worker belongs in this project's worker policy.")
    w = c.get("worker", key)
    if not w or not w["enabled"]:
        return result("blocked", "worker_unavailable", "human",
                      "Review enrollment and authorize an enabled worker.")
    info = dict(generation=w["generation"], observed=w["updated"])
    if key != "local" and not any(b["worker"] == key and b["generation"] == w["generation"]
                                  and b["expires"] > now() for b in c.all("binding")):
        return result("blocked", "worker_binding_missing", "human",
                      "Enroll the worker with a fresh invitation.", **info)
    proof = w.get("qualification", {})
    if (not w["qualified"] or proof.get("generation") != w["generation"]
            or not proof.get("readback") or not w.get("fingerprint")):
        return result("blocked", "worker_unqualified", "agent",
                      "Check worker prerequisites and run commission for this worker.", **info)
    # The dispatch fingerprint includes system capacity. Changing autonomous
    # mode alone also revises system, so compare slots at qualification.
    system = c.need("system", "instance")
    if order(c, "system", "instance") > order(c, "worker", key):
        row = c.db.execute("""select data from events where kind='system' and id='instance'
            and seq < (select max(seq) from events where kind='worker' and id=?)
            order by seq desc limit 1""", (key,)).fetchone()
        if not row or json.loads(row[0])["body"].get("slots") != system["slots"]:
            return result("blocked", "worker_capacity_changed", "agent",
                          "Run commission against the current capacity.", **info)
    info.update(max_age=86400)
    if not fresh(w["updated"], 86400):
        return result("partial", "worker_stale", "agent",
                      "Refresh qualification with commission fresh=true.", **info)
    if key != "local":
        return result("partial", "worker_liveness_unknown", "agent",
                      "Confirm remote availability before dispatch. Qualification is recorded.", **info)
    return result("ready", "worker_qualified", "none",
                  "Use the recorded qualification. Dispatch rechecks the runtime fingerprint.", **info)


def automation(c, p):
    s = c.need("system", "instance")
    if not s["autonomous"]:
        return [result("blocked", "automation_manual", "human",
                       "Keep manual operation or explicitly authorize autonomy with configure.")]
    if c.get("health_hold", "storage", {}).get("pause_rev"):
        return [result("blocked", "automation_storage_hold", "agent",
                       "Inspect health and relieve storage pressure before resuming.")]
    if s["paused"]:
        return [result("blocked", "automation_paused", "human",
                       "Review the pause and resume only when authorized.")]
    checks = [worker(c, p, "local")]
    row = c.db.execute("""select data from records where kind='schedule' and id glob 'scheduler-*'
                         order by rowid desc limit 1""").fetchone()
    job = json.loads(row[0]) if row else {}
    limit = c.get("health_policy", "limits", {}).get("max_idle", 60)
    info = dict(observed=job.get("time"), max_age=limit)
    if not job or order(c, "schedule", job["id"]) <= order(c, "system", "instance"):
        check = result("unknown", "scheduler_unobserved", "agent",
                       "Inspect the next supervised tick under the current configuration.")
    elif job.get("blocked"):
        check = result("blocked", job["blocked"], "agent", "Run commission. No autonomous work starts before it passes.",
                       **info)
    elif job["stage"] == "failed" or (job["stage"] not in ("success", "empty") and job["due"] < now()):
        check = result("blocked", "scheduler_failed", "agent", "Investigate the failed or overdue tick.", **info)
    elif job["stage"] not in ("success", "empty"):
        check = result("partial", "scheduler_running", "none", "Wait for the tick to finish.", **info)
    elif not fresh(job["time"], limit):
        check = result("partial", "scheduler_stale", "agent", "Inspect scheduler supervision and health.", **info)
    else:
        check = result("ready", "scheduler_observed", "none", "Monitor the next scheduled tick.", **info)
    return checks + [check]


def signed_record(c, r):
    # A receipt attests that activation verified the Ed25519 signature. Recheck
    # the small content-addressed blobs, never start a verifier or a container.
    try:
        for ref in [r["signer"], r["signature"]]:
            path = c.home / "artifacts" / ref
            if path.is_symlink() or path.stat().st_size > 4096:
                return False
            c.read(ref)
        return True
    except (Error, KeyError, OSError):
        return False


def readback_scope(c, p, d, r):
    # Include the signed manifest, signer, receipt and exact deployment generation.
    return digest([c.instance, p["id"], p["rev"], d, r])


def delivery(c, p, *, include_readback=True):
    import delivery as releases
    import knowledge

    if project_extend.unread(p):
        return result("blocked", "delivery_source_gap", "agent",
                      "Resolve missing source mirrors in the project inventory.")
    if "delivery_lane" in p or "lane_review" in p:
        import lane_policy
        reasons = lane_policy.drift(c, p)
        if reasons:
            return result("blocked", reasons[0], "agent",
                          "Read lanes.assess. Review branch evidence and reapprove the affected policy before delivery.",
                          branch=p["branch"], reasons=reasons)
    policy = p["policy"]
    remote = policy.get("remote_checks", [])
    checks = policy.get("checks", [])
    if (not isinstance(remote, list) or not isinstance(checks, list)
            or any(not isinstance(x, dict) or not isinstance(x.get("id"), str) for x in [*checks, *remote])
            or not isinstance(policy.get("required", []), list)
            or any(not isinstance(key, str) for key in policy.get("required", []))
            or not isinstance(policy.get("remote_target", {}), dict)):
        return result("blocked", "delivery_configuration", "agent",
                      "Review malformed check definitions and delivery target.")
    executors = {x["id"] for x in [*checks, *remote]}
    if policy.get("product"):
        executors.add("product")
    import delivery_readiness
    mandatory = set(policy.get("required", []))
    if delivery_readiness.contract(policy)["active"]:
        mandatory.discard(delivery_readiness.CONTROL)
    import delivery_rollout
    if delivery_rollout.CONTROL in mandatory:
        try:
            delivery_rollout.enabled(policy)
        except Error:
            return result("blocked", "progressive_unavailable", "agent", "Check rollout and observer support.")
        import assurance
        if not assurance.approval_valid(p, assurance.stored(c, p)):
            return result("blocked", "rollout_approval_required", "human",
                          "Review the rollout limits and approve the current assurance policy.")
        if "remote_target" in policy:
            observer = policy["telemetry"]
            problem = grant(c, p, observer["credential"], "telemetry:" + observer["source"], {})
            if problem:
                return problem
        mandatory.discard(delivery_rollout.CONTROL)
    if "code_review" in policy:
        import code_review
        if not code_review.binding(c, p):
            return result("blocked", "review_unavailable", "agent",
                          "Bind an independent reviewer before integration.")
        mandatory.discard(code_review.OPERATION)
    if (not executors and not policy.get("static_only")) or mandatory - executors:
        return result("blocked", "delivery_checks_missing", "agent",
                      "Identify the missing check executors and propose a project policy update.")
    baseline = order(c, "project", p["id"])
    targets = [("ci", spec) for spec in remote]
    if "remote_target" in policy:
        targets.append(("deploy", policy["remote_target"]))
    for purpose, target in targets:
        if purpose == "ci" and (target.get("no_charge") is not True or not target.get("cases")
                                or not target.get("verifier")):
            return result("blocked", "delivery_ci_scope", "human",
                          "Confirm the independent verifier, cases and no-charge authorization.")
        origin = target.get("origin")
        origin = origin.rstrip("/") if isinstance(origin, str) else ""
        if not origin:
            return result("blocked", "delivery_origin_missing", "human", "Approve a service endpoint.")
        problem = grant(c, p, target.get("credential"), purpose, {}, origin)
        if problem:
            return problem
        if purpose == "ci" and c.get("delivery_outage", target["credential"], {}).get("retry", 0) > now():
            return result("blocked", "delivery_outage", "agent",
                          "Review the CI failure and wait for retry eligibility.")
        baseline = max(baseline, order(c, "grant", target["credential"]))
    d = c.get("deployment", p["id"], {})
    if d.get("pending"):
        return result("partial", "delivery_pending", "agent", "Reconcile the pending deployment before promotion.")
    if not d.get("active"):
        return result("partial", "delivery_unproven", "agent",
                      "Verify a candidate and inspect the first authorized signed release.", external=bool(targets))
    r = c.get("release", d["active"], {})
    m = r.get("manifest", {})
    proof = c.get("verification", m.get("run"), {})
    if (r.get("project") != p["id"] or r.get("state") != "active" or digest(m) != d["active"]
            or not c.get("release_trust", r.get("signer"), {}).get("enabled")
            or not signed_record(c, r) or not proof.get("passed") or not m.get("artifact")
            or proof.get("verifier") != c.instance or proof.get("project") != p["id"]
            or r.get("receipt", {}).get("artifact") != m["artifact"]
            or not all(ref and (c.home / "artifacts" / ref).is_file()
                       for ref in [r["signer"], r.get("signature"), m["artifact"], *m["evidence"]])):
        return result("blocked", "delivery_evidence_missing", "agent",
                      "Inspect the signed manifest, verification and target receipt with release.readback.")
    info = dict(observed=r["updated"], max_age=86400, external=bool(targets))
    try:
        current = (m["pins"] == releases.heads(p)
                   and m["intent"] == knowledge.pins(c, c.need("ticket", m["ticket"])))
    except (Error, OSError):
        current = False
    activation = order(c, "release", r["id"])
    if not current or m["policy"] != digest(policy) or activation <= baseline:
        return result("partial", "delivery_changed", "agent",
                      "Revalidate the deployment against the current project and grants.", **info)
    # Restore rewrites paths and timestamps before recording the new writer.
    # Neither those edits nor a replayed response observe a target on this host.
    readback = order(c, "release_readback", r["id"]) if include_readback else 0
    restored = c.db.execute("select max(rowid) from records where kind='restore'").fetchone()[0]
    if restored and max(activation, readback) < restored:
        info["observed"] = None
        return result("partial", "delivery_stale", "agent",
                      "Verify the target after recovery with a new release.readback request.", **info)
    # Reactivating a previous release during rollback supersedes its old readbacks.
    if readback > activation:
        read = c.need("release_readback", r["id"])
        if read.get("scope") != readback_scope(c, p, d, r):
            return result("partial", "delivery_changed", "agent",
                          "Inspect the current deployment with release.readback.", **info)
        if read.get("verified") is not True:
            return result("blocked", "delivery_readback_failed", "agent",
                          "Repair the target or verification failure and repeat release.readback.", **info)
        info["observed"] = read["updated"]
    if not fresh(info["observed"], info["max_age"]):
        return result("partial", "delivery_stale", "agent", "Inspect the target with release.readback.", **info)
    return result("ready", "delivery_observed", "none",
                  "Use release.readback for live verification of the recorded signed deployment.", **info)


def assess(c, p, need):
    kind = need["kind"]
    if kind == "integration":
        return integration(c, p, need["id"], need.get("action"))
    if kind == "intake":
        import ticket_start
        start = ticket_start.brief(c, p["id"])
        if p.get("tracker"):
            return [dict(row, ticket_start=start) for key in trackers.of(p) for row in integration(c, p, key, "sync")]
        return [result("ready", "local_intake", "none", "Submit local work with ticket.submit.", ticket_start=start)]
    if kind == "worker":
        return [worker(c, p, need["id"])]
    if kind == "automation":
        return automation(c, p)
    if kind == "delivery":
        return [delivery(c, p)]
    raise ValueError("unsupported operational need")
