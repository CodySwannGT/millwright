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
_IDENTITY = ("kind", "repo", "path", "mark", "id", "ref", "caught", "from", "note")
# Only the person can say which is right, or whether what they said still holds.
ASK = ("disagreement", "expired", "new_risk")
# Kept from one answer to the next, whoever gives it.
_KEPT = ("was", "private", "shared", "checks")


def identity(item):
    """What stays the same when the same evidence is cited again. Another date is not another finding."""
    return digest([item.get(k) for k in _IDENTITY])


def _spoken(record):
    return next((i for i in record["evidence"] if i["kind"] == "statement" and i["from"] == "client"), None)


def _checks(*records):
    return sorted({i["id"] for r in records if r for i in r["evidence"] if i["kind"] == "check"})


def word(record):
    """The person's answer behind a record, including one recorded as a statement or by a person directly."""
    if not record or record.get("said"):
        return (record or {}).get("said")
    statement = _spoken(record)
    if record["state"] == "unknown" or not statement and record["respondent_kind"] != "human":
        return None
    note, at, until = ((statement[k] for k in ("note", "at", "until")) if statement
                       else (record["why"], record["updated"], record["updated"] + DAYS))
    return dict(record.get("heard", {}), state=record["state"], note=note, at=at, until=until, checked=True,
                risks=record["risks"], known=sorted(map(identity, record["evidence"])))


def carry(prior, data, replaced=None):
    """Keep a person's answer when somebody looks again. Only a newer answer from a person takes its place."""
    said, statement = word(prior) or word(replaced), _spoken(data)
    # Citing something the client said before their last answer does not make it their latest.
    newer = data["state"] != "unknown" and (data["respondent_kind"] == "human" or statement and (
        not said or statement["at"] > said["at"]))
    kept = {k: said[k] for k in _KEPT if said and k in said} | dict(checks=_checks(prior, data, said and dict(
        evidence=[dict(kind="check", id=i) for i in said.get("checks", ())])))
    if newer:
        if not said and prior and prior["state"] != "unknown":
            kept["was"] = prior["state"]  # Shows how often people had to step in.
        return dict(data, heard=kept)
    if not said:
        return data
    risks = data["risks"] if said["risks"] is None else said["risks"]
    return dict(data, said=dict(said, **kept, checked=True, risks=risks))


def weigh(record, items, state, factory, missed, exposed):
    """Set the person's answer against what the evidence supports now. Return the state, a status and the answer."""
    said = word(record)
    if not said:
        return state, None, None
    public, told = {k: said[k] for k in ("state", "note", "at", "until", "was") if k in said}, said["state"]
    # A person can overrule what an agent concluded, never what the factory does or has seen fail.
    if told == "missing" and factory or told == "covered" and set(said.get("checks", ())) & set(missed):
        told = "partial"
    limited = told != said["state"]
    if not record.get("said"):
        return (told, "limited", public) if limited and state == said["state"] else (state, "agrees", public)
    if told == state:
        return state, "limited" if limited else "agrees", public
    if now() >= said["until"]:
        return state, "expired", public
    if told == "not_needed" and said["risks"] is not None and exposed(said["risks"]):
        return state, "new_risk", public
    fresh = any(row["status"] == "holds" and identity(raw) not in said["known"]
                and not (raw["kind"] == "statement" and raw["at"] <= said["at"])
                for row, raw in zip(items, record["evidence"]))
    if said["checked"] and fresh and record["state"] not in ("unknown", said["state"]):
        return "unknown", "disagreement", public
    return told, "limited" if limited else "unconfirmed" if said["checked"] else "unchecked", public


def steps(said, standing, todo):
    """Add what a person's answer calls for, without hiding work that is already waiting on somebody."""
    waiting = [step for step in todo if step in ("approve", "wait")]
    if standing in ASK:
        return ["ask", *(step for step in todo if step == "recheck"), *waiting]
    return ["look", *waiting] if said and not said["checked"] else todo


def terms(rows, project):
    """Names to look for, by question. Another project's names appear only when marked as fit to share."""
    found = {}
    for row in rows:
        said = row.get("said") or row.get("heard") or {}
        names = {*said.get("shared", ()), *(said.get("private", ()) if row["project"] == project else ())}
        if names:
            found.setdefault(row.get("replaces") or row["question"], set()).update(names)
    return {question: sorted(names) for question, names in found.items()}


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
    """Record what a person said. It needs no evidence, because they are the source.

    Without a current scan the risks are unknown, so the next look records them.
    """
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
    before = word(prior) or {}
    if a["state"] == "unknown":
        require(prior and prior.get("said"), "nothing_to_withdraw")
        return c.put(answers.KIND, prior["id"], {k: v for k, v in prior.items() if k != "said"}, expected)
    record = prior or dict(project=p["id"], area=name.partition(".")[0], question=name, state="unknown",
                           why="No agent has looked yet", importance="medium", evidence=[], pins=answers._pins(p),
                           respondent_kind="unknown", risks=sorted(risks or ()), signals=[])
    was = before.get("was") if before else record["state"]
    # Each call says whether its own names may be shared. Nothing private becomes shared by being listed earlier.
    lists = {k: [n for n in before.get(k, []) if n not in names] for k in ("private", "shared")}
    chosen = "shared" if a.get("shared") else "private"
    lists[chosen] = [*names, *lists[chosen]][:TERMS]
    said = dict(lists, state=a["state"], note=note, at=now(), until=until, checked=False,
                risks=None if risks is None else sorted(risks), known=sorted(map(identity, record["evidence"])),
                checks=sorted({*before.get("checks", ()), *_checks(record)}),
                **({"was": was} if was not in (None, "unknown") else {}))
    return c.put(answers.KIND, answers.key(p["id"], name), dict(record, said=said), expected)
