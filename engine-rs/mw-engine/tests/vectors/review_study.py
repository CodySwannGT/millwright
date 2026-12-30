"""Vectors for engine/review_study.py: outcomes decided before any Git read. Where Python reaches
`delivery.git` (here a failing read of /nonexistent), Rust reaches its `pending("delivery.git")` at
the same point. Run: python3 -I -B engine-rs/mw-engine/tests/vectors/review_study.py"""
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[3] / "engine"))
from core import Error
import review_study
H = "a" * 40
H2 = "b" * 40
def arm(**kw):
    d = dict(provider="claude", effort="high", runs={H: None})
    d.update(kw); return d
def case(**kw):
    d = dict(base=H2, head=H, defects={"d1": "repo/x.py"})
    d.update(kw); return d
studies = [
    {},
    dict(cases={}, arms=[arm()]),
    dict(cases=[], arms=[arm()]),
    dict(cases=[case()], arms=[]),
    dict(cases=[case()], arms=[arm()] * 17),
    dict(cases=[case()] * 129, arms=[arm()]),
    dict(cases=[case(), case()], arms=[arm()]),
    dict(cases=[case(defects={})], arms=[arm()]),
    dict(cases=[dict(base=H2, defects={})], arms=[arm()]),
    dict(cases=[case(head=[1])], arms=[arm()]),
    dict(cases=[case(defects={}), case(head=H2)], arms=[arm(runs={H: None, H2: None})]),
    dict(cases=[case()], arms=[arm(runs={H2: None})]),
    dict(cases=[case()], arms=[arm(runs=[H])]),
    dict(cases=[case()], arms=[arm(provider=["x"])]),
    dict(cases=[case()], arms=[dict(provider="x", effort="low")]),
    dict(cases=[case()], arms=[arm(provider="bad id")]),
    dict(cases=[case()], arms=[arm(effort="extreme")]),
    dict(cases=[case(base="zz")], arms=[arm()]),
    dict(cases=[case(base=5)], arms=[arm()]),
    dict(cases=[case(head=7, base=H2)], arms=[arm(runs={H: None})]),
    dict(cases=[case(head="A" * 40)], arms=[arm(runs={"A" * 40: None})]),
    dict(cases=[case(defects=0), case(head=H2, defects=[1])], arms=[arm(runs={H: None})]),
]
historicals = [
    [H2, H, None, "high"],
    [H2, H, "claude", "max"],
    [H2, H, "claude", ["high"]],
    ["g" * 40, H, "claude", "low"],
    [H2, "a" * 63, "claude", "low"],
    [None, H, "claude", "medium"],
    [H2, H, "..x", "medium"],
]
def show(f):
    try:
        return {"ok": f()}
    except Error as e:
        return {"error": e.code}
    except Exception as e:
        return {"exception": type(e).__name__}
out = []
for s in studies:
    out.append({"fn": "compare", "study": s, "expect": show(lambda: review_study.compare("/nonexistent", s))})
for a in historicals:
    out.append({"fn": "historical", "args": a, "expect": show(lambda: review_study.historical("/nonexistent", *a))})
for x in out:
    if x["expect"] == {"error": "git_failed"}:
        x["expect"] = {"pending": "not ported yet: delivery.git"}
(HERE / "review_study.json").write_text(json.dumps(out, indent=1) + "\n")
