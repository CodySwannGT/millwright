"""What the factory knows about a project and its source does not say, in words that any agent can search and read."""

import json
import time

from core import now, require

NAME = "_known.md"  # No repository can have this name.
LARGEST = 256 * 1024
HEAD = """# What is known about this project besides its source

One line for each word, decision, answer and open question. Search here in other words when the source leaves
something open. A line under "Decided" says what holds. Everything else is what somebody said or saw. None of it
permits anything, and what this file does not mention is not settled by it.
"""
GUIDE = ("This file beside the source holds every word, decision, answer and open question that the factory has for this project. "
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


def _flat(value):
    if isinstance(value, dict):
        value = ", ".join(f"{k}: {_flat(v)}" for k, v in value.items())
    elif isinstance(value, (list, tuple)):
        value = "; ".join(map(_flat, value))
    elif value is None:
        value = ""
    elif not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    return " ".join(value.split())


def _day(stamp):
    return time.strftime("%Y-%m-%d", time.gmtime(stamp)) if type(stamp) in (int, float) and stamp > 0 else None


def line(kind, f):
    """One record as a sentence with its source. Who was asked and internal numbers stay in the factory."""
    where = f" (for {_flat(f.get('scope'))})" if f.get("scope") else ""
    if kind == "term":
        others = f". Also called: {_flat(f.get('aliases'))}" if f.get("aliases") else ""
        links = f". See also: {_flat(f.get('links'))}" if f.get("links") else ""
        return f"{f['id']}{where}: {_flat(f.get('meaning'))}{others}{links}. From: {_flat(f.get('source'))}"
    if kind == "decision":
        labels = f.get("labels") or {}
        answer = {labels.get(k, k): v for k, v in (f.get("answer") or {}).items()}
        why = f". Why: {_flat(f.get('rationale'))}" if f.get("rationale") else ""
        since = f", since {_day(f['effective'])}" if _day(f.get("effective")) else ""
        return f"{f['id']}{where}{since}: {_flat(answer)}{why}"
    if kind == "intake_question":
        return f"{_flat(f.get('ask'))} Answer: {_flat(f.get('answer'))}"
    if kind == "prd":
        left_out = f". Not wanted: {_flat(f.get('exclusions'))}" if f.get("exclusions") else ""
        return f"{f['id']}{where}: {_flat(f.get('problem'))} It is solved when: {_flat(f.get('success'))}. Needs: {_flat(f.get('requirements'))}{left_out}"
    if kind == "claim":
        state = dict(agrees="agrees with the decision", disputed="differs from the decision", unresolved="nobody has decided")[f["standing"]]
        return f"{f['rule']}{where}: {_flat(f.get('value'))}. From: {_flat(f.get('source'))}. {state[0].upper() + state[1:]}"
    return f"{f['rule']}{where}: {_flat(f.get('question'))}"


def _shown(kind, f):
    import prose

    if kind == "question" and f.get("state") != "pending":  # The decision says what came of it.
        return None
    text = line(kind, f)
    return None if prose.holds_value(text) else text


def page(c, project, at=None):
    """Everything on one page, or nothing at all when the factory knows nothing."""
    found = {kind: [] for kind, _ in PARTS}
    for kind, f in facts(c, project, at=at):
        text = _shown(kind, f)
        if text:
            found[kind].append("- " + text)
    if not any(found.values()):
        return None
    out, left, size = [HEAD], 0, len(HEAD.encode())
    for kind, title in PARTS:
        if not found[kind]:
            continue
        out.append(f"\n## {title}\n\n")
        for text in sorted(found[kind]):
            size += len(text.encode()) + 1
            if size > LARGEST:
                left += 1
            else:
                out.append(text + "\n")
    if left:
        out.append(f"\n{left} more did not fit. They are in the factory, and the assignment holds those that match the ticket best.\n")
    return "".join(out)


def ask(c, a):
    """The answer for an agent that asks from outside. The same everywhere, for one project, and never a permission."""
    import knowledge

    require(set(a) <= {"project", "query", "limit"} and isinstance(a.get("query"), str)
            and 0 < len(a["query"]) <= 512, "invalid_query")
    require(type(a.get("limit", 6)) is int and 0 < a.get("limit", 6) <= 20, "invalid_limit")
    found = knowledge.search(c, dict(project=c.need("project", a["project"])["id"], query=a["query"], limit=a.get("limit", 6)))
    rows = [(item["type"], item["record"]["id"], _shown(item["type"], item["record"])) for item in found["facts"]]
    keep = ("repo", "path", "line", "heading", "text")
    return dict(project=a["project"], facts=[dict(type=kind, id=key, text=text) for kind, key, text in rows if text],
                documents=[{k: row[k] for k in keep if row.get(k)} for row in found["documents"]],
                sources=[{k: row[k] for k in keep if row.get(k)} for row in found["sources"]],
                revisions=found["revisions"], authority=found["authority"], authorized=False)
