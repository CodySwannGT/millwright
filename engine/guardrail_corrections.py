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
_WORDS = ("state", "note", "at")
# Only the person can say which is right, or whether what they said still holds.
ASK = ("disagreement", "expired", "new_risk")


def identity(item):
    """What stays the same when the same evidence is cited again. Another date is not another finding."""
    return digest([item.get(k) for k in _IDENTITY])


def _known(record):
    return sorted(map(identity, record["evidence"]))


def cited(*records):
    """Every check ever cited for this need. Leaving one out of a later answer does not excuse what it missed."""
    return {i for r in records if r for i in r.get("checks", ())} | {
        i["id"] for r in records if r for i in r["evidence"] if i["kind"] == "check"}


def _spoken(record):
    """What a person says in this answer: their own words when they answer directly, or else the latest statement."""
    if record["state"] == "unknown":
        return None
    if record["respondent_kind"] == "human":
        at = record.get("updated", now())
        return dict(state=record["state"], note=record["why"], at=at, until=at + DAYS)
    found = [i for i in record["evidence"] if i["kind"] == "statement" and i["from"] == "client"]
    last = max(found, key=lambda i: i["at"], default=None)
    return last and dict({k: last[k] for k in ("note", "at", "until")}, state=record["state"])


def _held(record):
    """The person's last word on record, including that they took it back."""
    if not record or "said" in record:
        return (record or {}).get("said")
    # Recorded by a version that kept no separate answer.
    said = _spoken(record)
    return said and dict(said, checked=True, own=True, risks=record["risks"], known=_known(record))


def word(record):
    """The answer a person gave and has not taken back."""
    said = _held(record)
    return said if said and said["state"] != "unknown" else None


def _newest(*answers):
    """One need has one answer: the latest. When two questions become one, show the other beside it."""
    found = sorted(filter(None, answers), key=lambda a: (a["state"] != "unknown", a["at"]))
    if len(found) < 2:
        return found[0] if found else None
    old, new = found[-2:]
    lists = {mine: sorted({*new.get(mine, ()), *(set(old.get(mine, ())) - set(new.get(other, ())))})[:TERMS]
             for mine, other in (("private", "shared"), ("shared", "private"))}
    beside = {k: old[k] for k in _WORDS} if old["state"] != "unknown" else new.get("before")
    if beside and [beside[k] for k in _WORDS] == [new.get(k) for k in _WORDS]:
        beside = new.get("before")
    return dict(new, **lists, known=sorted({*new.get("known", ()), *old.get("known", ())}),
                unrelated=sorted({*new.get("unrelated", ()), *old.get("unrelated", ())}),
                **({"before": beside} if beside else {}))


def carry(prior, data, replaced=None):
    """Keep a person's answer when somebody looks again. Only a newer answer from a person takes its place."""
    said, spoken = _newest(_held(prior), _held(replaced)), _spoken(data)
    data = dict(data, checks=sorted(cited(prior, replaced, data)))
    live = said and said["state"] != "unknown"
    # Citing something the client said before their last answer does not make it their latest.
    if spoken and (data["respondent_kind"] == "human" or not said or spoken["at"] > said["at"]):
        kept = {k: said[k] for k in ("was", "private", "shared", "unrelated") if live and k in said}
        if not live and prior and prior["state"] != "unknown":
            kept["was"] = prior["state"]  # Shows how often people had to step in.
        said = dict(kept, **spoken, checked=True, own=True, risks=data["risks"], known=_known(data))
    elif live:
        said = dict(said, checked=True, own=False, risks=data["risks"] if said["risks"] is None else said["risks"])
    return dict(data, said=said) if said else data


def give_back(c, p, name, saved):
    """A question that comes back must not repeat an answer the person has since changed on its replacement."""
    import guardrail_answers as answers

    prior = c.get(answers.KIND, answers.key(p["id"], name))
    if prior:
        said = _newest(_held(prior), word(saved)) if word(prior) else _held(prior)
        c.put(answers.KIND, prior["id"], dict(prior, checks=sorted(cited(prior, saved)),
                                              **({"said": dict(said, own=False)} if said else {})))


def _blank(p, name, risks):
    import guardrail_answers as answers

    return dict(project=p["id"], area=name.partition(".")[0], question=name, state="unknown",
                why="No agent has looked yet", importance="medium", evidence=[], pins=answers._pins(p),
                respondent_kind="unknown", risks=sorted(risks or ()), signals=[])


def weigh(record, items, state, factory, missed, exposed):
    """Set the person's answer against what the evidence supports now. Return the state, a status and the answer."""
    said = word(record)
    if not said:
        return state, None, None
    public, told = {k: said[k] for k in (*_WORDS, "until", "was", "before") if k in said}, said["state"]
    # A person can overrule what an agent concluded, never what the factory does or has seen fail.
    failed = sorted((cited(record) - set(said.get("unrelated", ()))) & set(missed)) if told == "covered" else []
    if failed or told == "missing" and factory:
        told = "partial"
    limited = dict(limited_by=failed) if failed else {}
    if told == state:
        return state, "limited" if told != said["state"] else "agrees", dict(public, **limited)
    if said.get("own"):
        # They answered from this evidence themselves. When it is gone, somebody has to look again.
        return (told, "limited", dict(public, **limited)) if state == said["state"] else (state, "unsupported", public)
    if now() >= said["until"]:
        return state, "expired", public
    if told == "not_needed" and said["risks"] is not None and exposed(said["risks"]):
        return state, "new_risk", public
    fresh = any(row["status"] == "holds" and identity(raw) not in said["known"]
                and not (raw["kind"] == "statement" and raw["at"] <= said["at"])
                for row, raw in zip(items, record["evidence"]))
    if said["checked"] and fresh and record["state"] not in ("unknown", said["state"]):
        return "unknown", "disagreement", public
    if told != said["state"]:
        return told, "limited", dict(public, **limited)
    return told, "unconfirmed" if said["checked"] else "unchecked", public


def steps(said, standing, todo):
    """Add what a person's answer calls for, without hiding work that is already waiting on somebody."""
    waiting = [step for step in todo if step in ("approve", "wait")]
    if standing in ASK:
        return ["ask", *(step for step in todo if step == "recheck"), *waiting]
    return ["look", *waiting] if said and not said["checked"] else todo


def terms(rows, project):
    """Names to look for, by question. Another project's names appear only when marked as fit to share."""
    found, replaced = {}, {(row["project"], row["replaces"]) for row in rows if row.get("replaces")}
    for row in rows:
        # A replaced question handed its names on, so they are taken back in one place.
        said = (row["project"], row["question"]) not in replaced and word(row) or {}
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
                                                        "shared", "unrelated", "expected"}, "invalid_correction")
    name, expected = a["question"], a.get("expected", 0)
    require(isinstance(name, str) and type(expected) is int and a["state"] in answers.STATES
            and type(a.get("shared", False)) is bool, "invalid_correction")
    prior = c.get(answers.KIND, answers.key(p["id"], name))
    require(prior or name in QUESTIONS, "invalid_question")
    require(not answers._replacing(c, p, name), "question_replaced")
    names, until, unrelated = a.get("look_for", []), a.get("until", now() + DAYS), a.get("unrelated", [])
    require(isinstance(names, list) and len(names) <= 5
            and all(isinstance(n, str) and re.fullmatch(r"[a-z0-9][a-z0-9 .+-]{1,39}", n) for n in names),
            "invalid_correction", "look_for takes up to five short lower-case names.")
    require(isinstance(unrelated, list) and all(isinstance(i, str) and i in cited(prior) for i in unrelated),
            "invalid_correction", "unrelated names checks that were cited for this question.")
    require(type(until) is int and now() < until <= now() + answers.YEAR, "invalid_evidence_dates")
    note = answers._text(a["said"], 600, "invalid_correction")
    before = word(prior)
    if a["state"] == "unknown":
        require(before, "nothing_to_withdraw")
        left = dict(prior, said=dict(state="unknown", at=now()), checks=sorted(cited(prior)))
        if before.get("own"):
            # The whole record was their answer. Nothing else stands behind it.
            left.update(state="unknown", why="A person took this answer back", evidence=[], respondent_kind="unknown")
            left.pop("options", None)
        return c.put(answers.KIND, prior["id"], left, expected)
    record = prior or _blank(p, name, risks)
    was = before.get("was") if before else record["state"]
    before = before or {}
    # Each call says whether its own names may be shared. Nothing private becomes shared by being listed earlier.
    lists = {k: [n for n in before.get(k, []) if n not in names] for k in ("private", "shared")}
    chosen = "shared" if a.get("shared") else "private"
    lists[chosen] = [*names, *lists[chosen]][:TERMS]
    said = dict(lists, state=a["state"], note=note, at=now(), until=until, checked=False, own=False,
                risks=None if risks is None else sorted(risks), known=_known(record),
                unrelated=sorted({*before.get("unrelated", ()), *unrelated}),
                **({"was": was} if was not in (None, "unknown") else {}))
    return c.put(answers.KIND, answers.key(p["id"], name),
                 dict(record, said=said, checks=sorted(cited(record))), expected)
