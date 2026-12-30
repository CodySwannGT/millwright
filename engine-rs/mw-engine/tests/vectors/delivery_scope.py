"""Vectors for engine/delivery_scope.py `selected_files(check, plan, files)` (selected names in
order). Run: python3 -I -B engine-rs/mw-engine/tests/vectors/delivery_scope.py"""
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[3] / "engine"))
from core import Error  # noqa: E402
import delivery_scope  # noqa: E402

files = {name: (0o644, b"x") for name in ("app/a.py", "app/sub/b.py", "web/c.js", "app", "apple/d", "readme")}
plans = [dict(pins={"app": "1", "web": "2"}), dict(pins=["app"]), dict(pins={}), {}]
checks = [
    {}, dict(components=None), dict(components=["app"]), dict(components=["app", "web"]),
    dict(components=[]), dict(components="app"), dict(components=["nope"]), dict(components=[5]),
    dict(components=[["app"]]), dict(components=["app"], cwd="app"), dict(components=["app"], cwd="web"),
    dict(components=["app"], cwd="."), dict(components=["app"], cwd=["app"]), dict(components=["app", 5]),
    dict(components=["web", "app"], cwd="web"), dict(components={"app": 1}),
]
out = []
for p in plans:
    for k in checks:
        try:
            expect = {"ok": list(delivery_scope.selected_files(k, p, files))}
        except Error as e:
            expect = {"error": e.code}
        except Exception as e:
            expect = {"exception": type(e).__name__}
        out.append({"check": k, "plan": p, "files": list(files), "expect": expect})
(HERE / "delivery_scope.json").write_text(json.dumps(out, indent=0, sort_keys=True) + "\n")
print(len(out))
