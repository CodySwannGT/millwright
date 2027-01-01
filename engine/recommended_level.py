"""Recommend how much must be checked before a release. The owner chooses, and choosing nothing changes nothing."""

import guardrail_answers as answers
from core import Error, now, require

KIND = "guardrail_stakes"
HANDLES = {
    "money": "moves or records money",
    "health": "keeps health records",
    "regulated": "has to prove to somebody outside that it was checked",
    "personal_data": "keeps personal details",
    "identity": "decides who gets in",
}
STRICT = ("money", "health", "regulated")
# A word in a file name is a reason to look, not an answer. It can only make the advice stricter.
GUESSED = ("money",)
NEEDS = {
    "running.alarms": "Nobody can show that an error in production would be noticed.",
    "running.cause": "Nobody can show that the cause of an error could be found.",
    "shipping.undo": "Nobody can show that undoing a release has really been tried.",
}
ORDER = ("prototype", "standard", "regulated")
ROW = {"what", "applies", "why", "evidence"}


def save(c, p, rows, current):
    """Keep what the examining agent says the project handles. Each claim needs a place in the source."""
    require(isinstance(rows, list) and 0 < len(rows) <= len(HANDLES), "invalid_handles",
            "handles is a list with at most one row for each of " + ", ".join(HANDLES) + ".")
    found, pins = {}, answers._pins(p)
    for row in rows:
        require(isinstance(row, dict) and {"what", "applies", "why"} <= set(row) <= ROW
                and isinstance(row["what"], str) and row["what"] in HANDLES and row["what"] not in found
                and type(row["applies"]) is bool, "invalid_handles",
                "Each row has what, applies (true or false), why and evidence.")
        why = row["why"] if isinstance(row["why"], str) else ""
        why = answers._text(" ".join(why.split()), 300, "invalid_handles")
        items = row.get("evidence", [])
        require(isinstance(items, list) and all(isinstance(i, dict) and i.get("kind") == "source" for i in items)
                and (items or not row["applies"]), "invalid_handles",
                "Cite the source for everything that applies.")
        found[row["what"]] = dict(applies=row["applies"], why=why,
                                  evidence=answers._evidence(c, p, pins, [current(i) for i in items]))
    before = c.get(KIND, p["id"], {}).get("handles", {})
    c.put(KIND, p["id"], dict(project=p["id"], handles={**before, **found}, at=now()))
    return sorted(found)


def _handles(c, p):
    """What still holds. A claim whose lines are all gone has to be looked at again."""
    record = c.get(KIND, p["id"], {}).get("handles", {})
    pins = answers._pins(p)
    cited = {(i["repo"], i["path"]) for row in record.values() for i in row["evidence"]}
    found, unreadable = answers._lines(p, pins, cited)
    lines = {name: answers._places(rows) for name, rows in found.items()}, unreadable
    result = {}
    for what, row in record.items():
        items = [answers._observe(i, pins, lines, {}, {}, {}, {}) for i in row["evidence"]]
        if not items or any(i["status"] != "gone" for i in items):
            result[what] = dict(row, evidence=items)
    return result


def _shown(name, question):
    """Whether the answer supports waiting for a check. Written down is not the same as tried."""
    if not question or question["state"] != "covered":
        return False
    if name != "shipping.undo":
        return True
    said = question.get("said") or {}
    return said.get("state") == "covered" and said["standing"] in ("agrees", "unchecked", "unconfirmed") or any(
        # What a vendor says its product can do is no try either.
        i["status"] == "holds" and (i["kind"] in ("run", "factory") or i["kind"] == "statement" and i["from"] == "client")
        for i in question["evidence"])


def recommend(c, p, areas, risks):
    import assurance

    entry = assurance.stored(c, p)
    chosen = (assurance.settings_of(c, p) or {}).get("tier")
    questions = {q["id"]: q for area in areas.values() for q in area["questions"]}
    # A project may have put its own question in the place of one of these.
    questions = {**questions, **{q["replaces"]: q for q in questions.values() if q.get("replaces")}}
    handles = _handles(c, p)
    applies = [what for what in HANDLES if handles.get(what, {}).get("applies")]
    guessed = [risk for risk in GUESSED if risk in risks and risk not in handles]
    missing = [dict(question=name, says=says) for name, says in NEEDS.items() if not _shown(name, questions.get(name))]
    unknown = [what for what in HANDLES if what not in handles]
    because = [dict(what=what, says=f"This project {HANDLES[what]}.", why=handles[what]["why"],
                    evidence=handles[what]["evidence"]) for what in applies]
    if set(applies) & set(STRICT):
        level = "regulated"
    elif guessed:
        level = "regulated"
        because += [dict(what=what, guess=True, says=f"File or goal names suggest that this project {HANDLES[what]}. "
                         "Nobody has confirmed it.") for what in guessed]
    elif missing or unknown:
        level = None
    else:
        level = "standard" if applies else "prototype"
    result = dict(level=level, because=because, missing=missing, not_examined=unknown, chosen=chosen,
                  owner="human", covers="Checks that the factory runs. The project's own pipeline changes only through a ticket.")
    if level is None:
        result["until_then"] = "Run every check before a release. That is what happens when nothing is chosen."
    settings = (entry or {}).get("settings") or {}
    waits = any(row.get("mode") != "blocking" for row in settings.get("placement", {}).values()) if chosen else False
    looser = bool(chosen and (waits if level is None else ORDER.index(chosen) < ORDER.index(level)))
    if looser:
        result["looser_than_recommended"] = True
    if level and (looser or not entry):
        # This only previews. The owner approves what the preview returns. A stricter choice is left alone.
        keep = ("obligations", "classes") + (("placement",) if level != "regulated" else ())
        result["preview"] = dict(op="assurance.configure", args=dict(
            project=p["id"], expected=(entry or {}).get("rev", 0),
            settings=dict({k: settings[k] for k in keep if k in settings}, tier=level)))
    return result


def ready(c, p, areas, risks):
    """The report still answers when this part cannot be read."""
    try:
        return recommend(c, p, areas, risks)
    except answers.UNREADABLE as e:
        return dict(level=None, unavailable=getattr(e, "code", "source_unavailable"))
