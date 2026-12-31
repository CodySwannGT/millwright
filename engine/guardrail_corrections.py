"""What a person said about an answer, kept apart from what agents find.

An agent examines the project. A person only corrects it: "we use something else for that, you missed it".
A later look that finds nothing is not evidence against them, so it never replaces what they said. New
evidence that disagrees is shown beside it, and the person decides.
"""
import re

from core import digest, now, require
from guardrail_questions import QUESTIONS

DAYS = 180 * 86400
TERMS = 10
_IDENTITY = ("kind", "repo", "path", "mark", "id", "ref", "from", "note", "at")


def identity(item):
    """What stays the same when the same evidence is cited again."""
    return digest([item.get(k) for k in _IDENTITY])


def word(record):
    """The person's answer behind a record, including one recorded as a statement or by a person directly."""
    if not record or record.get("said"):
        return (record or {}).get("said")
    if record["state"] == "unknown":
        return None
    spoken = next((i for i in record["evidence"] if i["kind"] == "statement" and i["from"] == "client"), None)
    if spoken:
        note, at, until = spoken["note"], spoken["at"], spoken["until"]
    elif record["respondent_kind"] == "human":
        note, at, until = record["why"], record["updated"], record["updated"] + DAYS
    else:
        return None
    return dict(state=record["state"], note=note, at=at, until=until, checked=True, risks=record["risks"],
                known=sorted(map(identity, record["evidence"])), **({"was": record["was"]} if "was" in record else {}))


def carry(prior, data):
    """Keep a person's answer when somebody looks again. Only a person's newer answer takes its place."""
    said = word(prior)
    if word(dict(data, updated=now())):
        # Remember what the agent had said, so the report can show how often people had to step in.
        was = said.get("was") if said else (prior or {}).get("state")
        return dict(data, was=was) if was not in (None, "unknown") else data
    return dict(data, said=dict(said, checked=True)) if said else data


def weigh(record, items, state, factory, exposed):
    """Set the person's answer against what the evidence supports now. Return the state, a status and the answer."""
    said = word(record)
    if not said:
        return state, None, None
    public = {k: said[k] for k in ("state", "note", "at", "until", "was") if k in said}
    if not record.get("said"):
        return state, "agrees", public
    told = said["state"]
    held = [(row, raw) for row, raw in zip(items, record["evidence"]) if row["status"] == "holds"]
    if told == "missing" and factory or told == "covered" and any(row.get("missed") for row, _ in held):
        told = "partial"
    if now() >= said["until"]:
        return state, "expired", public
    if told == "not_needed" and exposed(said["risks"]):
        return state, "new_risk", public
    if told == state:
        return state, "agrees", public
    if said["checked"] and any(identity(raw) not in said["known"] for _, raw in held):
        return "unknown", "disagreement", public
    return told, "unconfirmed" if said["checked"] else "unchecked", public


def terms(rows, project):
    """Names to look for, by question. Another project's names appear only when marked as fit to share."""
    found = {}
    for row in rows:
        said = row.get("said") or {}
        if row["project"] == project or said.get("shared"):
            found.setdefault(row.get("replaces") or row["question"], set()).update(said.get("look_for", ()))
    return {question: sorted(names) for question, names in found.items() if names}


def people(areas):
    """How often people agreed with an agent's answer or had to correct it. Unreviewed answers prove nothing."""
    counts = dict(confirmed=0, corrected=0, told=0, unreviewed=0)
    for area in areas.values():
        for q in area["questions"]:
            said = q.get("said")
            if said:
                was = said.get("was")
                counts["told" if was is None else "confirmed" if was == said["state"] else "corrected"] += 1
            elif q.get("recorded", "unknown") != "unknown":
                counts["unreviewed"] += 1
    return counts


def correct(c, p, a, risks):
    """Record what a person said. It needs no evidence, because they are the source."""
    import guardrail_answers as answers

    require({"question", "state", "said"} <= set(a) <= {"project", "question", "state", "said", "until", "look_for",
                                                        "shared", "expected"}, "invalid_correction")
    name, expected = a["question"], a.get("expected", 0)
    require(isinstance(name, str) and type(expected) is int and a["state"] in answers.STATES
            and type(a.get("shared", False)) is bool, "invalid_correction")
    prior = c.get(answers.KIND, answers.key(p["id"], name))
    require(prior or name in QUESTIONS, "invalid_question")
    require(not answers._replacing(c, p, name), "question_replaced")
    names, until = a.get("look_for", []), a.get("until", now() + DAYS)
    require(isinstance(names, list) and len(names) <= 5
            and all(isinstance(n, str) and re.fullmatch(r"[a-z0-9][a-z0-9 .+-]{1,39}", n) for n in names),
            "invalid_correction", "look_for takes up to five short lower-case names.")
    require(type(until) is int and now() < until <= now() + answers.YEAR, "invalid_evidence_dates")
    note = answers._text(a["said"], 600, "invalid_correction")
    before = word(prior)
    if a["state"] == "unknown":
        require(prior and prior.get("said"), "nothing_to_withdraw")
        return c.put(answers.KIND, prior["id"], {k: v for k, v in prior.items() if k != "said"}, expected)
    record = prior or dict(project=p["id"], area=name.partition(".")[0], question=name, state="unknown",
                           why="No agent has looked yet", importance="medium", evidence=[], pins=answers._pins(p),
                           respondent_kind="unknown", risks=sorted(risks), signals=[])
    was = before.get("was") if before else record["state"]
    kept = (before or {}).get("look_for", [])
    said = dict(state=a["state"], note=note, at=now(), until=until, checked=False, risks=sorted(risks),
                known=sorted(map(identity, record["evidence"])),
                look_for=list(dict.fromkeys([*names, *kept]))[:TERMS],
                shared=a.get("shared", (before or {}).get("shared", False)),
                **({"was": was} if was not in (None, "unknown") else {}))
    return c.put(answers.KIND, answers.key(p["id"], name), dict(record, said=said), expected)
