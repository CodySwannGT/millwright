//! Python semantics the engine relies on, for faithful translation of `engine/*.py`.
//!
//! Values are `serde_json::Value` with insertion-ordered maps (as Python dicts). Use these helpers
//! instead of re-deriving Python behavior in each module: truthiness, ordering, `str()`,
//! `json.dumps`, `round`, floor division and character slicing differ from Rust's defaults.

use mw_core::python_float;
use serde_json::{Map, Number, Value, json};
use std::cmp::Ordering;

/// Python truthiness: None, False, 0, 0.0, "", [] and {} are false.
pub fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().is_some_and(|f| f != 0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// `a or b`.
pub fn or<'a>(a: &'a Value, b: &'a Value) -> &'a Value {
    if truthy(a) { a } else { b }
}

/// `d.get(key, default)` that distinguishes a missing key from a stored null.
pub fn get_or<'a>(d: &'a Value, key: &str, default: &'a Value) -> &'a Value {
    d.as_object().and_then(|m| m.get(key)).unwrap_or(default)
}

/// `key in d` for dicts, `x in list`, or substring for strings.
pub fn contains(container: &Value, item: &Value) -> bool {
    match container {
        Value::Object(m) => item.as_str().is_some_and(|k| m.contains_key(k)),
        Value::Array(a) => a.iter().any(|x| eq(x, item)),
        Value::String(s) => item.as_str().is_some_and(|sub| s.contains(sub)),
        _ => false,
    }
}

/// Python `==`: 1 == 1.0 and True == 1, unlike `Value`'s own equality.
pub fn eq(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Number(_) | Value::Bool(_), Value::Number(_) | Value::Bool(_)) => num(a) == num(b),
        (Value::Array(x), Value::Array(y)) => {
            x.len() == y.len() && x.iter().zip(y).all(|(p, q)| eq(p, q))
        }
        (Value::Object(x), Value::Object(y)) => {
            x.len() == y.len() && x.iter().all(|(k, v)| y.get(k).is_some_and(|w| eq(v, w)))
        }
        _ => a == b,
    }
}

fn num(v: &Value) -> f64 {
    match v {
        Value::Bool(b) => f64::from(u8::from(*b)),
        Value::Number(n) => n.as_f64().unwrap_or(f64::NAN),
        _ => f64::NAN,
    }
}

/// Python ordering for values Python can compare: numbers (and bools) with each other, strings by
/// code point, lists and tuples element by element. `None` for anything Python would refuse.
pub fn cmp(a: &Value, b: &Value) -> Option<Ordering> {
    match (a, b) {
        (Value::Number(x), Value::Number(y)) => match (x.as_i64(), y.as_i64()) {
            (Some(i), Some(j)) => Some(i.cmp(&j)),
            _ => num(a).partial_cmp(&num(b)),
        },
        (Value::Number(_) | Value::Bool(_), Value::Number(_) | Value::Bool(_)) => {
            num(a).partial_cmp(&num(b))
        }
        (Value::String(x), Value::String(y)) => Some(x.cmp(y)),
        (Value::Array(x), Value::Array(y)) => {
            for (p, q) in x.iter().zip(y) {
                if !eq(p, q) {
                    return cmp(p, q);
                }
            }
            Some(x.len().cmp(&y.len()))
        }
        _ => None,
    }
}

/// `sorted(items, key=...)`: stable, with Python's ordering of the keys. Incomparable keys sort as
/// equal here, where Python would raise; callers port only code whose keys Python can compare.
pub fn sort_by_key<T>(items: &mut [T], key: impl Fn(&T) -> Value) {
    items.sort_by(|a, b| cmp(&key(a), &key(b)).unwrap_or(Ordering::Equal));
}

/// Python `str(x)` for JSON values. Containers use Python's repr form.
pub fn str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        _ => repr(v),
    }
}

/// Python `repr(x)` for JSON values.
pub fn repr(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::Number(n) => number(n),
        Value::String(s) => repr_str(s),
        Value::Array(a) => format!("[{}]", a.iter().map(repr).collect::<Vec<_>>().join(", ")),
        Value::Object(m) => format!(
            "{{{}}}",
            m.iter()
                .map(|(k, v)| format!("{}: {}", repr_str(k), repr(v)))
                .collect::<Vec<_>>()
                .join(", ")
        ),
    }
}

/// A number as Python prints it: integers in full, floats as `repr(float)`.
pub fn number(n: &Number) -> String {
    if let Some(i) = n.as_i64() {
        i.to_string()
    } else if let Some(u) = n.as_u64() {
        u.to_string()
    } else {
        let f = n.as_f64().unwrap_or(f64::NAN);
        if f.is_nan() {
            "nan".into()
        } else if f.is_infinite() {
            if f > 0.0 { "inf".into() } else { "-inf".into() }
        } else {
            python_float(f)
        }
    }
}

/// `repr(float)`.
pub fn float_repr(f: f64) -> String {
    number(&Number::from_f64(f).unwrap_or_else(|| Number::from(0)))
}

fn repr_str(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::with_capacity(s.len() + 2);
    out.push(quote);
    for ch in s.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if (c as u32) < 0x20 || c as u32 == 0x7f => {
                out.push_str(&format!("\\x{:02x}", c as u32))
            }
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

/// Options for `json.dumps`. The default is Python's default: `", "` and `": "` separators,
/// insertion order, ASCII escapes, no indent.
#[derive(Debug, Clone, Default)]
pub struct Dumps {
    pub indent: Option<usize>,
    pub sort_keys: bool,
    /// `separators=(",", ":")`.
    pub compact: bool,
    /// `ensure_ascii=False`.
    pub unicode: bool,
}

/// Python `json.dumps(value, ...)`. Non-finite floats print as Python does (`NaN`, `Infinity`).
pub fn dumps(v: &Value, o: &Dumps) -> String {
    let mut out = String::new();
    dump(v, o, 0, &mut out);
    out
}

fn dump(v: &Value, o: &Dumps, depth: usize, out: &mut String) {
    let (item_sep, key_sep) = match (o.compact, o.indent.is_some()) {
        (true, _) => (",", ":"),
        (false, true) => (",", ": "),
        (false, false) => (", ", ": "),
    };
    let newline = |out: &mut String, d: usize| {
        if let Some(n) = o.indent {
            out.push('\n');
            out.push_str(&" ".repeat(n * d));
        }
    };
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => {
            let s = number(n);
            out.push_str(match s.as_str() {
                "nan" => "NaN",
                "inf" => "Infinity",
                "-inf" => "-Infinity",
                other => other,
            })
        }
        Value::String(s) => string(s, o.unicode, out),
        Value::Array(a) if a.is_empty() => out.push_str("[]"),
        Value::Array(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push_str(item_sep);
                }
                newline(out, depth + 1);
                dump(x, o, depth + 1, out);
            }
            newline(out, depth);
            out.push(']');
        }
        Value::Object(m) if m.is_empty() => out.push_str("{}"),
        Value::Object(m) => {
            let mut keys: Vec<&String> = m.keys().collect();
            if o.sort_keys {
                keys.sort();
            }
            out.push('{');
            for (i, k) in keys.into_iter().enumerate() {
                if i > 0 {
                    out.push_str(item_sep);
                }
                newline(out, depth + 1);
                string(k, o.unicode, out);
                out.push_str(key_sep);
                dump(&m[k], o, depth + 1, out);
            }
            newline(out, depth);
            out.push('}');
        }
    }
}

fn string(s: &str, unicode: bool, out: &mut String) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c if !unicode && (c as u32) > 0x7e => {
                let mut buf = [0u16; 2];
                for unit in c.encode_utf16(&mut buf) {
                    out.push_str(&format!("\\u{unit:04x}"));
                }
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

/// `round(x, ndigits)`: correctly rounded, ties to even on the exact binary value.
pub fn round(x: f64, ndigits: usize) -> f64 {
    format!("{x:.ndigits$}").parse().unwrap_or(x)
}

/// `round(x)` with no digits: an integer, ties to even.
pub fn round_int(x: f64) -> i64 {
    format!("{x:.0}")
        .parse::<f64>()
        .map(|f| f as i64)
        .unwrap_or(0)
}

/// `a // b` for integers (floor division).
pub fn floordiv(a: i64, b: i64) -> i64 {
    let q = a / b;
    if (a % b != 0) && ((a < 0) != (b < 0)) {
        q - 1
    } else {
        q
    }
}

/// `a % b` for integers (sign of the divisor).
pub fn modulo(a: i64, b: i64) -> i64 {
    let r = a % b;
    if r != 0 && ((r < 0) != (b < 0)) {
        r + b
    } else {
        r
    }
}

/// `s[start:end]` by code point, with Python's clamping and negative indices.
pub fn slice(s: &str, start: Option<i64>, end: Option<i64>) -> String {
    let chars: Vec<char> = s.chars().collect();
    let n = chars.len() as i64;
    let fix = |i: i64| if i < 0 { (n + i).max(0) } else { i.min(n) };
    let (a, b) = (fix(start.unwrap_or(0)), fix(end.unwrap_or(n)));
    if a >= b {
        String::new()
    } else {
        chars[a as usize..b as usize].iter().collect()
    }
}

/// `len(s)` in code points.
pub fn len(s: &str) -> usize {
    s.chars().count()
}

/// `dict(base, **updates)`: a copy of `base` with keys set or replaced, keeping Python's order
/// (replaced keys stay in place, new keys go last).
pub fn merge(base: &Value, updates: Value) -> Value {
    let mut m: Map<String, Value> = base.as_object().cloned().unwrap_or_default();
    if let Value::Object(u) = updates {
        for (k, v) in u {
            m.insert(k, v);
        }
    }
    Value::Object(m)
}

/// An empty dict, for readability where Python writes `{}`.
pub fn dict() -> Value {
    json!({})
}

// Subscripts, membership and comparisons that raise as Python does (KeyError, TypeError,
// AttributeError), for code that reads stored values without validating their shape first.

/// `d[key]` with a string key: KeyError when missing, TypeError when `d` is not a dict.
pub fn at<'a>(d: &'a Value, key: &str) -> Result<&'a Value, mw_store::Error> {
    match d {
        Value::Object(m) => m
            .get(key)
            .ok_or_else(|| mw_store::Error::raised("KeyError")),
        _ => Err(mw_store::Error::raised("TypeError")),
    }
}

/// `d.get(key)`: `None` when missing, AttributeError when `d` is not a dict.
pub fn get<'a>(d: &'a Value, key: &str) -> Result<Option<&'a Value>, mw_store::Error> {
    match d {
        Value::Object(m) => Ok(m.get(key)),
        _ => Err(mw_store::Error::raised("AttributeError")),
    }
}

/// `d.get(key, default)` with AttributeError when `d` is not a dict.
pub fn get_default<'a>(
    d: &'a Value,
    key: &str,
    default: &'a Value,
) -> Result<&'a Value, mw_store::Error> {
    Ok(get(d, key)?.unwrap_or(default))
}

/// `hash(x)` succeeds: lists and dicts are unhashable.
pub fn hashable(v: &Value) -> Result<(), mw_store::Error> {
    match v {
        Value::Array(_) | Value::Object(_) => Err(mw_store::Error::raised("TypeError")),
        _ => Ok(()),
    }
}

/// `list(x)` for iteration: list items, dict keys, string characters; TypeError otherwise.
pub fn iterate(v: &Value) -> Result<Vec<Value>, mw_store::Error> {
    match v {
        Value::Array(a) => Ok(a.clone()),
        Value::Object(m) => Ok(m.keys().map(|k| Value::String(k.clone())).collect()),
        Value::String(s) => Ok(s.chars().map(|c| Value::String(c.to_string())).collect()),
        _ => Err(mw_store::Error::raised("TypeError")),
    }
}

/// `item in container`, raising TypeError where Python does (an unhashable key for a dict, a
/// non-string in a string, or a container that is neither).
pub fn within(container: &Value, item: &Value) -> Result<bool, mw_store::Error> {
    match container {
        Value::Object(m) => {
            hashable(item)?;
            Ok(item.as_str().is_some_and(|k| m.contains_key(k)))
        }
        Value::Array(a) => Ok(a.iter().any(|x| eq(x, item))),
        Value::String(s) => match item {
            Value::String(sub) => Ok(s.contains(sub.as_str())),
            _ => Err(mw_store::Error::raised("TypeError")),
        },
        _ => Err(mw_store::Error::raised("TypeError")),
    }
}

/// `a < b` (and friends through `ordering`), raising TypeError for values Python cannot order.
pub fn ordering(a: &Value, b: &Value) -> Result<Ordering, mw_store::Error> {
    cmp(a, b).ok_or_else(|| mw_store::Error::raised("TypeError"))
}

/// `a < b`.
pub fn lt(a: &Value, b: &Value) -> Result<bool, mw_store::Error> {
    Ok(ordering(a, b)? == Ordering::Less)
}

/// `a <= b`.
pub fn le(a: &Value, b: &Value) -> Result<bool, mw_store::Error> {
    Ok(ordering(a, b)? != Ordering::Greater)
}

/// `str.isspace()` for one character: Unicode White_Space plus the separators U+001C..U+001F.
pub fn isspace(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// `s.strip()` with no argument.
pub fn strip(s: &str) -> &str {
    s.trim_matches(isspace)
}

/// The Python `OSError` subclass for an I/O error, by errno, as `Error::raised` expects.
pub fn os_error(e: &std::io::Error) -> mw_store::Error {
    let name = match e.raw_os_error() {
        Some(libc::EEXIST) => "FileExistsError",
        Some(libc::ENOENT) => "FileNotFoundError",
        Some(libc::EACCES | libc::EPERM) => "PermissionError",
        Some(libc::EISDIR) => "IsADirectoryError",
        Some(libc::ENOTDIR) => "NotADirectoryError",
        Some(libc::EAGAIN | libc::EALREADY | libc::EINPROGRESS) => "BlockingIOError",
        Some(libc::EINTR) => "InterruptedError",
        Some(libc::ECHILD) => "ChildProcessError",
        Some(libc::EPIPE | libc::ESHUTDOWN) => "BrokenPipeError",
        Some(libc::ECONNABORTED) => "ConnectionAbortedError",
        Some(libc::ECONNREFUSED) => "ConnectionRefusedError",
        Some(libc::ECONNRESET) => "ConnectionResetError",
        Some(libc::ESRCH) => "ProcessLookupError",
        Some(libc::ETIMEDOUT) => "TimeoutError",
        _ => "OSError",
    };
    mw_store::Error::raised(name)
}

/// A path built from a Python string: os functions raise ValueError for an embedded NUL.
pub fn path_arg(s: &str) -> Result<&std::path::Path, mw_store::Error> {
    if s.contains('\0') {
        return Err(mw_store::Error::raised("ValueError"));
    }
    Ok(std::path::Path::new(s))
}

/// A value bound as an sqlite3 parameter: str, int, float, bool and None bind; integers beyond
/// 64 bits overflow and containers are refused, as Python's sqlite3 does.
pub fn sql_param(v: &Value) -> Result<rusqlite::types::Value, mw_store::Error> {
    use rusqlite::types::Value as Sql;
    Ok(match v {
        Value::Null => Sql::Null,
        Value::Bool(b) => Sql::Integer(i64::from(*b)),
        Value::Number(n) => match (n.as_i64(), n.as_u64()) {
            (Some(i), _) => Sql::Integer(i),
            (None, Some(_)) => return Err(mw_store::Error::raised("OverflowError")),
            _ => Sql::Real(n.as_f64().unwrap_or(0.0)),
        },
        Value::String(s) => Sql::Text(s.clone()),
        _ => return Err(mw_store::Error::raised("ProgrammingError")),
    })
}

/// `c.get(kind, id)` for an id of any JSON type: sqlite3 binds it and SQLite compares it with the
/// TEXT column as Python's Context does (so `5` finds the record `"5"`, `None` finds nothing).
pub fn context_get(
    c: &mw_store::Store,
    kind: &str,
    id: &Value,
) -> Result<Option<Value>, mw_store::Error> {
    if let Value::String(s) = id {
        return c.get(kind, s);
    }
    let key = sql_param(id)?;
    let row: Option<String> = match c.db().query_row(
        "select data from records where kind=? and id=?",
        rusqlite::params![kind, key],
        |r| r.get(0),
    ) {
        Ok(s) => Some(s),
        Err(rusqlite::Error::QueryReturnedNoRows) => None,
        Err(e) => return Err(sql_error(e)),
    };
    row.map(|s| mw_store::stored(&s)).transpose()
}

/// A failed sqlite3 call, as the Python exception the engine would raise.
pub fn sql_error(e: rusqlite::Error) -> mw_store::Error {
    match e {
        rusqlite::Error::SqliteFailure(f, _)
            if f.code == rusqlite::ErrorCode::ConstraintViolation =>
        {
            mw_store::Error::raised("IntegrityError")
        }
        _ => mw_store::Error::raised("OperationalError"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn python_rendering() {
        assert_eq!(str(&json!(1.0)), "1.0");
        assert_eq!(str(&json!(null)), "None");
        assert_eq!(
            repr(&json!({"a": [1, "x'", true]})),
            r#"{'a': [1, "x'", True]}"#
        );
        let v = json!({"b": 1, "a": [1.5, "é"]});
        assert_eq!(
            dumps(&v, &Dumps::default()),
            r#"{"b": 1, "a": [1.5, "\u00e9"]}"#
        );
        let o = Dumps {
            indent: Some(2),
            sort_keys: true,
            ..Dumps::default()
        };
        assert_eq!(
            dumps(&v, &o),
            "{\n  \"a\": [\n    1.5,\n    \"\\u00e9\"\n  ],\n  \"b\": 1\n}"
        );
    }

    #[test]
    fn python_arithmetic() {
        assert_eq!(round(0.125, 2), 0.12);
        assert_eq!(round(2.675, 2), 2.67);
        assert_eq!(round_int(2.5), 2);
        assert_eq!(round_int(3.5), 4);
        assert_eq!(floordiv(-7, 2), -4);
        assert_eq!(modulo(-7, 2), 1);
        assert_eq!(slice("héllo", Some(-3), None), "llo");
        assert!(eq(&json!(1), &json!(1.0)));
        assert_eq!(
            cmp(&json!([1, "b"]), &json!([1, "a"])),
            Some(Ordering::Greater)
        );
    }
}
