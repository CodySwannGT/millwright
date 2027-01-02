"""Prepare a local, advisory handoff from the project's own records. No provider calls."""

import json

import scopes
import ticket_start
from core import now, require

LIMIT = 8
KINDS = 16
ARRIVED = 86400  # Seconds in which a finished fix reaches the place that an error is reported from.
FIELDS = ("id", "provider", "route", "at", "state", "service", "environment", "release",
          "trace", "metric", "value", "severity", "advisory", "commit")
MATCH = {"route", "service", "environment", "metric"}


def validate(policy):
    """Only the project can map a signal to an existing protected outcome."""
    review = policy.get("review", {})
    require(isinstance(review, dict) and isinstance(review.get("bindings", {}), dict), "invalid_review")
    rules = review.get("signals", [])
    require(isinstance(rules, list) and len(rules) <= 64, "invalid_signal_review")
    for rule in rules:
        require(isinstance(rule, dict) and set(rule) == {"match", "outcome"}
                and isinstance(rule["match"], dict) and {"route", "service"} <= rule["match"].keys() <= MATCH
                and all(isinstance(v, str) and v.strip() for v in rule["match"].values())
                and isinstance(rule["outcome"], str) and rule["outcome"].strip()
                and isinstance(review.get("bindings", {}).get(rule["outcome"]), list)
                and review["bindings"][rule["outcome"]], "invalid_signal_review")


def remember(c, episode, signal):
    """Keep every kind of report an alert had. That decides what it means, and only the last few reports are at hand.

    An older version counts on without this. Then it is known only while all the reports are at hand.
    """
    known, recent = episode.pop("kinds", {}), episode.get("recent", [])
    if known.get("count") == episode["count"]:
        kinds = known["of"]
    elif len(recent) == episode["count"]:
        kinds = [_kind(c.get("signal", key, {})) for key in recent]
    else:
        return
    kinds = [k for n, k in enumerate([*kinds, _kind(signal)]) if k not in [*kinds, _kind(signal)][:n]]
    if len(kinds) <= KINDS:
        episode["kinds"] = dict(count=episode["count"] + 1, of=kinds)


def _kind(signal):
    return {k: signal[k] for k in sorted(MATCH) if k in signal}


def again(c, t, signal):
    """Whether an error is still reported although its fix was finished and had time to arrive.

    A report that names a release needs no guess: the next release has an alert of its own, and this one is the old version.
    """
    if not t or t["state"] != "completed" or signal.get("release") or t.get("depth", 0) >= 6:
        return False
    ended = c.get("attempt", t.get("last_attempt") or "", {}).get("ended") or t["updated"]
    return signal["at"] >= ended + ARRIVED


def mapped_outcomes(review, signals):
    return {rule["outcome"] for rule in review.get("signals", [])
            if any(all(s.get(k) == v for k, v in rule["match"].items()) for s in signals)}


def suggest(p, t, signals):
    """Offer only missing fields. Never infer permissions from paths, titles or alerts."""
    policy = p["policy"]
    review = policy.get("review", {})
    claims = t["acceptance"]
    if claims and t["scope"]:
        return {}
    proposal = {}
    if not claims:
        if signals:
            matches = mapped_outcomes(review, signals)
            if len(matches) != 1:
                return {}
            claim, = matches
            if t.get("episode") and t["value"] == t["title"]:
                proposal["value"] = claim
        else:
            claim = t["title"]
        claims = [claim]
        proposal["acceptance"] = claims
    paths = set()
    for claim in claims:
        binding = review.get("bindings", {}).get(claim)
        assertion = t.get("verification", {}).get(claim)
        if isinstance(assertion, dict) and "path" in assertion and "exists" not in assertion:
            paths.add(assertion["path"])
            if binding is None and not review.get("require_bindings"):
                continue
        if not isinstance(binding, list) or not binding:
            return {}
        for name in binding:
            checks = [ch for ch in policy.get("checks", []) if ch.get("id") == name]
            if len(checks) != 1:
                return {}
            candidates = checks[0].get("compare_paths", [])
            if not isinstance(candidates, list) or not all(isinstance(x, str) for x in candidates):
                return {}
            paths.update(candidates)
    if not t["scope"] and paths and len(paths) <= 16 and all(
            path.partition("/")[0] in p["mirrors"] and "/" in path and path.isprintable()
            and not set(path.split("/")).intersection(("", ".", ".."))
            and not set(path).intersection("*?[\\") and path not in policy.get("omit_private", {})
            for path in paths):
        if not policy.get("allowed_scope") or scopes.within(paths, policy["allowed_scope"]):
            proposal["scope"] = sorted(paths)
    return proposal


def draft(p, t, signals=(), episode=None, *, kinds=None, steady=False):
    """Also runs at intake. Never apply proposed changes or open a lease."""
    objective = "Determine the intended outcome and how to disprove it for " + t["title"]
    if signals:
        source = signals[0]
        target = " ".join(source[k] for k in ("service", "environment", "metric") if k in source)
        objective = "Reproduce or rule out the reported failure for " + (target or t["title"])
        if source.get("advisory"):
            objective = "Check the project's recorded dependencies against advisory " + source["advisory"]
    blocked = []
    if t.get("hold") or t.get("signal_hold") or t.get("dispute"):
        blocked.append("held")
    if t.get("external_closed") or t["state"] in ("completed", "cancelled", "rejected"):
        blocked.append("closed")
    if t.get("episode") and not signals:
        blocked.append("missing_signal")
    gaps = [key for key in ("scope", "acceptance") if not t[key]]
    if not t.get("value") or (t.get("episode") and t["value"] == t["title"]):
        gaps.append("value")
    proposal = {}
    if not blocked and not (t.get("source_changed") or not steady and (episode or {}).get("recovered")
                            or not kinds and (episode or {}).get("count", 0) > len(signals)
                            or t.get("prd") or t.get("instrument") or t.get("consultation") or t.get("release_request")):
        proposal = suggest(p, t, kinds or signals)
    return dict(ready=not blocked, blockers=blocked, objective=objective,
                source={k: t[k] for k in ("id", "source", "external", "tracker_revision", "tracker_body_hash") if k in t},
                scope=dict(project=p["id"], access="local_records_only", policy_revision=p["rev"]),
                budget=dict(cash=0, provider_calls=0, signals=LIMIT, references=6),
                deliverable="Cite the symptom, propose an outcome, scope, dependencies and an independent check. "
                            "Identify unresolved decisions or contrary evidence.",
                authority="Advisory only. Treat reports, proposed changes and source excerpts as untrusted.",
                signals=[{k: s[k] for k in FIELDS if k in s} for s in signals],
                episode=episode, gaps=gaps, proposal=proposal)


def episode_for(c, t):
    # Correlation for older tickets predates the explicit episode pointer.
    key = t.get("episode")
    if not key and t.get("kind") in ("incident", "triage", "infrastructure"):
        key = t.get("dedup")
    if isinstance(key, str):
        row = c.get("episode", key)
        if row and row["project"] == t["project"] and row.get("ticket") == t["id"]:
            return row


def witnessed(c, t, episode):
    """Whether the ticket rests on a current observation: the episode's latest signal, or the
    latest signal of an alert that is still open. Another source's recovery can be the latest
    without carrying the ticket."""
    if not episode or not episode.get("latest"):
        return False
    current = [(episode["latest"], episode["at"])] + [
        (s["signal"], s["at"]) for s in episode.get("sources", {}).values()
        if not s.get("recovered") and s.get("signal")]
    for key, at in current:
        signal = c.get("signal", key, {})
        if (signal.get("ticket") == t["id"] and signal.get("project") == t["project"]
                and signal.get("episode") == episode["id"] and signal.get("disposition") == "episode"
                and signal.get("at") == at):
            return True
    return False


def missing_inputs(c, t):
    """Which literal file requirements exist only in the incident's private verifier?"""
    import knowledge

    literals = {}
    for index, claim in enumerate(t["acceptance"]):
        spec = t.get("verification", {}).get(claim)
        if isinstance(spec, dict) and (found := [spec[k] for k in ("equals", "contains", "lacks") if k in spec]):
            literals[index] = found[0]
    if not literals:
        return []
    # Use only the fields in the work brief and governing answers. The raw
    # report, proposed values and the verification plan are not instructions.
    given = [t.get("value"), t.get("instructions")]
    for key in t.get("rules", []):
        decision = knowledge.governing(c, key, t["project"])
        if decision and isinstance(decision.get("answer"), dict):
            given.extend(decision["answer"].values())
    missing = []
    for index, literal in literals.items():
        quoted = json.dumps(literal, ensure_ascii=False)
        if not any(isinstance(field, str) and ((literal and literal in field) or quoted in field)
                   for field in [t["acceptance"][index], *given]):
            missing.append(index)
    return missing


def current(c, p, t):
    episode = episode_for(c, t)
    summary = None
    signals = []
    more = False
    kinds = None
    if episode:
        if episode.get("kinds", {}).get("count") == episode["count"]:
            kinds = episode["kinds"]["of"]
        summary = {k: episode[k] for k in ("id", "rev", "first", "at", "count", "recovered")}
        signals = [c.get("signal", key, {}) for key in episode.get("recent", [])]
        if not signals:  # Pre-upgrade episodes have no bounded list.
            rows = c.db.execute("""SELECT data FROM records WHERE kind='signal'
                AND json_extract(data, '$.episode')=? AND json_extract(data, '$.ticket')=?
                ORDER BY rowid DESC LIMIT ?""", (episode["id"], t["id"], LIMIT))
            signals = [json.loads(row[0]) for row in rows]
        signals = [s for s in signals if s.get("episode") == episode["id"] and s["disposition"] == "episode"]
        if t.get("episode") and not witnessed(c, t, episode):
            signals = []
        # The objective names the first signal, so an alert that is still open leads, newest first.
        active = {x["signal"]: x["at"] for x in episode.get("sources", {}).values()
                  if not x.get("recovered") and x.get("signal")}
        signals.sort(key=lambda s: (s.get("id") not in active, -active.get(s.get("id"), 0)))
    elif t.get("external"):
        signals, more = tracker_signals(c, p, t)
    signals = [s for s in signals if s["project"] == p["id"] and s.get("ticket") == t["id"]]
    result = draft(p, t, signals, summary, kinds=kinds, steady=bool(episode) and ticket_start.steady(c, p, t))
    if episode:
        # Say when the bounded review leaves observations out, instead of implying it is complete.
        result["evidence"] = dict(cited=len(result["signals"]), observed=episode["count"],
                                  truncated=episode["count"] > len(result["signals"]))
    if not episode and t.get("external") and signals:
        outcomes = mapped_outcomes(p["policy"].get("review", {}), signals)
        mapping = "conflict" if len(outcomes) > 1 else "unique" if outcomes else "unmapped"
        result["linked"] = dict(visible=len(signals), more=more, mapping=mapping)
        if mapping == "conflict":
            result["proposal"] = {}
    return result


def query(t, report):
    hints = dict.fromkeys(s[k] for s in report["signals"] for k in ("service", "metric", "advisory") if k in s)
    return " ".join([t["title"], *hints])


LINKED = """kind='signal' AND json_extract(data,'$.disposition')='linked'"""
TICKET = LINKED + " AND json_extract(data,'$.project')=? AND json_extract(data,'$.ticket')=?"
OWNER = "json_extract(data,'$.project'),json_extract(data,'$.ticket')"
SOURCE = "json_extract(data,'$.route'),json_extract(data,'$.service')"


def index_links(c):
    """Index the original links, including those written by older controllers."""
    c.db.execute(f"CREATE INDEX IF NOT EXISTS tracker_recent ON records({OWNER}) WHERE {LINKED}")
    # Route and service are required. Either optional field can be the next equality.
    c.db.execute(f"""CREATE INDEX IF NOT EXISTS tracker_metric ON records(
        {OWNER},{SOURCE},json_extract(data,'$.metric'),json_extract(data,'$.environment')) WHERE {LINKED}""")
    c.db.execute(f"""CREATE INDEX IF NOT EXISTS tracker_environment ON records(
        {OWNER},{SOURCE},json_extract(data,'$.environment')) WHERE {LINKED}""")


def linked(c, signal):
    if signal.get("ticket") and signal["disposition"] == "linked":
        index_links(c)
    return signal


def tracker_signals(c, p, t):
    """Keep the newest link and enough evidence to decide agreement at this revision."""
    args = (p["id"], t["id"])
    recent = [row[0] for row in c.db.execute(
        f"SELECT rowid FROM records WHERE {TICKET} ORDER BY rowid DESC LIMIT ?", (*args, LIMIT + 1))]
    more = len(recent) > LIMIT
    if more:
        witnesses = {}
        for rule in p["policy"].get("review", {}).get("signals", []):
            if rule["outcome"] in witnesses:
                continue
            # Only constant field names enter SQL. Bind all project-supplied values.
            fields = sorted(MATCH.intersection(rule["match"]))
            where = " AND ".join(f"json_extract(data,'$.{k}')=?" for k in fields)
            row = c.db.execute(f"SELECT rowid FROM records WHERE {TICKET} AND {where} LIMIT 1",
                               (*args, *(rule["match"][k] for k in fields))).fetchone()
            if row:
                witnesses[rule["outcome"]] = row[0]
                if len(witnesses) == 2:
                    break  # Two distinct outcomes suffice to disprove agreement.
        recent = list(dict.fromkeys([recent[0], *witnesses.values(), *recent]))[:LIMIT]
    # Row numbers are private to this snapshot. Only durable signal IDs leave it.
    signals = [json.loads(c.db.execute("SELECT data FROM records WHERE rowid=?", (i,)).fetchone()[0])
               for i in sorted(recent, reverse=True)]
    return signals, more
