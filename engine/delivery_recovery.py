"""Restore one deployment even when its active fallback fails during a canary."""

from core import Error, digest, require
import delivery_checks as checks
import delivery_rollout as rollout


def unsent(c, p, r, cand, *, suspending=False):
    """Bind the initial reader's refusal to this reservation and suspended writer."""
    ticket = c.need("ticket", cand["ticket"])
    slot = c.need("attempt", cand["attempt"])
    # Each of release, attempt and ticket is written once on the failure path.
    delta = 1 if suspending else 0
    return dict(reason="deployment_uncertain", state="not_sent", release=r["id"], revision=r["rev"] + delta,
                project=p["id"], project_revision=p["rev"], deployment=c.need("deployment", p["id"])["rev"],
                attempt=slot["id"], attempt_revision=slot["rev"] + delta, ticket_revision=ticket["rev"] + delta,
                candidate_revision=cand["rev"])


def cancel_unsent(c, a):
    """A delayed cancellation must never resume an unrelated remote withdrawal."""
    import delivery

    require(c.actor == c.role == "owner", "denied")
    require(set(a) == {"release", "expected"} and type(a["expected"]) is int and a["expected"] > 0
            and isinstance(a["release"], str), "invalid_cancellation")
    r = c.need("release", a["release"])
    if r["state"] == "withdrawn" and r.get("cancelled_unsent") == a["expected"]:
        return r
    require(r["rev"] == a["expected"], "stale_revision")
    p = c.need("project", r["project"])
    d = c.need("deployment", p["id"])
    m = r["manifest"]
    require(r["state"] == "installing" and r["stages"] == ["development", "staging"]
            and not r.get("container") and not r.keys() & {"restoring", "activating", "receipt", "flag", "canary_until"}
            and r["canary"] and m.get("rollout") and "remote_target" in p["policy"]
            and digest(p["policy"]) == m["policy"] and d.get("pending") == r["id"]
            and d.get("active") == m["previous"] and d["sequence"] == m["deployment"],
            "installation_uncertain")
    delivery.authenticate(c, r)
    t = c.need("ticket", m["ticket"])
    cand = c.need("candidate", m["candidate"])
    slot = c.need("attempt", cand["attempt"])
    require(r.get("install_refusal") == unsent(c, p, r, cand)
            and cand["ticket"] == slot["ticket"] == t["id"] and t["project"] == r["project"] == p["id"]
            and t.get("candidate") == cand["id"] and t.get("last_attempt") == slot["id"] and not t.get("attempt")
            and t["state"] == slot["state"] == "suspended"
            and t.get("cause") == slot.get("reason") == "predecessor_unconfirmed", "installation_uncertain")
    rollout.check_predecessor(c, r)
    c.put("deployment", p["id"], dict(d, pending=None), d["rev"])
    return c.put("release", r["id"], dict(r, state="withdrawn", exposure=0, cancelled_unsent=r["rev"],
                 reason="cancelled before canary installation"), r["rev"])


def identity(c, expected, old):
    payload = dict(expected=expected["id"], restore=old["id"] if old else None,
                   artifact=old["manifest"]["artifact"] if old else None)
    effect = digest([c.instance, expected["project"], "rollback", payload])
    return effect, payload


def confirm(c, target, expected, record, *, send):
    import delivery

    # Only the writer that opened this attempt can distinguish a failed initial
    # read from an uncertain write. A later 404 cannot establish the difference.
    unsent = send

    def sending():
        nonlocal unsent
        unsent = False

    try:
        receipt = delivery.remote(c, expected, target, recovery=record, send=send, before_write=sending)
    except Error as exc:
        if unsent:
            c.put("rollback", record["id"], dict(record, state="not_sent", reason=exc.code), record["rev"])
            c.commit()
        raise
    c.put("rollback", record["id"], dict(record, state="confirmed", receipt=receipt), record["rev"])


def restore(c, d, expected, previous, *, paired=False):
    """One conditional receiver change and independent readback of the restored artifact."""
    import delivery

    project = expected["project"]
    policy = c.need("project", project)["policy"]
    target = policy.get("remote_target")
    old = c.need("release", previous) if previous else None
    if old:
        require(old["project"] == project and not old.get("restoring"), "rollback_target_unavailable")
    if target:
        if old:
            delivery.authenticate(c, old)
            if paired:
                require(rollout.compatible(policy, old["manifest"].get("serving_policy")),
                        "rollback_target_unavailable")
        effect, payload = identity(c, expected, old)
        record = c.get("rollback", effect)
        if record:
            require(record["payload"] == payload and record["project"] == project, "rollback_uncertain")
        send = not record or record["state"] == "not_sent"
        if send:
            record = c.put("rollback", effect, dict(state="pending", payload=payload, project=project),
                           record["rev"] if record else 0)
            c.commit()
        require(c.need("deployment", project)["rev"] == d["rev"]
                and c.need("release", expected["id"])["rev"] == expected["rev"]
                and c.need("rollback", effect)["rev"] == record["rev"], "stale_release")
        confirm(c, target, expected, record, send=send)
    if old:
        receipt = delivery.production(c, old, not target)
        c.put("release", previous, dict(old, state="active", receipt=receipt), old["rev"])
    c.put("deployment", project, dict(d, active=previous, pending=None), d["rev"])


def both(c, d, active, pending, reason):
    """Fence both releases and keep the bad observation before any remote effect."""
    require(active["state"] == "active" and pending["state"] in ("installing", "canary", "paused")
            and pending["manifest"]["previous"] == active["id"]
            and pending["project"] == active["project"], "stale_release")
    for release, other, cause in ((active, pending, reason), (pending, active, "unhealthy predecessor")):
        spec = release["manifest"].get("rollout", pending["manifest"]["rollout"])
        clock = release.get("restoring") or rollout.progress(release, cause, spec)
        paired = dict(clock, paired=other["id"], prior_state=release["state"])
        c.put("release", release["id"], dict(release, state="withdrawing", restoring=paired), release["rev"])
    # A single-release restoration may have committed its intent and released the lock.
    saved = c.put("deployment", d["id"], d, d["rev"])
    c.commit()
    require(c.need("deployment", d["id"])["rev"] == saved["rev"], "stale_release")
    return resume(c, saved, c.need("release", active["id"]))


def receiver_source(c, target, active, pending):
    """Never request a return to the known bad target, even on interrupted recovery."""
    import delivery

    effect, payload = identity(c, pending, active)
    earlier = c.get("rollback", effect)
    if earlier:
        require(earlier["payload"] == payload and earlier["project"] == active["project"], "rollback_uncertain")
    if earlier and earlier["state"] != "not_sent":
        # An older withdrawal might already have applied. Only read its signed receipt.
        confirm(c, target, pending, earlier, send=False)
        return active, pending
    if pending["restoring"]["prior_state"] == "installing" and not pending.get("receipt"):
        if "canary_until" not in pending:
            return active, pending
        # The install may have crossed the boundary. Prove it without sending another one.
        receipt = delivery.production(c, dict(pending, state="installing"))
        pending = c.put("release", pending["id"], dict(pending, receipt=receipt), pending["rev"])
    return pending, pending


def resume(c, d, requested):
    import delivery

    require(d.get("pending") and d.get("active") and requested["id"] in (d["active"], d["pending"]),
            "stale_release")
    active, pending = (c.need("release", d[key]) for key in ("active", "pending"))
    for release, other in ((active, pending), (pending, active)):
        require(release["project"] == d["id"] and release["state"] == "withdrawing"
                and release.get("restoring", {}).get("paired") == other["id"], "stale_release")
        delivery.authenticate(c, release)
    require(pending["manifest"]["previous"] == active["id"], "stale_release")
    previous = active["manifest"]["previous"]
    if previous:
        require(c.need("release", previous)["state"] == "retired", "rollback_target_unavailable")
    policy = c.need("project", d["id"])["policy"]
    require(digest(policy) == pending["manifest"]["policy"], "policy_changed")
    target = policy.get("remote_target")
    expected = pending
    if target:
        expected, pending = receiver_source(c, target, active, pending)
    restore(c, d, expected, previous, paired=True)
    for release in (pending, active):
        delivery.withdrawn(c, release, previous, release["restoring"]["reason"])
    result = c.need("release", requested["id"])
    c.commit()
    for release in (pending, active):
        checks.remove(release.get("container"))
    return result
