"""Read existing project incidents and compare the two releases behind an attributed escape."""
import json

from core import Error, digest


LIMIT = 24


def _recent(c, project, kind, field=None, value=None):
    clause, args = "", [kind, project]
    if field:
        clause = " AND json_extract(data, ?)=?"
        args.extend(["$." + field, value])
    query = ("SELECT data FROM records WHERE kind=? AND json_extract(data,'$.project')=?" + clause
             + " ORDER BY rowid DESC LIMIT ?")
    rows = [json.loads(raw) for (raw,) in c.db.execute(query, (*args, LIMIT + 1))]
    return rows[:LIMIT], len(rows) > LIMIT


def _manifest(c, project, key):
    r = c.need("release", key)
    m = r["manifest"]
    if r["project"] == m["project"] == project and digest(m) == r["id"] == key:
        return m


def _witness(c, item, snapshot):
    """Read the original observation via the existing event timeline index."""
    row = c.db.execute("SELECT data FROM events WHERE kind='escape' AND id=? ORDER BY seq LIMIT 1",
                       (item["id"],)).fetchone()
    if not row or item["state"] not in ("open", "cleared"):
        return False
    original = json.loads(row[0])["body"]
    if original["state"] != "open" or digest(original) != digest(snapshot):
        return False
    # Clearing a finding acknowledges that event. It does not replace the observation.
    fields = ("id", "project", "check", "release", "pins", "incident", "trace", "recorded", "runs")
    return (item["id"] == digest([item["project"], item["check"], item["release"]])
            and digest([item[k] for k in fields]) == digest([original[k] for k in fields]))


def _pair(c, item):
    """A release boundary can contain many edits. Do not attribute it to a commit or a tool."""
    project = item["project"]
    try:
        trace = c.need("assurance_trace", item["trace"])
        incident = c.need("ticket", item["incident"])
        if (trace["id"] != item["trace"] or trace["project"] != project or trace["check"] != item["check"]
                or trace["state"] != "finished" or trace["outcome"] != "escape"
                or trace["responsible"] != item["release"] or trace["runs"] != item["runs"]
                or not _witness(c, item, trace["escape"]) or incident["project"] != project
                or incident["id"] != item["incident"] or incident.get("source") != "assurance"
                or incident.get("kind") != "incident" or incident.get("episode") != item["id"]):
            return
        bad = _manifest(c, project, item["release"])
        if not bad or bad["pins"] != item["pins"] or not bad.get("previous"):
            return
        prior = _manifest(c, project, bad["previous"])
        if not prior or prior["pins"] == bad["pins"]:
            return
        logs = []
        for release, manifest, state in ((bad["previous"], prior, "passed"), (item["release"], bad, "failed")):
            rows = [row for row in trace["runs"] if row["release"] == release]
            if len(rows) != 1:
                return
            row = rows[0]
            if (row["state"] != state or row["observed"] != state or row["pins"] != manifest["pins"]
                    or (state == "passed" and row.get("rc") != 0)
                    or not row.get("log_ref") or not c.read(row["log_ref"])):
                return
            logs.append(row["log_ref"])
        return dict(previous=bad["previous"], previous_pins=prior["pins"], pins=bad["pins"],
                    passed_log=logs[0], failed_log=logs[1])
    except (Error, KeyError, TypeError, ValueError, OSError):
        return


def breakages(c, project):
    escapes, more_escapes = _recent(c, project, "escape")
    incidents, more_incidents = _recent(c, project, "ticket", "kind", "incident")
    withdrawn, more_withdrawn = _recent(c, project, "release", "state", "withdrawn")
    records = []
    for item in escapes:
        boundary = _pair(c, item)
        records.append(dict(id=item.get("id"), recorded=item.get("recorded"), state=item.get("state"),
                            incident=item.get("incident"), release=item.get("release"),
                            check=digest(item["check"]) if item.get("check") else None,
                            boundary=boundary, attribution="release_pair" if boundary else "unconfirmed"))
    # A withdrawn release or an incident is a lead, never a finding by itself.
    return dict(limit=LIMIT, order="last_write_first", escapes=records,
                incidents=[i["id"] for i in incidents], withdrawn=[r["id"] for r in withdrawn],
                truncated=dict(escapes=more_escapes, incidents=more_incidents, withdrawn=more_withdrawn))
