"""Select optional advice. Authority, acceptance and mandate never pass through this module."""

import json

from core import canonical, digest, require
from knowledge import words


def settings(policy):
    option = policy.get("guidance", {})
    require(isinstance(option, dict) and set(option) <= {"mode", "bytes"}, "invalid_guidance")
    mode, limit = option.get("mode", "shadow"), option.get("bytes", 8192)
    require(mode in ("shadow", "bounded") and type(limit) is int and 2 <= limit <= 65536,
            "invalid_guidance")
    return mode, limit


def eligible(c, ticket, profile):
    # Also install the index on existing authorities. Keep legacy non-text areas
    # in the global bucket and apply the original equality test below.
    c.db.execute("""
        create index if not exists active_lessons on records(
            json_extract(data,'$.project'), json_extract(data,'$.profile'),
            case when json_type(data,'$.area')='text' then json_extract(data,'$.area') else '' end
        ) where kind='lesson' and json_extract(data,'$.active')=1
    """)
    area = ticket.get("area")
    rows = c.db.execute("""
        select data from records indexed by active_lessons
        where kind='lesson' and json_extract(data,'$.active')=1
          and json_extract(data,'$.project')=? and json_extract(data,'$.profile')=?
          and (case when json_type(data,'$.area')='text' then json_extract(data,'$.area') else '' end)
              in ('', ?) order by rowid
    """, (ticket["project"], profile, area if isinstance(area, str) else ""))
    for row in rows:
        lesson = json.loads(row[0])
        if not lesson.get("area") or lesson["area"] == area:
            yield lesson


def plan(work, lessons, mode, limit):
    title = words(work["title"])
    terms = set(title.split() + words(work["acceptance"]).split())
    ranked, original = [], []
    total = 1
    for lesson in lessons:
        text = lesson["instruction"]
        size = len(canonical(text)) + 1  # ASCII JSON string and its separator
        total += size
        if mode == "shadow":
            original.append(lesson)
        evidence = (words(lesson["case"]), words(text))
        exact = any(" " + title + " " in " " + part + " " for part in evidence) if title else False
        hits = len(terms.intersection(" ".join(evidence).split()))
        rank = (-exact, -hits, not lesson.get("area"), lesson["id"])
        ranked.append((rank, size, lesson["rev"]))

    # Only compact sort keys persist for the entire eligible set in bounded mode.
    selected = {}
    used = 1
    ranked.sort()
    for rank, size, revision in ranked:
        if used + size <= limit:
            selected[rank[-1]] = revision
            used += size
    summary = dict(version=1, mode=mode, limit=limit, matched=len(ranked), proposed=len(selected),
                   eligible_bytes=max(2, total), proposed_bytes=max(2, used),
                   proposed_sha256=digest(list(selected.items())))
    return original, ranked, selected, summary


def select(c, ticket, work):
    profile = ticket["route"]["profile"]
    mode, limit = settings(c.need("project", ticket["project"])["policy"])
    original, _, selected, summary = plan(work, eligible(c, ticket, profile), mode, limit)
    summary["through"] = c.db.execute("select max(seq) from events").fetchone()[0]
    sent = original if mode == "shadow" else [c.need("lesson", key) for key in selected]
    return sent, selected, summary


def inspect(c, args):
    """Rebuild a ranked page on demand from history instead of logging exclusions at launch."""
    start = args.get("offset", 0)
    require(type(start) is int and start >= 0, "invalid_offset")
    attempt = c.need("attempt", args["attempt"])
    saved = attempt.get("guidance_selection")
    require(saved and saved["version"] == 1, "selection_unavailable")
    through = saved["through"]
    row = c.db.execute("""
        select data from events where kind='ticket' and id=? and seq<=? order by seq desc limit 1
    """, (attempt["ticket"], through)).fetchone()
    ticket = json.loads(row[0])["body"]
    require(ticket["project"] == args["project"], "project_scope")
    profile = attempt["route"]["profile"]
    work = json.loads(c.read(attempt["context"]))["work"]

    def historical():
        for row in c.db.execute("""
            select data from events where seq in (
                select max(seq) from events where kind='lesson' and seq<=? group by id
            )
        """, (through,)):
            lesson = json.loads(row[0])["body"]
            if (lesson.get("active") and lesson["project"] == ticket["project"]
                    and lesson["profile"] == profile
                    and (not lesson.get("area") or lesson["area"] == ticket.get("area"))):
                yield lesson

    # Reconstruct only the proposal. Shadow sends every eligible lesson.
    _, ranked, proposed, proof = plan(work, historical(), "bounded", saved["limit"])
    require(dict(proof, mode=saved["mode"], through=through) == saved, "selection_mismatch")
    page = [dict(id=rank[-1], revision=rev, proposed=rank[-1] in proposed,
                 included=saved["mode"] == "shadow" or rank[-1] in proposed)
            for rank, _, rev in ranked[start:start + 100]]
    end = start + len(page)
    return dict(project=ticket["project"], attempt=attempt["id"], selection=saved, lessons=page,
                launched=bool(attempt.get("launched")), next=end if end < len(ranked) else None)


def confirm(c, ticket, sent, selected, used):
    # Confirm precisely the launch snapshot, even if the catalog changed while unlocked.
    acknowledged = {x for x in used if isinstance(x, str)} if isinstance(used, list) else set()
    route = ticket["route"]
    for lesson in sent:
        key = lesson["id"]
        receipt = digest([ticket["attempt"], key])
        if c.get("guidance_receipt", receipt):
            continue
        instruction = lesson["instruction"].encode()
        sha = digest(instruction)
        seen = sha in acknowledged
        c.put("guidance_receipt", receipt, dict(
            lesson=key, lesson_revision=lesson["rev"], project=lesson["project"], ticket=ticket["id"],
            attempt=ticket["attempt"], instruction=sha, bytes=len(instruction), acknowledged=seen,
            profile=route["profile"], revision=route["profile_revision"], proposed=key in selected,
        ))
        current = c.need("lesson", key)
        count = current.get("acknowledged", 0) + int(seen)
        c.put("lesson", key, dict(
            current, uses=count, acknowledged=count,
            acknowledged_revision=route["profile_revision"] if seen else current.get("acknowledged_revision"),
            deliveries=current.get("deliveries", 0) + 1, bytes=current["bytes"] + len(instruction),
        ))
