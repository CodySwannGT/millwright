"""Explicit owner decisions for branch-specific integration and delivery."""
# millwright-lanes-v1
import json

from core import Error, digest, require, safe
import lane_inventory
import lane_policy as policy
import trackers
from knowledge import git
from operations import LANES as OPS


def check_restore(c, version, projects):
    """Verify the obligations before moving any data or transferring writer authority."""
    groups = c.all("lane")
    marked = {p["id"]: p for p in projects if "delivery_lane" in p}
    assessed = [p for p in projects if "lane_review" in p]
    if version < 5:
        require(not (groups or assessed or marked or c.all("lane_link") or c.all("lane_landing") or
                     c.db.execute("select 1 from events where kind='lane' limit 1").fetchone() or
                     any("lane_grant" in t or "lane_source" in t for t in c.all("ticket"))), "INCOMPATIBLE")
        return
    require((groups or assessed) and {s["project"] for g in groups for s in g["lanes"].values()} == marked.keys(),
            "INCOMPATIBLE")
    for p in marked.values():
        policy.member(c, p)
    _check_obligations(c, marked)


def _records(c, kind):
    """The snapshot audit was checked first. Bind each row to its key and last audited body."""
    items = {}
    for key, data in c.db.execute("select id, data from records where kind=?", (kind,)):
        row = json.loads(data)
        require(isinstance(row, dict) and row.get("id") == key, "INCOMPATIBLE")
        items[key] = row
    remaining = set(items)
    rows = c.db.execute("""select e.id, e.data from events e join
            (select max(seq) as last from events where kind=? group by id)
            on e.seq=last""", (kind,))
    for key, data in rows:
        body = json.loads(data)["body"]
        if body != {"deleted": True}:
            require(key in remaining and digest(items[key]) == digest(body), "INCOMPATIBLE")
            remaining.remove(key)
    require(not remaining, "INCOMPATIBLE")
    return items


def _check_obligations(c, marked):
    _records(c, "lane")
    _records(c, "project")
    tickets = _records(c, "ticket")
    landings = _records(c, "lane_landing")
    links = _records(c, "lane_link")
    # Git records the exact destinations *before* moving the ref. A partially
    # landed change can still be resumed. A finished one must account for them all.
    landed = {k: pr for k, pr in _records(c, "pr").items()
              if "ports" in pr and pr["state"] == "landed"}
    require(set(landed) == {row["candidate"] for row in landings.values()}, "INCOMPATIBLE")
    children = [key for row in landings.values() for key in row["children"]]
    require(len(children) == len(links) and set(children) == links.keys() ==
            {k for k, t in tickets.items() if "lane_source" in t}, "INCOMPATIBLE")
    destinations = set()
    for key, row in landings.items():
        pr = landed[row["candidate"]]
        require(key in tickets and key == pr["ticket"] and
                tickets[key]["project"] == row["project"] == pr["project"] in marked and
                pr["verified_run"] == row["run"] and
                pr["ports"] == [links[k]["lane"] for k in row["children"]], "INCOMPATIBLE")
        mark = marked[row["project"]]["delivery_lane"]
        require((row["group"], row["lane"]) == (mark["project"], mark["lane"]), "INCOMPATIBLE")
        if key not in links:
            require(key == row["root"], "INCOMPATIBLE")
            destinations.add((key, row["project"]))
    for key, link in links.items():
        src = link["source"]
        origin = landings.get(src["ticket"])
        require(origin and key in origin["children"] and src == tickets[key]["lane_source"]
                and all(origin[k] == src[k] for k in ("root", "candidate", "run"))
                and link["project"] == tickets[key]["project"] in marked
                and link["state"] in ("pending", "waived", "landed")
                and (link["state"] == "landed") == (key in landings), "INCOMPATIBLE")
        mark = marked[link["project"]]["delivery_lane"]
        target = (src["root"], link["project"])
        require((mark["project"], mark["lane"]) == (origin["group"], link["lane"])
                and target not in destinations, "INCOMPATIBLE")
        destinations.add(target)
        if key in landings:
            row = landings[key]
            require(row["root"] == src["root"] and row["run"] == link["run"]
                    and row["candidate"] == link["candidate"], "INCOMPATIBLE")
    # Reach every port once from an original ticket before recursing in pending().
    remaining = set(links)
    parents = list(landings.keys() - links.keys())
    while parents:
        for child in landings[parents.pop()]["children"]:
            remaining.remove(child)
            if child in landings:
                parents.append(child)
    require(not remaining, "INCOMPATIBLE")
    for key, t in tickets.items():
        if t["state"] == "sync_pending":
            require(key in landings and (t["hold"] or pending(c, key)), "INCOMPATIBLE")
        if key in landings and t["state"] == "completed":
            require(not pending(c, key), "INCOMPATIBLE")


def selected(c, a):
    group = c.need("lane", safe(a["project"]))
    name = safe(a["lane"])
    require(name in group["lanes"], "unknown_lane")
    spec = group["lanes"][name]
    p = c.need("project", spec["project"])
    require(policy.member(c, p) == (group, name, spec), "lane_changed")
    return group, p, spec


def submit(c, a):
    import work
    require(set(a) == {"project", "expected", "lane", "ticket"}, "invalid_lane_ticket")
    group, p, _ = selected(c, a)
    policy.expected(a, group)
    data = a["ticket"]
    require(isinstance(data, dict) and not {"project", "authorized", "lane", "parent", "dedup"} & data.keys()
            and data.get("role", "implementation") == "implementation", "invalid_lane_ticket")
    return work.submit(c, dict(data, project=p["id"]))


def change(p, cand):
    # Compare both modes, every before/after blob and the literal paths. The
    # two branches need not otherwise have the same tree or commit history.
    return digest({n: digest(git(p["mirrors"][n], "diff-tree", "-r", "--no-abbrev", "--no-renames",
                                  "--raw", "-z", cand["bases"][n], cand["pins"][n], "--", binary=True))
                   for n in cand["changed"]})


def issue_terms(c, p, t):
    """Pin what was approved. A tracker revision may also change on an identical reopen."""
    key = digest([p["id"], t["external"]])
    link = c.need("source", key)
    require(link["ticket"] == t["id"] and link["route"] in trackers.of(p)
            and link["external"] == t["external"] and link["revision"] == t["tracker_revision"]
            and link.get("body_hash") and link["body_hash"] == t.get("tracker_body_hash"),
            "tracker_incomplete")
    return dict(queue=link["route"], external=t["external"], title=t["title"], body_hash=link["body_hash"])


def landed_source(c, p, t, receipt):
    import work
    require(not any(t.get(k) for k in ("hold", "external_closed", "signal_hold", "dispute"))
            and not policy.drift(c, p), "lane_source_closed")
    require(work.tracker_ready(c, p, t, internal=bool(t.get("release_request"))),
            "tracker_incomplete", "Refresh the original issue queue and confirm the source ticket")
    if rid := t.get("release"):
        release = c.need("release", rid)
        require(release["state"] in ("active", "retired") and not release.get("restoring"),
                "lane_source_closed")
    candidate = c.need("candidate", receipt["candidate"])
    landed = c.need("pr", candidate["id"])
    require(candidate["ticket"] == t["id"] and landed["state"] == "landed"
            and landed["verified_run"] == receipt["run"], "lane_source_changed")
    for n, pin in candidate["pins"].items():
        git(p["mirrors"][n], "merge-base", "--is-ancestor", pin, "refs/heads/" + p["branch"])
    return candidate


def confirmed(c, p, t):
    decision = t.get("lane_confirmation")
    return (decision and t["state"] in ("sync_pending", "completed") and not t["authorized"]
            and t.get("source_changed") and not any(t.get(k) for k in ("external_closed", "signal_hold", "dispute"))
            and decision["version"] == t["version"] and decision["policy"] == p["rev"]
            and decision["candidate"] == t["candidate"]
            and decision["grant"] == t["lane_grant"]["approval"]
            and t["lane_grant"]["issue"] == issue_terms(c, p, t))


def source(c, t):
    """A port also carries the state of every earlier leg, including the original release."""
    first, seen = None, set()
    confirmations = []
    while src := t.get("lane_source"):
        require(t["id"] not in seen, "lane_source_changed")
        seen.add(t["id"])
        link = c.need("lane_link", t["id"])
        prior = c.need("ticket", src["ticket"])
        parent = c.need("project", prior["project"])
        grant = prior.get("lane_grant", {})
        require(link["source"] == src and link["state"] in ("pending", "landed")
                and prior["state"] in ("sync_pending", "completed", "integrated"), "lane_source_closed")
        if prior["authorized"]:
            require(grant.get("version") == prior.get("version", 0), "lane_source_closed")
        else:
            require(confirmed(c, parent, prior), "lane_source_closed")
            confirmations.append(prior["lane_confirmation"]["approval"])
        candidate = landed_source(c, parent, prior, src)
        first = first or (parent, candidate)
        t = prior
    require(first, "lane_source_changed")
    return (*first, confirmations)


def compare_base(c, t, p, bases):
    parent, cand, confirmations = source(c, t)
    for n, paths in cand["changed"].items():
        refs = [":(literal)" + path for path in paths]
        def entries(project, revision):
            return git(project["mirrors"][n], "ls-tree", "-rz", revision, "--", *refs, binary=True)
        require(entries(parent, cand["bases"][n]) == entries(p, bases[n]), "lane_conflict",
                "Review overlapping edits before deciding whether to waive the port")
    return parent, cand, confirmations


def patches(c, t, workspace):
    parent, cand, _ = compare_base(c, t, c.need("project", t["project"]), workspace["bases"])
    return {n: git(parent["mirrors"][n], "diff", "--no-ext-diff", "--no-textconv", "--binary",
                   "--no-renames", cand["bases"][n], cand["pins"][n], "--", binary=True).decode()
            for n in cand["changed"]}


def bind(c, a):
    """Move an unstarted obligation to the actual synced issue. Grant authority separately."""
    import work
    require(set(a) <= {"project", "ticket", "expected", "issue", "issue_expected", "approve"},
            "invalid_lane_scope")
    port = c.need("ticket", a["ticket"])
    issue = c.need("ticket", a["issue"])
    policy.expected(a, port)
    policy.expected({"expected": a.get("issue_expected")}, issue)
    target = c.need("project", port["project"])
    require("delivery_lane" in target, "invalid_lane_scope")
    group, name, _ = policy.member(c, target)
    require(group["id"] == a["project"] and issue["project"] == target["id"] and target.get("tracker")
            and not policy.drift(c, target), "invalid_lane_scope")
    require(port.get("instrument") == "lane_port" and not port.get("external")
            and not issue.get("instrument") and not issue.get("lane_source") and issue.get("external")
            and not issue.get("release_request") and not issue.get("review_target")
            and not issue.get("scope") and not issue.get("acceptance") and not issue.get("verification")
            and issue["risk"] == "routine", "invalid_lane_issue")
    for ticket in (port, issue):
        require(ticket["role"] == "implementation" and ticket["state"] == "submitted"
                and not ticket["authorized"] and not ticket["hold"] and not ticket["attempt"] and not ticket["tries"]
                and not ticket.get("lane_grant") and not ticket.get("signal_hold") and not ticket.get("dispute")
                and not ticket.get("source_changed") and not ticket.get("external_closed"), "invalid_lane_issue")
    require(not any(port["id"] in other.get("dependencies", []) or port["id"] == other.get("parent")
                    for other in c.all("ticket")), "lane_in_use")
    require(work.tracker_ready(c, target, issue), "tracker_incomplete")
    _, _, confirmations = source(c, port)
    link = c.need("lane_link", port["id"])
    landing = c.need("lane_landing", link["source"]["ticket"])
    require(link["state"] == "pending" and link["lane"] == name and link["project"] == target["id"]
            and landing["children"].count(port["id"]) == 1 and not c.get("lane_link", issue["id"])
            and not c.get("lane_landing", issue["id"]), "lane_changed")
    changes = {key: port[key] for key in ("scope", "risk", "acceptance", "verification")}
    queue = trackers.link(c, issue)["route"]
    snapshot = dict(project=group["id"], lane=name, policy=group["rev"], revision=target["rev"],
                    obligation=link, ticket=port["id"], expected=port["rev"], issue=issue["id"],
                    issue_expected=issue["rev"], external=issue["external"], tracker_revision=issue["tracker_revision"],
                    title=issue["title"], queue=queue, body_hash=issue.get("tracker_body_hash"),
                    inputs=digest([landing, port, issue, c.need("route", queue)]),
                    changes=changes, authorized=False, confirmations=confirmations)
    if result := policy.preview(c, a, "bind", **snapshot):
        return result

    # Move the obligation and retire its placeholder atomically.
    c.db.execute("SAVEPOINT bind_port")
    try:
        revised = c.call("ticket.revise", dict(ticket=issue["id"], expected=issue["rev"], changes=changes))
        bound = c.put("ticket", issue["id"], dict(revised, lane_source=link["source"]),
                      revised["rev"])
        c.put("lane_landing", landing["id"], dict(landing, children=[
            issue["id"] if key == port["id"] else key for key in landing["children"]]), landing["rev"])
        c.delete("lane_link", port["id"])
        c.put("lane_link", issue["id"], dict(link, prior=port["id"], binding=a["approve"]), 0)
        port.pop("lane_source")
        work.transition(c, port, "cancelled", "port bound to synced issue", successor=issue["id"])
        return bound
    except BaseException:
        c.db.execute("ROLLBACK TO bind_port")
        raise
    finally:
        c.db.execute("RELEASE bind_port")


def outstanding(c, landing):
    """Show the owner which ports, including any work already started, still need the source."""
    for key in landing["children"]:
        link = c.need("lane_link", key)
        if link["state"] == "landed":
            yield from outstanding(c, c.need("lane_landing", key))
        elif link["state"] == "pending":
            ticket = c.need("ticket", key)
            yield dict(ticket=key, lane=link["lane"], expected=ticket["rev"], state=ticket["state"],
                       attempt=ticket["attempt"], grant=ticket.get("lane_grant", {}).get("approval"))


def confirm(c, a):
    """Accept a landed change as a source again, without granting work or waiving any port."""
    require(set(a) <= {"project", "lane", "ticket", "expected", "production", "reason", "approve"},
            "invalid_lane_confirmation")
    group, p, spec = selected(c, a)
    t = c.need("ticket", a["ticket"])
    policy.expected(a, t)
    require(a.get("production") is spec["production"], "production_grant_required")
    reason = a.get("reason")
    require(isinstance(reason, str) and 0 < len(reason.strip()) <= 1000, "confirmation_reason")
    grant = t.get("lane_grant", {})
    require(t["project"] == p["id"] and t["state"] == "sync_pending" and not t["attempt"]
            and not t["authorized"] and t.get("source_changed") and not t.get("external_closed")
            and grant.get("issue") and p.get("tracker") and t.get("external")
            and t["version"] > grant["version"] and not confirmed(c, p, t), "invalid_lane_confirmation")
    landing = c.need("lane_landing", t["id"])
    require(landing["project"] == p["id"] and landing["group"] == group["id"] == grant["project"]
            and landing["lane"] == a["lane"] == grant["lane"] and landing["candidate"] == t["candidate"]
            and grant["ticket"] == t["id"] and grant["source"] == t.get("lane_source"), "lane_source_changed")
    landed_source(c, p, t, landing)
    require(issue_terms(c, p, t) == grant["issue"], "lane_issue_changed")
    ancestors = source(c, t)[2] if t.get("lane_source") else []
    ports = list(outstanding(c, landing))
    require(ports, "invalid_lane_confirmation")
    scope = dict(project=group["id"], lane=a["lane"], revision=group["rev"], target=spec, policy=p["rev"],
                 ticket=t["id"], expected=t["rev"], version=t["version"], decision=digest(t),
                 issue=grant["issue"], tracker_revision=t["tracker_revision"], grant=grant["approval"],
                 landing=landing, confirmations=ancestors, ports=ports, reason=reason, authorized=False)
    if result := policy.preview(c, a, "confirm", **scope):
        return result
    record = dict(approval=a["approve"], actor=c.actor, reason=reason, version=t["version"], candidate=t["candidate"],
                  policy=p["rev"], grant=grant["approval"], tracker_revision=t["tracker_revision"])
    return c.put("ticket", t["id"], dict(t, lane_confirmation=record), t["rev"])


def grant(c, a):
    import delivery
    import work
    require(set(a) <= {"project", "lane", "ticket", "expected", "production", "approve"}, "invalid_lane_grant")
    group, p, spec = selected(c, a)
    t = c.need("ticket", a["ticket"])
    policy.expected(a, t)
    require(a.get("production") is spec["production"], "production_grant_required")
    require(t["project"] == p["id"] and t["state"] in work.CLAIMABLE and t["role"] == "implementation"
            and not t.get("hold") and not t["attempt"] and not t.get("review_target")
            and not c.get("lane_landing", t["id"]), "invalid_lane_ticket")
    require(not policy.drift(c, p), "lane_drift")
    require(not any(t.get(k) for k in ("signal_hold", "dispute", "external_closed", "source_changed")),
            "invalid_lane_ticket")
    require(work.tracker_ready(c, p, t, internal=bool(t.get("release_request"))), "tracker_incomplete",
            "Refresh the primary queue. For a new follow-up, bind a synced issue before granting it")
    bases = delivery.heads(p)
    scope = dict(project=group["id"], lane=a["lane"], target=spec, revision=group["rev"],
                 policy=p["rev"], ticket=t["id"], expected=t["rev"], version=t.get("version", 0),
                 decision=digest(t), bases=bases, source=t.get("lane_source"))
    if p.get("tracker") and t.get("external"):
        scope["issue"] = issue_terms(c, p, t)
    if "lane_source" in t:
        _, _, scope["confirmations"] = compare_base(c, t, p, bases)
    if result := policy.preview(c, a, "grant", **scope):
        return result
    return c.put("ticket", t["id"], dict(t, authorized=True, lane_grant=dict(scope, approval=a["approve"])), t["rev"])


def blockers(c, p, t, admit):
    group, name, spec = policy.member(c, p)
    approval = t.get("lane_grant", {})
    reasons = policy.drift(c, p)
    if (approval.get("project") != group["id"] or approval.get("lane") != name
            or approval.get("target") != spec or approval.get("revision") != group["rev"]
            or approval.get("policy") != p["rev"] or approval.get("ticket") != t["id"]
            or approval.get("version") != t.get("version", 0) or approval.get("source") != t.get("lane_source")
            or t.get("review_target")):
        reasons.append("lane_grant_required")
    if admit and approval and "lane_grant_required" not in reasons:
        import delivery
        if delivery.heads(p) != approval["bases"]:
            reasons.append("stale_lane_base")
    if admit and c.get("lane_landing", t["id"]):
        reasons.append("already_landed")
    if "lane_source" in t:
        import delivery
        try:
            if admit:
                _, _, actual = compare_base(c, t, p, delivery.heads(p))
                if approval and approval.get("confirmations", []) != actual and "lane_grant_required" not in reasons:
                    reasons.append("lane_grant_required")
            else:
                source(c, t)
        except Error as error:
            reasons.append(error.code)
    return reasons


def validate(c, p, t, cand):
    require(cand["bases"] == t["lane_grant"]["bases"], "stale_lane_base")
    policy.check_boundary(c, p, cand["pins"])
    if "lane_source" in t:
        compare_base(c, t, p, cand["bases"])
        require(change(p, cand) == t["lane_source"]["change"], "lane_change_mismatch")


def prepare(c, t, p, cand, proof):
    """Check all follow-ups before moving the first ref, without exposing tickets.

    Store the expected destinations with the integration intent. Retrying an
    interrupted integration must produce the same obligations. Apply them with
    the final landed receipt, after rechecking every Git ref and proof.
    """
    c.db.execute("SAVEPOINT proposed_ports")
    try:
        ports = link(c, t, p, cand, proof)
    finally:
        c.db.execute("ROLLBACK TO proposed_ports")
        c.db.execute("RELEASE proposed_ports")
    # Two branches of the same change can converge on a third. An interrupted
    # landing has already promised that destination, even before its link exists.
    if ports and "lane_source" in t:
        root = t["lane_source"]["root"]
        for other in c.all("pr"):
            if (other["id"] != cand["id"] and other["state"] == "landing"
                    and set(ports).intersection(other.get("ports", []))):
                prior = c.need("ticket", other["ticket"])
                require(prior.get("lane_source", {}).get("root") != root, "lane_landing_pending",
                        "Recover the earlier landing before continuing this port")
    return ports


def record(c, t, p, cand, proof, expected):
    # A driver can catch an Error and commit a suspension. Even there, never
    # let a partial group of tickets or a premature parent completion escape.
    c.db.execute("SAVEPOINT landing_ports")
    try:
        require(link(c, t, p, cand, proof) == expected, "lane_changed")
    except BaseException:
        c.db.execute("ROLLBACK TO landing_ports")
        raise
    finally:
        c.db.execute("RELEASE landing_ports")


def link(c, t, p, cand, proof):
    """One obligation per destination, including graphs with reverse edges."""
    import work
    group, name, spec = policy.member(c, p)
    if seen := c.get("lane_landing", t["id"]):
        require(seen["candidate"] == cand["id"] and seen["run"] == proof["run"], "lane_landed")
        return [c.need("lane_link", key)["lane"] for key in seen["children"]]
    root = t.get("lane_source", {}).get("root", t["id"])
    original = c.need("ticket", root)
    assigned = {original["project"]} | {x["project"] for x in c.all("lane_link") if x["source"]["root"] == root}
    src = dict(root=root, ticket=t["id"], candidate=cand["id"], run=proof["run"], change=change(p, cand))
    children = []
    for dest in (spec["follow"] if cand["changed"] else []):
        target = group["lanes"][dest]
        if target["project"] in assigned:
            continue
        claim = "Carry the verified change from " + t["id"] + " to " + dest
        child = work.submit(c, dict(project=target["project"], title=claim, source="lane",
                                    scope=[n + "/" + path for n, paths in cand["changed"].items() for path in paths],
                                    risk=t["risk"], acceptance=[claim], verification={claim: target["checks"]},
                                    dedup=digest([group["id"], root, dest, src])), instrument="lane_port")
        require(child.get("instrument") == "lane_port" and not child.get("lane_source")
                and not child["authorized"] and child["state"] == "submitted" and not child["attempt"],
                "lane_collision")
        c.put("ticket", child["id"], dict(child, lane_source=src), child["rev"])
        c.put("lane_link", child["id"], dict(project=target["project"], lane=dest, state="pending", source=src), 0)
        children.append(child["id"])
    c.put("lane_landing", t["id"], dict(project=p["id"], group=group["id"], lane=name, root=root,
                                        candidate=cand["id"], run=proof["run"], children=children), 0)
    if "lane_source" in t:
        row = c.need("lane_link", t["id"])
        require(row["state"] == "pending", "lane_closed")
        c.put("lane_link", t["id"], dict(row, state="landed", candidate=cand["id"], run=proof["run"]), row["rev"])
        settle(c, row["source"]["ticket"])
    return [c.need("lane_link", key)["lane"] for key in children]


def pending(c, ticket):
    landing = c.get("lane_landing", ticket, {})
    for child in landing.get("children", []):
        link = c.need("lane_link", child)
        if link["state"] == "pending" or (link["state"] == "landed" and pending(c, child)):
            return True
    return False


def settle(c, ticket):
    import work
    while ticket:
        t = c.need("ticket", ticket)
        if pending(c, ticket):
            return
        if (t["state"] == "sync_pending" and not t["hold"]
                and (t["authorized"] or confirmed(c, c.need("project", t["project"]), t))):
            work.transition(c, t, "completed", "all required ports landed or waived")
        ticket = t.get("lane_source", {}).get("ticket")


def waive(c, a):
    import work
    require(set(a) <= {"project", "ticket", "expected", "reason", "approve"}, "invalid_waiver")
    t = c.need("ticket", a["ticket"])
    policy.expected(a, t)
    link = c.need("lane_link", t["id"])
    p = c.need("project", t["project"])
    group, name, _ = policy.member(c, p)
    reason = a.get("reason")
    require(isinstance(reason, str) and 0 < len(reason.strip()) <= 1000, "waiver_reason")
    require(a["project"] == group["id"] and link["state"] == "pending" and not t["attempt"] and not t["hold"]
            and t["state"] in (*work.CLAIMABLE, "rejected", "cancelled", "suspended")
            and not c.get("pr", t.get("candidate", "")) and not c.get("lane_landing", t["id"]), "invalid_waiver")
    _, _, confirmations = source(c, t)
    if result := policy.preview(c, a, "waive", project=a["project"], lane=name, policy=group["rev"], obligation=link,
                                ticket=t["id"], expected=t["rev"], reason=reason, confirmations=confirmations):
        return result
    work.transition(c, t, "cancelled", "waived port", authorized=False)
    reply = c.put("lane_link", t["id"], dict(link, state="waived", reason=reason,
                                            approval=a["approve"], actor=c.actor), link["rev"])
    settle(c, link["source"]["ticket"])
    return reply


def readiness(c, a):
    """Project-only view. Never send a peer's identifiers or decisions to a scoped client."""
    require(set(a) == {"project"}, "invalid_lane_scope")
    p = c.need("project", safe(a["project"]))
    mode = "default"
    drift = []
    if "delivery_lane" in p or "lane_review" in p:
        mode = "configured" if "delivery_lane" in p else "assessed"
        drift = policy.drift(c, p)
    incoming = waiting = 0
    if mode == "configured":
        incoming = sum(row["state"] == "pending" and row["project"] == p["id"] for row in c.all("lane_link"))
        waiting = sum(row["project"] == p["id"] and pending(c, row["id"]) for row in c.all("lane_landing"))
    return dict(project=p["id"], mode=mode, drift=drift, incoming=incoming, awaiting_ports=waiting,
                ticket_grant_required=mode == "configured", authorized=False)


def obligation(c, row):
    """Flag a conflict before asking for a grant. Never record a decision on a read."""
    if row["state"] != "pending":
        return row
    import delivery
    import work
    t = c.need("ticket", row["id"])
    if t["state"] not in work.CLAIMABLE or t["attempt"]:
        return row
    target = c.need("project", row["project"])
    for flag, reason in (("hold", "held"), ("signal_hold", "reconciliation"), ("dispute", "reconciliation"),
                         ("external_closed", "external_closed"), ("source_changed", "source_changed")):
        if t.get(flag):
            return dict(row, review=dict(reason=reason, action="Review the ticket and its source before proceeding"))
    if target.get("tracker") and not t.get("external"):
        return dict(row, review=dict(reason="lane_issue_required",
                                     action="Use lanes.bind with an unstarted issue from this project's primary queue"))
    if not work.tracker_ready(c, target, t):
        return dict(row, review=dict(reason="tracker_incomplete", action="Refresh the issue queue and verify its link"))
    try:
        _, _, actual = compare_base(c, t, target, delivery.heads(target))
        if t.get("lane_grant") and t["lane_grant"].get("confirmations", []) != actual:
            return dict(row, review=dict(reason="lane_grant_required",
                                         action="Preview lanes.grant again for the confirmed source"))
    except Error as exc:
        note = "Resolve the source or branch condition before reviewing this port."
        if exc.code == "lane_conflict":
            note = ("Review the overlapping edits. Keep this port pending until the bases agree or the owner "
                    "explicitly waives it.")
        elif exc.code == "lane_source_closed":
            note = ("Check each earlier landing, release and hold. If an issue reopened unchanged, "
                    "review its pending ports with lanes.confirm.")
        return dict(row, review=dict(reason=exc.code, action=note))
    return row


def status(c, a):
    require(set(a) <= {"project", "ticket"}, "invalid_lane_scope")
    group = c.need("lane", a["project"])
    targets = {}
    for name, spec in group["lanes"].items():
        p = c.need("project", spec["project"])
        targets[name] = dict(spec, drift=policy.drift(c, p))
    report = dict(project=group["id"], rev=group["rev"], lanes=targets)
    if "ticket" in a:
        t = c.need("ticket", a["ticket"])
        require(t["project"] in {s["project"] for s in targets.values()}, "invalid_lane_scope")
        if t.get("instrument") == "lane_port" and t.get("successor"):
            # A lost bind response can be recovered using the original follow-up ID.
            link = c.need("lane_link", t["successor"])
            require(t["state"] == "cancelled" and link.get("prior") == t["id"]
                    and link["project"] == t["project"], "lane_changed")
            report["successor"] = t["successor"]
            t = c.need("ticket", t["successor"])
        root = t.get("lane_source", {}).get("root", t["id"])
        if t.get("lane_confirmation"):
            report["last_confirmation"] = t["lane_confirmation"]
        report.update(root=root, state=c.need("ticket", root)["state"], pending=pending(c, root),
                      obligations=[obligation(c, x) for x in c.all("lane_link") if x["source"]["root"] == root])
    return report


def handle(c, op, a):
    require(c.role == "owner", "denied")
    if op == "lanes.assess":
        require(set(a) <= {"project", "rules"}, "invalid_lane_assessment")
        return lane_inventory.assess(c.need("project", a["project"]), a.get("rules"))
    handlers = {"lanes.adopt": policy.adopt, "lanes.submit": submit, "lanes.grant": grant, "lanes.configure": policy.configure,
                "lanes.bind": bind, "lanes.confirm": confirm, "lanes.status": status,
                "lanes.readiness": readiness, "lanes.waive": waive}
    return handlers[op](c, a)
