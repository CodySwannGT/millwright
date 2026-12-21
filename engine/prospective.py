"""Owner-only forecasts for work outside the native executor. No execution authority."""
from collections import Counter, defaultdict
import re
from statistics import mean, median

from core import digest, now, require, safe
import feedback


OPS = {
    "effort.start": "Freeze a prediction on an unused ticket {ticket,revision,group,mark,tokens,probability}",
    "effort.advance": "Checkpoint, pause or seal one measured interval {ticket,expected,action,mark,tree?,build?}",
    "effort.resume": "Review the paused packet before continuing {ticket,expected,packet,mark,probability,note}",
    "effort.abandon": "Close an incomplete measurement without erasing receipts {ticket,expected}",
    "effort.report": "Recheck delivery, forecast error and continuation evidence {project,ticket?}",
}


def probability(value):
    require(type(value) in (int, float) and 0 <= value <= 1, "invalid_probability")
    return value


def check_mark(c, mark):
    require(isinstance(mark, dict) and set(mark) == {"stream", "model", "counts"}, "invalid_mark")
    feedback.identity(mark)
    feedback.counter(mark["counts"])
    require(mark["stream"] not in feedback.native_streams(c), "worker_session")


def acquire(c, t, mark):
    stream = mark["stream"]
    for row in c.all("external_usage"):
        if row["stream"] == stream:
            counts = mark["counts"]
            require(counts.keys() == row["end"].keys() and all(counts[k] >= v for k, v in row["end"].items()),
                    "interval_conflict")
    c.put("active_meter", stream, dict(ticket=t["id"]), 0)


def append_note(c, t, mark, note, kinds, prior=None):
    require(isinstance(note, dict) and set(note) == {"kind", "summary", "evidence"}
            and note["kind"] in kinds and isinstance(note["evidence"], list)
            and note["evidence"], "invalid_handoff")
    evidence = ([prior] if prior else []) + note["evidence"]
    return c.call("handoff.note", dict(note, evidence=evidence, ticket=t["id"], revision=t["rev"],
                                      session=mark["stream"]))


def change(c, op, t, a):
    ticket = t["id"]
    if op == "effort.abandon":
        item = c.need("effort", ticket)
        require(set(a) == {"ticket", "expected"} and type(a["expected"]) is int
                and item["state"] in ("active", "paused"), "invalid_abandon")
        if item["state"] == "active":
            c.delete("active_meter", item["mark"]["stream"])
        return c.put("effort", ticket, dict(item, state="abandoned"), a["expected"])
    mark = a.get("mark")
    check_mark(c, mark)
    if op == "effort.start":
        require(set(a) == {"ticket", "revision", "group", "mark", "tokens", "probability"}
                and type(a["revision"]) is int and t["rev"] == a["revision"]
                and t["state"] in ("submitted", "refined") and not t["tries"]
                and not any(r["ticket"] == ticket for r in c.all("external_usage")), "invalid_start")
        feedback.counter(a["tokens"])
        require(a["tokens"].keys() == mark["counts"].keys(), "counter_mismatch")
        group = safe(a["group"])
        history = report(c, t["project"])["forecasts"]
        prior = next((r for r in history if (r["group"], r["model"]) == (group, mark["model"])), {})
        acquire(c, t, mark)
        return c.put("effort", ticket, dict(ticket=ticket, project=t["project"], revision=t["rev"],
                     group=group, model=mark["model"], tokens=a["tokens"], started=now(),
                     reference=prior.get("median_tokens"), reference_cases=prior.get("measured", 0),
                     probability=probability(a["probability"]), mark=mark, state="active",
                     streams=[mark["stream"]], reviews=[], receipts=0), 0)
    item = c.need("effort", ticket)
    require(type(a.get("expected")) is int and a["expected"] == item["rev"]
            and t["rev"] == item["revision"], "stale_revision")
    if op == "effort.resume":
        require(set(a) == {"ticket", "expected", "mark", "packet", "probability", "note"}
                and item["state"] == "paused" and mark["stream"] not in item["streams"]
                and len(item["streams"]) < 32, "fresh_session_required")
        require(mark["counts"].keys() == item["tokens"].keys(), "counter_mismatch")
        packet = feedback.packet(c, t)
        require(a["packet"] == packet["digest"], "stale_packet")
        note = append_note(c, t, mark, a["note"], ("decision", "correction"), item["pause_note"])
        acquire(c, t, mark)
        item["streams"].append(mark["stream"])
        item["reviews"].append(dict(packet=a["packet"], note=note["id"], previous=item["pause_note"],
                                    challenge=note["kind"] == "correction", model=mark["model"],
                                    probability=probability(a["probability"])))
        item.update(state="active", mark=mark)
    else:
        action = a.get("action")
        require(action in ("checkpoint", "pause", "seal") and item["state"] == "active"
                and set(a) == {"ticket", "expected", "action", "mark"} |
                {"checkpoint": set(), "pause": {"note"}, "seal": {"tree", "build"}}[action], "invalid_step")
        old = item["mark"]
        require(all(old[k] == mark[k] for k in ("stream", "model")), "wrong_session")
        if mark != old:
            feedback.usage(c, t, dict(ticket=ticket, stage="implement", stream=mark["stream"],
                           model=mark["model"], start=old["counts"], end=mark["counts"]), metered=True)
            item["receipts"] += 1
            item["mark"] = mark
        require(item["receipts"] > item.get("paused_at", 0), "empty_interval")
        if action != "checkpoint":
            c.delete("active_meter", mark["stream"])
        if action == "pause":
            note = append_note(c, t, mark, a["note"], ("next",))
            item.update(state="paused", pause_note=note["id"], paused_at=item["receipts"])
        if action == "seal":
            tree = a["tree"]
            require(isinstance(tree, str) and re.fullmatch("[0-9a-f]{40}([0-9a-f]{24})?", tree), "invalid_tree")
            work = digest([t["project"], safe(a["build"])])
            key = digest([t["project"], work])
            require(not c.get("observed_delivery", key), "already_observed")
            c.put("effort_build", key, dict(ticket=ticket), 0)
            c.put("effort_tree", digest([t["project"], tree]), dict(ticket=ticket), 0)
            item.update(state="sealed", sealed=now(), tree=tree, build=a["build"], work=work)
    return c.put("effort", ticket, item, item["rev"])


def delivery(c, item):
    if item["state"] != "sealed":
        return dict(state=item["state"])
    project = item["project"]
    row = c.get("observed_delivery", digest([project, item["work"]]))
    if not row:
        return dict(state="pending")
    if row["verify"]["tree"] != item["tree"] or row["at"] < item["sealed"]:
        return dict(state="mismatch")
    if not any(p["source"] == "evidence" and p["project"] == project and p["enabled"]
               and p["peer"] == row["producer"] and p.get("complete") and p["observed"] + p["freshness"] >= now()
               for p in c.all("metric_peer")):
        return dict(state="unconfirmed")
    return {k: row[k] for k in ("state", "proof", "release", "recovery", "human", "cause")}


def evaluate(c, item, rows, workers):
    result = delivery(c, item)
    valid = [r for r in rows if r["stream"] not in workers]
    complete = (item["state"] == "sealed" and len(valid) == len(rows) == item["receipts"]
                and c.need("ticket", item["ticket"])["rev"] == item["revision"])
    actual = Counter()
    for r in valid:
        actual.update(r["tokens"])
    error = {k: actual[k] - v for k, v in item["tokens"].items()} if complete else None
    success = None
    if complete and result["state"] in ("delivered", "reversed") and result["recovery"] is not None:
        success = result["state"] == "delivered" and not result["recovery"]
    def loss(p):
        return (p - success)**2 if success is not None else None
    costs = [r["api_equivalent"] for r in valid]
    return dict(ticket=item["ticket"], group=item["group"], model=item["model"], forecast=item["tokens"],
                reference=item["reference"], reference_cases=item["reference_cases"],
                probability=item["probability"], actual=dict(actual) if valid else None, error=error,
                api_equivalent=sum(costs) if complete and None not in costs else None, complete=complete,
                delivery=result, without_recovery=success, squared_error=loss(item["probability"]),
                reviews=[dict(r, squared_error=loss(r["probability"])) for r in item["reviews"]])


def report(c, project, ticket=None):
    if ticket:
        item = c.need("effort", safe(ticket))
        require(item["project"] == project, "wrong_project")
        items = [item]
    else:
        items = [v for v in c.all("effort") if v["project"] == project]
    rows = defaultdict(list)
    for r in c.all("external_usage") if items else ():
        if r["project"] == project:
            rows[r["ticket"]].append(r)
    workers = feedback.native_streams(c) if items else set()
    results = [evaluate(c, v, rows[v["ticket"]], workers) for v in items]
    if ticket:
        return dict(results[0], grants_execution=False)
    groups = defaultdict(list)
    for r in results:
        groups[r["group"], r["model"]].append(r)
    forecasts = []
    for (group, model), batch in sorted(groups.items()):
        measured = [r for r in batch if r["complete"]]
        scored = [r for r in batch if r["squared_error"] is not None]
        # Count each work item once, regardless of how many reviewers weighed in.
        reviewed = [r for r in scored if r["reviews"]]
        paired = [r for r in measured if r["reference"] is not None]
        forecasts.append(dict(group=group, model=model, started=len(batch), measured=len(measured),
            scored=len(scored), without_recovery=sum(r["without_recovery"] for r in scored),
            brier=mean(r["squared_error"] for r in scored) if scored else None,
            token_mae=mean(abs(sum(r["error"].values())) for r in measured) if measured else None,
            category_mae={k: mean(abs(r["error"][k]) for r in measured if k in r["error"])
                          for k in sorted({k for r in measured for k in r["error"]})},
            paired=len(paired), paired_mae=mean(abs(sum(r["error"].values())) for r in paired) if paired else None,
            reference_mae=mean(abs(sum(r["actual"].values())-r["reference"]) for r in paired) if paired else None,
            median_tokens=median(sum(r["actual"].values()) for r in measured) if measured else None,
            reviewed=len(reviewed), review_brier_gain=mean(r["squared_error"] - r["reviews"][-1]["squared_error"]
                                                         for r in reviewed) if reviewed else None))
    return dict(project=project, started=len(items), states=dict(Counter(r["delivery"]["state"] for r in results)),
                measured=sum(r["complete"] for r in results), scored=sum(r["squared_error"] is not None for r in results),
                forecasts=forecasts, grants_execution=False)


def handle(c, op, a):
    require(c.role == "owner", "denied")
    if op == "effort.report":
        require(set(a) - {"ticket"} == {"project"}, "invalid_scope")
        return report(c, c.need("project", safe(a["project"]))["id"], safe(a["ticket"]) if "ticket" in a else None)
    return change(c, op, c.need("ticket", safe(a.get("ticket"))), a)
