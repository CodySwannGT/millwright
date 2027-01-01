"""Record review_protocol vectors (issue #234). Run from the repository root:
python3 -I -B engine-rs/mw-engine/vectors/review_protocol.py
Each case holds synthetic inputs and Python's outcome; `secret_scan` marks cases that reached the
final secret scan (delivery_checks.SECRET), which the Rust port leaves pending for now."""

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "engine"))

import review_protocol  # noqa: E402
from core import Error, digest  # noqa: E402

reached = [False]


class Probe:
    def __init__(self, pattern):
        self.pattern = pattern

    def search(self, data):
        reached[0] = True
        return self.pattern.search(data)


review_protocol.SECRET = Probe(review_protocol.SECRET)


def outcome(fn, *args):
    reached[0] = False
    try:
        out = {"ok": fn(*args)}
    except Error as e:
        out = {"error": e.code, "message": str(e)}
    except Exception as e:  # noqa: BLE001
        out = {"raised": type(e).__name__}
    out["secret_scan"] = reached[0]
    return out


def expand(v):
    """{"__repeat__": [text, n]} stands for text * n, to keep large inputs out of the file."""
    if isinstance(v, dict):
        if set(v) == {"__repeat__"}:
            return v["__repeat__"][0] * v["__repeat__"][1]
        return {k: expand(x) for k, x in v.items()}
    if isinstance(v, list):
        return [expand(x) for x in v]
    return v


def packet_digest(*args):
    return digest(review_protocol.packet(*args))


cases = []
scope = {"provider": "anthropic", "effort": "high", "pins": {"app": "a" * 40}}
rules = {"checks": ["no secrets"], "n": 1}
diffs = {"app/a.py": "+print('é')\n", "app/b.py": "-x\n"}
for s, r, d in [(scope, rules, diffs), (scope, [], {"x": ""}), (scope, rules, {}), ({}, None, {"a": "b"}),
                (scope, rules, {"a": 1}), (scope, rules, {"a": None}),
                (scope, rules, {f"f{i}": "" for i in range(257)}), (scope, rules, {f"f{i}": "" for i in range(256)}),
                (scope, rules, {"big": {"__repeat__": ["x", 1 << 20]}}),
                (scope, rules, {"big": {"__repeat__": ["x", (1 << 20) - 400]}}),
                (scope, rules, {"big": {"__repeat__": ["\u00e9", 200000]}}),
                (dict(scope, files="old", rules="old"), rules, diffs)]:
    cases.append({"fn": "packet", "args": [s, r, d], "expect": outcome(packet_digest, s, r, expand(d))})

packet = review_protocol.packet(scope, rules, diffs)
good = dict(request=packet["request"], provider="anthropic", effort="high", pins=scope["pins"],
            coverage=packet["scope"]["files"], verdict="approved", findings=[], reference="run-1:abc/def")
finding = dict(path="app/a.py", line=3, summary="Use a constant")
variants = [
    good,
    dict(good, verdict="changes_requested", findings=[finding]),
    dict(good, findings=[finding]),
    dict(good, verdict="changes_requested"),
    dict(good, extra=1),
    {k: v for k, v in good.items() if k != "reference"},
    dict(good, request="0" * 64),
    dict(good, provider="other"),
    dict(good, effort="low"),
    dict(good, pins={}),
    dict(good, coverage={}),
    dict(good, reference=""),
    dict(good, reference="-x"),
    dict(good, reference="a" * 200),
    dict(good, reference="a" * 201),
    dict(good, reference="a b"),
    dict(good, reference=5),
    dict(good, findings="x", verdict="changes_requested"),
    dict(good, findings=[finding] * 65, verdict="changes_requested"),
    dict(good, findings=[finding] * 64, verdict="changes_requested"),
    dict(good, findings=[dict(finding, path="other.py")], verdict="changes_requested"),
    dict(good, findings=[dict(finding, path=1)], verdict="changes_requested"),
    dict(good, findings=[dict(finding, line=0)], verdict="changes_requested"),
    dict(good, findings=[dict(finding, line=2 ** 31)], verdict="changes_requested"),
    dict(good, findings=[dict(finding, line=2 ** 31 - 1)], verdict="changes_requested"),
    dict(good, findings=[dict(finding, line=True)], verdict="changes_requested"),
    dict(good, findings=[dict(finding, line=3.0)], verdict="changes_requested"),
    dict(good, findings=[dict(finding, summary="  ")], verdict="changes_requested"),
    dict(good, findings=[dict(finding, summary="x" * 1001)], verdict="changes_requested"),
    dict(good, findings=[dict(finding, summary="x" * 1000)], verdict="changes_requested"),
    dict(good, findings=[dict(finding, summary="tab\there")], verdict="changes_requested"),
    dict(good, findings=[dict(finding, summary="é漢")], verdict="changes_requested"),
    dict(good, findings=[dict(finding, extra=1)], verdict="changes_requested"),
    dict(good, findings=["x"], verdict="changes_requested"),
    dict(good, findings=[finding], verdict="changes_requested", reference="ghp_" + "a" * 36),
    dict(good, findings=[dict(finding, summary="key AKIA" + "A" * 16)], verdict="changes_requested"),
    [],
    "x",
]
for data in variants:
    cases.append({"fn": "validate", "args": [packet, data], "expect": outcome(review_protocol.validate, packet, data)})
for bad_packet in [{}, {"scope": {}, "request": packet["request"]}, {"scope": packet["scope"]}]:
    cases.append({"fn": "validate", "args": [bad_packet, good],
                  "expect": outcome(review_protocol.validate, bad_packet, good)})
rows = ",\n".join(json.dumps(v, ensure_ascii=False, separators=(",", ":")) for v in cases)
sys.path.append(str(HERE))
from gen import guarded  # noqa: E402

(HERE / "review_protocol.json").write_text(guarded("[\n" + rows + "\n]\n"))
