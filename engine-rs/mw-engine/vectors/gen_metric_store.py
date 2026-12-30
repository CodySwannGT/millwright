"""Record metric_store helper outcomes for the Rust port (issue #234).

Run from the repository root: python3 -I -B engine-rs/mw-engine/vectors/gen_metric_store.py
Synthetic facts on in-memory projections. Writes vectors/metric_store.json.
"""

import json
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "engine"))

import metric_store  # noqa: E402
from core import Error  # noqa: E402


def outcome(fn, *args):
    try:
        return {"ok": fn(*args)}
    except Error as e:
        return {"error": e.code}
    except Exception as e:  # noqa: BLE001
        return {"raised": type(e).__name__}


def steps(seq):
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.row_factory = sqlite3.Row
    db.executescript(metric_store.SCHEMA)
    try:
        for step in seq:
            if step[0] == "materialize":
                metric_store.materialize(db, *step[1:])
            else:
                metric_store.prune(db, *step[1:])
        rows = {t: [dict(r) for r in db.execute(f"SELECT * FROM {t} ORDER BY {o}")]
                for t, o in (("facts", "origin,ref"), ("daily", "project,source,metric,day"))}
        decoded = [metric_store.decode(r) for r in db.execute("SELECT * FROM facts ORDER BY origin,ref")]
        return {"ok": {"rows": rows, "decoded": decoded}}
    except Error as e:
        return {"error": e.code}
    except Exception as e:  # noqa: BLE001
        return {"raised": type(e).__name__}


def main():
    cases = []

    def case(fn, *args):
        cases.append({"fn": fn, "args": list(args), "expect": outcome(getattr(metric_store, fn), *args)})

    h = "ab" * 32
    base = dict(project="demo", metric="work.cycle", id="t1", at=1767000000, amount=3, tags={"case": "c1"})
    for origin, source, f in [
        ("", "controller", base), ("host-a", "controller", base), ("host-a", "github-actions", base),
        ("host-a", "github-actions", dict(base, tags={"repository": "octo/app"})),
        ("host-a", "github-review", dict(base, id=h, tags={"repository": "octo/app"})),
        ("host-a", "github-actions", dict(base, id=5, tags={})),
        ("host-a", "github-actions", dict(base, tags=[])),
        ("host-a", "ci", dict(base, metric="release.verified")),
        ("", "ci", dict(base, metric=["x"])), ("", "ci", dict(base, metric=None)),
        ("", "ci", {k: v for k, v in base.items() if k != "project"}),
        ("", "ci", {k: v for k, v in base.items() if k != "id"}),
        ("", "ci", dict(base, amount=1.5, at=1.25)),
    ]:
        case("reference", origin, source, f)
    for v in [h, h.upper(), "x", "", 5, None, h + "\n"]:
        case("provider_id", v)
    T = 1767000000
    D = 86400
    f = lambda **k: dict(base, **k)  # noqa: E731
    seqs = [
        [("materialize", "", "controller", f(), 1, 1)],
        [("materialize", "", "controller", f(), 1, 1), ("materialize", "", "controller", f(amount=4), 2, 2),
         ("materialize", "", "controller", f(amount=5), 3, 1)],
        [("materialize", "host", "ci", f(amount=None, tags={"state": "x"}), 7, 3)],
        [("materialize", "", "controller", f(project=None), 1, 1), ("materialize", "", "controller", f(project=""), 2, 2)],
        [("materialize", "", "controller", f(at=T - 40 * D), 1, 1),
         ("materialize", "", "controller", f(id="t2", at=T - 50 * D, amount=None), 2, 2),
         ("materialize", "", "controller", f(id="t3", at=T - 60 * D, tags={"state": "withdrawn"}), 3, 3),
         ("materialize", "", "controller", f(id="t4", at=T - 100 * D), 4, 4),
         ("materialize", "peer", "controller", f(id="t5", at=T - 45 * D), 5, 5),
         ("materialize", "", "controller", f(id="t6", at=T - 5 * D, amount=2.5), 6, 6),
         ("prune", T, 0)],
        [("materialize", "", "controller", f(at=T - 40 * D), 1, 1),
         ("materialize", "", "controller", f(id="t2", at=T - 40 * D, amount=7), 2, 2),
         ("prune", T, 0), ("materialize", "", "controller", f(id="t3", at=T - 40 * D), 3, 3), ("prune", T, 0)],
        [("materialize", "", "controller", f(at=T - 10 * D), 1, 1), ("prune", T, T - 5 * D)],
        [("materialize", "", "controller", f(at=T - 10 * D, tags={"state": "outside_cohort"}), 1, 1),
         ("prune", T, T)],
        [("materialize", "", "controller", f(at="x"), 1, 1)],
        [("materialize", "", "controller", f(amount={"a": 1}), 1, 1)],
        [("materialize", "", "controller", f(at=2.5 * D), 1, 1), ("prune", 200 * D, 0)],
        [("materialize", "", "controller", f(tags={"b": [1, 2.0, None], "a": "é"}), 1, 1)],
        [("materialize", "", "github-actions", f(tags={"repository": "o/r"}), 1, 1),
         ("materialize", "", "github-actions", f(tags={"repository": "o/s"}), 2, 2)],
        [("materialize", "", "controller", f(at=True), 1, 1)],
        [("materialize", "", "controller", f(at=2**70), 1, 1)],
    ]
    for seq in seqs:
        cases.append({"fn": "steps", "args": [list(s) for s in seq], "expect": steps(seq)})
    (HERE / "metric_store.json").write_text(
        "[\n" + ",\n".join(json.dumps(c, ensure_ascii=False, separators=(",", ":")) for c in cases) + "\n]\n")


main()
