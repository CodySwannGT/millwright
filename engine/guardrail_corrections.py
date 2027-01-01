"""What a person said about an answer, kept apart from what agents find.

An agent examines the project. A person only corrects it: "we use something else for that, you missed it".
A later look that finds nothing is not evidence against them, so it never replaces what they said. New
evidence that disagrees is shown beside it, and the person decides.
"""
import json
import re

from core import digest, now, require
from guardrail_questions import QUESTIONS

DAYS = 180 * 86400
TERMS = 10
HEARD = 60
_IDENTITY = ("kind", "repo", "path", "mark", "id", "ref", "caught", "from", "note")
_WORDS = ("state", "note", "at")
# Only the person can say which is right, or whether what they said still holds.
ASK = ("disagreement", "expired", "new_risk")


def identity(item):
    """What stays the same when the same evidence is cited again. Another date is not another finding."""
    return digest([item.get(k) for k in _IDENTITY] + ([item["setting"]] if item["kind"] == "host" else []))


def _statements(record):
    return [i for i in record["evidence"] if i["kind"] == "statement" and i["from"] == "client"]


def _heard(record):
    """The client's words that already gave this question an answer. Words behind an open question have yet to."""
    if not record:
        return set()
    return {*record.get("heard", ()), *(map(identity, _statements(record)) if record["state"] != "unknown" else ())}


def _which(said):
    """Tell one answer from another. Every new answer has other words, another state or another time."""
    return said and digest([said.get(k) for k in _WORDS])


def _spoken(record, heard=(), last=None):
    """What a person says in this answer: their own words when they answer directly, or else the latest statement."""
    if record["state"] == "unknown":
        return None
    if record["respondent_kind"] == "human":
        at = record.get("updated", now())
        return dict(state=record["state"], note=record["why"], at=at, until=at + DAYS)
    # The same words under another date are not another answer, unless they still say the same thing.
    found = [i for i in _statements(record) if identity(i) not in heard
             or last and (last["state"], last.get("note")) == (record["state"], i["note"])]
    said = max(found, key=lambda i: i["at"], default=None)
    return said and dict({k: said[k] for k in ("note", "at", "until")}, state=record["state"])


def _held(record):
    """The person's last word on this question, including that they took it back."""
    if not record or "said" in record:
        return (record or {}).get("said")
    # Recorded by a version that kept no separate answer.
    said = _spoken(record)
    return said and dict(said, risks=record["risks"], known=sorted(map(identity, record["evidence"])))


def _own(record):
    """Which answer this whole record is, when a person gave it rather than an agent."""
    return _which(_held(record)) if record and "said" not in record else (record or {}).get("own")


def word(record):
    """The answer a person gave to this question and has not taken back."""
    said = _held(record)
    return said if said and said["state"] != "unknown" else None


def latest(record, replaced=None):
    """What a person last said about a need, and the other answer when they answered both questions.

    Each question keeps only what was said about it. Nothing is copied when one takes another's place, so
    nothing has to be put back when that ends.
    """
    found = sorted(filter(None, (word(replaced), word(record))), key=lambda said: said["at"])
    other = found[0] if len(found) == 2 and _which(found[0]) != _which(found[1]) else None
    return (found[-1] if found else None), other


def cited(*records):
    """Every check ever cited for a question. Leaving one out of a later answer does not excuse what it missed."""
    return {i for r in records if r for i in r.get("checks", ())} | {
        i["id"] for r in records if r for i in r["evidence"] if i["kind"] == "check"}


def carry(prior, data, replaced=None):
    """Keep a person's answer when somebody looks again. Only a newer answer from a person takes its place.

    Return the record, and the new answer if a person gave one.
    """
    last = max(filter(None, (_held(replaced), _held(prior))), key=lambda said: said["at"], default=None)
    spoken, before = _spoken(data, _heard(prior) | _heard(replaced), last), latest(prior, replaced)[0]
    # Citing something the client said before their last answer does not make it their latest.
    if spoken and data["respondent_kind"] != "human" and last and spoken["at"] <= last["at"]:
        spoken = None
    data = dict(data, recalled=True, checks=sorted(cited(prior, data)),
                heard=sorted(_heard(prior) | _heard(data))[-HEARD:])
    if spoken:
        was = before.get("was") if before else (prior or {}).get("state")
        spoken.update(risks=data["risks"], known=sorted(map(identity, data["evidence"])),
                      **({"was": was} if was not in (None, "unknown") else {}))
        data.update(said=_kept(prior, spoken), own=_which(spoken))
    else:
        data.update(said=_held(prior))
    seen = _which(latest(data, replaced)[0])
    # Without a scan at the time, an answer covers the risks the first look after it found, not later ones.
    same = next((r for r in (prior, replaced) if r and seen and r.get("seen") == seen and "seen_risks" in r), None)
    return dict(data, seen=seen, seen_risks=same["seen_risks"] if same else data["risks"]), spoken


def recall(c, record):
    """Put back what a person said when a version that does not look in the history has written over it.

    1.40.46 and older leave out what they do not know, and 1.40.48 takes such an answer to mean that nobody spoke.
    Neither writes `recalled`, so any answer without it is held against its history once, in the order it was
    written. What a person said directly counts from then on, also when they took an answer back. A statement that
    an agent cites counts only when it is newer than that.
    """
    if not record or record.get("recalled"):
        return record
    import guardrail_answers as answers

    # A damaged event is for the audit to report. It must not take every project's report down.
    history = ("with history as (select seq, case when json_valid(data) then json_extract(data, '$.body') end as body "
               "from events where kind='guardrail_answer' and id=? and seq>?) ")
    start = c.db.execute(history + "select max(seq) from history where json_extract(body, '$.deleted')",
                         (record["id"], 0)).fetchone()[0] or 0
    # Everything up to the last answer that was held against its history is in that answer already.
    first = c.db.execute(
        history + "select coalesce(max(case when json_extract(body, '$.recalled') then seq end), min(seq)) "
        "from history where json_extract(body, '$.recalled') or json_extract(body, '$.said.at') is not null",
        (record["id"], start)).fetchone()[0]
    held = before = None
    others = {}
    for row in c.db.execute(history + "select body from history where body is not null order by seq",
                            (record["id"], first - 1)).fetchall() if first else ():
        later = json.loads(row["body"])
        name = later.get("replaces")
        if name not in others:
            others[name] = answers.stored(c, dict(id=record["project"]), name) if name else None
        said = _held(others[name])
        # What was said about the other question after this answer had no part in it.
        replaced = others[name] if said and said["at"] <= later["updated"] else None
        held, before = _taken_in(held, before, later, replaced) if held else later, later
    if held and before["rev"] != record["rev"]:
        held = _taken_in(held, before, record, None)  # The event of the current answer is the damaged one.
    return dict(held or record, recalled=True)


def _taken_in(held, before, later, replaced):
    """Add the next answer in the history to what is known so far. `before` is the one written just before it."""
    said, last = later.get("said"), _held(held)
    quoted = {(i["note"], i["at"]) for i in (*_statements(before), *_statements(later))}
    told = said and _which(said) != _which(before.get("said")) and (said.get("note"), said["at"]) not in quoted
    # A word recorded at its own time was said then, whatever the clock showed before.
    told = told and (not last or said["at"] >= min(last["at"], later["updated"] - 1))
    # Its author either knew the person's last word or wrote down a new one.
    if told or said and _which(said) == _which(last):
        return dict(later, said=_kept(held, said), checks=sorted(cited(held, later)),
                    heard=sorted(_heard(held) | _heard(later))[-HEARD:])
    if said and replaced and _which(said) == _which(_held(replaced)):
        replaced = None  # The other question has these words from this answer. They are not older than themselves.
    taken = carry(held, later, replaced)[0]
    if later["state"] in ("covered", "partial"):
        return taken
    # Nobody told this author what the person said. Finding nothing is no look at the correction.
    return {k: v for k, v in taken.items() if k not in ("seen", "seen_risks")} | {
        k: held[k] for k in ("seen", "seen_risks") if k in held}


def _kept(record, said):
    """Names and exclusions outlive the answer they came with, until it is taken back.

    Each call says whether its own names may be shared. Listing a private name earlier never shares it.
    """
    if said["state"] == "unknown":
        return said
    old, given = word(record) or {}, {n for k in ("private", "shared") for n in said.get(k, ())}
    lists = {k: [*said.get(k, ()), *(n for n in old.get(k, ()) if n not in given)][:TERMS]
             for k in ("private", "shared")}
    return dict(said, **lists, unrelated=sorted({*old.get("unrelated", ()), *said.get("unrelated", ())}))


def pass_on(c, record, change):
    """A question standing in for another speaks for both, so an answer already given to the other must not go stale."""
    import guardrail_answers as answers

    if word(record):
        c.put(answers.KIND, record["id"], change(record))


def weigh(record, replaced, items, state, factory, missed, exposed):
    """Set the person's answer against what the evidence supports now.

    Return the state, a status, the answer and whether an agent has looked since.
    """
    said, before = latest(record, replaced)
    if not said:
        return state, None, None, True
    own, told = _which(said) == _own(record), said["state"]
    checked = own or _which(said) == record.get("seen")
    public = {k: said[k] for k in (*_WORDS, "until", "was") if k in said}
    if before:
        public["before"] = {k: before[k] for k in _WORDS}
    # A person can overrule what an agent concluded, never what the factory does or has seen fail.
    # A check is ruled out for one question at a time. An answer given to both is recorded on both.
    mine = set((word(record) or {}).get("unrelated", ()))
    others = set((word(replaced) or {"unrelated": mine}).get("unrelated", ()))
    failed = sorted(((cited(record) - mine) | (cited(replaced) - others)) & set(missed))
    if told == "covered" and failed:
        told, public["limited_by"] = "partial", failed
    elif told == "missing" and factory:
        told = "partial"
    limited = told != said["state"]
    if told == state or own and limited and state == said["state"]:
        return told, "limited" if limited else "agrees", public, checked
    if own:
        # They answered from this evidence themselves. When it is gone, somebody has to look again.
        return state, "unsupported", public, checked
    if now() >= said["until"]:
        return state, "expired", public, checked
    risks = record.get("seen_risks") if said["risks"] is None and checked else said["risks"]
    if told == "not_needed" and risks is not None and exposed(risks):
        return state, "new_risk", public, checked
    fresh = any(row["status"] == "holds" and identity(raw) not in said["known"]
                and not (raw["kind"] == "statement" and raw["at"] <= said["at"])
                for row, raw in zip(items, record["evidence"]))
    if checked and fresh and record["state"] not in ("unknown", said["state"]):
        return "unknown", "disagreement", public, checked
    return told, "limited" if limited else "unconfirmed" if checked else "unchecked", public, checked


def steps(standing, checked, todo):
    """Add what a person's answer calls for, without hiding work that is already waiting on somebody."""
    waiting = [step for step in todo if step in ("approve", "wait")]
    if standing in ASK:
        return ["ask", *(step for step in todo if step == "recheck"), *waiting]
    return todo if checked else ["look", *waiting]


def starting(name, record):
    """Whether this answer is about the starting question of that name.

    A project may have asked something of its own under a name that a later version gave to a starting question.
    That stays the project's question. What somebody said about it is no answer to the other one.
    """
    return name in QUESTIONS and (not record or bool(record.get("starting")) or not record.get("replaces")
                                  and record.get("ask") in (None, QUESTIONS[name]["ask"]))


def subject(name, record):
    """The question an answer speaks to: the one it replaces, or its own."""
    replaces = (record or {}).get("replaces")
    return replaces or (name if name not in QUESTIONS or starting(name, record) else "own " + name)


def terms(rows, project):
    """Names to look for, by question. Another project's names appear only when marked as fit to share."""
    found = {}
    for row in rows:
        said = word(row) or {}
        names = {*said.get("shared", ()), *(said.get("private", ()) if row["project"] == project else ())}
        if names:
            found.setdefault(subject(row["question"], row), set()).update(names)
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
    prior = answers.stored(c, p, name)
    require(prior or name in QUESTIONS, "invalid_question")
    require(not answers._replacing(c, p, name), "question_replaced")
    replaced = answers.stored(c, p, prior["replaces"]) if prior and prior.get("replaces") else None
    names, until, unrelated = a.get("look_for", []), a.get("until", now() + DAYS), a.get("unrelated", [])
    require(isinstance(names, list) and len(names) <= 5
            and all(isinstance(n, str) and re.fullmatch(r"[a-z0-9][a-z0-9 .+-]{1,39}", n) for n in names),
            "invalid_correction", "look_for takes up to five short lower-case names.")
    require(isinstance(unrelated, list) and all(isinstance(i, str) and i in cited(prior, replaced) for i in unrelated),
            "invalid_correction", "unrelated names checks that were cited for this question.")
    require(type(until) is int and now() < until <= now() + answers.YEAR, "invalid_evidence_dates")
    note = answers._text(a["said"], 600, "invalid_correction")
    before = latest(prior, replaced)[0]
    if a["state"] == "unknown":
        require(before, "nothing_to_withdraw")
        change = _withdrawn
        record = prior
    else:
        record = prior or dict(
            project=p["id"], area=name.partition(".")[0], question=name, ask=QUESTIONS[name]["ask"],
            starting=True, state="unknown", why="No agent has looked yet",
            importance="medium", evidence=[], pins=answers._pins(p), respondent_kind="unknown", recalled=True,
            risks=sorted(risks or ()), signals=[])
        was = before.get("was") if before else record["state"]
        said = dict(state=a["state"], note=note, at=now(), until=until, risks=None if risks is None else sorted(risks),
                    known=sorted(map(identity, [*record["evidence"], *(replaced or record)["evidence"]])),
                    **({"was": was} if was not in (None, "unknown") else {}))
        chosen = "shared" if a.get("shared") else "private"

        def change(record):
            return dict(record, own=_own(record), checks=sorted(cited(record)),
                        said=_kept(record, dict(said, **{chosen: names}, unrelated=unrelated)))
    saved = c.put(answers.KIND, answers.key(p["id"], name), change(record), expected)
    pass_on(c, replaced, change)
    return saved


def _withdrawn(record):
    """Take an answer back. What a person answered directly has nothing else behind it."""
    left = dict(record, said=dict(state="unknown", at=now()), checks=sorted(cited(record)),
                heard=sorted(_heard(record))[-HEARD:])
    if _own(record):
        left.update(state="unknown", why="A person took this answer back", evidence=[], respondent_kind="unknown")
        left.pop("options", None)
    return dict(left, own=None)
