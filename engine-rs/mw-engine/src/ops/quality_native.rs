//! Port of `engine/quality_native.py`: optional native analyzers from an owner-pinned image. Read
//! selected sources as data. Helper only: `quality` validates, proves and runs these analyzers.
//!
//! Analyzer reports are parsed as Python's `json.loads` with `pylib::json` (exact integers, lone
//! surrogates, repeated keys), so no report needs Python after the container ran. Python's
//! `RecursionError` on nesting deeper than its stack allows is not reproduced (see `pylib::json`).

use super::delivery_checks as runner;
use crate::py;
use crate::py::fnmatch::fnmatchcase;
use crate::py::value::hashable;
use crate::pylib::json::{self as pyjson, J, Options};
use mw_core::sha256_hex;
use mw_store::{Error, require, safe, uid};
use serde_json::{Value, json};
use std::io::Read;
use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};

/// `body` as Python's dict: names with their bytes, in insertion order.
pub type Body = Vec<(String, Vec<u8>)>;

fn s(v: &str) -> Value {
    Value::String(v.to_string())
}

/// `for x in v`: list items, dict keys or string characters.
fn iterate(v: &Value) -> Result<Vec<Value>, Error> {
    match v {
        Value::Array(a) => Ok(a.clone()),
        Value::Object(m) => Ok(m.keys().map(|k| s(k)).collect()),
        Value::String(t) => Ok(t.chars().map(|c| s(&c.to_string())).collect()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `fnmatch.fnmatchcase(name, pattern)`: TypeError unless both are text.
fn fnmatch(name: &Value, pattern: &Value) -> Result<bool, Error> {
    let pattern = pattern.as_str().ok_or_else(|| Error::raised("TypeError"))?;
    let name = name.as_str().ok_or_else(|| Error::raised("TypeError"))?;
    fnmatchcase(name, pattern)
}

pub fn matches(config: &Value, name: &Value) -> Result<bool, Error> {
    let mut included = false;
    for x in iterate(py::item(config, "include")?)? {
        if fnmatch(name, &x)? {
            included = true;
            break;
        }
    }
    if !included {
        return Ok(false);
    }
    for x in iterate(py::get(config, "exclude", &json!([]))?)? {
        if fnmatch(name, &x)? {
            return Ok(false);
        }
    }
    Ok(true)
}

/// The parts of `PurePosixPath(path)` and whether `str(PurePosixPath(path)) == path`.
fn posix(path: &str) -> (Vec<&str>, bool) {
    let parts: Vec<&str> = path
        .split('/')
        .filter(|p| !p.is_empty() && *p != ".")
        .collect();
    let root = if path.starts_with("//") && !path.starts_with("///") {
        "//"
    } else if path.starts_with('/') {
        "/"
    } else {
        ""
    };
    let joined = parts.join("/");
    let shown = if root.is_empty() && joined.is_empty() {
        ".".to_string()
    } else {
        format!("{root}{joined}")
    };
    let same = shown == path;
    (parts, same)
}

pub fn validate(settings: &Value, reserved: &Value) -> Result<(), Error> {
    let Value::Object(settings) = settings else {
        return Err(Error::new("invalid_native", ""));
    };
    let mut known: Vec<Value> = Vec::new();
    for x in iterate(reserved)? {
        hashable(&x)?;
        known.push(x);
    }
    let none = Value::Null;
    for (name, spec) in settings {
        safe(name)?;
        let allowed = [
            "image", "argv", "format", "include", "exclude", "cases", "timeout",
        ];
        require(
            matches!(spec, Value::Object(m) if m.keys().all(|k| allowed.contains(&k.as_str()))),
            "invalid_native",
            "",
        )?;
        let image = py::truthy(py::get(spec, "image", &none)?) && !runner::image(spec)?.is_empty();
        require(image, "untrusted_image", "")?;
        let format = py::get(spec, "format", &none)?;
        require(
            ["eslint", "rubocop", "json"]
                .iter()
                .any(|f| py::eq(format, &s(f))),
            "unknown_format",
            "",
        )?;
        let empty = json!([]);
        for key in ["include", "exclude", "argv"] {
            let values = py::get(spec, key, &empty)?;
            let ok = matches!(values, Value::Array(v)
                if v.iter().all(|x| x.as_str().is_some_and(|t| !t.is_empty()))
                    && (key == "exclude" || !v.is_empty()));
            require(ok, "invalid_native", "")?;
        }
        let first = &spec["argv"][0];
        let cases = py::get(spec, "cases", &none)?;
        require(
            first.as_str().is_some_and(|t| t.starts_with('/'))
                && matches!(cases, Value::Object(m) if !m.is_empty()),
            "invalid_native",
            "",
        )?;
        let Value::Object(cases) = cases else {
            unreachable!("checked above");
        };
        for (rule, case) in cases {
            let rule_value = s(rule);
            require(
                !rule.is_empty()
                    && !known.iter().any(|k| py::eq(k, &rule_value))
                    && case.is_object(),
                "duplicate_rule",
                "",
            )?;
            known.push(rule_value);
            let path = py::item(case, "path")?;
            let ok = matches(spec, path)? && {
                let path = path.as_str().unwrap_or_default();
                let (parts, same) = posix(path);
                same && !path.starts_with('/') && !parts.contains(&"..")
            };
            require(ok, "invalid_control_path", "")?;
            let (good, bad) = (py::item(case, "good")?, py::item(case, "bad")?);
            let mut ok = !py::eq(good, bad) && good.is_string() && bad.is_string();
            if ok {
                let severity = py::item(case, "severity")?;
                ok = ["error", "warning"].iter().any(|x| py::eq(severity, &s(x)));
            }
            if ok {
                ok = py::truthy(py::item(case, "message")?);
            }
            require(ok, "invalid_control", "")?;
        }
    }
    Ok(())
}

/// Python truthiness of a decoded value.
fn truthy(j: &J) -> bool {
    match j {
        J::Null => false,
        J::Bool(b) => *b,
        J::Int(n) | J::Float(n) => n.digits != "0",
        J::Const(_) => true,
        J::Str(t) => !t.is_empty(),
        J::List(items) => !items.is_empty(),
        J::Dict(pairs) => !pairs.is_empty(),
    }
}

/// `j[key]` on a decoded value: KeyError for a dict without it, TypeError for anything else.
fn subscript<'a>(j: &'a J, key: &str) -> Result<&'a J, Error> {
    match j {
        J::Dict(_) => j.get(key).ok_or_else(|| Error::raised("KeyError")),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `for x in j` where each `x` is then subscripted with a text key: only list items survive.
fn items(j: &J) -> Result<Vec<&J>, Error> {
    match j {
        J::List(items) => Ok(items.iter().collect()),
        // Iterating a dict or a string yields text, which a text subscript rejects.
        J::Dict(pairs) if pairs.is_empty() => Ok(Vec::new()),
        J::Str(t) if t.is_empty() => Ok(Vec::new()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `bytes.splitlines()` count: `\n`, `\r` and `\r\n` end lines.
fn line_count(b: &[u8]) -> usize {
    let mut n = 0;
    let mut i = 0;
    let mut open = false;
    while i < b.len() {
        match b[i] {
            b'\r' => {
                n += 1;
                open = false;
                if b.get(i + 1) == Some(&b'\n') {
                    i += 1;
                }
            }
            b'\n' => {
                n += 1;
                open = false;
            }
            _ => open = true,
        }
        i += 1;
    }
    n + usize::from(open)
}

/// A decoded scalar or container as a JSON value, where Rust holds it exactly.
fn exact(j: &J) -> Option<Value> {
    Some(match j {
        J::Null => Value::Null,
        J::Bool(b) => json!(b),
        J::Int(n) => json!(n.as_i64()?),
        J::Float(n) => {
            let sign = if n.neg { "-" } else { "" };
            let f: f64 = format!("{sign}{}e{}", n.digits, n.exp).parse().ok()?;
            serde_json::Number::from_f64(f).map(Value::Number)?
        }
        J::Const(_) => return None,
        J::Str(_) => json!(j.as_str()?),
        J::List(items) => Value::Array(items.iter().map(exact).collect::<Option<_>>()?),
        J::Dict(_) => return None,
    })
}

/// `rule in spec["cases"]` for a decoded rule.
fn member(cases: &Value, rule: &J) -> Result<bool, Error> {
    match cases {
        Value::Object(m) => match rule {
            J::List(_) | J::Dict(_) => Err(Error::raised("TypeError")),
            J::Str(_) => Ok(rule.as_str().is_some_and(|k| m.contains_key(k))),
            _ => Ok(false),
        },
        Value::Array(a) => Ok(exact(rule).is_some_and(|r| a.iter().any(|x| py::eq(x, &r)))),
        Value::String(t) => match rule {
            J::Str(_) => Ok(rule.as_str().is_some_and(|k| t.contains(k))),
            _ => Err(Error::raised("TypeError")),
        },
        _ => Err(Error::raised("TypeError")),
    }
}

/// `0 < line <= limit` for an exact integer.
fn within(line: &pyjson::Num, limit: usize) -> bool {
    !line.neg && line.digits != "0" && line.as_i64().is_some_and(|v| (v as u64) <= limit as u64)
}

pub fn parse(spec: &Value, raw: &str, rc: i64, inputs: &Body) -> Result<Vec<Value>, Error> {
    let fmt = py::item(spec, "format")?;
    let eslint = py::eq(fmt, &s("eslint"));
    let data =
        pyjson::loads(raw, Options::default()).map_err(|_| Error::raised("JSONDecodeError"))?;
    let rows = if eslint {
        &data
    } else {
        subscript(&data, "files")?
    };
    let J::List(rows) = rows else {
        return Err(Error::new("invalid_native_output", ""));
    };
    if py::eq(fmt, &s("json")) {
        require(
            matches!(subscript(&data, "complete")?, J::Bool(true)),
            "incomplete_native",
            "",
        )?;
    }
    let mut seen: Vec<&str> = Vec::new();
    let mut findings = Vec::new();
    for row in rows {
        let field = subscript(row, if eslint { "filePath" } else { "path" })?;
        let J::Str(name) = field else {
            return Err(Error::raised("AttributeError"));
        };
        let name = name.strip_prefix(b"/tmp/app/").unwrap_or(name);
        let name = name.strip_prefix(b"./").unwrap_or(name);
        let found = inputs
            .iter()
            .find(|(k, _)| k.as_bytes() == name)
            .map(|(k, v)| (k.as_str(), v));
        let fresh = found.is_some_and(|(k, _)| !seen.contains(&k));
        require(fresh, "native_path_mismatch", "")?;
        let (name, body) = found.expect("input");
        seen.push(name);
        let mut violations: Vec<(&J, &J)> = Vec::new();
        if eslint {
            require(
                !row.get("fatalErrorCount").is_some_and(truthy),
                "native_parse_failure",
                "",
            )?;
            for x in items(subscript(row, "messages")?)? {
                violations.push((subscript(x, "ruleId")?, subscript(x, "line")?));
            }
        } else if py::eq(fmt, &s("rubocop")) {
            for x in items(subscript(row, "offenses")?)? {
                let cop = subscript(x, "cop_name")?;
                violations.push((cop, subscript(subscript(x, "location")?, "start_line")?));
            }
        } else {
            for x in items(subscript(row, "findings")?)? {
                violations.push((subscript(x, "rule")?, subscript(x, "line")?));
            }
        }
        for (rule, line) in violations {
            let cases = py::item(spec, "cases")?;
            let known = member(cases, rule)?;
            let proved = known && matches!(line, J::Int(n) if within(n, line_count(body)));
            require(proved, "unproved_native_finding", "")?;
            let rule = rule.as_str().unwrap_or_default();
            let J::Int(n) = line else {
                unreachable!("checked above");
            };
            let config = py::item(cases, rule)?;
            findings.push(json!({
                "rule": rule, "path": name, "line": n.as_i64(),
                "severity": py::item(config, "severity")?, "message": py::item(config, "message")?,
            }));
        }
    }
    require(seen.len() == inputs.len(), "incomplete_native", "")?;
    require(
        rc == 0 || (rc == 1 && !findings.is_empty() && !py::eq(fmt, &s("json"))),
        "native_tool_failed",
        "",
    )?;
    Ok(findings)
}

/// `tempfile.TemporaryDirectory()`: a new owner-only folder in the temporary directory.
fn temporary_directory() -> Result<PathBuf, Error> {
    const LETTERS: &[u8] = b"abcdefghijklmnopqrstuvwxyz0123456789_";
    let base = runner::gettempdir()?;
    for _ in 0..10000 {
        let mut bytes = [0u8; 8];
        std::fs::File::open("/dev/urandom")
            .and_then(|mut f| f.read_exact(&mut bytes))
            .map_err(|e| py::value::os_error(&e))?;
        let name: String = bytes
            .iter()
            .map(|b| char::from(LETTERS[usize::from(*b) % LETTERS.len()]))
            .collect();
        let path = base.join(format!("tmp{name}"));
        match std::fs::DirBuilder::new().mode(0o700).create(&path) {
            Ok(()) => return Ok(path),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(py::value::os_error(&e)),
        }
    }
    Err(Error::raised("FileExistsError"))
}

/// The `with tempfile.TemporaryDirectory()` block: write the archive and run the analyzer.
fn launch_in(dir: &Path, spec: &Value, inputs: &Body, name: &str) -> Result<(i64, String), Error> {
    let path = dir.join("input.tar");
    let files: Vec<(String, i64, Vec<u8>)> = inputs
        .iter()
        .map(|(k, v)| (k.clone(), 0o644, v.clone()))
        .collect();
    std::fs::write(&path, runner::tar(&files)?).map_err(|e| py::value::os_error(&e))?;
    let mut diagnostics = serde_json::Map::new();
    let launched = runner::launch(
        &path,
        spec,
        py::item(spec, "argv")?,
        &s("."),
        runner::Launch {
            name: Some(name.to_string()),
            diagnostics: Some(&mut diagnostics),
            ..Default::default()
        },
    );
    runner::remove(name, None)?;
    launched
}

pub fn analyze(spec: &Value, body: &Body) -> Result<Vec<Value>, Error> {
    let mut inputs: Body = Vec::new();
    for (k, v) in body {
        if matches(spec, &s(k))? {
            inputs.push((k.clone(), v.clone()));
        }
    }
    require(!inputs.is_empty(), "native_empty_selection", "")?;
    let safe_inputs = inputs.iter().all(|(k, b)| {
        !k.starts_with('/')
            && !posix(k).0.contains(&"..")
            && !k.contains('\\')
            && !runner::PRIVATE.is_match(k)
            && !runner::SECRET.is_match(b)
    });
    require(safe_inputs, "unsafe_native_input", "")?;
    let name = format!("mw-{}", uid());
    let dir = temporary_directory()?;
    let outcome = launch_in(&dir, spec, &inputs, &name);
    let _ = std::fs::remove_dir_all(&dir);
    let (rc, raw) = outcome?;
    parse(spec, &raw, rc, &inputs).map_err(|e| {
        let caught = [
            "ValueError",
            "KeyError",
            "IndexError",
            "TypeError",
            "AttributeError",
        ];
        if caught.iter().any(|c| py::raised(&e, c)) {
            Error::new("invalid_native_output", "")
        } else {
            e
        }
    })
}

pub fn prove(spec: &Value) -> Result<Value, Error> {
    let mut cases = Vec::new();
    let Value::Object(listed) = py::item(spec, "cases")? else {
        return Err(Error::raised("AttributeError"));
    };
    for (rule, ex) in listed {
        let encode = |k: &str| -> Result<Vec<u8>, Error> {
            match py::item(ex, k)? {
                Value::String(t) => Ok(t.clone().into_bytes()),
                _ => Err(Error::raised("AttributeError")),
            }
        };
        let (good, bad) = (encode("good")?, encode("bad")?);
        let path = py::item(ex, "path")?;
        let path = match path {
            Value::String(p) => p.clone(),
            Value::Array(_) | Value::Object(_) => return Err(Error::raised("TypeError")),
            other => {
                // `{path: good}` with a key that is not text: no pattern can match it.
                matches(spec, other)?;
                return Err(Error::new("native_empty_selection", ""));
            }
        };
        require(
            analyze(spec, &vec![(path.clone(), good.clone())])?.is_empty(),
            "native_positive_failed",
            "",
        )?;
        let violations = analyze(spec, &vec![(path, bad.clone())])?;
        let rules: Vec<&Value> = violations.iter().map(|f| &f["rule"]).collect();
        require(
            rules.len() == 1 && rules[0] == &s(rule),
            "native_negative_failed",
            "",
        )?;
        cases.push(
            json!({"rule": rule, "good": sha256_hex(&good), "bad": sha256_hex(&bad),
                          "detected": true, "clean": true}),
        );
    }
    Ok(json!({"passed": true, "cases": cases, "tool": py::item(spec, "image")?}))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{check, vectors};

    fn body(v: &Value) -> Body {
        v.as_object()
            .unwrap()
            .iter()
            .map(|(k, t)| (k.clone(), t.as_str().unwrap().as_bytes().to_vec()))
            .collect()
    }

    /// Recorded from Python by `vectors/port_j.py`; every `analyze` case stops before a container.
    #[test]
    fn matches_python_vectors() {
        for case in vectors("quality_native") {
            let a = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "validate" => validate(&a[0], &a[1]).map(|()| Value::Null),
                "matches" => matches(&a[0], &a[1]).map(|b| json!(b)),
                "parse" => parse(
                    &a[0],
                    a[1].as_str().unwrap(),
                    a[2].as_i64().unwrap(),
                    &body(&a[3]),
                )
                .map(|f| json!(f)),
                "analyze" => {
                    let e = &case["expect"]["error"];
                    assert!(e == "native_empty_selection" || e == "unsafe_native_input");
                    analyze(&a[0], &body(&a[1])).map(|f| json!(f))
                }
                other => panic!("{other}"),
            };
            check(&case, got);
        }
    }

    #[test]
    fn counts_lines_as_bytes_splitlines() {
        for (text, n) in [
            ("", 0),
            ("a", 1),
            ("a\n", 1),
            ("a\r\nb", 2),
            ("a\rb\n\n", 3),
            ("\x0bx\x0c", 1),
        ] {
            assert_eq!(line_count(text.as_bytes()), n, "{text:?}");
        }
    }
}
