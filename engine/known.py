"""What the factory knows about a project and its source does not say, in words that any agent can search and read."""

import functools
import json
import time
from pathlib import Path

import credential_text
from core import digest, now, require

NAME = "_known.md"  # No repository can have this name.
LARGEST = 256 * 1024
NAMED = 100
ROOM = NAMED * 210 + 1000  # For the headings, and for the names of what does not fit.
HEAD = """# What is known about this project besides its source

One line for each word, decision, answer and open question. Search here in other words when the source leaves
something open. A line under "Decided" says what holds. Everything else is what somebody said or saw. None of it
permits anything, and what this file does not mention is not settled by it. A word marked [\u2026] may be a password
or a key. When the work depends on it, say so in your summary instead of guessing.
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
            # What a session may read or use is no fact about the project.
            if kind == "intake_question" and (not intake.told(f) or f.get("kind", "fact") != "fact"):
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


def ordinary(c, project):
    """The words this project often uses in its documents and facts where no credential is near. Each piece counts once."""
    import index_rows
    import prose

    idx = c.get("index", project)
    rows = index_rows.read(c, idx) if idx else []
    usual = credential_text.Ordinary(row["text"] for row in rows if "withheld" not in row and row["kind"] == prose.KIND)
    for kind, f in told(c, project):
        if not credential_text.near(text := line(kind, f)):
            usual.add(text)
    return usual


def _usual(c, project):
    """Reads the whole index of a project. So it waits until a line needs it, and most pages have none."""
    return functools.cache(lambda: ordinary(c, project))


def _shown(usual, kind, f):
    """The line without what looks like a key or directly follows "password:".

    Somebody wrote a fact down on purpose, and no file holds the rest of it. So everything else stays.
    """
    text = line(kind, f)
    return usual().hide(text, only_value=True) if credential_text.near(text) else text


def _fitting(found, room):
    """What has room and what has not, by kind. Decisions come first. Then the smallest parts, so that no large one takes the room of the others."""
    size = {kind: sum(len(text.encode()) + 3 for _, text, _ in rows) for kind, rows in found.items()}
    if sum(size.values()) <= room:
        return found, {}
    kept, left, order = {}, {}, sorted(found, key=lambda kind: (kind != "decision", size[kind]))
    for n, kind in enumerate(order):
        share, kept[kind], left[kind] = room if kind == "decision" else room // (len(order) - n), [], []
        for row in found[kind]:
            cost = len(row[1].encode()) + 3
            fits = cost <= share
            (kept if fits else left)[kind].append(row)
            share, room = share - cost * fits, room - cost * fits
    return kept, left


def page(c, project, at=None):
    """Everything on one page, or nothing at all when the factory knows nothing."""
    found = {kind: [] for kind, _ in PARTS}
    usual = _usual(c, project)
    for kind, f in told(c, project, at):
        # An observation that differs from a decision says more than one that agrees with it.
        found[kind].append((("disputed", "unresolved", "agrees").index(f["standing"]) if kind == "claim" else 0, _shown(usual, kind, f), _name(kind, f)))
    found = {kind: sorted(rows) for kind, rows in found.items()}
    kept, left = _fitting(found, LARGEST - len(HEAD.encode()) - ROOM)
    out = [HEAD]
    for kind, title in PARTS:
        if kept[kind]:
            out += [f"\n## {title}\n\n", *(f"- {text}\n" for text in sorted(text for _, text, _ in kept[kind]))]
    missing = sorted(((title, left[kind], len(found[kind])) for kind, title in PARTS if left.get(kind)), key=lambda part: len(part[1]))
    if missing:
        # A rule that is left out in silence looks as if there were none.
        names = [name for _, rows, _ in missing for _, _, name in rows]
        out.append("\n## Did not fit here\n\nThe factory has these too. When the work depends on one, say so in your summary instead of guessing.\n\n")
        out += [f"{title}: {len(rows)} of {total} left out\n" for title, rows, total in missing]
        listed = ["- " + usual().hide(name, only_value=True).encode()[:200].decode(errors="ignore") + "\n" for name in names[:NAMED]]
        out += ["\n", *listed, *([f"- {len(names) - NAMED} more\n"] if len(names) > NAMED else [])]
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

    require(set(a) <= {"project", "query", "limit"} and isinstance(a.get("query"), str)
            and 0 < len(a["query"]) <= 512, "invalid_query")
    require(type(a.get("limit", 6)) is int and 0 < a.get("limit", 6) <= 20, "invalid_limit")
    project = c.need("project", a["project"])["id"]
    found = knowledge.search(c, dict(project=project, query=a["query"], limit=a.get("limit", 6)), given=told(c, project))
    usual = _usual(c, project)
    facts = [dict(type=item["type"], id=_name(item["type"], item["record"]), text=_shown(usual, item["type"], item["record"]))
             for item in found["facts"]]
    for fact in facts:
        if credential_text.near(fact["id"]) and fact["type"] == "claim":
            fact["id"] = usual().hide(fact["id"], only_value=True)
    # An index from an older version may still hold a value. The factory builds it again by itself.
    ready = c.need("index", project).get("withheld") is not None
    keep = ("repo", "path", "line", "heading", "text", "missing", "withheld")
    places = {name: [{k: row[k] for k in keep if row.get(k)} for row in found[name]] if ready else [] for name in ("documents", "sources")}
    return dict(project=project, facts=facts, **places, revisions=found["revisions"], authority=found["authority"], authorized=False,
                **({} if ready else dict(waiting="The index of the source is not up to date. Ask again after the next change.")))
