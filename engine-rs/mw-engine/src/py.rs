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

/// `str.isspace()` for one character: Unicode White_Space plus the separators U+001C..U+001F.
pub fn isspace(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// `s.split()` with no separator: runs of Python whitespace, no empty parts.
pub fn split(s: &str) -> Vec<&str> {
    s.split(isspace).filter(|p| !p.is_empty()).collect()
}

/// `s.strip()` with no argument.
pub fn strip(s: &str) -> &str {
    s.trim_matches(isspace)
}

/// `s.splitlines()`: Python's line boundaries, without the final empty line.
pub fn splitlines(s: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let mut start = 0;
    let mut chars = s.char_indices().peekable();
    while let Some((i, c)) = chars.next() {
        if matches!(
            c,
            '\n' | '\r'
                | '\u{b}'
                | '\u{c}'
                | '\u{1c}'
                | '\u{1d}'
                | '\u{1e}'
                | '\u{85}'
                | '\u{2028}'
                | '\u{2029}'
        ) {
            lines.push(&s[start..i]);
            start = i + c.len_utf8();
            if c == '\r' && chars.peek().is_some_and(|&(_, d)| d == '\n') {
                chars.next();
                start += 1;
            }
        }
    }
    if start < s.len() {
        lines.push(&s[start..]);
    }
    lines
}

/// `sum(values)` for numbers, as CPython 3.12+ computes it: exact integers until the first float,
/// then Neumaier-compensated float addition (integers after that add uncompensated). `None` for a
/// non-number or an integer outside 64 bits, where Python would raise or keep a big integer.
pub fn sum(values: &[Value]) -> Option<Value> {
    let mut items = values.iter();
    let mut total: i64 = 0;
    let mut first = None;
    for v in items.by_ref() {
        match v {
            Value::Bool(b) => total = total.checked_add(i64::from(*b))?,
            Value::Number(n) if n.is_i64() => total = total.checked_add(n.as_i64()?)?,
            Value::Number(n) if n.is_f64() => {
                first = n.as_f64();
                break;
            }
            _ => return None,
        }
    }
    let Some(x) = first else {
        return Some(json!(total));
    };
    let (mut f, mut c) = (total as f64 + x, 0.0f64);
    for v in items {
        match v {
            Value::Number(n) if n.is_f64() => {
                let x = n.as_f64()?;
                let t = f + x;
                c += if f.abs() >= x.abs() {
                    (f - t) + x
                } else {
                    (x - t) + f
                };
                f = t;
            }
            Value::Number(n) if n.is_i64() => f += n.as_i64()? as f64,
            Value::Bool(b) => f += f64::from(u8::from(*b)),
            _ => return None,
        }
    }
    if c != 0.0 && c.is_finite() {
        f += c;
    }
    Some(json!(f))
}

/// `d[key]`: KeyError for a missing key, TypeError when `d` is not a dict.
pub fn item<'a>(d: &'a Value, key: &str) -> Result<&'a Value, mw_store::Error> {
    match d {
        Value::Object(m) => m
            .get(key)
            .ok_or_else(|| mw_store::Error::raised("KeyError")),
        _ => Err(mw_store::Error::raised("TypeError")),
    }
}

/// `d.get(key, default)`: AttributeError when `d` is not a dict.
pub fn get<'a>(d: &'a Value, key: &str, default: &'a Value) -> Result<&'a Value, mw_store::Error> {
    match d {
        Value::Object(m) => Ok(m.get(key).unwrap_or(default)),
        _ => Err(mw_store::Error::raised("AttributeError")),
    }
}

/// `isinstance(e, cls)` for a Python built-in exception carried by `Error::raised`, with the
/// standard hierarchy for the classes the engine catches.
pub fn raised(e: &mw_store::Error, cls: &str) -> bool {
    let Some(name) = e.exception.as_deref() else {
        return false;
    };
    let parent = |n: &str| -> Option<&'static str> {
        Some(match n {
            "UnicodeDecodeError" | "UnicodeEncodeError" => "UnicodeError",
            "UnicodeError" | "JSONDecodeError" | "TOMLDecodeError" => "ValueError",
            "FileNotFoundError" | "FileExistsError" | "PermissionError" | "IsADirectoryError"
            | "NotADirectoryError" | "TimeoutError" | "ConnectionError" | "ChildProcessError"
            | "InterruptedError" | "ProcessLookupError" | "BlockingIOError" => "OSError",
            "BrokenPipeError"
            | "ConnectionRefusedError"
            | "ConnectionResetError"
            | "ConnectionAbortedError" => "ConnectionError",
            "KeyError" | "IndexError" => "LookupError",
            "ZeroDivisionError" | "OverflowError" => "ArithmeticError",
            "CalledProcessError" | "TimeoutExpired" => "SubprocessError",
            // `binascii.Error`, which `base64.b64decode` raises.
            "Error" => "ValueError",
            _ => return None,
        })
    };
    let mut at = Some(name);
    while let Some(n) = at {
        if n == cls {
            return true;
        }
        at = parent(n);
    }
    false
}

/// `b.decode()` (strict UTF-8): UnicodeDecodeError with Python's message on failure.
pub fn decode(b: &[u8]) -> Result<&str, mw_store::Error> {
    std::str::from_utf8(b).map_err(|e| {
        let start = e.valid_up_to();
        let (span, reason) = match e.error_len() {
            None => (b.len() - start, "unexpected end of data"),
            Some(n) if matches!(b[start], 0x80..=0xc1 | 0xf5..=0xff) => (n, "invalid start byte"),
            Some(n) => (n, "invalid continuation byte"),
        };
        let at = if span == 1 {
            format!("byte 0x{:02x} in position {start}", b[start])
        } else {
            format!("bytes in position {start}-{}", start + span - 1)
        };
        let mut err = mw_store::Error::raised("UnicodeDecodeError");
        err.message = format!("'utf-8' codec can't decode {at}: {reason}");
        err
    })
}

/// `except core.Error`: an engine error, not a Python built-in exception or a fallback to Python.
pub fn is_error(e: &mw_store::Error) -> bool {
    e.exception.is_none() && e.code != mw_store::FALLBACK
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
        assert_eq!(split(" a\u{1c}b\u{3000}c "), ["a", "b", "c"]);
        assert_eq!(splitlines("a\r\nb\rc\u{1d}d\n"), ["a", "b", "c", "d"]);
        assert_eq!(splitlines("a\n\nb"), ["a", "", "b"]);
        assert!(splitlines("").is_empty());
        assert_eq!(strip("\u{1f} x \n"), "x");
        assert!(eq(&json!(1), &json!(1.0)));
        // Recorded from CPython 3.14: compensated float sums after exact integers.
        assert_eq!(sum(&vec![json!(0.1); 10]), Some(json!(1.0)));
        assert_eq!(
            sum(&[json!(1), json!(0.1), json!(0.2), json!(3), json!(0.3)]),
            Some(json!(4.6))
        );
        assert_eq!(
            sum(&[json!(1e100), json!(1.0), json!(-1e100)]),
            Some(json!(1.0))
        );
        assert_eq!(sum(&[json!(true), json!(2)]), Some(json!(3)));
        // Messages recorded from CPython 3.14.
        for (bytes, message) in [
            (&b"\xff"[..], "byte 0xff in position 0: invalid start byte"),
            (
                b"ab\xe2\x82A",
                "bytes in position 2-3: invalid continuation byte",
            ),
            (
                b"ab\xe2\x82",
                "bytes in position 2-3: unexpected end of data",
            ),
            (b"\xe2", "byte 0xe2 in position 0: unexpected end of data"),
            (
                b"\xed\xa0\x80",
                "byte 0xed in position 0: invalid continuation byte",
            ),
            (b"\xc0\xaf", "byte 0xc0 in position 0: invalid start byte"),
            (
                b"\xf0\x9f\x98",
                "bytes in position 0-2: unexpected end of data",
            ),
        ] {
            let e = decode(bytes).unwrap_err();
            assert_eq!(e.message, format!("'utf-8' codec can't decode {message}"));
        }
        assert_eq!(
            String::from_utf8_lossy(b"a\xe2(\xa1\xf0\x80\x80\x80"),
            "a\u{fffd}(\u{fffd}\u{fffd}\u{fffd}\u{fffd}\u{fffd}"
        );
        assert_eq!(
            cmp(&json!([1, "b"]), &json!([1, "a"])),
            Some(Ordering::Greater)
        );
    }
}
