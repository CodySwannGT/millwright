"""Vectors for engine/ops_controls.py: `supported`, `initial`, `swap` and a local `Authority`.

Run: python3 -I -B engine-rs/mw-engine/tests/vectors/ops_controls.py
It rewrites ops_controls.json next to it. Local registry scenarios run in a temporary directory; the
Rust test rebuilds each one by name. Synthetic data only.
"""

import json
import os
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[3] / "engine"))

from core import Error  # noqa: E402
import ops_controls as oc  # noqa: E402


def outcome(fn):
    try:
        return {"ok": fn()}
    except Error as e:
        return {"error": e.code, "message": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"raised": type(e).__name__}


def state(**kw):
    s = dict(writer="lisa", generation=3, checks=["lint", "lisa", "test"], schedules=["lisa", "nightly"],
             callbacks=[], leases=[], routes=[], pending_releases=[])
    s.update(kw)
    return s


states = [
    state(),
    state(plan="p1"),
    state(writer="millwright", checks=["millwright"], schedules=[]),
    state(writer="none"),
    state(writer="other"),
    state(generation=0),
    state(generation=True),
    state(generation=1.0),
    state(checks=["a", "a"]),
    state(checks=["a", ""]),
    state(checks=["a", 1]),
    state(schedules="lisa"),
    state(routes={}),
    state(extra=1),
    {k: v for k, v in state().items() if k != "leases"},
    state(checks=["lisa", "millwright"]),
    state(writer="lisa", schedules=["millwright"]),
    [],
    "x",
]
out = {"supported": [], "swap": [], "local": []}
for s in states:
    out["supported"].append({"state": s, "supported": oc.supported(s), "initial": oc.initial(s)})
for s, owner in (
    (state(), "millwright"),
    (state(), "lisa"),
    (state(writer="millwright", checks=["millwright", "x", "millwright"], schedules=["millwright", "y"]), "lisa"),
    (state(checks=["lisa", "millwright"]), "millwright"),
    (state(writer="none"), "millwright"),
    (state(), "none"),
    (state(generation=5, plan="old"), "millwright"),
    (state(checks="lisa"), "millwright"),
):
    out["swap"].append({"state": s, "owner": owner, "result": outcome(lambda: list(oc.swap(s, "plan-1", owner)))})

good = state()
target = dict(good, generation=4, writer="none")
scenarios = {
    "missing": None,
    "valid": json.dumps(good),
    "invalid": "{",
    "list": "[1, 2]",
    "big": " " * (1024 ** 2) + "{}",
    "utf16": json.dumps(good).encode("utf-16"),
}
with tempfile.TemporaryDirectory() as tmp:
    for name, content in scenarios.items():
        for mode in ("plain", "symlink", "hardlink"):
            d = pathlib.Path(tmp) / f"{name}-{mode}"
            d.mkdir()
            path = d / "controls.json"
            if content is not None:
                real = d / "real.json"
                real.write_bytes(content if isinstance(content, bytes) else content.encode())
                if mode == "symlink":
                    path.symlink_to(real)
                elif mode == "hardlink":
                    os.link(real, path)
                else:
                    real.rename(path)
            auth = oc.Authority(None, str(path))
            read = outcome(auth.read)
            change = outcome(lambda: auth.change(good, target))
            after = path.read_bytes().decode("latin-1") if path.exists() else None
            out["local"].append({"name": name, "mode": mode, "read": read, "change": change, "after": after})
    for expected, wanted in ((good, dict(good, writer="bad")), (dict(good, writer="bad"), target)):
        d = pathlib.Path(tmp) / f"unsupported-{len(out['local'])}"
        d.mkdir()
        (d / "controls.json").write_text(json.dumps(good))
        auth = oc.Authority(None, str(d / "controls.json"))
        out["local"].append({"name": "valid", "mode": "plain", "expected": expected, "target": wanted,
                             "read": outcome(auth.read), "change": outcome(lambda: auth.change(expected, wanted)),
                             "after": (d / "controls.json").read_text()})
out["good"], out["target"] = good, target
(HERE / "ops_controls.json").write_text(json.dumps(out, separators=(",", ":")) + "\n")
