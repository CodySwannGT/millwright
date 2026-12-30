"""Vectors for engine/metric_outcomes.py's pure and projection-reading helpers.

Run: python3 -I -B engine-rs/mw-engine/tests/vectors/metric_outcomes.py
It rewrites metric_outcomes.json next to it. `merged`, `overlap`, `cohort` and `balance` take plain
values; `stops` and `timeline` read an in-memory projection built from the listed facts with
metric_store.SCHEMA. Synthetic data only.
"""

import json
import pathlib
import sqlite3
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[3] / "engine"))
CLOCK = 1767000000

from core import Error, canonical  # noqa: E402
import metric_outcomes as mo  # noqa: E402
import metric_store as store  # noqa: E402

mo.now = lambda: CLOCK
H = "a" * 64


def outcome(fn):
    try:
        result = fn()
        try:
            canonical(result)
        except (TypeError, ValueError):
            # The controller could not store this response: Rust hands such requests to Python.
            return {"unserializable": True}
        return {"ok": result}
    except Error as e:
        return {"error": e.code, "message": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"raised": type(e).__name__}


def projection(facts):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for f in facts:
        db.execute("INSERT INTO facts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (f.get("origin", ""), f["ref"], f["project"], f["source"], f["metric"], f.get("id", "x"),
                    f["at"], f.get("amount"), canonical(f.get("tags", {})) if not isinstance(f.get("tags"), str)
                    else f["tags"], f.get("revision", 1), f.get("hash", H), f.get("seq", 1)))
    return db


def row(metric, at, amount=None, revision=1, **tags):
    return dict(origin="", ref=f"{metric}/{at}/{revision}/{sorted(tags.items())}", project="p", source="s",
                metric=metric, id="i", at=at, amount=amount, tags=tags, revision=revision, hash=H, seq=1)


out = {"clock": CLOCK, "merged": [], "overlap": [], "cohort": [], "balance": [], "stops": [], "timeline": []}

for pairs in ([], [[1, 5], [3, 9], [20, 30]], [[10, 20], [1, 2], [2, 4]], [[5, 5]], [[0, 3]], "x",
              [[1, 2, 3]], [[1, CLOCK + 1]], [[1, True]], [[1.0, 2]], [[1, 2]] * 257, [[3, 4], [1, 2]] * 3):
    out["merged"].append({"pairs": pairs, "result": outcome(lambda: mo.merged(pairs))})
for a, b in (([[1, 10]], [[5, 20]]), ([[1, 3], [7, 9]], [[2, 8]]), ([], [[1, 2]]), ([[1, 2]], [[2, 3]])):
    out["overlap"].append({"a": a, "b": b, "result": mo.overlap(a, b)})

stamp = CLOCK
day = 86400
base = stamp - 10 * day
rows = [
    row("ticket.started", base, 1.0, ticket="t1", role="dev"),
    row("ticket.started", base + 5, 1.0, ticket="t2", role="dev"),
    row("ticket.started", base + 9, 1.0, ticket="t3", role="ops"),
    row("ticket.started", stamp - 40 * day, 1.0, ticket="old"),
    row("attempt.started", base + 10, 1.0, revision=1, ticket="t1", attempt="a1"),
    row("attempt.started", base + 11, 1.0, revision=2, ticket="t1", attempt="a2"),
    row("attempt.started", base + 12, 1.0, ticket="t2", attempt="b1"),
    row("attempt.started", base + 13, 1.0, ticket="t3", attempt="c1"),
    row("attempt.slot_seconds", base + 20, 1800.0, ticket="t1", attempt="a1"),
    row("attempt.slot_seconds", base + 21, 1200.0, ticket="t1", attempt="a2"),
    row("attempt.slot_seconds", base + 22, 600.0, ticket="t2", attempt="b1"),
    row("attempt.slot_seconds", base + 23, 300.0, ticket="t3", attempt="c1"),
    row("delivery.verified", base + 100, 1.0, ticket="t1"),
    row("delivery.verified", base + 100, 1.0, ticket="t2"),
    row("delivery.verified", stamp - 60, 1.0, ticket="t3"),
    row("delivery.escape", base + 200, 1.0, ticket="t2"),
    row("ticket.stage_seconds", base + 300, 5.0, revision=2, ticket="t1", outcome="completed"),
    row("ticket.stage_seconds", base + 299, 5.0, revision=1, ticket="t1", outcome="repair"),
    row("ticket.stage_seconds", base + 300, 5.0, ticket="t2", outcome="completed"),
    row("ticket.stage_seconds", base + 300, 5.0, ticket="t3", outcome="ready"),
    row("ticket.completed", base + 300, 1.0, ticket="t1"),
    row("ticket.completed", base + 300, 1.0, ticket="t2"),
    row("ticket.rejected", base + 300, 1.0, ticket="t3"),
    row("cost.cash_usd", base + 400, 0.25, ticket="t1", attempt="a1"),
    row("cost.cash_usd", base + 400, 0.5, ticket="t1", attempt="a2"),
    row("cost.cash_usd", base + 400, 0.125, ticket="t2", attempt="b1"),
    row("cost.cash_usd", base + 400, 1.0, ticket="t3", attempt="c1"),
    row("outcome.accepted", base + 500, 1.0, ticket="t1", attempt="a2", **{"class": "review"}),
    row("outcome.accepted", base + 500, 0.0, ticket="t2", attempt="b1", **{"class": "review"}),
    row("outcome.accepted", base + 500, 1.0, ticket="t3", attempt="c1", **{"class": "review"}),
    row("outcome.accepted", base + 500, 1.0, ticket="t1", attempt="a1", **{"class": "production"}),
]
done = [r for r in rows if r["tags"].get("ticket") != "t3"]
closed = done + [row("delivery.verified", base + 100, 1.0, ticket="t9"), row("ticket.started", base + 7, 1, ticket=7),
                 row("delivery.verified", base + 50, 1, ticket=7.0)]
missing = rows + [row("outcome.accepted", base + 600, None, ticket="t2", attempt="b1", **{"class": "product"}),
                  row("attempt.slot_seconds", base + 24, None, ticket="t2", attempt="b2")]
bad_tags = [row("ticket.started", base, 1.0, ticket=["t"])]
window = dict(project="p", window=3600)
sets = dict(rows=rows, done=done, closed=closed, missing=missing, none=[], bad_tags=bad_tags)
out["row_sets"] = sets
names = {id(v): k for k, v in sets.items()}
for case_rows, a in (
    (rows, window),
    (rows, dict(window, basis="review")),
    (rows, dict(window, basis="production")),
    (rows, dict(window, role="dev")),
    (rows, dict(window, role="dev", since=base, until=base + 6)),
    (done, window),
    (done, dict(window, window=day * 20)),
    (closed, window),
    (missing, dict(window, basis="product")),
    (missing, window),
    (sets["none"], window),
    (rows, dict(window, scope="client")),
    (rows, dict(window, scope="other")),
    (rows, dict(window, window=0)),
    (rows, dict(window, window=True)),
    (rows, dict(window, since=stamp - 40 * day)),
    (rows, dict(window, until=stamp + 2)),
    (rows, dict(window, basis="cash")),
    (rows, dict(window, extra=1)),
    (rows, dict(window, role="bad id")),
    (rows, {"project": "p"}),
    (bad_tags, window),
):
    out["cohort"].append({"rows": names[id(case_rows)], "a": a, "stamp": stamp,
                          "result": outcome(lambda: mo.cohort(case_rows, a, stamp))})


def bill(metric, amount, provider="aws", period="2026-11"):
    return dict(metric=metric, amount=amount, tags=dict(provider=provider, period=period))


for case_rows in (
    [bill("billing.total_usd", 100.5), bill("billing.direct_usd", 50.25), bill("billing.allocated_usd", 30.125),
     bill("billing.unassigned_usd", 20.125)],
    [bill("billing.total_usd", 0.3), bill("billing.direct_usd", 0.1), bill("billing.direct_usd", 0.2)],
    [bill("billing.total_usd", 1), bill("billing.direct_usd", 1), bill("billing.unassigned_usd", 0.0)],
    [bill("billing.total_usd", 10), bill("billing.total_usd", 10)],
    [bill("billing.direct_usd", 3.3333333333333335), bill("billing.direct_usd", None)],
    [bill("billing.total_usd", 1e-30), bill("billing.allocated_usd", 1e-30), bill("other", 2, provider="gcp")],
    [bill("billing.total_usd", 12345678901234.567), bill("billing.direct_usd", 0.1)],
    [],
):
    out["balance"].append({"rows": case_rows, "result": outcome(lambda: mo.balance(case_rows, "aws", "2026-11"))})


def fact(metric, at, amount=None, origin="", project="", **tags):
    return dict(origin=origin, ref=f"{metric}/{at}/{sorted(tags.items())}/{amount}", project=project, source="s",
                metric=metric, at=at, amount=amount, tags=tags)


pauses = [
    fact("ticket.started", stamp - 500, 1, project="p", ticket="t1"),
    fact("ticket.started", stamp - 400, 1, project="p", ticket="t2"),
    fact("ticket.started", stamp - 300, 1, origin="peer", project="p", ticket="t3"),
    fact("factory.pause", stamp - 450, 1, reason="emergency"),
    fact("factory.pause_seconds", stamp - 440, 30, reason="emergency"),
    fact("factory.pause", stamp - 350, 1, reason="maintenance"),
    fact("factory.pause_seconds", stamp - 340, None, reason="maintenance"),
    fact("factory.pause", stamp - 250, 1, reason="unknown"),
]
state = dict(detail_since=stamp - 30 * day, truncated=False, complete=True)
for facts, st, a in (
    (pauses, state, {}),
    (pauses[:6], state, {}),
    (pauses[:6], dict(state, truncated=True), {}),
    (pauses[:6], dict(state, truncated=True), {"since": stamp - 1000}),
    (pauses[:5], state, {"since": stamp - 445, "until": stamp}),
    ([], state, {}),
    (pauses, state, {"since": stamp - 31 * day}),
    (pauses, state, {"until": stamp + 2}),
    (pauses, state, {"since": 5.0}),
    (pauses, state, {"other": 1}),
    (pauses[3:5], state, {}),
    (pauses + [fact("factory.pause", stamp - 10, 1, reason=7)], state, {}),
):
    db = projection(facts)
    out["stops"].append({"facts": facts, "state": st, "a": a, "result": outcome(lambda: mo.stops(db, st, a))})


def ci(metric, at, amount, job=None, ref=None, **tags):
    t = dict(repository="r1", run_id="99", attempt="1", **tags)
    if job is not None:
        t["job_id"] = job
    return dict(origin="", ref=ref or f"{metric}/{job}/{at}", project="p", source="github-actions", metric=metric,
                at=at, amount=amount, tags=t)


jobs = [
    ci("ci.job", stamp - 100, 1, job=1, ref="j1", conclusion="success", suite="unit", runner="linux"),
    ci("ci.job_seconds", stamp - 100, 60, job=1, ref="j1s", conclusion="success"),
    ci("ci.queue_seconds", stamp - 100, 5, job=1, ref="j1q", conclusion="success"),
    ci("ci.job", stamp - 50, 1, job=2, ref="j2", conclusion="failure"),
    ci("ci.job_seconds", stamp - 50, 80, job=2, ref="j2s", conclusion="failure"),
    ci("ci.job", stamp - 10, 1, job="3", ref="j3", conclusion="skipped"),
    ci("ci.job", stamp - 200, 1, job=4, ref="j4", conclusion="success"),
    ci("ci.span_seconds", stamp - 10, 190, ref="span"),
]
base_a = dict(project="p", repository="r1", run_id="99", attempt="1")
for facts, a in (
    (jobs, base_a),
    (jobs, dict(base_a, offset=1, limit=2)),
    (jobs[:6] + jobs[7:], dict(base_a, limit=50)),
    (jobs[:5], base_a),
    (jobs, dict(base_a, run_id="98")),
    (jobs, dict(base_a, limit=0)),
    (jobs, dict(base_a, offset=3001)),
    (jobs, dict(base_a, other=1)),
    (jobs, {"project": "p", "repository": "r1"}),
    (jobs, dict(base_a, repository="bad id")),
    (jobs + [ci("ci.job", stamp - 5, 1, ref="nojob", conclusion="x")], base_a),
    (jobs + [ci("ci.job_seconds", stamp - 70, 100, job=5, ref="j5", conclusion="success")], dict(base_a, offset=2)),
):
    db = projection(facts)
    out["timeline"].append({"facts": facts, "a": a, "result": outcome(lambda: mo.timeline(db, "p", a))})

(HERE / "metric_outcomes.json").write_text(json.dumps(out, separators=(",", ":")) + "\n")
