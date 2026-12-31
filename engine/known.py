"""What the factory knows about a project and its source does not say, in words that any agent can search and read."""

import json
import time
from pathlib import Path

import credential_text
from core import digest, now, require

NAME = "_known.md"  # No repository can have this name.
LARGEST = 256 * 1024
NAMED = 200
HEAD = """# What is known about this project besides its source

One line for each word, decision, answer and open question. Search here in other words when the source leaves
something open. A line under "Decided" says what holds. Everything else is what somebody said or saw. None of it
permits anything, and what this file does not mention is not settled by it.
"""
GUIDE = ("This file beside the source holds the words, decisions, answers and open questions that the factory has for this project. "
         "Search it, in other words too, whenever the source leaves a rule open. It is evidence and permits nothing. "
         "What the assignment says comes first. Changes to the file are thrown away.")
PARTS = (("decision", "Decided"), ("term", "What words mean here"), ("intake_question", "What people answered"),
         ("prd", "What is wanted"), ("claim", "What was seen, not decided"), ("question", "Still open. Do not guess these."))


def facts(c, project, scope=None, at=None):
    """Words, decisions in force, claims, questions, goals and what people answered. Search and this page share them."""
    import intake
    import knowledge

    at = now() if at is None else at
    for kind in ("term", "decision", "claim", "question", "prd", "intake_question"):
        for f in c.all(kind):
            if f.get("project") != project:
                continue
            if kind == "intake_question" and not intake.told(f):
                continue
            if kind == "decision":
                f = knowledge.governing(c, f["id"], project, at)
                if f is None:
                    continue
            if f.get("withdrawn") or (scope and f.get("scope") != scope):
                continue
            if kind == "claim":
                answer = knowledge.governing(c, f["rule"], project, at)
                if answer and answer["scope"] != f["scope"]:
                    answer = None
                state = ("unresolved" if not answer
                         else "agrees" if answer["answer"] == f.get("value") else "disputed")
                f = dict(f, standing=state, governing_revision=answer["rev"] if answer else None)
            yield kind, f


def told(c, project, at=None):
    """The facts for somebody who cannot look into the factory. A decision carries the wording of its question."""
    asked = {}
    for q in sorted(c.all("question"), key=lambda q: q.get("base") or 0):
        if q.get("project") == project and q.get("state") == "answered":
            asked[q["id"]] = asked[q["rule"]] = q.get("question")
    for kind, f in facts(c, project, at=at):
        if kind == "question" and f.get("state") != "pending":
            continue  # Its words would push out the decision that settled it.
        if kind == "decision":
            f = dict(f, question=asked.get(f.get("source")) or asked.get(f["id"]))
        yield kind, f


def _flat(value):
    """One line, whatever somebody wrote. A line break could make a remark look like a decision of its own."""
    import intake

    if isinstance(value, dict):
        value = ", ".join(f"{_flat(k)}: {_flat(v)}" for k, v in value.items())
    elif isinstance(value, (list, tuple)):
        value = "; ".join(map(_flat, value))
    elif value is None:
        value = ""
    elif not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    return " ".join(intake._HIDDEN.sub(" ", value).split())


def _day(stamp):
    return time.strftime("%Y-%m-%d", time.gmtime(stamp)) if type(stamp) in (int, float) and stamp > 0 else None


def _name(kind, f):
    return _flat(f.get(dict(question="rule", claim="rule", intake_question="key").get(kind, "id")))


def _answer(f):
    labels = f.get("labels") or {}
    used = list(labels.values())
    return _flat({(labels[k] if used.count(labels[k]) == 1 else f"{labels[k]} ({k})") if k in labels else k: v
                  for k, v in (f.get("answer") or {}).items()})


def line(kind, f):
    """One record as a sentence with its source. Who was asked and internal numbers stay in the factory."""
    def part(before, field):
        return before + _flat(f[field]) if f.get(field) else ""

    start = _name(kind, f) + (f" (for {_flat(f['scope'])})" if f.get("scope") else "")
    if kind == "term":
        return f"{start}: {_flat(f.get('meaning'))}{part('. Also called: ', 'aliases')}{part('. See also: ', 'links')}{part('. From: ', 'source')}"
    if kind == "decision":
        since = f", since {_day(f['effective'])}" if _day(f.get("effective")) else ""
        return f"{start}{since}:{part(' ', 'question')} {_answer(f)}{part('. Why: ', 'rationale')}"
    if kind == "intake_question":
        return f"{_flat(f.get('ask'))} Answer: {_flat(f.get('answer'))}"
    if kind == "prd":
        return (f"{start}: {_flat(f.get('problem'))}{part(' It is solved when: ', 'success')}{part('. Needs: ', 'requirements')}"
                f"{part('. Not wanted: ', 'exclusions')}")
    if kind == "claim":
        state = dict(agrees="Agrees with the decision", disputed="Differs from the decision", unresolved="Nobody has decided")[f["standing"]]
        return f"{start}: {_flat(f.get('value'))}{part('. From: ', 'source')}. {state}"
    return f"{start}: {_flat(f.get('question'))}"


def _shown(kind, f):
    """The line, or nothing when it may hold a credential."""
    text = line(kind, f)
    return None if credential_text.given(text) else text


def _missing(rows):
    """Say what is not on the page. A rule that is left out in silence looks as if there were none."""
    names = [f"- {name if len(name) <= 100 and not credential_text.given(name) else 'one with a name that is not shown'}: {why}" for name, why in rows]
    more = [f"- {len(names) - NAMED} more"] if len(names) > NAMED else []
    return ["\n## Not shown here\n\nThe factory has these too. When the work depends on one, say so in your summary instead of guessing.\n\n",
            *(row + "\n" for row in names[:NAMED] + more)] if names else []


def page(c, project, at=None):
    """Everything on one page, or nothing at all when the factory knows nothing."""
    found, missing, size = {kind: [] for kind, _ in PARTS}, [], len(HEAD.encode())
    for kind, f in told(c, project, at):
        text = _shown(kind, f)
        if text:
            found[kind].append((text, _name(kind, f)))
        else:
            missing.append((_name(kind, f), "may hold a credential"))
    out = [HEAD]
    for kind, title in PARTS:
        shown = []
        for text, name in sorted(found[kind]):
            if size + len(text.encode()) + 3 > LARGEST:
                missing.append((name, "did not fit"))
            else:
                size += len(text.encode()) + 3
                shown.append(f"- {text}\n")
        if shown:
            out += [f"\n## {title}\n\n", *shown]
    out += _missing(sorted(missing))
    return "".join(out) if len(out) > 1 else None


def put(c, project, folder):
    """Lay the page beside the source and return what the assignment says about it.

    It only helps. Whatever goes wrong here is noted, and the work starts without it.
    """
    try:
        text = page(c, project)
        if text is None:
            return None
        data = text.encode()
        (Path(folder) / NAME).write_bytes(data)
        return dict(file=NAME, sha256=digest(data), use=GUIDE)
    except Exception as e:
        (Path(folder) / NAME).unlink(missing_ok=True)
        c.event("known.deferred", project, dict(reason=getattr(e, "code", type(e).__name__)))
        return None


def ask(c, a):
    """The answer for an agent that asks from outside. The same everywhere, for one project, and never a permission."""
    import knowledge
    import prose

    require(set(a) <= {"project", "query", "limit"} and isinstance(a.get("query"), str)
            and 0 < len(a["query"]) <= 512, "invalid_query")
    require(type(a.get("limit", 6)) is int and 0 < a.get("limit", 6) <= 20, "invalid_limit")
    project = c.need("project", a["project"])["id"]
    found = knowledge.search(c, dict(project=project, query=a["query"], limit=a.get("limit", 6)), given=told(c, project))

    def fact(kind, f):
        text, name = _shown(kind, f), _name(kind, f)
        return dict(type=kind, id=name, text=text) if text else dict(
            type=kind, id="" if credential_text.given(name) else name, withheld="This may hold a credential, so it is not shown.")

    def place(row):
        if credential_text.shaped(row["text"]):  # An index from an older version may still hold such a line.
            row = dict(row, text="credential", withheld=prose.WITHHELD)
        return {k: row[k] for k in ("repo", "path", "line", "heading", "text", "withheld") if row.get(k)}

    return dict(project=project, facts=[fact(item["type"], item["record"]) for item in found["facts"]],
                documents=[place(row) for row in found["documents"]], sources=[place(row) for row in found["sources"]],
                revisions=found["revisions"], authority=found["authority"], authorized=False)
