//! Python's `json.loads` on `str`, as a value tree that keeps what `serde_json` cannot: exact
//! integers and decimals of any size (`parse_float=Decimal`), lone surrogate escapes, and
//! duplicate keys. Iterative, so deep nesting cannot exhaust the stack.

use super::text;

/// Python's default limit on digits in `int(str)` (`sys.get_int_max_str_digits()`).
const INT_MAX_STR_DIGITS: usize = 4300;
/// libmpdec's largest adjusted exponent and smallest exponent (`MPD_MAX_EMAX`, `MPD_MIN_ETINY`).
const MAX_EMAX: i128 = 999_999_999_999_999_999;
const MIN_ETINY: i128 = -1_999_999_999_999_999_997;

/// An exact number: `(-1)^neg × digits × 10^exp`, normalized (no trailing zeros, zero unsigned).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Num {
    pub neg: bool,
    pub digits: String,
    pub exp: i128,
}

impl Num {
    fn new(neg: bool, digits: &str, exp: i128) -> Num {
        let digits = digits.trim_start_matches('0');
        if digits.is_empty() {
            return Num {
                neg: false,
                digits: "0".into(),
                exp: 0,
            };
        }
        let trimmed = digits.trim_end_matches('0');
        Num {
            neg,
            digits: trimmed.into(),
            exp: exp + (digits.len() - trimmed.len()) as i128,
        }
    }

    /// The value as an `i64`, when it is a whole number in range.
    pub fn as_i64(&self) -> Option<i64> {
        if self.exp < 0 || self.exp > 18 {
            return None;
        }
        let text = format!("{}{}", self.digits, "0".repeat(self.exp as usize));
        let v: i64 = text.parse().ok()?;
        Some(if self.neg { -v } else { v })
    }
}

/// A Python string from JSON, as WTF-8: lone surrogates (`"\ud800"`) are kept, so equality is
/// exact. Valid UTF-8 whenever there is no lone surrogate.
pub type PyStr = Vec<u8>;

/// A decoded JSON value with Python's types.
#[derive(Debug, Clone, PartialEq)]
pub enum J {
    Null,
    Bool(bool),
    Int(Num),
    /// A float literal: `Decimal` with `parse_float=Decimal`; `Infinity` and `NaN` as their names.
    Float(Num),
    Const(&'static str),
    Str(PyStr),
    List(Vec<J>),
    /// Pairs in document order; a repeated key appears twice (Python's dict keeps the last value).
    Dict(Vec<(PyStr, J)>),
}

impl Drop for J {
    /// Iterative, so a value nested hundreds of thousands deep cannot exhaust the stack.
    fn drop(&mut self) {
        let mut stack: Vec<J> = Vec::new();
        let take = |j: &mut J, stack: &mut Vec<J>| match j {
            J::List(items) => stack.append(items),
            J::Dict(pairs) => stack.extend(pairs.drain(..).map(|(_, v)| v)),
            _ => {}
        };
        take(self, &mut stack);
        while let Some(mut j) = stack.pop() {
            take(&mut j, &mut stack);
        }
    }
}

impl J {
    /// `d[key]` with Python's dict semantics (the last of repeated keys).
    pub fn get(&self, key: &str) -> Option<&J> {
        match self {
            J::Dict(pairs) => pairs
                .iter()
                .rev()
                .find(|(k, _)| k == key.as_bytes())
                .map(|(_, v)| v),
            _ => None,
        }
    }

    /// The string, when it is valid UTF-8 (no lone surrogate).
    pub fn as_str(&self) -> Option<&str> {
        match self {
            J::Str(s) => std::str::from_utf8(s).ok(),
            _ => None,
        }
    }

    /// Python `==` between two decoded values (numbers by value; `True == 1`).
    pub fn py_eq(&self, other: &J) -> bool {
        fn num(j: &J) -> Option<Num> {
            match j {
                J::Bool(b) => Some(Num::new(false, if *b { "1" } else { "0" }, 0)),
                J::Int(n) | J::Float(n) => Some(n.clone()),
                _ => None,
            }
        }
        match (self, other) {
            (J::Const(a), J::Const(b)) => a == b && *a != "NaN",
            (J::List(a), J::List(b)) => {
                a.len() == b.len() && a.iter().zip(b).all(|(x, y)| x.py_eq(y))
            }
            (J::Dict(_), J::Dict(_)) => {
                let (a, b) = (self.dict_view(), other.dict_view());
                a.len() == b.len()
                    && a.iter()
                        .all(|(k, v)| b.iter().any(|(k2, v2)| k == k2 && v.py_eq(v2)))
            }
            (J::Str(a), J::Str(b)) => a == b,
            (J::Null, J::Null) => true,
            _ => match (num(self), num(other)) {
                (Some(a), Some(b)) => a == b,
                _ => false,
            },
        }
    }

    /// The dict as Python sees it: one entry per key, first position, last value.
    fn dict_view(&self) -> Vec<(&PyStr, &J)> {
        let mut out: Vec<(&PyStr, &J)> = Vec::new();
        if let J::Dict(pairs) = self {
            for (k, v) in pairs {
                match out.iter_mut().find(|(k2, _)| *k2 == k) {
                    Some(slot) => slot.1 = v,
                    None => out.push((k, v)),
                }
            }
        }
        out
    }
}

/// `json.loads` options.
#[derive(Debug, Clone, Copy, Default)]
pub struct Options {
    /// `parse_float=Decimal`: a float literal must be an exact `Decimal` (libmpdec's limits).
    pub decimal: bool,
    /// `parse_constant=_reject`: `NaN`, `Infinity` and `-Infinity` are errors.
    pub no_constants: bool,
    /// An `object_pairs_hook` that rejects a repeated key.
    pub unique_keys: bool,
    /// Keep the sign of a float zero (`-0.0`), which Python's `float` keeps and prints. Without
    /// it a zero is unsigned, as Python's `==` sees it.
    pub signed_zero: bool,
}

enum Frame {
    List(Vec<J>),
    Dict(Vec<(PyStr, J)>, PyStr, std::collections::HashSet<PyStr>),
}

/// Python raised `ValueError` (`JSONDecodeError`, `UnicodeDecodeError`, a digit limit, ...).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Invalid;

/// Text `json.loads(bytes)` would parse, for `decode`.
#[derive(Debug, PartialEq, Eq)]
pub struct Decoded {
    /// The text, with each lone surrogate replaced by U+FFFF: a character JSON's grammar treats
    /// the same way (string content inside a string, an error outside one).
    pub text: String,
    /// Whether a lone surrogate was replaced, so a successful parse holds a value Rust cannot.
    pub surrogates: bool,
}

/// The text `json.loads(bytes)` parses: the encoding `json.detect_encoding` picks (a UTF-32,
/// UTF-16 or UTF-8 BOM, else the pattern of NUL bytes, else UTF-8), decoded with `surrogatepass`.
/// `Err` where Python raises `UnicodeDecodeError`.
pub fn decode(b: &[u8]) -> Result<Decoded, Invalid> {
    let starts = |p: &[u8]| b.starts_with(p);
    let (body, size, big) = if starts(b"\x00\x00\xfe\xff") {
        (&b[4..], 4, true)
    } else if starts(b"\xff\xfe\x00\x00") {
        (&b[4..], 4, false)
    } else if starts(b"\xfe\xff") {
        (&b[2..], 2, true)
    } else if starts(b"\xff\xfe") {
        (&b[2..], 2, false)
    } else if let Some(rest) = b.strip_prefix(b"\xef\xbb\xbf") {
        (rest, 1, true)
    } else if b.len() >= 4 && b[0] == 0 {
        (b, if b[1] != 0 { 2 } else { 4 }, true)
    } else if b.len() >= 4 && b[1] == 0 {
        (b, if b[2] != 0 || b[3] != 0 { 2 } else { 4 }, false)
    } else if b.len() == 2 && b[0] == 0 {
        (b, 2, true)
    } else if b.len() == 2 && b[1] == 0 {
        (b, 2, false)
    } else {
        (b, 1, true)
    };
    let mut points: Vec<u32> = Vec::with_capacity(body.len() / size);
    match size {
        1 => {
            // UTF-8, where surrogatepass also accepts encoded surrogates (ED A0..BF 80..BF).
            let mut v = body.to_vec();
            let mut marks = Vec::new();
            for i in 0..v.len().saturating_sub(2) {
                if v[i] == 0xED
                    && (0xA0..=0xBF).contains(&v[i + 1])
                    && (0x80..=0xBF).contains(&v[i + 2])
                {
                    v[i] = 0xEF;
                    v[i + 1] = 0xBF;
                    v[i + 2] = 0xBF;
                    marks.push(i);
                }
            }
            let text = String::from_utf8(v).map_err(|_| Invalid)?;
            return Ok(Decoded {
                text,
                surrogates: !marks.is_empty(),
            });
        }
        _ => {
            if body.len() % size != 0 {
                return Err(Invalid);
            }
            for c in body.chunks(size) {
                let mut v = 0u32;
                for i in 0..size {
                    v = (v << 8) | c[if big { i } else { size - 1 - i }] as u32;
                }
                points.push(v);
            }
        }
    }
    let mut text = String::with_capacity(points.len());
    let mut surrogates = false;
    let mut i = 0;
    while i < points.len() {
        let v = points[i];
        i += 1;
        if size == 2
            && (0xD800..0xDC00).contains(&v)
            && i < points.len()
            && (0xDC00..0xE000).contains(&points[i])
        {
            let c = 0x10000 + ((v - 0xD800) << 10) + (points[i] - 0xDC00);
            i += 1;
            text.extend(char::from_u32(c));
        } else if (0xD800..0xE000).contains(&v) {
            surrogates = true;
            text.push('\u{ffff}');
        } else {
            text.push(char::from_u32(v).ok_or(Invalid)?);
        }
    }
    Ok(Decoded { text, surrogates })
}

/// `json.loads(text, ...)`. `Err` wherever Python raises `ValueError` (including
/// `JSONDecodeError` and the integer digit limit). Python's `RecursionError` on nesting deeper
/// than its C stack allows is not reproduced: the depth depends on the thread's stack (52,056
/// levels on the main thread and 104,718 on a worker thread of Python 3.14.3 on macOS).
pub fn loads(text: &str, o: Options) -> Result<J, Invalid> {
    let s = text.as_bytes();
    let mut i = 0;
    let mut stack: Vec<Frame> = Vec::new();
    let ws = |i: &mut usize| {
        while *i < s.len() && matches!(s[*i], b' ' | b'\t' | b'\n' | b'\r') {
            *i += 1;
        }
    };
    ws(&mut i);
    loop {
        // Parse one value, or open a container.
        let mut value = match s.get(i) {
            Some(b'{') => {
                i += 1;
                ws(&mut i);
                if s.get(i) == Some(&b'}') {
                    i += 1;
                    J::Dict(Vec::new())
                } else {
                    let key = string(s, &mut i)?;
                    ws(&mut i);
                    if s.get(i) != Some(&b':') {
                        return Err(Invalid);
                    }
                    i += 1;
                    ws(&mut i);
                    let mut seen = std::collections::HashSet::new();
                    seen.insert(key.clone());
                    stack.push(Frame::Dict(Vec::new(), key, seen));
                    continue;
                }
            }
            Some(b'[') => {
                i += 1;
                ws(&mut i);
                if s.get(i) == Some(&b']') {
                    i += 1;
                    J::List(Vec::new())
                } else {
                    stack.push(Frame::List(Vec::new()));
                    continue;
                }
            }
            Some(b'"') => J::Str(string(s, &mut i)?),
            _ => scalar(s, &mut i, o)?,
        };
        // Close every container this value completes.
        loop {
            ws(&mut i);
            match stack.last_mut() {
                None => {
                    return if i == s.len() {
                        Ok(value)
                    } else {
                        Err(Invalid)
                    };
                }
                Some(Frame::List(items)) => {
                    items.push(value);
                    match s.get(i) {
                        Some(b',') => {
                            i += 1;
                            ws(&mut i);
                            break;
                        }
                        Some(b']') => {
                            i += 1;
                            let Some(Frame::List(items)) = stack.pop() else {
                                unreachable!()
                            };
                            value = J::List(items);
                        }
                        _ => return Err(Invalid),
                    }
                }
                Some(Frame::Dict(pairs, key, seen)) => {
                    pairs.push((std::mem::take(key), value));
                    match s.get(i) {
                        Some(b',') => {
                            i += 1;
                            ws(&mut i);
                            let next = string(s, &mut i)?;
                            if o.unique_keys && !seen.insert(next.clone()) {
                                return Err(Invalid);
                            }
                            ws(&mut i);
                            if s.get(i) != Some(&b':') {
                                return Err(Invalid);
                            }
                            i += 1;
                            ws(&mut i);
                            *key = next;
                            break;
                        }
                        Some(b'}') => {
                            i += 1;
                            let Some(Frame::Dict(pairs, _, _)) = stack.pop() else {
                                unreachable!()
                            };
                            value = J::Dict(pairs);
                        }
                        _ => return Err(Invalid),
                    }
                }
            }
        }
    }
}

fn scalar(s: &[u8], i: &mut usize, o: Options) -> Result<J, Invalid> {
    let rest = &s[*i..];
    for (word, value) in [
        ("null", J::Null),
        ("true", J::Bool(true)),
        ("false", J::Bool(false)),
        ("NaN", J::Const("NaN")),
        ("Infinity", J::Const("Infinity")),
        ("-Infinity", J::Const("-Infinity")),
    ] {
        if rest.starts_with(word.as_bytes()) {
            if matches!(value, J::Const(_)) && o.no_constants {
                return Err(Invalid);
            }
            *i += word.len();
            return Ok(value);
        }
    }
    // -?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][-+]?[0-9]+)?
    let start = *i;
    let mut j = start;
    let neg = s.get(j) == Some(&b'-');
    if neg {
        j += 1;
    }
    let int_start = j;
    match s.get(j) {
        Some(b'0') => j += 1,
        Some(b'1'..=b'9') => {
            while s.get(j).is_some_and(u8::is_ascii_digit) {
                j += 1;
            }
        }
        _ => return Err(Invalid),
    }
    let int_digits = &s[int_start..j];
    let mut frac: &[u8] = b"";
    if s.get(j) == Some(&b'.') && s.get(j + 1).is_some_and(u8::is_ascii_digit) {
        let f = j + 1;
        j = f;
        while s.get(j).is_some_and(u8::is_ascii_digit) {
            j += 1;
        }
        frac = &s[f..j];
    }
    let mut exp: Option<i128> = None;
    if matches!(s.get(j), Some(b'e' | b'E')) {
        let mut k = j + 1;
        let eneg = s.get(k) == Some(&b'-');
        if matches!(s.get(k), Some(b'-' | b'+')) {
            k += 1;
        }
        let e0 = k;
        while s.get(k).is_some_and(u8::is_ascii_digit) {
            k += 1;
        }
        if k > e0 {
            // Saturate far beyond any exponent libmpdec accepts.
            let digits = std::str::from_utf8(&s[e0..k]).map_err(|_| Invalid)?;
            let digits = digits.trim_start_matches('0');
            let v: i128 = if digits.len() > 30 {
                10i128.pow(30)
            } else {
                digits.parse().unwrap_or(0)
            };
            exp = Some(if eneg { -v } else { v });
            j = k;
        }
    }
    *i = j;
    let digits = std::str::from_utf8(int_digits).map_err(|_| Invalid)?;
    if frac.is_empty() && exp.is_none() {
        if digits.len() > INT_MAX_STR_DIGITS {
            return Err(Invalid);
        }
        return Ok(J::Int(Num::new(neg, digits, 0)));
    }
    let frac = std::str::from_utf8(frac).map_err(|_| Invalid)?;
    let coefficient = format!("{digits}{frac}");
    let e = exp.unwrap_or(0) - frac.len() as i128;
    if o.decimal {
        // Decimal(text) is exact or raises InvalidOperation (caught as ValueError).
        let significant = coefficient.trim_start_matches('0').len().max(1) as i128;
        if e + significant - 1 > MAX_EMAX || e < MIN_ETINY {
            return Err(Invalid);
        }
    }
    let n = Num::new(neg, &coefficient, e);
    if o.signed_zero && neg && !o.decimal && n.digits == "0" {
        return Ok(J::Float(Num {
            neg: true,
            digits: "0".into(),
            exp: 0,
        }));
    }
    Ok(J::Float(n))
}

fn hex4(s: &[u8], at: usize) -> Result<u32, Invalid> {
    let h = s.get(at..at + 4).ok_or(Invalid)?;
    if !h.iter().all(u8::is_ascii_hexdigit) {
        return Err(Invalid);
    }
    u32::from_str_radix(std::str::from_utf8(h).map_err(|_| Invalid)?, 16).map_err(|_| Invalid)
}

fn push_wtf8(out: &mut Vec<u8>, cp: u32) {
    if (0xD800..=0xDFFF).contains(&cp) {
        out.extend([
            0xE0 | (cp >> 12) as u8,
            0x80 | ((cp >> 6) & 0x3F) as u8,
            0x80 | (cp & 0x3F) as u8,
        ]);
    } else if let Some(c) = char::from_u32(cp) {
        let mut buf = [0u8; 4];
        out.extend(c.encode_utf8(&mut buf).as_bytes());
    }
}

/// A JSON string at `s[*i]` (which must be `"`), with `strict=True`: no raw control characters.
fn string(s: &[u8], i: &mut usize) -> Result<PyStr, Invalid> {
    if s.get(*i) != Some(&b'"') {
        return Err(Invalid);
    }
    let mut j = *i + 1;
    let mut out = Vec::new();
    loop {
        let b = *s.get(j).ok_or(Invalid)?;
        match b {
            b'"' => {
                *i = j + 1;
                return Ok(out);
            }
            b'\\' => {
                let e = *s.get(j + 1).ok_or(Invalid)?;
                j += 2;
                match e {
                    b'"' => out.push(b'"'),
                    b'\\' => out.push(b'\\'),
                    b'/' => out.push(b'/'),
                    b'b' => out.push(8),
                    b'f' => out.push(12),
                    b'n' => out.push(b'\n'),
                    b'r' => out.push(b'\r'),
                    b't' => out.push(b'\t'),
                    b'u' => {
                        let mut cp = hex4(s, j)?;
                        j += 4;
                        // A high surrogate followed by an escaped low surrogate is one character.
                        if (0xD800..=0xDBFF).contains(&cp)
                            && s.get(j) == Some(&b'\\')
                            && s.get(j + 1) == Some(&b'u')
                            && let Ok(low) = hex4(s, j + 2)
                            && (0xDC00..=0xDFFF).contains(&low)
                        {
                            cp = 0x10000 + ((cp - 0xD800) << 10) + (low - 0xDC00);
                            j += 6;
                        }
                        push_wtf8(&mut out, cp);
                    }
                    _ => return Err(Invalid),
                }
            }
            0..=0x1F => return Err(Invalid),
            _ => {
                out.push(b);
                j += 1;
            }
        }
    }
}

/// `s.strip()` is non-empty for a decoded string.
pub fn nonblank(s: &PyStr) -> bool {
    match std::str::from_utf8(s) {
        Ok(t) => !text::strip(t).is_empty(),
        // A lone surrogate is not whitespace.
        Err(_) => true,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ok(t: &str) -> bool {
        loads(t, Options::default()).is_ok()
    }

    #[test]
    fn python_json_grammar() {
        // Building and dropping a value a million levels deep needs no deep stack.
        let deep = format!("{}{}", "[".repeat(1_000_000), "]".repeat(1_000_000));
        assert!(loads(&deep, Options::default()).is_ok());
        for t in [
            " {\"a\": [1, 2.5e3, -0, true, null, \"\\ud800\"]} ",
            "NaN",
            "-Infinity",
            "[[[]]]",
            "{\"a\":1,\"a\":2}",
        ] {
            assert!(ok(t), "{t}");
        }
        for t in [
            "",
            "01",
            "[1,]",
            "{\"a\":1,}",
            "1.",
            ".5",
            "\"\t\"",
            "\u{feff}1",
            "[1] x",
            "'a'",
            "\"\\x\"",
            "-",
        ] {
            assert!(!ok(t), "{t}");
        }
        assert!(!ok(&"1".repeat(4301)) && ok(&"1".repeat(4300)));
        let strict = Options {
            decimal: true,
            no_constants: true,
            unique_keys: true,
            ..Options::default()
        };
        assert!(loads("{\"a\":1,\"a\":2}", strict).is_err());
        assert!(loads("NaN", strict).is_err());
        assert!(loads("1e999999999999999999", strict).is_ok());
        assert!(loads("123e999999999999999999", strict).is_err());
        assert!(loads("1e-1999999999999999997", strict).is_ok());
        assert!(loads("10e-1999999999999999998", strict).is_err());
        let a = loads("1.50", strict).unwrap();
        let b = loads("15e-1", strict).unwrap();
        assert!(a.py_eq(&b));
        assert!(
            loads("-0.0", strict)
                .unwrap()
                .py_eq(&loads("0", strict).unwrap())
        );
        let d = loads("{\"a\":1,\"a\":2}", Options::default()).unwrap();
        assert!(d.get("a").unwrap().py_eq(&J::Int(Num::new(false, "2", 0))));
    }
}
