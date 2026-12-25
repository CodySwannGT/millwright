"""Optional native analyzers from an owner-pinned image. Read selected sources as data."""

import fnmatch
import json
from pathlib import Path, PurePosixPath
import tempfile

import delivery_checks as runner
from core import Error, digest, require, safe, uid


def matches(config, name):
    return any(fnmatch.fnmatchcase(name, x) for x in config["include"]) and not any(
        fnmatch.fnmatchcase(name, x) for x in config.get("exclude", [])
    )


def validate(settings, reserved):
    require(isinstance(settings, dict), "invalid_native")
    known = set(reserved)
    for name, spec in settings.items():
        safe(name)
        require(
            isinstance(spec, dict)
            and set(spec) <= {"image", "argv", "format", "include", "exclude", "cases", "timeout"},
            "invalid_native",
        )
        require(spec.get("image") and runner.image(spec), "untrusted_image")
        require(spec.get("format") in ("eslint", "rubocop", "json"), "unknown_format")
        for key in ("include", "exclude", "argv"):
            values = spec.get(key, [])
            require(
                isinstance(values, list)
                and all(isinstance(v, str) and v for v in values)
                and (key == "exclude" or values),
                "invalid_native",
            )
        require(
            spec["argv"][0].startswith("/") and isinstance(spec.get("cases"), dict) and spec["cases"],
            "invalid_native",
        )
        for rule, case in spec["cases"].items():
            require(rule and rule not in known and isinstance(case, dict), "duplicate_rule")
            known.add(rule)
            path = case["path"]
            require(
                matches(spec, path)
                and str(PurePosixPath(path)) == path
                and not path.startswith("/")
                and ".." not in PurePosixPath(path).parts,
                "invalid_control_path",
            )
            require(
                case["good"] != case["bad"]
                and all(isinstance(case[k], str) for k in ("good", "bad"))
                and case["severity"] in ("error", "warning")
                and case["message"],
                "invalid_control",
            )


def parse(spec, raw, rc, inputs):
    fmt = spec["format"]
    data = json.loads(raw)
    rows = data if fmt == "eslint" else data["files"]
    require(isinstance(rows, list), "invalid_native_output")
    if fmt == "json":
        require(data["complete"] is True, "incomplete_native")
    seen = set()
    findings = []
    for row in rows:
        name = row["filePath" if fmt == "eslint" else "path"].removeprefix("/tmp/app/").removeprefix("./")
        require(name in inputs and name not in seen, "native_path_mismatch")
        seen.add(name)
        if fmt == "eslint":
            require(not row.get("fatalErrorCount"), "native_parse_failure")
            violations = [(x["ruleId"], x["line"]) for x in row["messages"]]
        elif fmt == "rubocop":
            violations = [(x["cop_name"], x["location"]["start_line"]) for x in row["offenses"]]
        else:
            violations = [(x["rule"], x["line"]) for x in row["findings"]]
        for rule, line in violations:
            require(
                rule in spec["cases"] and type(line) is int and 0 < line <= len(inputs[name].splitlines()),
                "unproved_native_finding",
            )
            config = spec["cases"][rule]
            findings.append(
                dict(rule=rule, path=name, line=line, severity=config["severity"], message=config["message"])
            )
    require(seen == set(inputs), "incomplete_native")
    require(rc == 0 or (rc == 1 and findings and fmt != "json"), "native_tool_failed")
    return findings


def analyze(spec, body):
    inputs = {k: value for k, value in body.items() if matches(spec, k)}
    require(inputs, "native_empty_selection")
    require(
        all(
            not k.startswith("/")
            and ".." not in PurePosixPath(k).parts
            and "\\" not in k
            and not runner.PRIVATE.search(k)
            and not runner.SECRET.search(b)
            for k, b in inputs.items()
        ),
        "unsafe_native_input",
    )
    name = "mw-" + uid()
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "input.tar"
        path.write_bytes(runner.tar({k: (0o644, v) for k, v in inputs.items()}))
        try:
            rc, raw = runner.launch(path, spec, spec["argv"], ".", name=name, diagnostics={})
        finally:
            runner.remove(name)
    try:
        return parse(spec, raw, rc, inputs)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise Error("invalid_native_output") from exc


def prove(spec):
    cases = []
    for rule, ex in spec["cases"].items():
        good, bad = ex["good"].encode(), ex["bad"].encode()
        require(not analyze(spec, {ex["path"]: good}), "native_positive_failed")
        violations = analyze(spec, {ex["path"]: bad})
        require([f["rule"] for f in violations] == [rule], "native_negative_failed")
        cases.append(dict(rule=rule, good=digest(good), bad=digest(bad), detected=True, clean=True))
    return dict(passed=True, cases=cases, tool=spec["image"])
