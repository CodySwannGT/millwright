//! Python semantics the engine relies on, for faithful translation of `engine/*.py`.
//!
//! Values are `serde_json::Value` with insertion-ordered maps (as Python dicts). Use these helpers
//! instead of re-deriving Python behavior in each module: truthiness, ordering, `str()`,
//! `json.dumps`, `round`, floor division and character slicing differ from Rust's defaults.

pub mod fnmatch;
pub mod json;
pub mod text;
pub mod value;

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

/// `x // y` for floats, as CPython's `float_floor_div` (`y` nonzero).
pub fn float_floordiv(x: f64, y: f64) -> f64 {
    let m = x % y;
    let mut div = (x - m) / y;
    if m != 0.0 && ((y < 0.0) != (m < 0.0)) {
        div -= 1.0;
    }
    if div != 0.0 {
        let floor = div.floor();
        if div - floor > 0.5 {
            floor + 1.0
        } else {
            floor
        }
    } else {
        0.0f64.copysign(x / y)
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

// ---- Arithmetic on JSON numbers, as Python's int and float (`+`, `-`, `*`, `/`, `abs`, `sum`,
// `statistics.mean`, `statistics.median`, `min`, `max`). Bools count as ints. An integer result
// beyond 64 bits or a non-finite float cannot be held in a JSON value: those return FALLBACK.

/// A Python number: `int` (bools included) or `float`.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Num {
    Int(i64),
    Float(f64),
}

fn too_wide() -> mw_store::Error {
    mw_store::Error::new(mw_store::FALLBACK, "number outside Rust's exact range")
}

impl Num {
    /// A JSON number or bool; TypeError for anything else, FALLBACK above i64.
    pub fn of(v: &Value) -> Result<Num, mw_store::Error> {
        match v {
            Value::Bool(b) => Ok(Num::Int(i64::from(*b))),
            Value::Number(n) => {
                if let Some(i) = n.as_i64() {
                    Ok(Num::Int(i))
                } else if n.is_u64() {
                    Err(too_wide())
                } else {
                    Ok(Num::Float(n.as_f64().unwrap_or(f64::NAN)))
                }
            }
            _ => Err(mw_store::Error::raised("TypeError")),
        }
    }

    pub fn value(self) -> Result<Value, mw_store::Error> {
        match self {
            Num::Int(i) => Ok(json!(i)),
            Num::Float(f) => Number::from_f64(f).map(Value::Number).ok_or_else(too_wide),
        }
    }

    /// `float(x)`.
    pub fn float(self) -> f64 {
        match self {
            Num::Int(i) => i as f64,
            Num::Float(f) => f,
        }
    }
}

fn binary(
    a: &Value,
    b: &Value,
    int: fn(i64, i64) -> Option<i64>,
    float: fn(f64, f64) -> f64,
) -> Result<Value, mw_store::Error> {
    match (Num::of(a)?, Num::of(b)?) {
        (Num::Int(x), Num::Int(y)) => int(x, y).map(|i| json!(i)).ok_or_else(too_wide),
        (x, y) => Num::Float(float(x.float(), y.float())).value(),
    }
}

/// `a + b`.
pub fn add(a: &Value, b: &Value) -> Result<Value, mw_store::Error> {
    binary(a, b, i64::checked_add, |x, y| x + y)
}

/// `a - b`.
pub fn sub(a: &Value, b: &Value) -> Result<Value, mw_store::Error> {
    binary(a, b, i64::checked_sub, |x, y| x - y)
}

/// `a * b`.
pub fn mul(a: &Value, b: &Value) -> Result<Value, mw_store::Error> {
    binary(a, b, i64::checked_mul, |x, y| x * y)
}

/// `a / b`: always a float, correctly rounded for two ints as Python's true division.
pub fn truediv(a: &Value, b: &Value) -> Result<Value, mw_store::Error> {
    let (x, y) = (Num::of(a)?, Num::of(b)?);
    if y.float() == 0.0 {
        return Err(mw_store::Error::raised("ZeroDivisionError"));
    }
    match (x, y) {
        (Num::Int(p), Num::Int(q))
            if p.unsigned_abs() <= 1 << 53 && q.unsigned_abs() <= 1 << 53 =>
        {
            Num::Float(p as f64 / q as f64).value()
        }
        (Num::Int(p), Num::Int(q)) => {
            let mut total = Exact::default();
            total.add_int(p);
            if q < 0 {
                total.neg = !total.neg;
            }
            Num::Float(total.divide(q.unsigned_abs())?).value()
        }
        _ => Num::Float(x.float() / y.float()).value(),
    }
}

/// `abs(x)`.
pub fn abs(v: &Value) -> Result<Value, mw_store::Error> {
    match Num::of(v)? {
        Num::Int(i) => i.checked_abs().map(|i| json!(i)).ok_or_else(too_wide),
        Num::Float(f) => Num::Float(f.abs()).value(),
    }
}

/// Builtin `sum(items)` with start 0, as CPython 3.12+: exact ints first; from the first float on,
/// Neumaier-compensated addition of every item, the compensation added
/// at the end when nonzero and finite. Ints outside 64 bits fall back to Python.
pub fn sum<'a>(items: impl IntoIterator<Item = &'a Value>) -> Result<Value, mw_store::Error> {
    let mut items = items.into_iter();
    let mut int: i64 = 0;
    let mut hi = loop {
        let Some(v) = items.next() else {
            return Ok(json!(int));
        };
        match Num::of(v)? {
            Num::Int(i) => int = int.checked_add(i).ok_or_else(too_wide)?,
            Num::Float(f) => break int as f64 + f,
        }
    };
    let mut lo = 0.0;
    for v in items {
        // CPython 3.14 takes the Neumaier step for ints (and bools) too, not only floats.
        let x = Num::of(v)?.float();
        let t = hi + x;
        if hi.abs() >= x.abs() {
            lo += (hi - t) + x;
        } else {
            lo += (x - t) + hi;
        }
        hi = t;
    }
    if lo != 0.0 && lo.is_finite() {
        hi += lo;
    }
    Num::Float(hi).value()
}

/// `statistics.mean(items)`: the exact mean, an int when every item is an int (or bool) and the
/// mean is integral, otherwise the correctly rounded float.
pub fn mean<'a>(items: impl IntoIterator<Item = &'a Value>) -> Result<Value, mw_store::Error> {
    let mut total = Exact::default();
    let (mut n, mut ints, mut int_sum) = (0u64, true, 0i128);
    for v in items {
        n += 1;
        match Num::of(v)? {
            Num::Int(i) => {
                total.add_int(i);
                int_sum += i128::from(i);
            }
            Num::Float(f) => {
                if !f.is_finite() {
                    return Err(too_wide());
                }
                ints = false;
                total.add_float(f);
            }
        }
    }
    if n == 0 {
        return Err(mw_store::Error::raised("StatisticsError"));
    }
    if ints && int_sum % i128::from(n) == 0 {
        let mean = i64::try_from(int_sum / i128::from(n)).map_err(|_| too_wide())?;
        return Ok(json!(mean));
    }
    Num::Float(total.divide(n)?).value()
}

/// `statistics.median(items)`: the middle item as it is, or `(a + b) / 2` of the middle two.
pub fn median(items: &[Value]) -> Result<Value, mw_store::Error> {
    let mut data = items.to_vec();
    for v in &data {
        Num::of(v)?;
    }
    sort_by_key(&mut data, Value::clone);
    let n = data.len();
    if n == 0 {
        return Err(mw_store::Error::raised("StatisticsError"));
    }
    if n % 2 == 1 {
        return Ok(data[n / 2].clone());
    }
    truediv(&add(&data[n / 2 - 1], &data[n / 2])?, &json!(2))
}

/// `min(items)` (`max` with `largest`): the first extreme item; ValueError when empty, TypeError
/// when Python could not compare two items.
pub fn extreme<'a>(
    items: impl IntoIterator<Item = &'a Value>,
    largest: bool,
) -> Result<&'a Value, mw_store::Error> {
    let mut best: Option<&Value> = None;
    for v in items {
        best = Some(match best {
            None => v,
            Some(b) => {
                let order = cmp(v, b).ok_or_else(|| mw_store::Error::raised("TypeError"))?;
                let better = if largest {
                    order == Ordering::Greater
                } else {
                    order == Ordering::Less
                };
                if better { v } else { b }
            }
        });
    }
    best.ok_or_else(|| mw_store::Error::raised("ValueError"))
}

/// An exact signed rational in units of 2^-1074, enough for any int or finite float.
#[derive(Debug, Default, Clone)]
struct Exact {
    neg: bool,
    /// Little-endian 64-bit limbs of the magnitude.
    mag: Vec<u64>,
}

const UNIT: u32 = 1074;

impl Exact {
    fn shifted(value: u64, bits: u32) -> Vec<u64> {
        let (words, rem) = ((bits / 64) as usize, bits % 64);
        let mut out = vec![0u64; words];
        out.push(value << rem);
        if rem > 0 {
            out.push(value >> (64 - rem));
        }
        trim(&mut out);
        out
    }

    fn add_int(&mut self, i: i64) {
        self.add_signed(i < 0, Self::shifted(i.unsigned_abs(), UNIT));
    }

    fn add_float(&mut self, f: f64) {
        let bits = f.to_bits();
        let (exp, frac) = (((bits >> 52) & 0x7ff) as u32, bits & ((1 << 52) - 1));
        let mag = if exp == 0 {
            Self::shifted(frac, 0)
        } else {
            Self::shifted(frac | (1 << 52), exp - 1)
        };
        self.add_signed(f.is_sign_negative(), mag);
    }

    fn add_signed(&mut self, neg: bool, mag: Vec<u64>) {
        if neg == self.neg {
            self.mag = add_mag(&self.mag, &mag);
        } else if cmp_mag(&self.mag, &mag) != Ordering::Less {
            self.mag = sub_mag(&self.mag, &mag);
        } else {
            self.mag = sub_mag(&mag, &self.mag);
            self.neg = neg;
        }
        if self.mag.is_empty() {
            self.neg = false;
        }
    }

    /// The correctly rounded float of this value divided by `n` (n > 0), ties to even.
    fn divide(&self, n: u64) -> Result<f64, mw_store::Error> {
        if self.mag.is_empty() {
            return Ok(0.0);
        }
        // Enough quotient bits for 53 significant bits, a rounding bit and slack.
        let want = 64 - n.leading_zeros() + 57;
        let have = bit_len(&self.mag);
        let extra = want.saturating_sub(have) + 2;
        let scaled = shl(&self.mag, extra);
        let (q, r) = div_small(&scaled, n);
        let exponent = -(UNIT as i64) - i64::from(extra);
        let len = i64::from(bit_len(&q));
        let mut lsb = (exponent + len - 53).max(-(UNIT as i64));
        let shift = (lsb - exponent) as u32;
        let mut kept = bits_from(&q, shift, 54);
        let half = bit(&q, shift - 1);
        let rest = r != 0 || any_below(&q, shift - 1);
        if half && (rest || kept & 1 == 1) {
            kept += 1;
        }
        if kept == 1 << 53 {
            kept = 1 << 52;
            lsb += 1;
        }
        let bits = if kept < 1 << 52 {
            kept
        } else {
            let biased = lsb + 1075;
            if biased >= 2047 {
                return Err(mw_store::Error::raised("OverflowError"));
            }
            ((biased as u64) << 52) | (kept - (1 << 52))
        };
        let f = f64::from_bits(bits);
        Ok(if self.neg { -f } else { f })
    }
}

fn trim(v: &mut Vec<u64>) {
    while v.last() == Some(&0) {
        v.pop();
    }
}

fn add_mag(a: &[u64], b: &[u64]) -> Vec<u64> {
    let mut out = Vec::with_capacity(a.len().max(b.len()) + 1);
    let mut carry = 0u128;
    for i in 0..a.len().max(b.len()) {
        let s = u128::from(*a.get(i).unwrap_or(&0)) + u128::from(*b.get(i).unwrap_or(&0)) + carry;
        out.push(s as u64);
        carry = s >> 64;
    }
    out.push(carry as u64);
    trim(&mut out);
    out
}

/// `a - b` for `a >= b`.
fn sub_mag(a: &[u64], b: &[u64]) -> Vec<u64> {
    let mut out = Vec::with_capacity(a.len());
    let mut borrow = 0u64;
    for (i, &x) in a.iter().enumerate() {
        let (d, o1) = x.overflowing_sub(*b.get(i).unwrap_or(&0));
        let (d, o2) = d.overflowing_sub(borrow);
        out.push(d);
        borrow = u64::from(o1 || o2);
    }
    trim(&mut out);
    out
}

fn cmp_mag(a: &[u64], b: &[u64]) -> Ordering {
    a.len()
        .cmp(&b.len())
        .then_with(|| a.iter().rev().cmp(b.iter().rev()))
}

fn bit_len(a: &[u64]) -> u32 {
    a.last().map_or(0, |top| {
        (a.len() as u32 - 1) * 64 + 64 - top.leading_zeros()
    })
}

fn shl(a: &[u64], bits: u32) -> Vec<u64> {
    let (words, rem) = ((bits / 64) as usize, bits % 64);
    let mut out = vec![0u64; words];
    let mut carry = 0u64;
    for &x in a {
        out.push((x << rem) | carry);
        carry = if rem == 0 { 0 } else { x >> (64 - rem) };
    }
    out.push(carry);
    trim(&mut out);
    out
}

fn div_small(a: &[u64], n: u64) -> (Vec<u64>, u64) {
    let mut q = vec![0u64; a.len()];
    let mut r = 0u128;
    for i in (0..a.len()).rev() {
        let cur = (r << 64) | u128::from(a[i]);
        q[i] = (cur / u128::from(n)) as u64;
        r = cur % u128::from(n);
    }
    trim(&mut q);
    (q, r as u64)
}

fn bit(a: &[u64], i: u32) -> bool {
    a.get((i / 64) as usize)
        .is_some_and(|w| (w >> (i % 64)) & 1 == 1)
}

fn any_below(a: &[u64], i: u32) -> bool {
    (0..i).any(|j| bit(a, j))
}

/// `count` bits of `a` starting at bit `from`.
fn bits_from(a: &[u64], from: u32, count: u32) -> u64 {
    (0..count).fold(0u64, |acc, j| acc | (u64::from(bit(a, from + j)) << j))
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
pub fn get_opt<'a>(d: &'a Value, key: &str) -> Result<Option<&'a Value>, mw_store::Error> {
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
    Ok(get_opt(d, key)?.unwrap_or(default))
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
        assert_eq!(split(" a\u{1c}b\u{3000}c "), ["a", "b", "c"]);
        assert_eq!(splitlines("a\r\nb\rc\u{1d}d\n"), ["a", "b", "c", "d"]);
        assert_eq!(splitlines("a\n\nb"), ["a", "", "b"]);
        assert!(splitlines("").is_empty());
        assert_eq!(strip("\u{1f} x \n"), "x");
        assert!(eq(&json!(1), &json!(1.0)));
        // Recorded from CPython 3.14: compensated float sums after exact integers.
        assert_eq!(sum(&vec![json!(0.1); 10]).ok(), Some(json!(1.0)));
        assert_eq!(
            sum(&[json!(1), json!(0.1), json!(0.2), json!(3), json!(0.3)]).ok(),
            Some(json!(4.6))
        );
        assert_eq!(
            sum(&[json!(1e100), json!(1.0), json!(-1e100)]).ok(),
            Some(json!(1.0))
        );
        assert_eq!(sum(&[json!(true), json!(2)]).ok(), Some(json!(3)));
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

#[cfg(test)]
mod arithmetic_vectors {
    //! `sum`, `statistics.mean`, `statistics.median` and `/` recorded from Python 3.14.
    use super::*;

    fn outcome(r: Result<Value, mw_store::Error>) -> Value {
        match r {
            Ok(v) => json!({"ok": v}),
            Err(e) if e.code == mw_store::FALLBACK => json!({"nonfinite": true}),
            Err(e) => json!({"raised": e.exception.unwrap_or(e.code)}),
        }
    }

    fn check(name: &str, f: impl Fn(&[Value]) -> Result<Value, mw_store::Error>) {
        let all: Value = serde_json::from_str(VECTORS).unwrap();
        for case in all[name].as_array().unwrap() {
            let items = case[0].as_array().unwrap();
            let got = mw_core::canonical(&outcome(f(items))).unwrap();
            let want = mw_core::canonical(&case[1]).unwrap();
            assert_eq!(got, want, "{name}({})", case[0]);
        }
    }

    #[test]
    fn sum_is_compensated_like_python() {
        check("sum", |items| sum(items));
        assert_eq!(sum(&vec![json!(0.1); 10]).unwrap(), json!(1.0));
        // Python continues with arbitrary-precision ints; Rust hands such a request to Python.
        let wide = sum(&[json!(i64::MAX), json!(1), json!(-1)]).unwrap_err();
        assert_eq!(wide.code, mw_store::FALLBACK);
    }

    #[test]
    fn mean_is_exact_like_statistics() {
        check("mean", |items| mean(items));
        assert_eq!(mean(&[json!(1), json!(2), json!(3)]).unwrap(), json!(2));
    }

    #[test]
    fn median_keeps_the_middle_item() {
        check("median", median);
    }

    #[test]
    fn true_division() {
        let all: Value = serde_json::from_str(VECTORS).unwrap();
        for case in all["truediv"].as_array().unwrap() {
            let got = outcome(truediv(&case[0], &case[1]));
            assert_eq!(
                mw_core::canonical(&got).unwrap(),
                mw_core::canonical(&case[2]).unwrap(),
                "{case}"
            );
        }
        assert_eq!(add(&json!(1), &json!(true)).unwrap(), json!(2));
        assert_eq!(sub(&json!(1), &json!(0.5)).unwrap(), json!(0.5));
        assert_eq!(mul(&json!(3), &json!(2)).unwrap(), json!(6));
        assert_eq!(abs(&json!(-2.5)).unwrap(), json!(2.5));
        assert_eq!(extreme(&[json!(1), json!(1.0)], true).unwrap(), &json!(1));
        assert_eq!(
            extreme(&[json!(2.0), json!(2)], false).unwrap(),
            &json!(2.0)
        );
    }

    const VECTORS: &str = r#"{"sum":[[[0.1,1e+16,1,-1e+16,0.1],{"ok":1.2000000000000002}],[[1e+16,0.1,3,0.1,-1e+16],{"ok":3.2}],[[1e+16,true,-1e+16,0.5],{"ok":1.5}],[[0.1,0.1,0.1,0.1,0.1,0.1,0.1,0.1,0.1,0.1],{"ok":1.0}],[[1e+100,1.0,-1e+100],{"ok":1.0}],[[true,0.5,true],{"ok":2.5}],[[1,2,3],{"ok":6}],[[1,2],{"ok":3}],[[true,false,false],{"ok":1}],[[0.1,0.2,0.3],{"ok":0.6}],[[],{"ok":0}],[[5],{"ok":5}],[[2.5],{"ok":2.5}],[[1,3],{"ok":4}],[[3,1,2],{"ok":6}],[[1,1.0],{"ok":2.0}],[[1.0,1],{"ok":2.0}],[[-0.0],{"ok":0.0}],[[0.0,-0.0],{"ok":0.0}],[[1e+308,1e+308,-1e+308],{"nonfinite":true}],[[5e-324,5e-324,5e-324],{"ok":1.5e-323}],[[4611686018427387904,2305843009213693952,-4611686018427387904],{"ok":2305843009213693952}],[[7,0.1,3],{"ok":10.1}],[[3,1.5,2,1.5],{"ok":8.0}],[[1e-310,3e-310,2.5e-311],{"ok":4.25e-310}],[[9007199254740993,1.0],{"ok":9007199254740992.0}],[[0.1,0.7,0.3,0.9,1.1],{"ok":3.1}],[[875,25.0,81.764,-521],{"ok":460.764}],[[67.292,false,-690,4636242076.660269],{"ok":4636241453.952269}],[[552],{"ok":552}],[[772],{"ok":772}],[[7576256005.109634,-14613022811.765375,-1.1075788789847874e-09,-8.050913805382455e-09,-48.40375],{"ok":-7036766855.059491}],[[-0.15770297486718032,6.821,80.84035,-9.426792583405888e-05,3.425470843250364e-08,-34.7219,1382150069.4864697],{"ok":1382150122.2681224}],[[-4.658301877236746e-10,748,-3.3,-1.7907634530818229e-09],{"ok":744.6999999977434}],[[7.455340492564025e-12],{"ok":7.455340492564025e-12}],[[10.17],{"ok":10.17}],[[-986,228,89.779,-461,-914,-0.032037235328807666,0.7933192828552031,false,false],{"ok":-2042.4597179524735}],[[6.230240688775004e-05,44.1,-1.2510848078433701e-05,10.0,0.00974911862313229,261,-73.34632,-6.74991,2.1772783557996523e-05],{"ok":235.01359068296549}],[[384,-244,-66,231,true,true,-39.919,665],{"ok":932.081}],[[-73.7158],{"ok":-73.7158}],[[-329,-109,-80.5955,true],{"ok":-517.5955}],[[-0.006614315348871301,-563960.5390295646,-55.0,961],{"ok":-563054.5456438799}],[[1.4967057382443994e-05,false,268,true],{"ok":269.0000149670574}],[[-7055840.870210117,-16.046,-154,-991,66.5079],{"ok":-7056935.408310116}],[[8.54754428822677e-06,-65,3259.744010569814,8.772209794921726e-07,0.000715962195227708,-500,850,2.4595557508689136e-08,799349.6720475961],{"ok":802894.4167835774}],[[-0.0006563568189265259],{"ok":-0.0006563568189265259}],[[-17.2499,-744,764,62.0],{"ok":64.7501}],[[817,-6.573954784951121e-05,6.121020783258273e-13,14.179,-445,265],{"ok":651.1789342604528}],[[-339,-9.963827005472416e-12,-9.076302927043104e-12,996,459,28,-69.0,false,-27.8],{"ok":1047.199999999981}],[[-993,-2.3952387578349256e-11,-91.408,56.524,-91.312,285],{"ok":-834.196000000024}],[[false,-96.4,39.0,-5.5111808440305215e-09,0.08729681421155469,1.1815039501960411e-05,414,665],{"ok":1021.6873086237399}],[[46.747,62.32416,-707,-204,-812,31.841,-952,false,-765],{"ok":-3299.08784}],[[1.5815283804211178e-11,571,5.8,533,133,-336,-6.391555990567903e-11,-632],{"ok":274.7999999999519}],[[8.852473407049469e-05,true,true,24],{"ok":26.00008852473407}],[[49.5,13.681,3.418,-179],{"ok":-112.401}],[[-3.29975,-11.38929,-727430429050.9619],{"ok":-727430429065.651}],[[86.957838,90.69,71.0588,1.692966220342236e-05],{"ok":248.7066549296622}],[[646,true,true,-7127797392.246587],{"ok":-7127796744.246587}],[[188,64323.023933763194,476,940,47.0,-54.1,55.0,7.077630200113717e-06],{"ok":65974.92394084082}],[[273,7.171911304706265e-05,-908,true],{"ok":-633.9999282808869}],[[871,-270],{"ok":601}],[[-98.62,true,319,91.067,-348,-438,-115,816],{"ok":227.447}],[[927,0.035685665566353865,-408931945.8171468,88.843952,544,-322939.2517682159,-77.341,-88.1,13.3],{"ok":-409253477.3302773}],[[3.1074262342211246e-10,146,-322],{"ok":-175.99999999968927}],[[-8.46,4.109342555492561e-10,50896.088113978745,-22.0,-215,-721,33],{"ok":49962.62811397915}],[[-0.0029178126342224654,-103535882510.27301,19,-7.757382370295739e-05,36.2964],{"ok":-103535882454.9796}],[[-147,-21.76305],{"ok":-168.76305}],[[-185,8.94397873819055e-09,-59.58],{"ok":-244.579999991056}],[[644,-18.554568,false,26.7284,-40.119295,-94.0],{"ok":518.054537}],[[-5.324080066103856e-08],{"ok":-5.324080066103856e-08}],[[601,-92.5875,8.934610850248076e-10,91.8,622,891,-263,1.191,85.96],{"ok":1937.3635000008935}],[[-73.128666,5.506941218223535e-12,0.004794393031915514,-5.898339311519272e-11,-125950564458.48508,-354],{"ok":-125950564885.60895}],[[69.05063,18],{"ok":87.05063}],[[-15.57777,-95.326,-1.9708433094065867e-08,-92.55,true,19.3,6.0838719023756777e-05,-71.30456588357022],{"ok":-254.45827506455961}],[[-651,0.73052,-775,-11.5,-955,-36.0,-0.8977678084486429,10,977],{"ok":-1441.6672478084488}],[[true,true,18882924395.637524,613],{"ok":18882925010.637524}],[[-2286.040410440027,668,false,true,-82.1231,-938,-96.1851,-890],{"ok":-3623.3486104400267}],[[-598622964324.5842,60.72,-0.0009315763803971886,0.26299905697315107],{"ok":-598622964263.6022}],[[-155,-202],{"ok":-357}],[[85.7,0.7290078659944401,1.0667309700304849e-08,true,596,-3.096714128634712e-08,50.54859,90.0,455],{"ok":1278.9775978456946}],[[416],{"ok":416}],[[60.0,74.45160306718775],{"ok":134.45160306718776}],[[-0.03325768113591894,-601,false,165,true,-5792022609.608325,-688,-7.138155313498185e-13],{"ok":-5792023732.6415825}],[[-55983.67474860926,0.9883],{"ok":-55982.68644860926}],[[-62.4,-91.73638,-951,-7.97191587101567e-05,-48,false],{"ok":-1153.1364597191587}],[[0.07434005096477035,32.214983],{"ok":32.28932305096477}],[[-0.11259104587433355,104],{"ok":103.88740895412566}]],"mean":[[[0.1,0.1,0.1,0.1,0.1,0.1,0.1,0.1,0.1,0.1],{"ok":0.1}],[[1e+100,1.0,-1e+100],{"ok":0.3333333333333333}],[[true,0.5,true],{"ok":0.8333333333333334}],[[1,2,3],{"ok":2}],[[1,2],{"ok":1.5}],[[true,false,false],{"ok":0.3333333333333333}],[[0.1,0.2,0.3],{"ok":0.2}],[[],{"raised":"StatisticsError"}],[[5],{"ok":5}],[[2.5],{"ok":2.5}],[[1,3],{"ok":2}],[[3,1,2],{"ok":2}],[[1,1.0],{"ok":1.0}],[[1.0,1],{"ok":1.0}],[[-0.0],{"ok":0.0}],[[0.0,-0.0],{"ok":0.0}],[[1e+308,1e+308,-1e+308],{"ok":3.333333333333333e+307}],[[5e-324,5e-324,5e-324],{"ok":5e-324}],[[4611686018427387904,2305843009213693952,-4611686018427387904],{"ok":7.686143364045646e+17}],[[7,0.1,3],{"ok":3.3666666666666667}],[[3,1.5,2,1.5],{"ok":2.0}],[[1e-310,3e-310,2.5e-311],{"ok":1.41666666666667e-310}],[[9007199254740993,1.0],{"ok":4503599627370497.0}],[[0.1,0.7,0.3,0.9,1.1],{"ok":0.62}],[[875,25.0,81.764,-521],{"ok":115.191}],[[67.292,false,-690,4636242076.660269],{"ok":1159060363.4880672}],[[552],{"ok":552}],[[772],{"ok":772}],[[7576256005.109634,-14613022811.765375,-1.1075788789847874e-09,-8.050913805382455e-09,-48.40375],{"ok":-1407353371.011898}],[[-0.15770297486718032,6.821,80.84035,-9.426792583405888e-05,3.425470843250364e-08,-34.7219,1382150069.4864697],{"ok":197450017.46687466}],[[-4.658301877236746e-10,748,-3.3,-1.7907634530818229e-09],{"ok":186.17499999943584}],[[7.455340492564025e-12],{"ok":7.455340492564025e-12}],[[10.17],{"ok":10.17}],[[-986,228,89.779,-461,-914,-0.032037235328807666,0.7933192828552031,false,false],{"ok":-226.93996866138596}],[[6.230240688775004e-05,44.1,-1.2510848078433701e-05,10.0,0.00974911862313229,261,-73.34632,-6.74991,2.1772783557996523e-05],{"ok":26.112621186996165}],[[384,-244,-66,231,true,true,-39.919,665],{"ok":116.510125}],[[-73.7158],{"ok":-73.7158}],[[-329,-109,-80.5955,true],{"ok":-129.398875}],[[-0.006614315348871301,-563960.5390295646,-55.0,961],{"ok":-140763.63641096998}],[[1.4967057382443994e-05,false,268,true],{"ok":67.25000374176435}],[[-7055840.870210117,-16.046,-154,-991,66.5079],{"ok":-1411387.0816620234}],[[8.54754428822677e-06,-65,3259.744010569814,8.772209794921726e-07,0.000715962195227708,-500,850,2.4595557508689136e-08,799349.6720475961],{"ok":89210.49075373083}],[[-0.0006563568189265259],{"ok":-0.0006563568189265259}],[[-17.2499,-744,764,62.0],{"ok":16.187525}],[[817,-6.573954784951121e-05,6.121020783258273e-13,14.179,-445,265],{"ok":108.52982237674213}],[[-339,-9.963827005472416e-12,-9.076302927043104e-12,996,459,28,-69.0,false,-27.8],{"ok":116.35555555555344}],[[-993,-2.3952387578349256e-11,-91.408,56.524,-91.312,285],{"ok":-139.03266666667065}],[[false,-96.4,39.0,-5.5111808440305215e-09,0.08729681421155469,1.1815039501960411e-05,414,665],{"ok":127.71091357796749}],[[46.747,62.32416,-707,-204,-812,31.841,-952,false,-765],{"ok":-366.56531555555557}],[[1.5815283804211178e-11,571,5.8,533,133,-336,-6.391555990567903e-11,-632],{"ok":34.34999999999399}],[[8.852473407049469e-05,true,true,24],{"ok":6.500022131183518}],[[49.5,13.681,3.418,-179],{"ok":-28.10025}],[[-3.29975,-11.38929,-727430429050.9619],{"ok":-242476809688.55032}],[[86.957838,90.69,71.0588,1.692966220342236e-05],{"ok":62.17666373241555}],[[646,true,true,-7127797392.246587],{"ok":-1781949186.0616467}],[[188,64323.023933763194,476,940,47.0,-54.1,55.0,7.077630200113717e-06],{"ok":8246.865492605102}],[[273,7.171911304706265e-05,-908,true],{"ok":-158.49998207022173}],[[871,-270],{"ok":300.5}],[[-98.62,true,319,91.067,-348,-438,-115,816],{"ok":28.430875}],[[927,0.035685665566353865,-408931945.8171468,88.843952,544,-322939.2517682159,-77.341,-88.1,13.3],{"ok":-45472608.59225304}],[[3.1074262342211246e-10,146,-322],{"ok":-58.66666666656309}],[[-8.46,4.109342555492561e-10,50896.088113978745,-22.0,-215,-721,33],{"ok":7137.518301997023}],[[-0.0029178126342224654,-103535882510.27301,19,-7.757382370295739e-05,36.2964],{"ok":-20707176490.995922}],[[-147,-21.76305],{"ok":-84.381525}],[[-185,8.94397873819055e-09,-59.58],{"ok":-81.52666666368533}],[[644,-18.554568,false,26.7284,-40.119295,-94.0],{"ok":86.34242283333333}],[[-5.324080066103856e-08],{"ok":-5.324080066103856e-08}],[[601,-92.5875,8.934610850248076e-10,91.8,622,891,-263,1.191,85.96],{"ok":215.2626111112104}],[[-73.128666,5.506941218223535e-12,0.004794393031915514,-5.898339311519272e-11,-125950564458.48508,-354],{"ok":-20991760814.268158}],[[69.05063,18],{"ok":43.525315}],[[-15.57777,-95.326,-1.9708433094065867e-08,-92.55,true,19.3,6.0838719023756777e-05,-71.30456588357022],{"ok":-31.807284383069952}],[[-651,0.73052,-775,-11.5,-955,-36.0,-0.8977678084486429,10,977],{"ok":-160.1852497564943}],[[true,true,18882924395.637524,613],{"ok":4720731252.659381}],[[-2286.040410440027,668,false,true,-82.1231,-938,-96.1851,-890],{"ok":-452.91857630500334}],[[-598622964324.5842,60.72,-0.0009315763803971886,0.26299905697315107],{"ok":-149655741065.90054}],[[-155,-202],{"ok":-178.5}],[[85.7,0.7290078659944401,1.0667309700304849e-08,true,596,-3.096714128634712e-08,50.54859,90.0,455],{"ok":142.10862198285497}],[[416],{"ok":416}],[[60.0,74.45160306718775],{"ok":67.22580153359388}],[[-0.03325768113591894,-601,false,165,true,-5792022609.608325,-688,-7.138155313498185e-13],{"ok":-724002966.5801978}],[[-55983.67474860926,0.9883],{"ok":-27991.34322430463}],[[-62.4,-91.73638,-951,-7.97191587101567e-05,-48,false],{"ok":-192.18940995319312}],[[0.07434005096477035,32.214983],{"ok":16.144661525482384}],[[-0.11259104587433355,104],{"ok":51.94370447706283}]],"median":[[[0.1,0.1,0.1,0.1,0.1,0.1,0.1,0.1,0.1,0.1],{"ok":0.1}],[[1e+100,1.0,-1e+100],{"ok":1.0}],[[true,0.5,true],{"ok":true}],[[1,2,3],{"ok":2}],[[1,2],{"ok":1.5}],[[true,false,false],{"ok":false}],[[0.1,0.2,0.3],{"ok":0.2}],[[],{"raised":"StatisticsError"}],[[5],{"ok":5}],[[2.5],{"ok":2.5}],[[1,3],{"ok":2.0}],[[3,1,2],{"ok":2}],[[1,1.0],{"ok":1.0}],[[1.0,1],{"ok":1.0}],[[-0.0],{"ok":-0.0}],[[0.0,-0.0],{"ok":0.0}],[[1e+308,1e+308,-1e+308],{"ok":1e+308}],[[5e-324,5e-324,5e-324],{"ok":5e-324}],[[4611686018427387904,2305843009213693952,-4611686018427387904],{"ok":2305843009213693952}],[[7,0.1,3],{"ok":3}],[[3,1.5,2,1.5],{"ok":1.75}],[[1e-310,3e-310,2.5e-311],{"ok":1e-310}],[[9007199254740993,1.0],{"ok":4503599627370496.0}],[[0.1,0.7,0.3,0.9,1.1],{"ok":0.7}],[[875,25.0,81.764,-521],{"ok":53.382}],[[67.292,false,-690,4636242076.660269],{"ok":33.646}],[[552],{"ok":552}],[[772],{"ok":772}],[[7576256005.109634,-14613022811.765375,-1.1075788789847874e-09,-8.050913805382455e-09,-48.40375],{"ok":-8.050913805382455e-09}],[[-0.15770297486718032,6.821,80.84035,-9.426792583405888e-05,3.425470843250364e-08,-34.7219,1382150069.4864697],{"ok":3.425470843250364e-08}],[[-4.658301877236746e-10,748,-3.3,-1.7907634530818229e-09],{"ok":-1.1282968204027487e-09}],[[7.455340492564025e-12],{"ok":7.455340492564025e-12}],[[10.17],{"ok":10.17}],[[-986,228,89.779,-461,-914,-0.032037235328807666,0.7933192828552031,false,false],{"ok":false}],[[6.230240688775004e-05,44.1,-1.2510848078433701e-05,10.0,0.00974911862313229,261,-73.34632,-6.74991,2.1772783557996523e-05],{"ok":6.230240688775004e-05}],[[384,-244,-66,231,true,true,-39.919,665],{"ok":1.0}],[[-73.7158],{"ok":-73.7158}],[[-329,-109,-80.5955,true],{"ok":-94.79775000000001}],[[-0.006614315348871301,-563960.5390295646,-55.0,961],{"ok":-27.503307157674435}],[[1.4967057382443994e-05,false,268,true],{"ok":0.5000074835286912}],[[-7055840.870210117,-16.046,-154,-991,66.5079],{"ok":-154}],[[8.54754428822677e-06,-65,3259.744010569814,8.772209794921726e-07,0.000715962195227708,-500,850,2.4595557508689136e-08,799349.6720475961],{"ok":8.54754428822677e-06}],[[-0.0006563568189265259],{"ok":-0.0006563568189265259}],[[-17.2499,-744,764,62.0],{"ok":22.37505}],[[817,-6.573954784951121e-05,6.121020783258273e-13,14.179,-445,265],{"ok":7.089500000000307}],[[-339,-9.963827005472416e-12,-9.076302927043104e-12,996,459,28,-69.0,false,-27.8],{"ok":-9.076302927043104e-12}],[[-993,-2.3952387578349256e-11,-91.408,56.524,-91.312,285],{"ok":-45.65600000001197}],[[false,-96.4,39.0,-5.5111808440305215e-09,0.08729681421155469,1.1815039501960411e-05,414,665],{"ok":0.04365431462552832}],[[46.747,62.32416,-707,-204,-812,31.841,-952,false,-765],{"ok":-204}],[[1.5815283804211178e-11,571,5.8,533,133,-336,-6.391555990567903e-11,-632],{"ok":2.9000000000079074}],[[8.852473407049469e-05,true,true,24],{"ok":1.0}],[[49.5,13.681,3.418,-179],{"ok":8.5495}],[[-3.29975,-11.38929,-727430429050.9619],{"ok":-11.38929}],[[86.957838,90.69,71.0588,1.692966220342236e-05],{"ok":79.008319}],[[646,true,true,-7127797392.246587],{"ok":1.0}],[[188,64323.023933763194,476,940,47.0,-54.1,55.0,7.077630200113717e-06],{"ok":121.5}],[[273,7.171911304706265e-05,-908,true],{"ok":0.5000358595565235}],[[871,-270],{"ok":300.5}],[[-98.62,true,319,91.067,-348,-438,-115,816],{"ok":-48.81}],[[927,0.035685665566353865,-408931945.8171468,88.843952,544,-322939.2517682159,-77.341,-88.1,13.3],{"ok":0.035685665566353865}],[[3.1074262342211246e-10,146,-322],{"ok":3.1074262342211246e-10}],[[-8.46,4.109342555492561e-10,50896.088113978745,-22.0,-215,-721,33],{"ok":-8.46}],[[-0.0029178126342224654,-103535882510.27301,19,-7.757382370295739e-05,36.2964],{"ok":-7.757382370295739e-05}],[[-147,-21.76305],{"ok":-84.381525}],[[-185,8.94397873819055e-09,-59.58],{"ok":-59.58}],[[644,-18.554568,false,26.7284,-40.119295,-94.0],{"ok":-9.277284}],[[-5.324080066103856e-08],{"ok":-5.324080066103856e-08}],[[601,-92.5875,8.934610850248076e-10,91.8,622,891,-263,1.191,85.96],{"ok":85.96}],[[-73.128666,5.506941218223535e-12,0.004794393031915514,-5.898339311519272e-11,-125950564458.48508,-354],{"ok":-36.56433300002949}],[[69.05063,18],{"ok":43.525315}],[[-15.57777,-95.326,-1.9708433094065867e-08,-92.55,true,19.3,6.0838719023756777e-05,-71.30456588357022],{"ok":-7.788885009854216}],[[-651,0.73052,-775,-11.5,-955,-36.0,-0.8977678084486429,10,977],{"ok":-11.5}],[[true,true,18882924395.637524,613],{"ok":307.0}],[[-2286.040410440027,668,false,true,-82.1231,-938,-96.1851,-890],{"ok":-89.1541}],[[-598622964324.5842,60.72,-0.0009315763803971886,0.26299905697315107],{"ok":0.13103374029637693}],[[-155,-202],{"ok":-178.5}],[[85.7,0.7290078659944401,1.0667309700304849e-08,true,596,-3.096714128634712e-08,50.54859,90.0,455],{"ok":50.54859}],[[416],{"ok":416}],[[60.0,74.45160306718775],{"ok":67.22580153359388}],[[-0.03325768113591894,-601,false,165,true,-5792022609.608325,-688,-7.138155313498185e-13],{"ok":-0.01662884056831638}],[[-55983.67474860926,0.9883],{"ok":-27991.34322430463}],[[-62.4,-91.73638,-951,-7.97191587101567e-05,-48,false],{"ok":-55.2}],[[0.07434005096477035,32.214983],{"ok":16.144661525482384}],[[-0.11259104587433355,104],{"ok":51.94370447706283}]],"truediv":[[1,3,{"ok":0.3333333333333333}],[1152921504606846976,3,{"ok":3.843071682022823e+17}],[-7,2,{"ok":-3.5}],[0,-5,{"ok":-0.0}],[1.5,0,{"raised":"ZeroDivisionError"}],[3,0.0,{"raised":"ZeroDivisionError"}],[4611686018427387905,2305843009213693951,{"ok":2.0}],[-4611686018427387904,7,{"ok":-6.588122883467697e+17}],[10,4,{"ok":2.5}],[true,3,{"ok":0.3333333333333333}]]}"#;
}
