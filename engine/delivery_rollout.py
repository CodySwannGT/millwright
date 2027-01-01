"""An optional, release-bound canary gate. Only the controller can widen exposure."""

from core import Error, digest, now, require, uid
import faults

CONTROL = "millwright.progressive"
FINAL = ("passed", "failed", "unavailable", "superseded")


def enabled(policy):
    # A previous controller sees a missing required executor and stops before landing.
    rules = policy.get("required", [])
    for key in ("checks", "remote_checks"):
        if isinstance(policy.get(key), list):
            require(all(not isinstance(x, dict) or x.get("id") != CONTROL for x in policy[key]), "reserved_check")
    if not isinstance(rules, list):
        require(not isinstance(rules, (str, dict)) or CONTROL not in rules, "invalid_progressive_delivery")
        return False
    if CONTROL not in rules:
        return False
    require(rules.count(CONTROL) == 1, "invalid_progressive_delivery")
    if "remote_target" in policy:
        target = policy["remote_target"]
        observer = policy.get("telemetry")
        require(isinstance(target, dict) and target.get("progressive") is True
                and isinstance(target.get("origin"), str) and isinstance(target.get("credential"), str)
                and isinstance(observer, dict) and all(isinstance(observer.get(k), str) and observer[k].strip()
                    for k in ("source", "credential")) and target["credential"] != observer["credential"]
                and type(observer.get("max_age", 300)) is int and 0 < observer.get("max_age", 300) <= 3600,
                "unsupported_remote_canary")
    return True


def compatible(policy, previous):
    """A previously healthy release can still serve after enrolling the same target."""
    from delivery import serving_policy

    if serving_policy(policy) == previous:
        return True
    if not enabled(policy):
        return False
    prior = dict(policy, required=[r for r in policy["required"] if r != CONTROL])
    for legacy in [prior, {k: v for k, v in prior.items() if k != "required" or v}]:
        if serving_policy(legacy) == previous:
            return True
        if "remote_target" in legacy:
            target = {k: v for k, v in legacy["remote_target"].items() if k != "progressive"}
            for old_target in (target, legacy["remote_target"], dict(target, progressive=False)):
                base = dict(legacy, remote_target=old_target)
                if serving_policy(base) == previous:
                    return True
                # Adding the first independent observer is part of enrollment. A
                # replacement observer or a different receiver must still fail.
                if serving_policy({k: v for k, v in base.items() if k != "telemetry"}) == previous:
                    return True
    return False


def check_observer(c, p):
    if "remote_target" in p["policy"]:
        # Establish the ability to observe before permitting the first exposure.
        import ops

        observer = p["policy"]["telemetry"]
        ops.secret(c, observer["credential"], "telemetry:" + observer["source"], p["id"])


def plan(c, p, t, spec, previous):
    """The first release needs a complete baseline. Only subsequent releases have a rollback target."""
    if not enabled(p["policy"]) or spec.get("review_only"):
        return None
    import assurance

    policy = p["policy"]
    entry = assurance.stored(c, p)
    settings = assurance.settings_of(c, p)
    require(settings and assurance.approval_valid(p, entry), "rollout_approval_required")
    if not previous:
        require(not t.get("canary"), "rollback_target_unavailable")
        return None
    if "remote_target" in policy:
        require(not t.get("experiment"), "unsupported_remote_canary")
    # A 100% policy permits any smaller fraction. Use the existing pilot default instead
    # of exposing everyone while there are still checks or a health verdict outstanding.
    limit = settings["first_exposure_percent"]
    percent = min(limit, 5) if t.get("canary") or limit == 100 else limit
    post = [cmd["id"] for cmd in spec["deferred"]
            if settings["placement"][cmd["id"]]["mode"] == "post_deploy"]
    return dict(first_exposure_percent=percent, post_deploy=post, approval=entry["approval"]["digest"],
                command_digest=digest([spec["deferred"], spec.get("execution")]),
                rollback_objective_seconds=settings["rollback_objective_seconds"],
                ttl_seconds=policy.get("canary_seconds", 86400))


def recorded_pass(c, previous, command):
    """Causal attribution needs the same measured command on the immediate predecessor."""
    m = previous["manifest"]
    proof = c.get("verification", m["run"])
    if not (proof and proof.get("passed") and proof["verifier"] == c.instance
            and proof["manifest"]["artifact"] == m["artifact"]):
        return False
    if command in proof["plan"]["commands"]:
        return any(t["rule"] == command["id"] and t["state"] == "passed" for t in proof["tests"])
    if command in proof["plan"].get("deferred", []):
        row = c.get("post_deploy", previous["id"], {})
        return row.get("artifact") == m["artifact"] and any(
            t["rule"] == command["id"] and t["state"] == "passed" for t in row["runs"])
    return False


def current(c, release, *, reconcile=False):
    """Check the immutable release and the authority to continue after an unlocked interval."""
    import assurance
    import code_review
    import delivery
    import knowledge
    import ticket_refinement
    import work

    m = release["manifest"]
    spec = m["rollout"]
    p = c.need("project", release["project"])
    t = c.need("ticket", m["ticket"])
    d = c.need("deployment", p["id"])
    entry = assurance.stored(c, p)
    require(release["state"] in ("canary", "paused") and not release.get("restoring")
            and d.get("pending") == release["id"] and d.get("active") == m["previous"]
            and release["flag"]["expires"] > now(), "stale_release")
    require(t.get("release") == release["id"] and t["state"] == "observing"
            and not work.blockers(c, t, False) and m["intent"] == knowledge.pins(c, t)
            and spec["acceptance"] == ticket_refinement.fingerprint(t), "stale_intent")
    require(digest(p["policy"]) == m["policy"] and assurance.approval_valid(p, entry)
            and entry["approval"]["digest"] == spec["approval"], "stale_policy")
    if "remote_target" in p["policy"]:
        import readiness_operations

        observer = p["policy"]["telemetry"]
        require(not readiness_operations.grant(c, p, observer["credential"], "telemetry:" + observer["source"], {}),
                "observer_unavailable")
    require(m["pins"] == delivery.heads(p), "stale_candidate")
    cand = c.need("candidate", m["candidate"])
    require(code_review.gate(c, p, cand).get("code_review") == m.get("code_review"), "review_changed")
    if reconcile:
        delivery.authenticate(c, release)
    else:
        receipt = delivery.production(c, release)
        require(receipt.get("healthy") is not False, "target_unhealthy")
        require(receipt == release["receipt"], "target_mismatch")
    return p


def complete(c, release):
    spec = release["manifest"].get("rollout")
    if not spec or not spec["post_deploy"]:
        return True
    result = c.get("post_deploy", release["id"], {})
    return (result.get("state") == "passed" and result["artifact"] == release["manifest"]["artifact"]
            and [item["rule"] for item in result["runs"] if item["state"] == "passed"] == spec["post_deploy"])


def after_checks(c, release, sample):
    """Whole-second timestamps cannot order a check and sample in the same second."""
    runs = c.get("post_deploy", release["id"], {}).get("runs", [])
    last = max([release["exposed_at"], *(test["finished"] for test in runs)])
    require(type(sample.get("at")) is int and sample["at"] > last, "stale_telemetry")


def run(c, a):
    """One protected check per step. Always execute the actual signed archive with the original isolation."""
    import assurance
    import delivery
    import execution

    require(c.actor == c.role == "owner", "denied")
    require(set(a) == {"release"}, "invalid_post_deploy")
    rid = a["release"]
    r = c.need("release", rid)
    m = r["manifest"]
    rules = m.get("rollout", {}).get("post_deploy")
    require(rules, "no_post_deploy_checks")
    row = c.get("post_deploy", rid, dict(project=r["project"], artifact=m["artifact"], runs=[]))
    if row.get("state") in FINAL:
        return row
    require(row.get("expires", 0) <= now(), "busy")
    try:
        p = current(c, r)
    except Error as exc:
        if exc.code in ("target_unhealthy", "observer_unavailable"):
            delivery.rollback(c, r, exc.code)
            return c.put("post_deploy", rid, dict(row, state="superseded", reason=exc.code))
        raise
    proof = c.need("verification", m["run"])
    plan = proof["plan"]
    expected = dict(proof["manifest"])
    acceptance = expected.pop("acceptance")
    expected["rollout"] = dict(expected["rollout"], acceptance=acceptance)
    require(proof["passed"] and proof["verifier"] == c.instance and proof["candidate"] == m["candidate"]
            and proof["project"] == p["id"] and all(m.get(k) == v for k, v in expected.items())
            and m["rollout"]["command_digest"] == digest([plan["deferred"], plan.get("execution")]),
            "proof_required")
    rule = rules[len(row["runs"])]
    cmd = next((x for x in plan["deferred"] if x["id"] == rule), None)
    require(cmd is not None and not cmd.keys() & {"components", "compare_paths"}, "invalid_post_deploy")
    holder = uid()
    lease = c.put("post_deploy", rid, dict(row, state="running", holder=holder, check=rule,
                  expires=now() + assurance.lease_seconds(p), started=now()))
    c.unlock()
    try:
        try:
            test = execution.run(c, plan, c.home / "artifacts" / m["artifact"], p["policy"], cmd)
            state = test["state"] if test["state"] in ("passed", "failed") else "unavailable"
            if test["rule"] != rule or state == "passed" and (
                    test["missing"] or test["rc"] != 0 or type(test["observed"]) is not int
                    or test["observed"] < max(1, cmd.get("minimum", 1))
                    or test["observed"] != len(set(test["passed_cases"]))):
                state = "unavailable"
        except (Error, ValueError, OSError, KeyError, TypeError) as exc:
            state = "unavailable"
            test = dict(reason=exc.code if isinstance(exc, Error) else type(exc).__name__)
    finally:
        c.lock()
    saved = c.need("post_deploy", rid)
    if saved.get("holder") != holder:
        return saved
    r = c.need("release", rid)
    try:
        current(c, r)
        require(saved["expires"] > now(), "lease_expired")
    except Error as exc:
        state = "superseded"
        test = dict(reason=exc.code)
    result = dict(rule=rule, state=state, started=lease["started"], finished=now(), release=rid,
                  artifact=m["artifact"], rc=test.get("rc"), reason=test.get("reason"),
                  log_ref=c.blob(test.get("log", "").encode()), execution=test.get("execution"),
                  evidence={k: test[k] for k in ("expected", "observed", "passed_cases", "missing", "controls",
                                                 "test_digest", "elapsed", "adapter") if k in test})
    runs = [*lease["runs"], result]
    next_state = "pending" if state == "passed" and len(runs) < len(rules) else state
    saved = c.put("post_deploy", rid, dict(lease, state=next_state, holder=None, expires=0, runs=runs))
    if state == "superseded" and (r["state"] not in ("canary", "paused") or r.get("restoring")):
        return saved
    row = c.need("deferral", digest([rid, rule])[:32])
    if state == "passed":
        assurance.clear(c, [row], "post_deploy")
        return saved
    if state == "failed":
        # A failure with no passing predecessor warrants withdrawal, but not causal attribution.
        prior = c.need("release", m["previous"])
        if recorded_pass(c, prior, cmd):
            assurance.escape(c, p, rule, r, row, saved)
    delivery.rollback(c, r, "post-deploy " + state + ": " + rule)
    return saved


def watching(c):
    """Only releases still referenced by a deployment can need recovery."""
    rows = c.db.execute(
        "SELECT r.id FROM records d CROSS JOIN records r ON r.kind='release' AND "
        "r.id=coalesce(json_extract(d.data,'$.pending'),json_extract(d.data,'$.active')) "
        "WHERE d.kind='deployment' AND (json_extract(d.data,'$.pending') IS NOT NULL "
        "OR json_extract(r.data,'$.restoring') IS NOT NULL)").fetchall()
    return [row[0] for row in rows]


def schedule(c):
    """At most one step a tick. Do not let another holder's lease starve other projects."""
    for rid in watching(c):
        with faults.apart(c, "release", rid):
            r = c.need("release", rid)
            if r["state"] not in ("canary", "paused") or not r["manifest"].get("rollout"):
                continue
            c.wake_by(r["flag"]["expires"])
            if r.get("restoring") or not r["manifest"]["rollout"]["post_deploy"]:
                continue
            saved = c.get("post_deploy", r["id"], {})
            if saved.get("state") in FINAL:
                continue
            if saved.get("expires", 0) > now():
                c.wake_by(saved["expires"])
                continue
            try:
                result = run(c, dict(release=r["id"]))
                if result["state"] == "pending":
                    c.wake_by(now())
            except Error as exc:
                c.event("post_deploy.deferred", r["id"], dict(reason=exc.code))
                continue
            return


def progress(r, reason, spec):
    start = now()
    if r.get("flag"):
        start = min(start, r["flag"]["expires"])
    return dict(start=start, reason=reason, objective_seconds=spec["rollback_objective_seconds"])


def begin_restore(c, r, reason):
    """Start the clock before a target operation. An interruption must not reset it."""
    if r.get("restoring"):
        return r
    clock = progress(r, reason, r["manifest"]["rollout"])
    state = "paused" if r["state"] == "canary" else r["state"]
    saved = c.put("release", r["id"], dict(r, state=state, restoring=clock), r["rev"])
    c.commit()
    require(c.need("release", r["id"])["rev"] == saved["rev"], "stale_release")
    return saved


def restored(r):
    if not r.get("restoring"):
        return r
    r = dict(r)
    progress = r.pop("restoring")
    end = now()
    seconds = end - progress["start"]
    r["restoration"] = dict(progress, confirmed=end, seconds=seconds,
                            met=0 <= seconds <= progress["objective_seconds"])
    return r


def check_predecessor(c, release):
    """Do not widen exposure after losing the verified fallback."""
    import delivery

    old = c.need("release", release["manifest"]["previous"])
    require(old["state"] == "active" and not old.get("restoring") and old["project"] == release["project"],
            "rollback_target_unavailable")
    try:
        receipt = delivery.production(c, old)
    except Error as exc:
        if exc.code == "target_unhealthy":
            raise Error("predecessor_unhealthy") from exc
        raise
    require(receipt == old["receipt"], "rollback_target_unavailable")


def before_install(c, release):
    """A signed failure can arrive before the canary is even sent."""
    import delivery

    try:
        check_predecessor(c, release)
    except Error as exc:
        if exc.code == "predecessor_unhealthy":
            prior = c.need("release", release["manifest"]["previous"])
            delivery.rollback(c, prior, "unhealthy predecessor on readback", regression=True)
        # The worker must suspend this ticket even if recovery succeeded.
        raise


def activate_remote(c, r, *, observation=None, reconcile=False):
    """Recover an acknowledged external effect by readback alone, even on a fresh controller."""
    import delivery

    m = r["manifest"]
    require(m.get("rollout") and complete(c, r) and bool(r.get("activating")) == reconcile,
            "promotion_pending")
    if not reconcile:
        payload = dict(previous=m["previous"], release=r["id"], artifact=m["artifact"],
                       expires=r["flag"]["expires"], observation=observation)
        effect = digest([c.instance, r["project"], "promote", payload])
        c.put("promotion", effect, dict(project=r["project"], payload=payload, state="pending"))
        r = c.put("release", r["id"], dict(r, activating=effect), r["rev"])
        c.commit()
    require(c.need("release", r["id"])["rev"] == r["rev"], "stale_release")
    record = c.need("promotion", r["activating"])
    # The commit above releases the writer lock. Revalidate after acquiring it
    # again. Only the caller that created this intent knows whether it sent a PUT.
    uncertain = reconcile

    def sending():
        nonlocal uncertain
        uncertain = True

    try:
        p = current(c, r, reconcile=reconcile)
        cand = c.need("candidate", m["candidate"])
        t = c.need("ticket", m["ticket"])
        _, reconciliation = delivery.reconcile(c, p, cand, m["previous"])
        require(reconciliation == m["reconciliation"], "stale_companion")
        delivery.review_remote(c, p, c.need("proof", cand["id"]))
        event = c.need("observation", record["payload"]["observation"])
        require(event["release"] == r["id"] and event["sample"]["healthy"] is True
                and record["payload"]["release"] == r["id"] and t["release"] == r["id"], "stale_release")
        after_checks(c, r, event["sample"])
        if not reconcile:
            check_predecessor(c, r)
        receipt = delivery.remote(c, r, p["policy"]["remote_target"], send=not reconcile, promotion=record,
                                  before_write=sending)
    except Error as exc:
        if not uncertain and c.need("release", r["id"])["rev"] == r["rev"]:
            c.put("promotion", record["id"], dict(record, state="not_sent", reason=exc.code), record["rev"])
            retry = {k: v for k, v in r.items() if k != "activating"}
            saved = c.put("release", r["id"], retry, r["rev"])
            if exc.code == "predecessor_unhealthy":
                prior = c.need("release", m["previous"])
                delivery.rollback(c, prior, "unhealthy predecessor on readback", regression=True)
                return c.need("release", r["id"])
            if exc.code == "target_unhealthy":
                return delivery.rollback(c, saved, "unhealthy target")
            if saved["flag"]["expires"] <= now():
                return delivery.rollback(c, saved, "expired canary")
            c.commit()
        raise
    activated = dict(r, state="active", exposure=100, reason="healthy cohort")
    del activated["activating"]
    try:
        activated["receipt"] = delivery.production(c, activated)
    except Error as exc:
        if exc.code != "target_unhealthy":
            raise
        c.put("promotion", record["id"], dict(record, state="confirmed", receipt=receipt), record["rev"])
        pending = {k: v for k, v in r.items() if k != "activating"}
        saved = c.put("release", r["id"], pending, r["rev"])
        return delivery.rollback(c, saved, "unhealthy promoted target")
    c.put("promotion", record["id"], dict(record, state="confirmed", receipt=receipt))
    return delivery.activate(c, activated)
