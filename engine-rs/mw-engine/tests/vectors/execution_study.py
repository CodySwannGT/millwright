"""Vectors for engine/execution_study.py `confirmed(result, check)` (truthiness of its value).
Run: python3 -I -B engine-rs/mw-engine/tests/vectors/execution_study.py"""
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[3] / "engine"))
from core import Error  # noqa: E402
import execution_study  # noqa: E402

good = dict(state="passed", rc=0, case_results={"a": "passed", "b": "passed"}, rule="r1",
            execution={"clean": True})
check = dict(id="r1", cases=["a", "b"])
results = [
    good, dict(good, state="failed"), dict(good, rc=1), dict(good, rc=0.0), dict(good, rc=False),
    dict(good, missing=["a"]), dict(good, missing=[]), dict(good, case_results={"a": "passed"}),
    dict(good, case_results={"b": "passed", "a": "passed"}), dict(good, rule="r2"),
    dict(good, execution={}), dict(good, execution={"clean": 1}), dict(good, cached=True),
    dict(good, cached=0), {k: v for k, v in good.items() if k != "execution"}, dict(good, execution=None),
    dict(good, execution=[]), [], "x",
]
checks = [
    check, dict(check, cases=[]), dict(check, cases=None), dict(id="r1"), dict(check, cases=["a", "a"]),
    dict(check, cases="ab"), dict(check, cases={"a": 1, "b": 2}), dict(check, cases=5),
    dict(check, cases=[["a"]]), dict(check, cases=[1, 2]), dict(check, cases=[1, 1.0]),
    dict(cases=["a", "b"]), dict(check, id=None), [],
]
out = []
for r in results:
    for k in checks:
        try:
            expect = {"ok": bool(execution_study.confirmed(r, k))}
        except Error as e:
            expect = {"error": e.code}
        except Exception as e:
            expect = {"exception": type(e).__name__}
        out.append({"result": r, "check": k, "expect": expect})
(HERE / "execution_study.json").write_text(json.dumps(out, indent=0, sort_keys=True) + "\n")
print(len(out))
