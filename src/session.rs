//! `millwright session`: a literal port of `scripts/session.py` and the `extract` it imports from
//! `scripts/agent_usage.py` (#234 step 4). Only counters and explicit notes leave this process.
//!
//! Rust serves the command lines whose parse it reproduces exactly: the action, then options
//! spelled out in full, each as `--name value` (a value not starting with `-`) or `--name=value`,
//! integers as Python's `int()` reads them within 64 bits, and finite decimal probabilities. Any
//! other command line (help, an abbreviated or unknown option, a usage error, a value argparse
//! would read differently) goes to the script, as does a session file whose JSON Rust cannot hold
//! exactly while nothing has been sent yet. Either happens before any effect.

use mw_engine::py::{self, Dumps};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::fs;
use std::os::unix::fs::MetadataExt;
use std::process::Command;
use std::time::{Duration, Instant};

/// How the script would end, other than by printing a result.
enum Stop {
    /// One of the exceptions `main` catches: it prints its one message and exits 1.
    Caught,
    /// `sys.exit(value)`, which `main` does not catch.
    Exit(Value),
    /// Rust cannot reproduce this run and nothing has been sent: run the script instead.
    Decline(&'static str),
}

type R<T> = Result<T, Stop>;

const ACTIONS: [&str; 6] = ["start", "watch", "checkpoint", "pause", "resume", "seal"];
const FAILED: &str =
    "Cannot confirm session counters or controller response. Read back the effort before retrying.";

#[derive(Default)]
struct Args {
    action: String,
    ticket: String,
    file: String,
    revision: i64,
    group: String,
    input: i64,
    read: i64,
    output: i64,
    probability: f64,
    seconds: i64,
    summary: String,
    evidence: Vec<String>,
    kind: String,
    packet: String,
    expected: i64,
    tree: String,
    build: String,
}

/// The options of one action: (name, type, required). Types: s string, i int, f float, a append,
/// k one of decision/correction.
fn options(action: &str) -> Vec<(&'static str, char)> {
    let mut o = vec![("ticket", 's'), ("file", 's')];
    if action == "start" {
        o.extend([
            ("revision", 'i'),
            ("group", 's'),
            ("input", 'i'),
            ("read", 'i'),
            ("output", 'i'),
        ]);
    }
    if matches!(action, "start" | "resume") {
        o.push(("probability", 'f'));
    }
    if action == "watch" {
        o.push(("seconds", 'i'));
    }
    if matches!(action, "pause" | "resume") {
        o.extend([("summary", 's'), ("evidence", 'a')]);
    }
    if action == "resume" {
        o.extend([("kind", 'k'), ("packet", 's'), ("expected", 'i')]);
    }
    if action == "seal" {
        o.extend([("tree", 's'), ("build", 's')]);
    }
    o
}

/// Python's `float(text)` for plain decimal text, the only kind served here. `None` for any other.
fn decimal(s: &str) -> Option<f64> {
    let b = s.as_bytes();
    let mut i = usize::from(matches!(b.first(), Some(b'+' | b'-')));
    let digits = |i: &mut usize| {
        let from = *i;
        while *i < b.len() && b[*i].is_ascii_digit() {
            *i += 1;
        }
        *i - from
    };
    let whole = digits(&mut i);
    let mut frac = 0;
    if i < b.len() && b[i] == b'.' {
        i += 1;
        frac = digits(&mut i);
    }
    if whole + frac == 0 {
        return None;
    }
    if i < b.len() && matches!(b[i], b'e' | b'E') {
        i += 1;
        if i < b.len() && matches!(b[i], b'+' | b'-') {
            i += 1;
        }
        if digits(&mut i) == 0 {
            return None;
        }
    }
    if i != b.len() {
        return None;
    }
    // Rust's parse rounds correctly, as Python's does.
    s.parse::<f64>().ok().filter(|f| f.is_finite())
}

/// The command lines whose argparse result is certain, or `None`.
fn parse(argv: &[String]) -> Option<Args> {
    let action = argv.first()?;
    if !ACTIONS.contains(&action.as_str()) {
        return None;
    }
    let known = options(action);
    let mut a = Args {
        action: action.clone(),
        seconds: 3600,
        ..Args::default()
    };
    let mut seen: Vec<&str> = Vec::new();
    let mut i = 1;
    while i < argv.len() {
        let name_value = argv[i].strip_prefix("--")?;
        let (name, value) = match name_value.split_once('=') {
            Some((n, v)) => (n, v.to_string()),
            None => {
                let v = argv.get(i + 1)?;
                if v.starts_with('-') {
                    return None;
                }
                i += 1;
                (name_value, v.clone())
            }
        };
        i += 1;
        let &(name, kind) = known.iter().find(|(n, _)| *n == name)?;
        let int = || crate::argparse::py_int(&value).and_then(|n| i64::try_from(n).ok());
        match (name, kind) {
            ("ticket", _) => a.ticket = value,
            ("file", _) => a.file = value,
            ("group", _) => a.group = value,
            ("summary", _) => a.summary = value,
            ("packet", _) => a.packet = value,
            ("tree", _) => a.tree = value,
            ("build", _) => a.build = value,
            ("evidence", _) => a.evidence.push(value),
            ("kind", _) if value == "decision" || value == "correction" => a.kind = value,
            ("probability", _) => a.probability = decimal(&value)?,
            ("revision", _) => a.revision = int()?,
            ("input", _) => a.input = int()?,
            ("read", _) => a.read = int()?,
            ("output", _) => a.output = int()?,
            ("expected", _) => a.expected = int()?,
            ("seconds", _) => a.seconds = int()?,
            _ => return None,
        }
        seen.push(name);
    }
    if known
        .iter()
        .any(|(n, _)| *n != "seconds" && !seen.contains(n))
    {
        return None;
    }
    if a.action == "watch" && !(1..=86400).contains(&a.seconds) {
        return None;
    }
    Some(a)
}

/// `pathlib.PurePosixPath(text)` as a string: repeated and trailing slashes and `.` parts go, two
/// leading slashes stay.
pub(crate) fn pure_path(s: &str) -> String {
    let root = if s.starts_with("//") && !s.starts_with("///") {
        "//"
    } else if s.starts_with('/') {
        "/"
    } else {
        ""
    };
    let parts: Vec<&str> = s
        .split('/')
        .filter(|p| !p.is_empty() && *p != ".")
        .collect();
    let joined = format!("{root}{}", parts.join("/"));
    if joined.is_empty() {
        ".".into()
    } else {
        joined
    }
}

/// `a == b` in Python for JSON values: ints exactly, an int and a float by exact value.
fn eq(a: &Value, b: &Value) -> bool {
    fn int(v: &Value) -> Option<i128> {
        match v {
            Value::Bool(b) => Some(i128::from(*b)),
            Value::Number(n) => n
                .as_i64()
                .map(i128::from)
                .or_else(|| n.as_u64().map(i128::from)),
            _ => None,
        }
    }
    match (a, b) {
        (Value::Number(_) | Value::Bool(_), Value::Number(_) | Value::Bool(_)) => {
            match (int(a), int(b)) {
                (Some(x), Some(y)) => x == y,
                (Some(x), None) | (None, Some(x)) => {
                    let f = if int(a).is_some() { b } else { a }
                        .as_f64()
                        .unwrap_or(f64::NAN);
                    f.fract() == 0.0 && f.abs() < 1e38 && f as i128 == x
                }
                (None, None) => a.as_f64() == b.as_f64(),
            }
        }
        (Value::Array(x), Value::Array(y)) => {
            x.len() == y.len() && x.iter().zip(y).all(|(p, q)| eq(p, q))
        }
        (Value::Object(x), Value::Object(y)) => {
            x.len() == y.len() && x.iter().all(|(k, v)| y.get(k).is_some_and(|w| eq(v, w)))
        }
        _ => a == b,
    }
}

/// `v[key]`: a dict's item, else one of the exceptions `main` catches.
fn item<'a>(v: &'a Value, key: &str) -> R<&'a Value> {
    v.as_object().and_then(|m| m.get(key)).ok_or(Stop::Caught)
}

/// `v.get(key, default)` on a dict, else AttributeError (caught).
fn get(v: &Value, key: &str) -> R<Value> {
    Ok(v.as_object()
        .ok_or(Stop::Caught)?
        .get(key)
        .cloned()
        .unwrap_or(Value::Null))
}

fn is_int(v: &Value) -> bool {
    v.is_i64() || v.is_u64()
}

/// `agent_usage.counters(info)`. Counts beyond 63 bits never come from a session, but Python
/// reads them, so they go to the script while nothing has been sent.
fn counters(info: &Value, sent: bool) -> R<Map<String, Value>> {
    let usage = item(info, "total_token_usage")?;
    let mut row = Map::new();
    for (name, key) in [
        ("input", "input_tokens"),
        ("read", "cached_input_tokens"),
        ("output", "output_tokens"),
    ] {
        row.insert(name.into(), item(usage, key)?.clone());
    }
    if row
        .values()
        .any(|v| !is_int(v) || v.as_i64().is_some_and(|n| n < 0))
    {
        return Err(Stop::Caught);
    }
    let n = |k: &str| row[k].as_i64();
    let (Some(input), Some(read), Some(output)) = (n("input"), n("read"), n("output")) else {
        return Err(if sent {
            Stop::Caught
        } else {
            Stop::Decline("wide_count")
        });
    };
    if read > input {
        return Err(Stop::Caught);
    }
    let written = usage
        .as_object()
        .and_then(|m| m.get("cache_write_input_tokens"))
        .cloned()
        .unwrap_or(json!(0));
    let total = input as u64 + output as u64; // Both are at least 0 here.
    if py::truthy(&written) || !eq(&get(usage, "total_tokens")?, &json!(total)) {
        return Err(Stop::Caught);
    }
    row.insert("input".into(), json!(input - read));
    Ok(row)
}

/// `agent_usage.extract(path, mark, allow_same=)`. `sent` says whether anything went to the
/// controller yet: until then a file Rust cannot read exactly is left to the script.
fn extract(path: &str, mark: Option<&Value>, allow_same: bool, sent: bool) -> R<Value> {
    let data = fs::read(path).map_err(|_| Stop::Caught)?;
    let (mut stream, mut model, mut previous): (Option<String>, Value, Option<Value>) =
        (None, Value::Null, None);
    let mut found = mark.is_none();
    let marked = mark.is_some_and(py::truthy);
    let mut rest: &[u8] = &data;
    while !rest.is_empty() {
        let Some(end) = rest.iter().position(|b| *b == b'\n') else {
            return Err(Stop::Caught); // A line without its newline.
        };
        let line = &rest[..=end];
        rest = &rest[end + 1..];
        let it = match py::json::loads(line) {
            Ok(v) => v,
            Err(py::json::Loads::Unrepresentable) if !sent => {
                return Err(Stop::Decline("unrepresentable_session"));
            }
            Err(_) => return Err(Stop::Caught),
        };
        let payload = match it.as_object() {
            Some(m) => m.get("payload").cloned().unwrap_or_else(|| json!({})),
            None => return Err(Stop::Caught),
        };
        let kind = get(&it, "type")?;
        if kind == "session_meta" {
            if stream.is_some() || !py::truthy(&get(&payload, "id")?) {
                return Err(Stop::Caught);
            }
            let id = item(&payload, "id")?.as_str().ok_or(Stop::Caught)?;
            stream = Some(
                Sha256::digest(format!("codex/{id}").as_bytes())
                    .iter()
                    .map(|b| format!("{b:02x}"))
                    .collect(),
            );
        } else if kind == "turn_context" {
            model = get(&payload, "model")?;
        } else if kind == "event_msg"
            && get(&payload, "type")? == "token_count"
            && py::truthy(&get(&payload, "info")?)
        {
            let row = counters(&get(&payload, "info")?, sent)?;
            let Some(s) = stream.as_ref().filter(|_| py::truthy(&model)) else {
                return Err(Stop::Caught);
            };
            let point = json!({"stream": s, "model": model, "counts": row});
            if let Some(m) = mark
                && marked
                && found
            {
                if !eq(&model, item(m, "model")?) {
                    return Err(Stop::Caught);
                }
                let before = item(previous.as_ref().ok_or(Stop::Caught)?, "counts")?;
                for (k, n) in &row {
                    if n.as_i64() < item(before, k)?.as_i64() {
                        return Err(Stop::Caught);
                    }
                }
            }
            if mark.is_some_and(|m| eq(&point, m)) {
                found = true;
            }
            previous = Some(point);
        }
    }
    let Some(previous) = previous.filter(|_| found) else {
        return Err(Stop::Caught);
    };
    let Some(m) = mark.filter(|m| py::truthy(m)) else {
        return Ok(previous);
    };
    if eq(&previous, m) && !allow_same {
        return Err(Stop::Caught);
    }
    Ok(json!({
        "stream": stream,
        "model": previous["model"],
        "start": item(m, "counts")?,
        "end": previous["counts"],
    }))
}

/// `session.rpc(op, **args)`: through `millwright rpc`, as the script runs it.
fn rpc(op: &str, args: Value, sent: &mut bool) -> R<Value> {
    let mut request = json!({"schema": 1, "op": op, "args": args});
    if op.starts_with("effort.") {
        let sorted = py::dumps(
            &request,
            &Dumps {
                sort_keys: true,
                ..Dumps::default()
            },
        );
        let id: String = Sha256::digest(sorted.as_bytes())
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect();
        request["request"] = json!(id);
        *sent = true;
    }
    let exe = std::env::current_exe().map_err(|_| Stop::Caught)?;
    let mut cmd = Command::new(&exe);
    cmd.arg("rpc").env("MW_SESSION_BIN", &exe);
    let input = py::dumps(&request, &Dumps::default()).into_bytes();
    let (_, out) = crate::ci::run(cmd, Some(input), Duration::from_secs(60)).ok_or(Stop::Caught)?;
    let text = String::from_utf8(out).map_err(|_| Stop::Caught)?;
    let response = py::json::loads_str(&text).map_err(|_| Stop::Caught)?;
    if !response.is_object() {
        return Err(Stop::Caught);
    }
    if !py::truthy(item(&response, "ok")?) {
        return Err(Stop::Exit(item(&response, "reason")?.clone()));
    }
    Ok(item(&response, "result")?.clone())
}

/// `session.collect(args)`.
fn collect(a: &Args) -> R<Value> {
    let path = pure_path(&a.file);
    let mut sent = false;
    match a.action.as_str() {
        "start" => {
            let mark = extract(&path, None, false, sent)?;
            return rpc(
                "effort.start",
                json!({
                    "ticket": a.ticket, "mark": mark, "revision": a.revision,
                    "probability": a.probability, "group": a.group,
                    "tokens": {"input": a.input, "read": a.read, "output": a.output},
                }),
                &mut sent,
            );
        }
        "resume" => {
            let mark = extract(&path, None, false, sent)?;
            return rpc(
                "effort.resume",
                json!({
                    "ticket": a.ticket, "mark": mark, "expected": a.expected,
                    "packet": a.packet, "probability": a.probability,
                    "note": {"kind": a.kind, "summary": a.summary, "evidence": a.evidence},
                }),
                &mut sent,
            );
        }
        _ => {}
    }
    let watch = a.action == "watch";
    let until = Instant::now() + Duration::from_secs(if watch { a.seconds as u64 } else { 0 });
    let mut stamp: Option<(u64, i128)> = None;
    loop {
        let mut it = rpc(
            "record",
            json!({"kind": "effort", "id": a.ticket}),
            &mut sent,
        )?;
        if !eq(item(&it, "state")?, &json!("active")) {
            if watch {
                return Ok(it);
            }
            return Err(Stop::Exit(json!("inactive_meter")));
        }
        let current = fs::metadata(&path).map_err(|_| Stop::Caught)?;
        let changed = (
            current.size(),
            i128::from(current.mtime()) * 1_000_000_000 + i128::from(current.mtime_nsec()),
        );
        if stamp != Some(changed) {
            // Check the entire interval, including model switches and resets between readings.
            let reading = extract(&path, Some(item(&it, "mark")?), true, sent)?;
            let mark = json!({
                "model": item(&reading, "model")?, "stream": item(&reading, "stream")?,
                "counts": item(&reading, "end")?,
            });
            if !watch || !eq(&mark, item(&it, "mark")?) {
                let mut args = json!({
                    "ticket": a.ticket, "expected": item(&it, "rev")?, "mark": mark,
                    "action": if watch { "checkpoint" } else { a.action.as_str() },
                });
                if a.action == "pause" {
                    args["note"] =
                        json!({"kind": "next", "summary": a.summary, "evidence": a.evidence});
                }
                if a.action == "seal" {
                    args["tree"] = json!(a.tree);
                    args["build"] = json!(a.build);
                }
                it = rpc("effort.advance", args, &mut sent)?;
            }
            stamp = Some(changed);
        }
        let now = Instant::now();
        if !watch || now >= until {
            return Ok(it);
        }
        std::thread::sleep((until - now).min(Duration::from_secs(15)));
    }
}

/// `session.main()`: whether the process succeeds, or `Err(reason)` to hand the command line to
/// the script, before anything is sent.
pub fn main(argv: &[String]) -> Result<bool, &'static str> {
    let Some(a) = parse(argv) else {
        return Err("usage");
    };
    match collect(&a) {
        Ok(v) => {
            println!("{}", py::dumps(&v, &Dumps::default()));
            Ok(true)
        }
        Err(Stop::Decline(why)) => Err(why),
        Err(Stop::Caught) => {
            eprintln!("{FAILED}");
            Ok(false)
        }
        // `sys.exit(value)`: None is success, an int its status, anything else printed.
        Err(Stop::Exit(v)) => Ok(match v {
            Value::Null => true,
            Value::Bool(b) => !b,
            Value::Number(n) if n.is_i64() || n.is_u64() => {
                if n.as_i64() != Some(0) {
                    std::process::exit((n.as_i64().unwrap_or(1) & 0xff) as i32);
                }
                true
            }
            Value::String(s) => {
                eprintln!("{s}");
                false
            }
            other => {
                eprintln!("{}", py::repr(&other));
                false
            }
        }),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn paths_read_as_pathlib_writes_them() {
        for (raw, want) in [
            ("", "."),
            (".", "."),
            ("a//b/", "a/b"),
            ("./a/./b", "a/b"),
            ("a/../b", "a/../b"),
            ("//x", "//x"),
            ("///x", "/x"),
            ("/", "/"),
        ] {
            assert_eq!(pure_path(raw), want, "{raw:?}");
        }
    }

    #[test]
    fn only_plain_decimals_are_read() {
        assert_eq!(decimal("0.8"), Some(0.8));
        assert_eq!(decimal("-.5e1"), Some(-5.0));
        assert_eq!(decimal("1."), Some(1.0));
        for s in [
            "", ".", "e1", "1e", " 1", "1_0", "inf", "nan", "1e400", "0x1", "١",
        ] {
            assert_eq!(decimal(s), None, "{s:?}");
        }
    }
}
