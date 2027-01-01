"""Read-only rule discovery and measured context costs, separate from enforcement."""

from collections import Counter
import json
from pathlib import Path

from core import digest, now, require
import guidance_facts
import guidance_patterns
import project_extend
import quality_git


def inspect(files):
    """Use only decoded, bounded text. Degradation must be visible on a partial tree."""
    text = {}
    omitted = Counter()
    remaining = 32 << 20

    def priority(path):
        return Path(path).name.lower() not in {"agents.md", "claude.md", "skill.md"}

    for path in sorted(files, key=priority):
        data = files[path]
        if len(data) > 1 << 20 or len(data) > remaining or len(text) >= 10000:
            omitted["size_or_count"] += 1
            continue
        try:
            text[path] = data.decode("utf-8")
        except UnicodeError:
            omitted["encoding"] += 1
            continue
        remaining -= len(data)
    results = []
    documentation = {}
    counts = Counter()
    for scanner in (guidance_facts, guidance_patterns):
        try:
            rows = scanner.scan(text, documentation) if scanner is guidance_facts else scanner.scan(text)
        except (ValueError, TypeError, RecursionError, OverflowError, KeyError, IndexError):
            # A malformed declaration must not disable project intake or look clean.
            omitted[scanner.__name__] += 1
            continue
        for row in rows:
            counts[row["code"]] += 1
            if len(results) < 200:
                results.append(row)
    summary = dict(
        documentation=documentation, advisory=True, scanned=len(text), omitted=dict(omitted), counts=dict(counts),
        truncated=sum(counts.values()) - len(results),
    )
    return dict(summary=summary, findings=results)


def shared(c):
    # Only these platform-owned supplements can be selected. The mandate
    # and repository instructions are outside the lesson lifecycle.
    return json.loads((c.root / "docs/optional-guidance.json").read_bytes())


def maintenance(c, project):
    import economy_trials

    suites = [s for s in c.all("suite") if s["project"] == project and s["kind"] == "guidance"]
    at = now()
    lessons = [l for l in c.all("lesson") if l["project"] == project]
    rows = []
    for lesson in sorted(lessons, key=lambda l: l["due"])[:128]:
        linked = [s for s in suites if s["lesson"] == lesson["id"]]
        covered = any(economy_trials.covers(c, s, at) for s in linked)
        rows.append(dict(
            id=lesson["id"], shared=lesson.get("shared"), active=lesson["active"],
            instruction_sha256=digest(lesson["instruction"].encode()), due=lesson["due"],
            registered=covered, last_review=lesson.get("last_review"), pending=lesson.get("review"),
            decision=lesson.get("decision"), deliveries=lesson["deliveries"],
            acknowledged=lesson["acknowledged"], review_seconds=lesson.get("review_seconds", 0),
            delivered_bytes=lesson["bytes"], measured_gain=lesson.get("assessment", {}).get("relative_gain"),
        ))
    return dict(shared={k:digest(v.encode()) for k,v in shared(c).items()}, lessons=rows,
                omitted=len(lessons)-len(rows), suites=len(suites),
                recurring=sum(s.get("recurring", False) and economy_trials.covers(c,s,at) for s in suites))


def observations(c, project):
    """Count receipts separately from worker acknowledgement and causal evidence."""
    lessons = [x for x in c.all("lesson") if x["project"] == project]
    reservations = [r for r in c.all("reservation") if r["project"] == project]
    budgets = []
    selection = Counter()
    for r in reservations:
        attempt = c.get("attempt", r["id"], {})
        budget = attempt.get("launch_budget") or attempt.get("transfer_budget")
        plan = attempt.get("guidance_selection")
        if plan and attempt.get("launched"):
            mode = plan["mode"]
            selection[mode + "_launches"] += 1
            omitted = plan["matched"] - plan["proposed"]
            saved = plan["eligible_bytes"] - plan["proposed_bytes"]
            selection["shadow_would_omit" if mode == "shadow" else "bounded_omitted"] += omitted
            selection["shadow_would_save_bytes" if mode == "shadow" else "bounded_saved_bytes"] += saved
        if budget:
            budgets.append(budget)
    at = now()
    return dict(
        selection=dict(selection), attempts=len(reservations),
        attempts_with_budget_signal=len(budgets),
        shortened_leases=sum(
            b["expires"] - b["started_at"] < b["requested"]["seconds"]
            for b in budgets if isinstance(b.get("requested"), dict) and type(b["requested"].get("seconds")) in (int, float)
        ),
        optional_lessons=len(lessons),
        active_due=sum(x["active"] and x["due"] <= at for x in lessons),
        deliveries=sum(x.get("deliveries", 0) for x in lessons),
        acknowledged=sum(x.get("acknowledged", 0) for x in lessons),
        delivered_bytes=sum(x.get("bytes", 0) for x in lessons),
        review_seconds=sum(x.get("review_seconds", 0) for x in lessons),
    )


def audit(c, args):
    """Re-evaluate fresh mirror heads and current analyzers even after an upgrade."""
    import readiness_inventory
    import friction
    import quality
    from delivery import heads
    from knowledge import mandate

    require(set(args) == {"project"}, "project_required")
    project = c.need("project", args["project"])
    pins = heads(project)
    intake = c.need("quality_intake", project["id"])
    repos = {}
    charter = mandate(c).encode()
    for name, revision in pins.items():
        _, files, skipped = quality_git.snapshot(project["mirrors"][name], revision,
                                                 preserved=project.get("preserved_assets", {}).get(name))
        preview = readiness_inventory.preview(c.root, project["mirrors"][name], revision, files)
        report = dict(inspect(files), skipped=len(skipped), embedded=preview)
        if "mandate" in preview:
            report["matches_current_mandate"] = preview["mandate"] == "current"
        repos[name] = report
    analyzers = [digest(Path(mod.__file__).read_bytes()) for mod in (guidance_facts, guidance_patterns)]
    platform = readiness_inventory.platform_digest(c.root)
    return dict(
        schema=1, project=project["id"], advisory=True, pins=pins, intake_pins=intake["pins"],
        gaps=project_extend.unread(project), repositories=repos,
        analyzer=digest([digest(Path(__file__).read_bytes()), *analyzers, platform]), embedded_platform=platform,
        mandate_sha256=digest(charter), observed=observations(c, project["id"]),
        mandate_bytes=len(charter), maintenance=maintenance(c, project["id"]),
        quality=quality.portfolio(c, project), friction=friction.report(c, project["id"]),
        limits="Static leads and recorded usage only. No verdict on necessity, authority or benefit.",
    )
