"""Synthetic projects and quality scans for engine-rs/shadow/quality.

Scans run through Python's own `quality.scan` on synthetic sources (the Python pack analyzes them in
a fresh interpreter), so both twins start from the same cases. Scan IDs are kept in the record
`fixture/scans` for requests to quote with "<<N:result.s1>>".
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, canonical  # noqa: E402
import quality  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
policy = {
    "quality": {
        "packs": ["python"],
        "protected": ["py.dynamic-shell"],
        "advisory": ["py.suppression"],
        "auto_retire": ["py.mutable-default"],
        "trials": {"min_holdout": 1},
    },
    "review": {"bindings": {}},
}
p = c.put("project", "demo", dict(policy=policy, managed=True, mirrors={}, gaps={}))
c.put("project", "plain", dict(policy={}, managed=False, mirrors={}, gaps={}))
c.put("project", "manual", dict(policy={"quality": {"packs": ["python"]}}, managed=False, mirrors={},
                                gaps={}, quality_revision=3))
for name, quality_policy in (
    ("rubyish", {"packs": ["ruby"], "protected": ["rb.suppression"]}),
    ("reactish", {"packs": ["react"]}),
    ("nativeish", {"native": {"zeta": {"cases": {"z.rule": {}}}, "alpha": {"cases": {"a.rule": {}}}},
                   "trials": {"max_loss_upper": 0.5}}),
):
    c.put("project", name, dict(policy={"quality": quality_policy}, managed=True, mirrors={}, gaps={}))
pins = {"main": "a" * 40}
report = {"main": {"revision": "a" * 40, "summary": {"files": 1}, "skipped": [], "note": 1.5}}
for name, project in (("demo", p), ("manual", c.need("project", "manual"))):
    c.put("quality_intake", name, dict(project=name, pins=pins, report=c.blob(canonical(report).encode()),
                                       summary={}, controls=quality.plan(project), gaps={}))
c.put("quality_intake", "broken", dict(project="broken", pins=pins, report="0" * 64, summary={}))


def source(n):
    text = (f"import subprocess\n\n\ndef f{n}(x=[]):\n    subprocess.run(f\"echo {{x}}\", shell=True)\n"
            f"    return x\n")
    return {f"src/m{n}.py": (None, text.encode())}


scans = {}
for n, phase in ((1, "history"), (2, "history"), (3, "holdout"), (4, "holdout"), (5, "history")):
    scans[f"s{n}"] = quality.scan(c, p, source(n), pins, pins, phase=phase)["id"]
manual = c.need("project", "manual")
first = quality.scan(c, manual, source(6), pins, pins, intake=True)
scans["s6"] = first["id"]
controls = quality.plan(manual)
c.put("quality_baseline", "manual", dict(project="manual", scan=first["id"], policy=controls["policy"],
                                         evaluator=controls["evaluator"], allowances=first["allowances"]))
scans["s7"] = quality.scan(c, manual, source(7), pins, pins, phase="holdout")["id"]
c.put("fixture", "scans", scans)
c.unlock()
c.close()
