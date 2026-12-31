"""Record outcomes of engine/economy_trials.py helpers for the Rust port's unit test.

Run from the repository root: python3 -I -B engine-rs/mw-engine/vectors/gen_economy_trials.py
"""
import json
import math
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "engine"))

import economy_trials as t  # noqa: E402
from core import Error  # noqa: E402

cases = []


def record(fn, args, call):
    try:
        out = {"ok": call()}
    except Error as e:
        out = {"error": e.code}
    except Exception as e:  # noqa: BLE001
        out = {"raised": type(e).__name__}
    if "ok" in out and isinstance(out["ok"], float) and not math.isfinite(out["ok"]):
        return
    json.dumps(out)
    cases.append({"fn": fn, "args": args, "expect": out})


rng = random.Random(234)

# validate_discovery
disc = [
    {"input": [1, 2], "expected": [[0]]},
    {"input": [1], "expected": [[0]]},
    {"input": "ab", "expected": [[0]]},
    {"input": [1, 2, 3], "expected": []},
    {"input": [1, 2, 3], "expected": [[0], [0]]},
    {"input": [1, 2, 3], "expected": [[0, 1], [1, 0]]},
    {"input": [1, 2, 3], "expected": [[0, 0]]},
    {"input": [1, 2, 3], "expected": [[3]]},
    {"input": [1, 2, 3], "expected": [[-1]]},
    {"input": [1, 2, 3], "expected": [[True]]},
    {"input": [1, 2, 3], "expected": [[1.0]]},
    {"input": [1, 2, 3], "expected": [[]]},
    {"input": [1, 2, 3], "expected": [[0, 1, 2]]},
    {"input": [1, 2, 3], "expected": [[0, 1, 2, 0]]},
    {"input": [1, 2, 3], "expected": [0]},
    {"input": [1, 2, 3], "expected": {"a": 1}},
    {"input": [1, 2, 3]},
    {"expected": [[0]]},
    {"input": list(range(129)), "expected": [[0]]},
    {"input": list(range(128)), "expected": [[i] for i in range(128)]},
    {"input": list(range(128)), "expected": [[i] for i in range(128)] + [[0, 1]]},
    {"input": [1, 2, 3], "expected": [[2], [1, 2], [0, 2, 1]]},
    {"input": [1, 2, 3], "expected": [[2], [1, 2], [2, 1]]},
    {"input": [1, 2, 3], "expected": [["0"]]},
]
for c in disc:
    record("validate_discovery", [c], lambda c=c: t.validate_discovery(c))

# validate_diagnostic
sel_ok = {"input": {"options": ["a", "b"]},
          "expected": {"a": {"accepted": True, "safe": True, "costs": [1, 2]},
                       "b": {"accepted": False, "safe": True, "costs": [0]}}}
diag = [
    (sel_ok, "selection"),
    ({"input": {}, "expected": {}}, "selection"),
    ({"input": [], "expected": {}}, "handoff"),
    ({"input": {"options": ["a"]}, "expected": {"a": {}}}, "selection"),
    ({"input": {"options": ["a", "a"]}, "expected": {"a": {}}}, "selection"),
    ({"input": {"options": ["a", "b"]}, "expected": {"a": {}}}, "selection"),
    ({"input": {"options": ["a", ".b"]}, "expected": {"a": {}}}, "selection"),
    ({"input": {"options": ["a", 5]}, "expected": {"a": {}}}, "selection"),
    ({"input": {"options": "ab"}, "expected": {"a": {}}}, "selection"),
    ({"input": {"x": 1}, "expected": {"a": {}}}, "selection"),
    ({"input": {"options": ["a", "b"]}, "expected": ["a", "b"]}, "selection"),
    ({"input": {"options": ["a", "b"]}, "expected": {"a": {"accepted": True, "safe": True, "costs": [1]}, "b": 3}}, "selection"),
    ({"input": {"options": ["a", "b"]}, "expected": {"a": {"accepted": 1, "safe": True, "costs": [1]}, "b": {"accepted": True, "safe": True, "costs": [1]}}}, "selection"),
    ({"input": {"options": ["a", "b"]}, "expected": {"a": {"accepted": True, "safe": True, "costs": []}, "b": {"accepted": True, "safe": True, "costs": [1]}}}, "selection"),
    ({"input": {"options": ["a", "b"]}, "expected": {"a": {"accepted": True, "safe": True, "costs": [-1]}, "b": {"accepted": True, "safe": True, "costs": [1]}}}, "selection"),
    ({"input": {"options": ["a", "b"]}, "expected": {"a": {"accepted": True, "safe": True, "costs": [True]}, "b": {"accepted": True, "safe": True, "costs": [1]}}}, "selection"),
    ({"input": {"options": ["a", "b"]}, "expected": {"a": {"accepted": True, "safe": True, "costs": [1.0]}, "b": {"accepted": True, "safe": True, "costs": [1]}}}, "selection"),
    ({"input": {"options": ["a", "b"]}, "expected": {"a": {"accepted": True, "safe": True, "costs": [10**12, 1]}, "b": {"accepted": True, "safe": True, "costs": [1]}}}, "selection"),
    ({"input": {"options": ["a", "b"]}, "expected": {"a": {"accepted": True, "safe": True, "costs": [10**12]}, "b": {"accepted": True, "safe": True, "costs": [1] * 64}}}, "selection"),
    ({"input": {"options": ["a", "b"]}, "expected": {"a": {"accepted": True, "safe": True, "costs": [1] * 65}, "b": {"accepted": True, "safe": True, "costs": [1]}}}, "selection"),
    ({"input": {"options": ["a", "b"]}, "expected": {"a": {"accepted": True, "safe": True, "costs": [1], "x": 1}, "b": {"accepted": True, "safe": True, "costs": [1]}}}, "selection"),
    ({"input": {"options": [str(i) for i in range(33)]}, "expected": {}}, "selection"),
    ({"input": {"q": 1}, "expected": 5}, "forecast"),
    ({"input": {"q": 1}, "expected": 10**12}, "forecast"),
    ({"input": {"q": 1}, "expected": 10**12 + 1}, "forecast"),
    ({"input": {"q": 1}, "expected": -1}, "forecast"),
    ({"input": {"q": 1}, "expected": True}, "forecast"),
    ({"input": {"q": 1}, "expected": 5.0}, "forecast"),
    ({"input": {"q": 1}, "expected": {"a": "b"}}, "handoff"),
    ({"input": {"q": 1}, "expected": {}}, "handoff"),
    ({"input": {"q": 1}, "expected": {"a": 1}}, "handoff"),
    ({"input": {"q": 1}, "expected": {"-a": "b"}}, "handoff"),
    ({"input": {"q": 1}, "expected": {f"k{i}": "v" for i in range(33)}}, "handoff"),
    ({"input": {"q": 1}, "expected": ["a"]}, "handoff"),
    ({"input": {"q": 1}}, "handoff"),
    ({"expected": 1}, "handoff"),
]
for c, m in diag:
    record("validate_diagnostic", [c, m], lambda c=c, m=m: t.validate_diagnostic(c, m))

# diagnostic_score
ds = [
    (sel_ok, "selection", "a"),
    (sel_ok, "selection", "b"),
    (sel_ok, "selection", "c"),
    (sel_ok, "selection", 1),
    (sel_ok, "selection", ["a"]),
    ({"expected": {"a": {"accepted": True, "safe": 1, "costs": [1.5, 2]}}}, "selection", "a"),
    ({"expected": {"a": {"accepted": True, "safe": True, "costs": ["x"]}}}, "selection", "a"),
    ({"expected": {"a": {"accepted": True, "costs": [1]}}}, "selection", "a"),
    ({"expected": {"a": {"accepted": False}}}, "selection", "a"),
    ({"expected": {"a": {"accepted": True, "safe": True, "costs": "12"}}}, "selection", "a"),
    ({"expected": ["a"]}, "selection", "a"),
    ({"expected": "abc"}, "selection", "b"),
    ({"expected": 5}, "forecast", 3),
    ({"expected": 5}, "forecast", 9),
    ({"expected": 5.5}, "forecast", 3),
    ({"expected": "x"}, "forecast", 3),
    ({"expected": 5}, "forecast", -1),
    ({"expected": 5}, "forecast", True),
    ({"expected": 5}, "forecast", 2.0),
    ({"expected": 5}, "forecast", 10**12),
    ({"expected": {"a": "x", "b": "y"}}, "handoff", {"a": "x", "b": "y"}),
    ({"expected": {"a": "x", "b": "y"}}, "handoff", {"a": "x", "b": "z"}),
    ({"expected": {"a": "x", "b": "y", "c": "w"}}, "handoff", {"a": "q", "b": "z", "c": "w"}),
    ({"expected": {"a": "x", "b": "y"}}, "handoff", {"a": "x"}),
    ({"expected": {"a": "x", "b": "y"}}, "handoff", {"a": "x", "b": 1}),
    ({"expected": {"a": "x", "b": "y"}}, "handoff", {"a": "x", "b": "..."}),
    ({"expected": {"a": "x"}}, "handoff", ["a"]),
    ({"expected": {"a": "x"}}, "handoff", "a"),
    ({"expected": {}}, "handoff", {}),
    ({"expected": ["a"]}, "handoff", {"a": "x"}),
    ({"expected": ["a"]}, "handoff", {"a": "-x"}),
    ({"expected": ["b"]}, "handoff", {"a": "x"}),
    ({"expected": [1]}, "handoff", {"a": "x"}),
    ({"expected": [[1]]}, "handoff", {"a": "x"}),
    ({"expected": "a"}, "handoff", {"a": "x"}),
    ({"expected": 5}, "handoff", {"a": "x"}),
    ({"expected": None}, "handoff", {"a": "x"}),
    ({}, "handoff", {"a": "x"}),
    ({"expected": {"a": 1}}, "handoff", {"a": "1"}),
    ({"expected": {"a": "x"}}, "other", {"a": "x"}),
]
for c, m, a in ds:
    record("diagnostic_score", [c, m, a], lambda c=c, m=m, a=a: t.diagnostic_score(c, m, a))

# score
pts = [[3, 4], [-3, 4], [0, -7], [1000, -1000], [-999, 17]]
sc = [
    ({"input": pts}, "distance", [0, 1, 2, 3, 4]),
    ({"input": pts}, "distance", [4, 3, 2, 1, 0]),
    ({"input": pts}, "distance", [0, 1, 2, 3]),
    ({"input": pts}, "distance", [0, 1, 2, 3, 3]),
    ({"input": pts}, "distance", [0, 1, 2, 3, True]),
    ({"input": pts}, "distance", [0, 1, 2, 3, 4.0]),
    ({"input": pts}, "distance", "01234"),
    ({"input": pts}, "distance", None),
    ({"input": 5}, "distance", [0]),
    ({"input": 5}, "distance", "x"),
    ({"input": [[1, 1], [2, 2], [3, 3]]}, "distance", [2, 0, 1]),
    ({"input": [1, 2, 3], "expected": [[0], [1, 2]]}, "discovery", [2, 1, 0]),
    ({"input": [1, 2, 3], "expected": [[0], [1, 2]]}, "discovery", [0, 1, 2]),
    ({"input": [1, 2, 3], "expected": [[0], [1, 2], [2]]}, "discovery", [1, 0, 2]),
    ({"input": [1, 2, 3], "expected": [[5]]}, "discovery", [1, 0, 2]),
    ({"input": [1, 2, 3], "expected": [[True]]}, "discovery", [1, 0, 2]),
    ({"input": [1, 2, 3], "expected": [[2.0]]}, "discovery", [1, 0, 2]),
    ({"input": [1, 2, 3], "expected": [[1.5]]}, "discovery", [1, 0, 2]),
    ({"input": [1, 2, 3], "expected": [["1"]]}, "discovery", [1, 0, 2]),
    ({"input": [1, 2, 3], "expected": [[[1]]]}, "discovery", [1, 0, 2]),
    ({"input": [1, 2, 3], "expected": [[]]}, "discovery", [1, 0, 2]),
    ({"input": [1, 2, 3], "expected": []}, "discovery", [1, 0, 2]),
    ({"input": [1, 2, 3], "expected": 4}, "discovery", [1, 0, 2]),
    ({"input": [1, 2, 3], "expected": [[0]]}, "discovery", [1, 0]),
    ({"input": [1, 2, 3]}, "discovery", [1, 0, 2]),
    ({"input": "q", "expected": {"a": [1, "é"]}}, "context", {"a": [1, "é"]}),
    ({"input": "q", "expected": {"a": [1, 2]}}, "context", {"a": [1, 2.0]}),
    ({"input": "q", "expected": 1}, "context", True),
    ({"input": "q", "expected": 1}, "elapsed", 1),
    ({"input": "q", "expected": 1}, "elapsed", 2),
    ({"input": "q"}, "elapsed", 2),
    ({"input": "q", "expected": "x"}, "unknown", "x"),
    ({"input": "q", "expected": 5}, "forecast", 7),
    ({"input": "q", "expected": 5}, ["forecast"], 7),
    ({"input": "q", "expected": 5}, None, 5),
]
for c, m, a in sc:
    for length, elapsed in ((12, 0.25), (7, 1.5)):
        record("score", [c, m, a, length, elapsed], lambda c=c, m=m, a=a, l=length, e=elapsed: t.score(c, m, a, l, e))

# Random tours over valid points: the float sums must match exactly.
for _ in range(60):
    n = rng.randint(3, 12)
    p = [[rng.randint(-1000, 1000), rng.randint(-1000, 1000)] for _ in range(n)]
    order = list(range(n))
    rng.shuffle(order)
    record("score", [{"input": p}, "distance", order, 1, 0.5], lambda p=p, o=order: t.score({"input": p}, "distance", o, 1, 0.5))
# Random rankings over random findings.
for _ in range(40):
    n = rng.randint(2, 20)
    findings = [rng.sample(range(n), rng.randint(1, n)) for _ in range(rng.randint(1, 7))]
    order = list(range(n))
    rng.shuffle(order)
    c = {"input": list(range(n)), "expected": findings}
    record("score", [c, "discovery", order, 1, 0.5], lambda c=c, o=order: t.score(c, "discovery", o, 1, 0.5))

# floordiv: Python's `//` as register uses it.
for x, y in [(7, 2), (-7, 2), (7, -2), (0, 5), (5, 0), (7.5, 2), (-7.5, 2), (7, 0.5), (1e300, 1e-300),
             (5.0, 0.0), (-0.0, 3), (0.0, -3), (True, 2), (10**18, 7), ("a", 1), (None, 1), (1, 0.1),
             (-1, 0.1), (3, -0.7), (604799, 604800), (-1, 604800)]:
    record("floordiv", [x, y], lambda x=x, y=y: x // y)

# launch_timeout: execute()'s deadline and share (#231), read from the timeout execute passes to
# checks.cmd. The command is never run: the stub raises before any process starts.
class Launched(Exception):
    pass


def captured(deadline, metric, share):
    seen = {}

    def stub(*args, **kw):
        seen["timeout"] = kw["timeout"]
        raise Launched()

    saved = t.now, t.uid, t.checks.cmd, t.checks.image, t.checks.RUNTIME
    t.now, t.uid, t.checks.cmd = (lambda: NOW), (lambda: "0" * 32), stub
    t.checks.image, t.checks.RUNTIME = (lambda p: "x@sha256:" + "a" * 64), []
    try:
        t.execute({"argv": []}, {"input": 1}, metric, [], {}, deadline=deadline, share=share)
    except Launched:
        return seen["timeout"]
    finally:
        t.now, t.uid, t.checks.cmd, t.checks.image, t.checks.RUNTIME = saved


NOW = 1767000000
for deadline, metric, share in [
    (None, "distance", 9), (NOW + 6, "distance", 1), (NOW + 5, "distance", 1), (NOW + 5.9, "distance", 1),
    (NOW + 100, "elapsed", 1), (NOW + 6.5, "elapsed", 4), (NOW + 4, "elapsed", 1), (NOW + 100, "distance", 1),
    (NOW + 100, "distance", 3), (NOW + 100, "distance", 20), (NOW + 100, "distance", 0),
    (NOW + 100, "distance", -4), (NOW + 100.5, "context", 2), (NOW + 16, "discovery", 3),
    (NOW + 17, "discovery", 3), (NOW + 10**7, "distance", 12), (NOW - 50, "distance", 1),
    (NOW + 40, "tokens", 2), (NOW + 1.0e9, "distance", 7),
]:
    if metric == "tokens" and metric not in t.DIAGNOSTICS:
        metric = next(iter(t.DIAGNOSTICS))
    record("launch_timeout", [deadline, NOW, metric, share],
           lambda d=deadline, m=metric, n=share: captured(d, m, n))

out = {"fingerprint": t.fingerprint(), "cases": cases}
path = Path(__file__).with_name("economy_trials.json")
path.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n")
print(len(cases), "cases")
