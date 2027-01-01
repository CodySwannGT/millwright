"""Record test vectors for the Rust port of delivery_environment, delivery_review, quality_git and
quality_native. Synthetic inputs only; nothing here starts a container.

Run from the repository root: python3 -I -B engine-rs/mw-engine/vectors/port_j.py
"""

import copy
import itertools
import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = HERE.parents[2] / "engine"
sys.path.insert(0, str(ENGINE))

from core import Error  # noqa: E402
import delivery_checks  # noqa: E402
import delivery_environment  # noqa: E402
import delivery_review  # noqa: E402
import quality_git  # noqa: E402
import quality_native  # noqa: E402

sys.path.append(str(HERE))
from gen import guarded  # noqa: E402


def outcome(fn, *args):
    try:
        return {"ok": fn(*args)}
    except Error as e:
        return {"error": e.code, "message": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"raised": type(e).__name__}


def write(name, value):
    rows = ",\n".join(json.dumps(v, ensure_ascii=False, separators=(",", ":")) for v in value)
    (HERE / f"{name}.json").write_text(guarded("[\n" + rows + "\n]\n"))


def never(*_a, **_k):
    raise AssertionError("a vector reached a container launch")


delivery_checks.launch = never
delivery_checks.remove = never
delivery_checks.cmd = never
quality_native.runner = delivery_checks

PIN = delivery_checks.PYTHON


def native_spec(**changes):
    spec = {
        "image": PIN, "argv": ["/usr/bin/lint", "--json"], "format": "eslint",
        "include": ["*.js", "src/*.ts"], "exclude": ["vendor/*"],
        "cases": {"no-eval": {"path": "a.js", "good": "x()", "bad": "eval(x)", "severity": "error",
                              "message": "Avoid eval"}},
    }
    spec.update(changes)
    return {k: v for k, v in spec.items() if v is not None}


def quality_native_vectors(rng):
    cases = []
    good = native_spec()
    variants = [
        {"lint": good},
        {"Lint.2": good, "other": native_spec(format="rubocop", cases={"Style/X": dict(good["cases"]["no-eval"], path="src/b.ts")})},
        [],
        "x",
        {"bad name": good},
        {"..x": good},
        {"lint": []},
        {"lint": dict(good, extra=1)},
        {"lint": native_spec(image=None)},
        {"lint": native_spec(image="")},
        {"lint": native_spec(image="python:3")},
        {"lint": native_spec(image=5)},
        {"lint": native_spec(format="pylint")},
        {"lint": native_spec(format=["eslint"])},
        {"lint": native_spec(include=[])},
        {"lint": native_spec(include="*.js")},
        {"lint": native_spec(include=[""])},
        {"lint": native_spec(include=[3])},
        {"lint": native_spec(exclude=[])},
        {"lint": native_spec(exclude=None)},
        {"lint": native_spec(exclude=[""])},
        {"lint": native_spec(argv=[])},
        {"lint": native_spec(argv=["lint"])},
        {"lint": native_spec(argv=None)},
        {"lint": native_spec(cases={})},
        {"lint": native_spec(cases=[])},
        {"lint": native_spec(cases=None)},
        {"lint": native_spec(cases={"": good["cases"]["no-eval"]})},
        {"lint": native_spec(cases={"no-eval": []})},
        {"lint": native_spec(cases={"no-eval": {}})},
        {"lint": native_spec(cases={"reserved": good["cases"]["no-eval"]})},
        {"a": good, "b": good},
    ]
    paths = ["a.js", "./a.js", "a//b.js", "/a.js", "../a.js", "src/../a.js", "src/a.ts", "vendor/a.js", "b.py",
             ".", "a.js/", 5, None, ["a.js"], "x/./a.js", "src/x.ts", "a\\b.js", "src/sub/a.ts"]
    for path in paths:
        variants.append({"lint": native_spec(include=["*", "*.js", "src/*.ts", "."],
                                             cases={"r": dict(good["cases"]["no-eval"], path=path)})})
    control = good["cases"]["no-eval"]
    for change in [{"good": "eval(x)"}, {"good": 5, "bad": 6}, {"good": 5}, {"bad": None},
                   {"severity": "info"}, {"severity": ["error"]}, {"message": ""}, {"message": None},
                   {"severity": "warning"}]:
        variants.append({"lint": native_spec(cases={"r": dict(control, **change)})})
    for key in ["path", "good", "bad", "severity", "message"]:
        variants.append({"lint": native_spec(cases={"r": {k: v for k, v in control.items() if k != key}})})
    for settings in variants:
        for reserved in (["reserved"], [], "reserved", {"a": 1}):
            cases.append({"fn": "validate", "args": [settings, reserved],
                          "expect": outcome(quality_native.validate, copy.deepcopy(settings), reserved)})
    for name in ["a.js", "src/a.ts", "vendor/a.js", "b.py", "src/x/a.ts", "", "A.JS", 5]:
        for spec in (good, native_spec(exclude=None), {"include": ["*"]}, {"exclude": ["*"]}, {}, {"include": "abc"}):
            cases.append({"fn": "matches", "args": [spec, name], "expect": outcome(quality_native.matches, spec, name)})

    inputs = {"a.js": "one\ntwo\r\nthree\rfour\n", "src/b.ts": "x", "c.rb": ""}
    rubocop = native_spec(format="rubocop", cases={"Style/X": control, "Lint/Y": dict(control, severity="warning", message="m")})
    jsonfmt = native_spec(format="json", cases={"rule-1": control})
    eslint = native_spec(cases={"no-eval": control, "semi": dict(control, message="Semicolons")})
    raws = {
        "eslint": [
            [{"filePath": "/tmp/app/a.js", "messages": [{"ruleId": "no-eval", "line": 2}, {"ruleId": "semi", "line": 4}]},
             {"filePath": "./src/b.ts", "messages": []}, {"filePath": "c.rb", "messages": []}],
            [{"filePath": "a.js", "messages": [{"ruleId": "no-eval", "line": 5}]}, {"filePath": "src/b.ts", "messages": []}, {"filePath": "c.rb", "messages": []}],
            [{"filePath": "a.js", "messages": [{"ruleId": "no-eval", "line": 0}]}],
            [{"filePath": "a.js", "messages": [{"ruleId": "no-eval", "line": 1.0}]}],
            [{"filePath": "a.js", "messages": [{"ruleId": "no-eval", "line": True}]}],
            [{"filePath": "a.js", "messages": [{"ruleId": "other", "line": 1}]}],
            [{"filePath": "a.js", "messages": [{"ruleId": None, "line": 1}]}],
            [{"filePath": "a.js", "messages": [{"ruleId": ["no-eval"], "line": 1}]}],
            [{"filePath": "a.js", "messages": [{"ruleId": "no-eval"}]}],
            [{"filePath": "a.js", "messages": {}} , {"filePath": "src/b.ts", "messages": ""}, {"filePath": "c.rb", "messages": []}],
            [{"filePath": "a.js", "messages": {"x": 1}}],
            [{"filePath": "a.js", "messages": "ab"}],
            [{"filePath": "a.js", "messages": None}],
            [{"filePath": "a.js", "messages": 3}],
            [{"filePath": "a.js", "fatalErrorCount": 1, "messages": []}],
            [{"filePath": "a.js", "fatalErrorCount": 0, "messages": []}, {"filePath": "src/b.ts", "messages": []}, {"filePath": "c.rb", "messages": []}],
            [{"filePath": "a.js", "messages": []}, {"filePath": "a.js", "messages": []}],
            [{"filePath": "zzz", "messages": []}],
            [{"filePath": 5, "messages": []}],
            [{"messages": []}],
            [["a.js"]],
            ["a.js"],
            [],
            {"files": []},
            "not json",
            "[1, 2",
            '[{"filePath": "a.js", "filePath": "src/b.ts", "messages": []}, {"filePath": "a.js", "messages": []}, {"filePath": "c.rb", "messages": []}]',
            '[{"filePath": "a.js", "messages": [{"ruleId": "no-eval", "line": 100000000000000000000000}]}]',
            '[{"filePath": "a.js", "messages": [{"ruleId": "no-eval", "line": NaN}]}]',
            '[{"filePath": "a\\ud800.js", "messages": []}]',
            'NaN',
        ],
        "rubocop": [
            {"files": [{"path": "a.js", "offenses": [{"cop_name": "Style/X", "location": {"start_line": 3}}]},
                       {"path": "src/b.ts", "offenses": []}, {"path": "./c.rb", "offenses": []}]},
            {"files": [{"path": "a.js", "offenses": [{"cop_name": "Lint/Y", "location": {}}]}]},
            {"files": [{"path": "a.js", "offenses": [{"location": {"start_line": 1}}]}]},
            {"files": [{"path": "a.js", "offenses": [{"cop_name": "Lint/Y", "location": 3}]}]},
            {"files": "x"},
            {"other": []},
            [],
            5,
        ],
        "json": [
            {"complete": True, "files": [{"path": "a.js", "findings": [{"rule": "rule-1", "line": 1}]},
                                         {"path": "src/b.ts", "findings": []}, {"path": "c.rb", "findings": []}]},
            {"complete": 1, "files": []},
            {"files": []},
            {"complete": True, "files": [{"path": "a.js", "findings": []}, {"path": "src/b.ts", "findings": []}, {"path": "c.rb", "findings": []}]},
        ],
    }
    for fmt, spec in (("eslint", eslint), ("rubocop", rubocop), ("json", jsonfmt)):
        for raw in raws[fmt]:
            text = raw if isinstance(raw, str) else json.dumps(raw)
            for rc in (0, 1, 2):
                encoded = {k: v.encode() for k, v in inputs.items()}
                cases.append({"fn": "parse", "args": [spec, text, rc, inputs],
                              "expect": outcome(quality_native.parse, spec, text, rc, encoded)})
    # Each analyze case stops before the container: an empty selection or an unsafe input.
    bodies = [
        {"b.py": "x"}, {}, {"/a.js": "x"}, {"../a.js": "x"}, {"src/../a.js": "x"}, {"a\\b.js": "x"},
        {".env.js": "x"}, {"x/id_rsa/a.js": "x"}, {"a.js": "AKIA" + "A" * 16},
        {"a.js": "-----BEGIN " + "RSA PRIVATE KEY-----"}, {"a.js": "ok", "b.js": "ghp_" + "a" * 36},
    ]
    for body in bodies:
        for spec in (native_spec(include=["*.js"], exclude=None),):
            encoded = {k: v.encode() for k, v in body.items()}
            result = outcome(quality_native.analyze, spec, encoded)
            assert result.get("error") in ("native_empty_selection", "unsafe_native_input"), result
            cases.append({"fn": "analyze", "args": [spec, body], "expect": result})
    write("quality_native", cases)


def review_vectors(rng):
    cases = []
    prd = {"id": "prd-1", "rev": 3, "requirements": ["r1", "r2"], "acceptance": ["a1"], "exclusions": []}
    case = {"id": "c1", "input": {"x": 1, "y": "a"}, "expect": {"ok": True}, "requirements": ["r1", "r2"],
            "acceptance": ["a1"]}
    journey = {"id": "j1", "argv": ["/app/run"], "cases": [case]}
    config = {"revision": 3, "journeys": [journey]}

    def project(cfg, key="prd-1"):
        return {"id": "p", "policy": {"prd_checks": {key: cfg}}}

    variants = [
        (project(config), prd),
        (project(config, "other"), prd),
        (project([]), prd),
        ({"id": "p", "policy": {}}, prd),
        ({"id": "p", "policy": {"prd_checks": []}}, prd),
        ({"id": "p"}, prd),
        (project(dict(config, revision=2)), prd),
        (project(dict(config, revision=3.0)), prd),
        (project(dict(config, journeys=[])), prd),
        (project(dict(config, journeys=[journey] * 17)), prd),
        (project(dict(config, journeys="j")), prd),
        (project(dict(config, journeys=[dict(journey, id="bad id")])), prd),
        (project(dict(config, journeys=[dict(journey, id=5)])), prd),
        (project(dict(config, journeys=[{k: v for k, v in journey.items() if k != "id"}])), prd),
        (project(dict(config, journeys=[["j1"]])), prd),
        (project(dict(config, journeys=[dict(journey, argv=[])])), prd),
        (project(dict(config, journeys=[dict(journey, argv="run")])), prd),
        (project(dict(config, journeys=[dict(journey, argv=["a", 1])])), prd),
        (project(dict(config, journeys=[dict(journey, cases=[])])), prd),
        (project(dict(config, journeys=[dict(journey, cases={"c": 1})])), prd),
        (project(dict(config, journeys=[dict(journey, cases="abc")])), prd),
        (project(dict(config, journeys=[dict(journey, cases=[5])])), prd),
        (project(dict(config, journeys=[dict(journey, cases=[case, case])])), prd),
        (project(dict(config, journeys=[journey, journey])), prd),
        (project(dict(config, journeys=[dict(journey, cases=[dict(case, id="c..d")])])), prd),
        (project(dict(config, journeys=[dict(journey, cases=[{k: v for k, v in case.items() if k != "input"}])])), prd),
        (project(dict(config, journeys=[dict(journey, cases=[dict(case, expect={})])])), prd),
        (project(dict(config, journeys=[dict(journey, cases=[dict(case, expect=[1])])])), prd),
        (project(dict(config, journeys=[dict(journey, cases=[dict(case, forbid="x")])])), prd),
        (project(dict(config, journeys=[dict(journey, cases=[dict(case, forbid=[""])])])), prd),
        (project(dict(config, journeys=[dict(journey, cases=[dict(case, forbid=["secret", "token"])])])), prd),
        (project(dict(config, journeys=[dict(journey, cases=[dict(case, input="x" * 33000)])])), prd),
        (project(dict(config, journeys=[dict(journey, cases=[dict(case, requirements=[], acceptance=[])])])), prd),
        (project(dict(config, journeys=[dict(journey, cases=[dict(case, requirements="r1")])])), prd),
        (project(dict(config, journeys=[dict(journey, cases=[dict(case, requirements=["r9"])])])), prd),
        (project(dict(config, journeys=[dict(journey, cases=[dict(case, requirements=[1])])])), prd),
        (project(dict(config, journeys=[dict(journey, cases=[dict(case, exclusions=["e1"])])])), prd),
        (project(dict(config, journeys=[dict(journey, cases=[dict(case, requirements=["r1"])])])), prd),
        (project(dict(config, journeys=[dict(journey, cwd="app")])), prd),
        (project(config), dict(prd, requirements="r1")),
        (project(dict(config, journeys=[dict(journey, cases=[dict(case, requirements=["r"])])])), dict(prd, requirements="r")),
        (project(config), {k: v for k, v in prd.items() if k != "exclusions"}),
        (project(config), {k: v for k, v in prd.items() if k != "rev"}),
        (project(config), dict(prd, exclusions=["e1", "e0"])),
        (project(config), dict(prd, requirements=["r1", "r2", "r3"])),
        (project(config), dict(prd, acceptance={"a1": 1})),
        (project(config), dict(prd, acceptance=5)),
    ]
    vary_cases = [
        {"x": [2, 3]},
        {"y": ["b"], "x": [2]},
        {"z": [1]},
        {"x": []},
        {"x": 2},
        [1],
        {},
        {"x": list(range(40))},
        {"x": [1, 2, 3], "y": ["b", "c", "d"]},
        {"x": [1, 2, 3, 4, 5], "y": ["b", "c", "d", "e", "f"]},
    ]
    for vary in vary_cases:
        variants.append((project(dict(config, journeys=[dict(journey, cases=[dict(case, vary=vary)])])), prd))
    variants.append((project(dict(config, journeys=[dict(journey, cases=[dict(case, input=[1], vary={"x": [1]})])])), prd))
    many = [dict(case, id="c%d" % i) for i in range(33)]
    variants.append((project(dict(config, journeys=[dict(journey, cases=many)])), prd))
    variants.append((project(dict(config, journeys=[dict(journey, cases=many[:31], ) ,
                                                    dict(journey, id="j2", cases=[dict(case, vary={"x": [5, 6]})])])), prd))
    for proj, p in variants:
        cases.append({"fn": "suite", "args": [proj, p], "expect": outcome(delivery_review.suite, proj, p)})
    for text, name in [('{"a": {"b": [1, {"secret": 2}]}}', "secret"), ('{"a": 1}', "b"), ('[{"x": 1}]', "x"),
                       ('"secret"', "secret"), ('{"a": [{"b": {"c": null}}]}', "c"), ("5", "a")]:
        cases.append({"fn": "contains_field", "args": [text, name],
                      "expect": outcome(delivery_review.contains_field, json.loads(text), name)})
    write("delivery_review", cases)


def environment_vectors(rng):
    cases = []
    for command in (["python3", "server.py"], ["python", "-c", "x"], ["python3", "-c"], ["python3", "-m", "x"],
                    ["node", "a.js"], ["python3"], ["python", "a", "b"]):
        for stamp in (None, 0, 1704067200):
            cases.append({"fn": "with_clock", "args": [command, stamp],
                          "expect": outcome(delivery_environment.with_clock, command, stamp)})
    for adapter in ("orchard", "sqlite", "archive", "other", 5):
        for cfg in ({}, {"seed": "x"}, {"seed": ""}):
            for baseline in ("ready", "empty"):
                cases.append({"fn": "capabilities", "args": [adapter, cfg, baseline],
                              "expect": outcome(delivery_environment.capabilities, adapter, cfg, baseline)})
    write("delivery_environment", cases)


def git_vectors(rng):
    cases = []
    files = {
        ".storybook/main.js": "x", "src/Design-System/a.ts": "x", "lib/tokens.json": "x", "a/b.stories.tsx": "x",
        "package.json": json.dumps({"dependencies": {"@mui/material": "1", "react": "1"},
                                    "devDependencies": {"storybook": "7", "@radix-ui/x": "1"}}),
        "web/package.json": json.dumps({"dependencies": {"left-pad": "1"}}),
        "bad/package.json": "not json", "list/package.json": "[1]", "deps/package.json": '{"dependencies": [1]}',
        "nulldeps/package.json": '{"dependencies": null, "devDependencies": {"storybook": 1}}',
        "dup/package.json": '{"dependencies": {"storybook": 1}, "dependencies": {"design-system-x": 2}}',
        "mypackage.json": json.dumps({"devDependencies": {"@chakra-ui/react": "1"}}),
        "big/package.json": '{"dependencies": {"storybook": 1e999, "x": NaN}, "n": 100000000000000000000000}',
        "skills/x/SKILL.md": "s", "tools/mcp.json": "m", "mcp-server/index.js": "m", "a/MCP/b.txt": "m",
        "docs/openapi.yaml": "o", "Swagger.json": "s", "api/schema.graphql": "g", "x.proto": "p",
        "asyncapi": "a", "notmcpx.txt": "n", "src/mcp\n": "n", "openapi\n": "o",
    }
    order = list(files)
    for _ in range(3):
        rng.shuffle(order)
        subset = {k: files[k].encode() for k in order}
        listed = {k: files[k] for k in order}
        cases.append({"fn": "design_sources", "args": [listed], "expect": outcome(quality_git.design_sources, subset)})
        cases.append({"fn": "agent_sources", "args": [listed], "expect": outcome(quality_git.agent_sources, subset)})
    utf16 = '{"dependencies": {"storybook": 1}}'.encode("utf-16")
    cases.append({"fn": "design_sources", "args": [{"package.json": utf16.hex()}], "hex": True,
                  "expect": outcome(quality_git.design_sources, {"package.json": utf16})})
    for path in ["a/.env", "a/.env.local", "x.KEY", "credentials", "credentials.json", "a/b.pem", "ok.txt",
                 ".npmrc", "x/.netrc", "a.p12\n", ".envrc", "my.env"]:
        cases.append({"fn": "private", "args": [path], "expect": {"ok": bool(quality_git.PRIVATE.search(path))}})
    write("quality_git", cases)


if __name__ == "__main__":
    rng = random.Random(234)
    quality_native_vectors(rng)
    review_vectors(rng)
    environment_vectors(rng)
    git_vectors(rng)
