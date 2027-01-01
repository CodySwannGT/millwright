"""Vectors for engine/guidance_delivery.py: `settings` and `plan` (ranking, the byte budget and the
summary) on synthetic lessons. Run: python3 -I -B engine-rs/mw-engine/tests/vectors/guidance_delivery.py"""
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[3] / "engine"))
from core import Error  # noqa: E402
import guidance_delivery  # noqa: E402


def show(f):
    try:
        return {"ok": f()}
    except Error as e:
        return {"error": e.code}
    except Exception as e:
        return {"exception": type(e).__name__}


policies = [
    {}, {"guidance": {}}, {"guidance": {"mode": "bounded"}}, {"guidance": {"mode": "bounded", "bytes": 2}},
    {"guidance": {"bytes": 65536}}, {"guidance": {"bytes": 65537}}, {"guidance": {"bytes": 1}},
    {"guidance": {"bytes": True}}, {"guidance": {"bytes": 100.0}}, {"guidance": {"mode": "off"}},
    {"guidance": {"mode": ["shadow"]}}, {"guidance": {"extra": 1}}, {"guidance": []}, {"guidance": None},
    {"guidance": "shadow"},
]


def lesson(ident, instruction, case="", area=None, rev=1):
    d = dict(id=ident, instruction=instruction, case=case, rev=rev)
    if area is not None:
        d["area"] = area
    return d


lessons = [
    lesson("l1", "Run the migration check before deploy", "migration deploy failed", rev=3),
    lesson("l2", "Keep the cache warm", "cache misses on deploy", area="ops"),
    lesson("l3", "Pin the toolchain", "Fix the flaky login test", area=""),
    lesson("l4", "Résumé text with ünïcode and \"quotes\"", "login"),
    lesson("l0", "x" * 50, "nothing in common"),
    lesson("l5", "Fix the flaky login test when it fails", "fix flaky login"),
]
works = [
    dict(title="Fix the flaky login test", acceptance="Login passes ten runs in a row"),
    dict(title="", acceptance="deploy cache"),
    dict(title="Deploy", acceptance=""),
    dict(title=["x"], acceptance=""),
    dict(acceptance=""),
]
out = []
for policy in policies:
    out.append({"fn": "settings", "policy": policy,
                "expect": show(lambda: list(guidance_delivery.settings(policy)))})
for work in works:
    for mode, limit in (("shadow", 8192), ("bounded", 8192), ("bounded", 60), ("bounded", 2), ("shadow", 120)):
        for subset in (lessons, lessons[:1], [], [dict(lessons[0], instruction=5)], [lesson("l9", "a", case=None)]):
            def run():
                original, ranked, selected, summary = guidance_delivery.plan(work, iter(subset), mode, limit)
                return dict(original=original, ranked=[[list(r), s, v] for r, s, v in ranked],
                            selected=selected, summary=summary)
            out.append({"fn": "plan", "work": work, "lessons": subset, "mode": mode, "limit": limit,
                        "expect": show(run)})
(HERE / "guidance_delivery.json").write_text(json.dumps(out, indent=0, sort_keys=True) + "\n")
print(len(out))
