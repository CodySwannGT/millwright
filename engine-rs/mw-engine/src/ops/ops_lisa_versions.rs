//! `engine/ops_lisa_versions.py`: static evidence for Lisa. Installation and successful application
//! are distinct observations. Helper-only: `ops_lisa` calls it.
//!
//! Python reads these files with `json.loads` (duplicate keys refused), so this module carries its
//! own reader with Python's grammar and values: NaN, Infinity and integers of any size parse, and
//! only a value that must leave this module (a digest of it, or an output field) needs an exact
//! form. Lone surrogates in a well-formed document and nesting deeper than `MAX_DEPTH` stay with
//! Python (FALLBACK).

use mw_core::{python_float, sha256_hex};
use mw_store::{Error, FALLBACK};
use serde_json::{Map, Value, json};
use std::cmp::Ordering;
use std::path::Path;

pub const NAMES: &[&str] = &["@codyswann/lisa", "lisa"];
pub const GATE_CONFIG: &str = ".lisa.config.json";
pub const GATE_HOLD: &str = "unverified Lisa gates";
pub const LEVELS: &[&str] = &["required", "optional", "off"];
const MAX_DEPTH: usize = 256;

/// A JSON value as Python's `json.loads` returns it.
#[derive(Debug, Clone, PartialEq)]
pub enum J {
    Null,
    Bool(bool),
    /// An int of any size, as its decimal text.
    Int(String),
    Float(f64),
    Str(String),
    List(Vec<J>),
    Dict(Vec<(String, J)>),
}

/// Why reading failed: a Python ValueError (or RecursionError, caught alike), or a value Rust
/// cannot hold exactly.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Failure {
    Value,
    Fallback,
}

impl J {
    pub fn get(&self, key: &str) -> Option<&J> {
        match self {
            J::Dict(items) => items.iter().find(|(k, _)| k == key).map(|(_, v)| v),
            _ => None,
        }
    }

    fn has(&self, key: &str) -> bool {
        self.get(key).is_some()
    }

    fn as_str(&self) -> Option<&str> {
        match self {
            J::Str(s) => Some(s),
            _ => None,
        }
    }

    /// `self == s` for a Python str.
    fn is(&self, s: &str) -> bool {
        self.as_str() == Some(s)
    }

    /// The value as `serde_json`, where it has an exact form.
    pub fn to_value(&self) -> Result<Value, Error> {
        let fallback = || Error::new(FALLBACK, "value outside Rust's exact range");
        Ok(match self {
            J::Null => Value::Null,
            J::Bool(b) => json!(b),
            J::Int(s) => {
                if let Ok(i) = s.parse::<i64>() {
                    json!(i)
                } else if let Ok(u) = s.parse::<u64>() {
                    json!(u)
                } else {
                    return Err(fallback());
                }
            }
            J::Float(f) => serde_json::Number::from_f64(*f)
                .map(Value::Number)
                .ok_or_else(fallback)?,
            J::Str(s) => json!(s),
            J::List(a) => Value::Array(a.iter().map(J::to_value).collect::<Result<_, _>>()?),
            J::Dict(m) => {
                let mut out = Map::new();
                for (k, v) in m {
                    out.insert(k.clone(), v.to_value()?);
                }
                Value::Object(out)
            }
        })
    }
}

/// `core.canonical(obj)` for a parsed value: ValueError for NaN and infinities.
pub fn canonical(v: &J) -> Result<String, Failure> {
    fn write(v: &J, out: &mut String) -> Result<(), Failure> {
        match v {
            J::Null => out.push_str("null"),
            J::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
            J::Int(s) => out.push_str(s),
            J::Float(f) if f.is_finite() => out.push_str(&python_float(*f)),
            J::Float(_) => return Err(Failure::Value),
            J::Str(s) => {
                out.push_str(&mw_core::canonical(&json!(s)).map_err(|_| Failure::Fallback)?)
            }
            J::List(a) => {
                out.push('[');
                for (i, x) in a.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    write(x, out)?;
                }
                out.push(']');
            }
            J::Dict(m) => {
                let mut items: Vec<&(String, J)> = m.iter().collect();
                items.sort_by(|a, b| a.0.cmp(&b.0));
                out.push('{');
                for (i, (k, x)) in items.into_iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    out.push_str(&mw_core::canonical(&json!(k)).map_err(|_| Failure::Fallback)?);
                    out.push(':');
                    write(x, out)?;
                }
                out.push('}');
            }
        }
        Ok(())
    }
    let mut out = String::new();
    write(v, &mut out)?;
    Ok(out)
}

/// `core.digest(obj)` of a parsed value.
fn digest(v: &J) -> Result<String, Failure> {
    Ok(sha256_hex(canonical(v)?.as_bytes()))
}

/// Python's `json.loads(text, object_pairs_hook=unique)`, strict.
pub fn loads(text: &str) -> Result<J, Failure> {
    if text.starts_with('\u{feff}') {
        return Err(Failure::Value);
    }
    let chars: Vec<char> = text.chars().collect();
    let mut p = Parser {
        s: &chars,
        i: 0,
        lone: false,
    };
    p.ws();
    let v = p.value(0)?;
    p.ws();
    if p.i != chars.len() {
        return Err(Failure::Value);
    }
    // Python reads the whole text first: a syntax error anywhere wins over a lone surrogate.
    if p.lone {
        return Err(Failure::Fallback);
    }
    Ok(v)
}

struct Parser<'a> {
    s: &'a [char],
    i: usize,
    /// A lone surrogate was read: a Python str, but not a Rust String.
    lone: bool,
}

impl Parser<'_> {
    fn peek(&self) -> Option<char> {
        self.s.get(self.i).copied()
    }

    fn ws(&mut self) {
        while matches!(self.peek(), Some(' ' | '\t' | '\n' | '\r')) {
            self.i += 1;
        }
    }

    fn word(&mut self, w: &str) -> bool {
        let n = w.chars().count();
        if self.s.len() >= self.i + n && self.s[self.i..self.i + n].iter().copied().eq(w.chars()) {
            self.i += n;
            true
        } else {
            false
        }
    }

    fn value(&mut self, depth: usize) -> Result<J, Failure> {
        if depth > MAX_DEPTH {
            return Err(Failure::Fallback);
        }
        match self.peek() {
            Some('"') => {
                self.i += 1;
                Ok(J::Str(self.string()?))
            }
            Some('{') => {
                self.i += 1;
                self.object(depth)
            }
            Some('[') => {
                self.i += 1;
                self.array(depth)
            }
            Some('n') if self.word("null") => Ok(J::Null),
            Some('t') if self.word("true") => Ok(J::Bool(true)),
            Some('f') if self.word("false") => Ok(J::Bool(false)),
            Some('N') if self.word("NaN") => Ok(J::Float(f64::NAN)),
            Some('I') if self.word("Infinity") => Ok(J::Float(f64::INFINITY)),
            Some('-') if self.word("-Infinity") => Ok(J::Float(f64::NEG_INFINITY)),
            _ => self.number(),
        }
    }

    fn number(&mut self) -> Result<J, Failure> {
        let start = self.i;
        let digit = |c: Option<char>| c.is_some_and(|c| c.is_ascii_digit());
        if self.peek() == Some('-') {
            self.i += 1;
        }
        match self.peek() {
            Some('1'..='9') => {
                while digit(self.peek()) {
                    self.i += 1;
                }
            }
            Some('0') => self.i += 1,
            _ => return Err(Failure::Value),
        }
        let mut float = false;
        if self.peek() == Some('.') && digit(self.s.get(self.i + 1).copied()) {
            self.i += 1;
            while digit(self.peek()) {
                self.i += 1;
            }
            float = true;
        }
        if matches!(self.peek(), Some('e' | 'E')) {
            let save = self.i;
            self.i += 1;
            if matches!(self.peek(), Some('+' | '-')) {
                self.i += 1;
            }
            if digit(self.peek()) {
                while digit(self.peek()) {
                    self.i += 1;
                }
                float = true;
            } else {
                self.i = save;
            }
        }
        let text: String = self.s[start..self.i].iter().collect();
        if float {
            return text
                .parse::<f64>()
                .map(J::Float)
                .map_err(|_| Failure::Value);
        }
        // int() refuses more than 4300 digits.
        if text.trim_start_matches('-').len() > 4300 {
            return Err(Failure::Value);
        }
        let normalized = if text == "-0" { "0".to_string() } else { text };
        Ok(J::Int(normalized))
    }

    fn hex4(&mut self) -> Result<u32, Failure> {
        if self.i + 4 > self.s.len() {
            return Err(Failure::Value);
        }
        let mut n = 0u32;
        for k in 0..4 {
            n = n * 16 + self.s[self.i + k].to_digit(16).ok_or(Failure::Value)?;
        }
        self.i += 4;
        Ok(n)
    }

    fn string(&mut self) -> Result<String, Failure> {
        let mut out = String::new();
        loop {
            let Some(c) = self.peek() else {
                return Err(Failure::Value);
            };
            self.i += 1;
            match c {
                '"' => return Ok(out),
                '\\' => {
                    let Some(e) = self.peek() else {
                        return Err(Failure::Value);
                    };
                    self.i += 1;
                    match e {
                        '"' => out.push('"'),
                        '\\' => out.push('\\'),
                        '/' => out.push('/'),
                        'b' => out.push('\u{8}'),
                        'f' => out.push('\u{c}'),
                        'n' => out.push('\n'),
                        'r' => out.push('\r'),
                        't' => out.push('\t'),
                        'u' => {
                            let mut u = self.hex4()?;
                            if (0xd800..0xdc00).contains(&u)
                                && self.peek() == Some('\\')
                                && self.s.get(self.i + 1) == Some(&'u')
                            {
                                let save = self.i;
                                self.i += 2;
                                match self.hex4() {
                                    Ok(low) if (0xdc00..0xe000).contains(&low) => {
                                        u = 0x10000 + ((u - 0xd800) << 10) + (low - 0xdc00);
                                    }
                                    Ok(_) => self.i = save,
                                    Err(e) => return Err(e),
                                }
                            }
                            match char::from_u32(u) {
                                Some(ch) => out.push(ch),
                                None => {
                                    self.lone = true;
                                    out.push('\u{fffd}');
                                }
                            }
                        }
                        _ => return Err(Failure::Value),
                    }
                }
                c if (c as u32) < 0x20 => return Err(Failure::Value),
                c => out.push(c),
            }
        }
    }

    fn object(&mut self, depth: usize) -> Result<J, Failure> {
        let mut items: Vec<(String, J)> = Vec::new();
        self.ws();
        if self.peek() == Some('}') {
            self.i += 1;
            return Ok(J::Dict(items));
        }
        let mut duplicate = false;
        loop {
            if self.peek() != Some('"') {
                return Err(Failure::Value);
            }
            self.i += 1;
            let key = self.string()?;
            self.ws();
            if self.peek() != Some(':') {
                return Err(Failure::Value);
            }
            self.i += 1;
            self.ws();
            let v = self.value(depth + 1)?;
            duplicate |= items.iter().any(|(k, _)| *k == key);
            items.push((key, v));
            self.ws();
            match self.peek() {
                Some('}') => {
                    self.i += 1;
                    break;
                }
                Some(',') => {
                    self.i += 1;
                    self.ws();
                }
                _ => return Err(Failure::Value),
            }
        }
        // `unique(pairs)` refuses duplicate keys once the object is complete.
        if duplicate {
            // Lone surrogates read as U+FFFD may collide where Python's keys differ.
            return Err(if self.lone {
                Failure::Fallback
            } else {
                Failure::Value
            });
        }
        Ok(J::Dict(items))
    }

    fn array(&mut self, depth: usize) -> Result<J, Failure> {
        let mut items = Vec::new();
        self.ws();
        if self.peek() == Some(']') {
            self.i += 1;
            return Ok(J::List(items));
        }
        loop {
            items.push(self.value(depth + 1)?);
            self.ws();
            match self.peek() {
                Some(']') => {
                    self.i += 1;
                    return Ok(J::List(items));
                }
                Some(',') => {
                    self.i += 1;
                    self.ws();
                }
                _ => return Err(Failure::Value),
            }
        }
    }
}

/// `str.isspace()`.
fn isspace(c: char) -> bool {
    crate::py::isspace(c)
}

/// The end of a JSON string starting at `i` (a `"`), as `"(?:[^"\\]|\\.)*"` matches it.
fn string_end(s: &[char], i: usize) -> Option<usize> {
    let mut j = i + 1;
    while j < s.len() {
        match s[j] {
            '"' => return Some(j + 1),
            '\\' if j + 1 < s.len() => j += 2,
            '\\' => return None,
            _ => j += 1,
        }
    }
    None
}

/// Bun text locks use JSONC. Leave comment delimiters and commas in strings untouched:
/// `re.sub(STRING + "|" + skip, ...)` for the comment pattern, then the trailing-comma pattern.
fn strip_jsonc(text: &str) -> String {
    let s: Vec<char> = text.chars().collect();
    let mut out: Vec<char> = Vec::with_capacity(s.len());
    let mut i = 0;
    while i < s.len() {
        if s[i] == '"'
            && let Some(end) = string_end(&s, i)
        {
            out.extend_from_slice(&s[i..end]);
            i = end;
            continue;
        }
        if s[i] == '/' && s.get(i + 1) == Some(&'/') {
            let mut j = i + 2;
            while j < s.len() && s[j] != '\r' && s[j] != '\n' {
                j += 1;
            }
            out.push(' ');
            i = j;
            continue;
        }
        if s[i] == '/'
            && s.get(i + 1) == Some(&'*')
            && let Some(close) =
                (i + 2..s.len().saturating_sub(1)).find(|&j| s[j] == '*' && s[j + 1] == '/')
        {
            out.push(' ');
            i = close + 2;
            continue;
        }
        out.push(s[i]);
        i += 1;
    }
    let s = out;
    let mut out: Vec<char> = Vec::with_capacity(s.len());
    let mut i = 0;
    while i < s.len() {
        if s[i] == '"'
            && let Some(end) = string_end(&s, i)
        {
            out.extend_from_slice(&s[i..end]);
            i = end;
            continue;
        }
        if s[i] == ',' {
            let mut j = i + 1;
            while j < s.len() && isspace(s[j]) {
                j += 1;
            }
            if matches!(s.get(j), Some('}' | ']')) {
                out.push(' ');
                i += 1;
                continue;
            }
        }
        out.push(s[i]);
        i += 1;
    }
    out.into_iter().collect()
}

/// `document(data, bun)`: one JSON object, refusing oversize input, bad UTF-8 and duplicate keys.
pub fn document(data: &[u8], bun: bool) -> Result<J, Failure> {
    if data.len() > 16 * 1024 * 1024 {
        return Err(Failure::Value);
    }
    let data = data.strip_prefix(b"\xef\xbb\xbf").unwrap_or(data);
    let text = std::str::from_utf8(data).map_err(|_| Failure::Value)?;
    let text = if bun {
        strip_jsonc(text)
    } else {
        text.to_string()
    };
    match loads(&text) {
        Ok(obj @ J::Dict(_)) => Ok(obj),
        Ok(_) => Err(Failure::Value),
        // Every caller treats RecursionError as ValueError, and a document that is not an
        // object fails either way.
        Err(Failure::Fallback)
            if !text
                .trim_start_matches([' ', '\t', '\n', '\r'])
                .starts_with('{') =>
        {
            Err(Failure::Value)
        }
        Err(e) => Err(e),
    }
}

/// `[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?` as `fullmatch`.
pub fn version_match(s: &str) -> bool {
    let b = s.as_bytes();
    let mut i = 0;
    for n in 0..3 {
        let start = i;
        while i < b.len() && b[i].is_ascii_digit() {
            i += 1;
        }
        if i == start {
            return false;
        }
        if n < 2 {
            if b.get(i) != Some(&b'.') {
                return false;
            }
            i += 1;
        }
    }
    let ident = |c: u8| c.is_ascii_alphanumeric() || c == b'.' || c == b'-';
    for lead in *b"-+" {
        if b.get(i) == Some(&lead) {
            let start = i + 1;
            i = start;
            while i < b.len() && ident(b[i]) {
                i += 1;
            }
            if i == start {
                return false;
            }
        }
    }
    i == b.len()
}

/// `[0-9A-Za-z.~^+*<>=| -]{1,100}` as `fullmatch`.
fn request_match(s: &str) -> bool {
    let n = s.chars().count();
    (1..=100).contains(&n)
        && s.chars()
            .all(|c| c.is_ascii_alphanumeric() || ".~^+*<>=| -".contains(c))
}

/// `[a-z][a-z0-9-]{0,max}` as `fullmatch`.
fn ident_match(s: &str, max: usize) -> bool {
    let mut chars = s.chars();
    chars.next().is_some_and(|c| c.is_ascii_lowercase())
        && s.chars().count() <= max + 1
        && chars.all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-')
}

fn gate_match(s: &str) -> bool {
    ident_match(s, 99)
}

/// `[a-z][a-z0-9-]{0,49}(?::[a-zA-Z0-9_.-]{1,64})?` as `fullmatch`.
fn moment_match(s: &str) -> bool {
    match s.split_once(':') {
        None => ident_match(s, 49),
        Some((head, tail)) => {
            ident_match(head, 49)
                && (1..=64).contains(&tail.chars().count())
                && tail
                    .chars()
                    .all(|c| c.is_ascii_alphanumeric() || "_.-".contains(c))
        }
    }
}

/// `\w` in a str pattern: `c.isalnum() or c == "_"`.
fn word(c: char) -> bool {
    let c = c as u32;
    WORD.binary_search_by(|&(a, b)| {
        if b < c {
            Ordering::Less
        } else if a > c {
            Ordering::Greater
        } else {
            Ordering::Equal
        }
    })
    .is_ok()
}

/// `re.search(r"(?i)\blisa\b", v)`. IGNORECASE also matches U+0130 and U+0131 for `i` and U+017F
/// for `s`, as Python's sre does.
fn mentions_lisa(v: &str) -> bool {
    let s: Vec<char> = v.chars().collect();
    let sets: [&[char]; 4] = [
        &['l', 'L'],
        &['i', 'I', '\u{130}', '\u{131}'],
        &['s', 'S', '\u{17f}'],
        &['a', 'A'],
    ];
    (0..s.len().saturating_sub(3)).any(|i| {
        (0..4).all(|k| sets[k].contains(&s[i + k]))
            && (i == 0 || !word(s[i - 1]))
            && s.get(i + 4).is_none_or(|c| !word(*c))
    })
}

/// `datetime.fromisoformat(s).isoformat()`, following CPython's C parser (which reads the UTF-8
/// bytes): `None` where Python raises ValueError.
pub fn isoformat(text: &str) -> Option<String> {
    let mut chars: Vec<char> = text.chars().collect();
    if chars.len() < 7 {
        return None;
    }
    // `_sanitize_isoformat_str`: the first non-ASCII character at a possible separator
    // position (7, 8 or 10) becomes 'T' before the string is read as UTF-8 bytes.
    for pos in [7, 8, 10] {
        if pos > chars.len() {
            break;
        }
        if chars.get(pos).is_some_and(|c| !c.is_ascii()) {
            chars[pos] = 'T';
            break;
        }
    }
    let text: String = chars.into_iter().collect();
    let b = text.as_bytes();
    let len = b.len();
    // The C code reads a NUL-terminated buffer: past the end reads as 0.
    let at = |i: usize| b.get(i).copied().unwrap_or(0);
    let sep = separator(b)?;
    let (mut year, mut month, mut day) = parse_date(&at, sep)?;
    let (mut hour, mut minute, mut second, mut micro) = (0, 0, 0, 0);
    let mut tz: Option<i64> = None;
    if len > sep {
        let start = sep + 1;
        let time = |i: usize| at(start + i);
        let (h, m, s, us, zone) = parse_time(&time, len - sep - 1)?;
        (hour, minute, second, micro) = (h, m, s, us);
        // `tzinfo_from_isoformat_results`: a zero second offset is UTC whatever its microseconds;
        // any other offset must lie strictly within a day.
        tz = match zone {
            None => None,
            Some((0, _)) => Some(0),
            Some((seconds, us)) => {
                let total = seconds * 1_000_000 + us;
                if total.abs() >= 86_400_000_000 {
                    return None;
                }
                Some(total)
            }
        };
    }
    // As the C code: `month <= 12` and `days_in_month` read their table without range checks.
    if hour == 24 && month <= 12 && day <= days_in_month(year, month) {
        if minute == 0 && second == 0 && micro == 0 {
            hour = 0;
            day += 1;
            if day > days_in_month(year, month) {
                day = 1;
                month += 1;
                if month > 12 {
                    month = 1;
                    year += 1;
                }
            }
        } else {
            return None;
        }
    }
    if !(1..=9999).contains(&year)
        || !(1..=12).contains(&month)
        || day < 1
        || day > days_in_month(year, month)
        || !(0..=23).contains(&hour)
        || !(0..=59).contains(&minute)
        || !(0..=59).contains(&second)
        || !(0..=999_999).contains(&micro)
    {
        return None;
    }
    let mut out = format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}");
    if micro != 0 {
        out.push_str(&format!(".{micro:06}"));
    }
    if let Some(total) = tz {
        let (sign, total) = if total < 0 {
            ('-', -total)
        } else {
            ('+', total)
        };
        let (secs, us) = (total / 1_000_000, total % 1_000_000);
        out.push_str(&format!("{sign}{:02}:{:02}", secs / 3600, secs % 3600 / 60));
        if secs % 60 != 0 || us != 0 {
            out.push_str(&format!(":{:02}", secs % 60));
            if us != 0 {
                out.push_str(&format!(".{us:06}"));
            }
        }
    }
    Some(out)
}

fn leap(year: i64) -> bool {
    year % 4 == 0 && (year % 100 != 0 || year % 400 == 0)
}

fn days_in_month(year: i64, month: i64) -> i64 {
    match month {
        2 if leap(year) => 29,
        2 => 28,
        4 | 6 | 9 | 11 => 30,
        1..=12 => 31,
        _ => 0,
    }
}

/// `_find_isoformat_datetime_separator`.
fn separator(b: &[u8]) -> Option<usize> {
    let len = b.len();
    let at = |i: usize| b.get(i).copied().unwrap_or(0);
    if len == 7 {
        return Some(7);
    }
    if at(4) == b'-' {
        if at(5) == b'W' {
            if len < 8 {
                return None;
            }
            if len > 8 && at(8) == b'-' {
                if len == 9 {
                    return None;
                }
                if len > 10 && at(10).is_ascii_digit() {
                    return Some(8);
                }
                return Some(10);
            }
            return Some(8);
        }
        return Some(10);
    }
    if at(4) == b'W' {
        let mut idx = 7;
        while idx < len && at(idx).is_ascii_digit() {
            idx += 1;
        }
        if idx < 9 {
            return Some(idx);
        }
        return Some(if idx % 2 == 0 { 7 } else { 8 });
    }
    Some(8)
}

/// `parse_digits`: `n` ASCII digits from `i`, or `None`.
fn digits(at: &dyn Fn(usize) -> u8, i: &mut usize, n: usize) -> Option<i64> {
    let mut v = 0i64;
    for _ in 0..n {
        let c = at(*i);
        *i += 1;
        if !c.is_ascii_digit() {
            return None;
        }
        v = v * 10 + i64::from(c - b'0');
    }
    Some(v)
}

/// `parse_isoformat_date` (the separator position bounds only the week form).
fn parse_date(at: &dyn Fn(usize) -> u8, len: usize) -> Option<(i64, i64, i64)> {
    let mut p = 0;
    let year = digits(at, &mut p, 4)?;
    let dashed = at(p) == b'-';
    if dashed {
        p += 1;
    }
    if at(p) == b'W' {
        p += 1;
        let week = digits(at, &mut p, 2)?;
        let mut weekday = 1;
        if p < len {
            if dashed {
                let c = at(p);
                p += 1;
                if c != b'-' {
                    return None;
                }
            }
            weekday = digits(at, &mut p, 1)?;
        }
        return iso_to_ymd(year, week, weekday);
    }
    let month = digits(at, &mut p, 2)?;
    if dashed {
        let c = at(p);
        p += 1;
        if c != b'-' {
            return None;
        }
    }
    let day = digits(at, &mut p, 2)?;
    Some((year, month, day))
}

/// Days since 0001-01-01 (day 1), as `_ymd2ord`.
fn ymd2ord(year: i64, month: i64, day: i64) -> i64 {
    let y = year - 1;
    let before_year = y * 365 + y / 4 - y / 100 + y / 400;
    let mut before_month = 0;
    for m in 1..month {
        before_month += days_in_month(year, m);
    }
    before_year + before_month + day
}

fn ord2ymd(n: i64) -> (i64, i64, i64) {
    // Walk from an estimate; the range is small (years 1..=10000).
    let mut year = (n / 366).max(1);
    while ymd2ord(year + 1, 1, 1) <= n {
        year += 1;
    }
    let mut month = 1;
    while month < 12 && ymd2ord(year, month + 1, 1) <= n {
        month += 1;
    }
    (year, month, n - ymd2ord(year, month, 1) + 1)
}

/// `iso_to_ymd`: an ISO week date, or `None` where Python raises.
fn iso_to_ymd(year: i64, week: i64, day: i64) -> Option<(i64, i64, i64)> {
    if !(1..=9999).contains(&year) {
        return None;
    }
    if !(1..53).contains(&week) {
        let first = ymd2ord(year, 1, 1) % 7;
        if !(week == 53 && (first == 4 || (first == 3 && leap(year)))) {
            return None;
        }
    }
    if !(1..8).contains(&day) {
        return None;
    }
    let first = ymd2ord(year, 1, 1);
    let weekday = (first + 6) % 7;
    let mut monday = first - weekday;
    if weekday > 3 {
        monday += 7;
    }
    Some(ord2ymd(monday + (week - 1) * 7 + (day - 1)))
}

/// `parse_hh_mm_ss_ff(tstr, tstr_end)`: (hour, minute, second, microsecond, more), where `more`
/// is the C function's 1 (text remains) and `None` its negative codes.
fn parse_clock(at: &dyn Fn(usize) -> u8, end: usize) -> Option<(i64, i64, i64, i64, bool)> {
    let mut vals = [0i64; 3];
    let mut p = 0usize;
    let mut separated = true;
    let mut fraction = false;
    for (i, slot) in vals.iter_mut().enumerate() {
        *slot = digits(at, &mut p, 2)?;
        let c = at(p);
        p += 1;
        if i == 0 {
            separated = c == b':';
        }
        if p >= end {
            return Some((vals[0], vals[1], vals[2], 0, c != 0));
        } else if separated && c == b':' {
            if i == 2 {
                return None;
            }
            continue;
        } else if c == b'.' || c == b',' {
            if i < 2 {
                return None;
            }
            fraction = true;
            break;
        } else if !separated {
            p -= 1;
        } else {
            return None;
        }
    }
    let _ = fraction;
    let remains = end.saturating_sub(p);
    let take = remains.min(6);
    let mut micro = digits(at, &mut p, take)?;
    const CORRECTION: [i64; 5] = [100_000, 10_000, 1_000, 100, 10];
    if take < 6 {
        micro *= CORRECTION.get(take.wrapping_sub(1)).copied()?;
    }
    while at(p).is_ascii_digit() {
        p += 1;
    }
    Some((vals[0], vals[1], vals[2], micro, at(p) != 0))
}

type Clock = (i64, i64, i64, i64, Option<(i64, i64)>);

/// `parse_isoformat_time`: the time and its UTC offset as (seconds, microseconds).
fn parse_time(at: &dyn Fn(usize) -> u8, len: usize) -> Option<Clock> {
    let mut tz = 0usize;
    loop {
        let c = at(tz);
        if c == b'Z' || c == b'+' || c == b'-' {
            break;
        }
        tz += 1;
        if tz >= len {
            break;
        }
    }
    let (hour, minute, second, micro, more) = parse_clock(at, tz)?;
    if tz == len {
        if more {
            return None;
        }
        return Some((hour, minute, second, micro, None));
    }
    if at(tz) == b'Z' {
        if at(tz + 1) != 0 {
            return None;
        }
        return Some((hour, minute, second, micro, Some((0, 0))));
    }
    let sign = if at(tz) == b'-' { -1 } else { 1 };
    let base = tz + 1;
    let shifted = |i: usize| at(base + i);
    let (th, tm, ts, tus, more) = parse_clock(&shifted, len - base)?;
    if more {
        return None;
    }
    Some((
        hour,
        minute,
        second,
        micro,
        Some((sign * (th * 3600 + tm * 60 + ts), sign * tus)),
    ))
}

/// A raised exception inside `receipt_info`, which `receipts` catches (ValueError, TypeError,
/// RecursionError), or a value Rust cannot hold.
fn caught(f: Failure) -> Result<(), Error> {
    match f {
        Failure::Value => Ok(()),
        Failure::Fallback => Err(Error::new(FALLBACK, "receipt outside Rust's exact range")),
    }
}

/// `receipt_info(data)`: the applied version and mode, or `Err(Failure::Value)` where Python
/// raises one of the errors `receipts` catches.
pub fn receipt_info(data: &[u8]) -> Result<Map<String, Value>, Failure> {
    let row = document(data, false)?;
    let mut info = Map::new();
    let version;
    if ["schema_version", "lisa_version", "apply_mode"]
        .iter()
        .any(|k| row.has(k))
    {
        if row.get("schema_version") != Some(&J::Int("1".into())) {
            return Err(Failure::Value);
        }
        version = row.get("lisa_version").cloned().unwrap_or(J::Null);
        let applied = match row.get("applied_at") {
            None => isoformat(""),
            Some(J::Str(s)) => isoformat(s),
            Some(_) => None, // TypeError: fromisoformat needs a str.
        }
        .ok_or(Failure::Value)?;
        let mode = row
            .get("apply_mode")
            .cloned()
            .unwrap_or_else(|| J::Str("unknown".into()));
        let stale = row.get("stale_paths").cloned().unwrap_or(J::Null);
        if !["full", "postinstall-safe", "unknown"]
            .iter()
            .any(|m| mode.is(m))
            || !matches!(stale, J::Null | J::List(_))
        {
            return Err(Failure::Value);
        }
        info.insert(
            "mode".into(),
            mode.to_value().map_err(|_| Failure::Fallback)?,
        );
        info.insert("applied_at".into(), json!(applied));
        info.insert(
            "stale_paths".into(),
            match &stale {
                J::List(a) => json!(a.len()),
                _ => Value::Null,
            },
        );
    } else {
        // Compatibility with the original operator exports and offline fixtures.
        let fallback = row.get("version").cloned().unwrap_or(J::Null);
        version = row.get("lisaVersion").cloned().unwrap_or(fallback);
        info.insert("mode".into(), json!("unknown"));
    }
    let Some(v) = version
        .as_str()
        .filter(|v| version_match(v) && v.chars().count() <= 100)
    else {
        return Err(Failure::Value);
    };
    if ["version", "lisaVersion"]
        .iter()
        .any(|k| row.get(k).is_some_and(|x| !x.is(v)))
    {
        return Err(Failure::Value);
    }
    info.insert("version".into(), json!(v));
    Ok(info)
}

fn os(e: std::io::Error) -> Error {
    crate::py::os_error(&e)
}

/// `Path(s).read_bytes()` for a Python value: TypeError for a non-string.
fn read_source(v: &Value) -> Result<Vec<u8>, Error> {
    match v {
        Value::String(s) => {
            crate::py::path_arg(s)?;
            std::fs::read(super::ops_writer::pathlib_str(s)).map_err(os)
        }
        _ => Err(Error::raised("TypeError")),
    }
}

/// `only(values)`: the single distinct value, if there is exactly one.
fn only(values: &[Value]) -> Value {
    let mut distinct: Vec<&Value> = Vec::new();
    for v in values {
        if !distinct.contains(&v) {
            distinct.push(v);
        }
    }
    if distinct.len() == 1 {
        distinct[0].clone()
    } else {
        Value::Null
    }
}

/// `snapshot.get(path)` for the snapshot dict (path → bytes) in insertion order.
fn lookup<'a>(snapshot: &'a [(String, Vec<u8>)], path: &str) -> Option<&'a Vec<u8>> {
    snapshot.iter().find(|(k, _)| k == path).map(|(_, v)| v)
}

pub fn receipts(
    snapshot: &[(String, Vec<u8>)],
    sources: &Map<String, Value>,
    unknown: &mut Vec<String>,
) -> Result<Map<String, Value>, Error> {
    let mut data: Vec<(String, Vec<u8>)> = snapshot
        .iter()
        .filter(|(k, _)| k.starts_with(".lisa/") && k.contains("receipt") && k.ends_with(".json"))
        .cloned()
        .collect();
    if let Some(source) = sources.get("receipt") {
        let raw = read_source(source)?;
        match data.iter_mut().find(|(k, _)| k == "machine") {
            Some(slot) => slot.1 = raw,
            None => data.push(("machine".into(), raw)),
        }
    }
    let mut reports = Map::new();
    for (path, raw) in &data {
        let info = match receipt_info(raw) {
            Ok(info) => info,
            Err(f) => {
                caught(f)?;
                unknown.push(format!("unreadable receipt:{path}"));
                continue;
            }
        };
        let partial = info["mode"] == json!("postinstall-safe")
            || info.get("stale_paths").is_some_and(crate::py::truthy);
        reports.insert(path.clone(), Value::Object(info));
        if partial {
            unknown.push(format!("partial apply:{path}"));
        }
    }
    let mut versions = Map::new();
    for (k, v) in &reports {
        versions.insert(k.clone(), v["version"].clone());
    }
    let values: Vec<Value> = versions.values().cloned().collect();
    let mut seen: Vec<&Value> = Vec::new();
    for v in &values {
        if !seen.contains(&v) {
            seen.push(v);
        }
    }
    if seen.len() > 1 {
        unknown.push("conflicting receipts".into());
    }
    let receipt = if versions.len() == data.len() {
        only(&values)
    } else {
        Value::Null
    };
    let mut out = Map::new();
    out.insert("receipts".into(), Value::Object(versions));
    out.insert("apply_receipts".into(), Value::Object(reports));
    out.insert("receipt".into(), receipt);
    Ok(out)
}

/// `os.path.realpath(path, strict=False)` (POSIX): links resolved as far as they exist; errors
/// leave the remaining parts unresolved.
pub fn realpath(filename: &str) -> Result<String, Error> {
    let mut rest: Vec<Option<String>> = filename
        .split('/')
        .rev()
        .map(|s| Some(s.to_string()))
        .collect();
    let mut part_count = rest.len();
    let mut path = if filename.starts_with('/') {
        "/".to_string()
    } else {
        std::env::current_dir()
            .map_err(os)?
            .to_string_lossy()
            .to_string()
    };
    let mut seen: Vec<(String, Option<String>)> = Vec::new();
    while part_count > 0 {
        let Some(name) = rest.pop() else { break };
        let Some(name) = name else {
            // A resolved symlink target: the next entry is the link itself.
            if let Some(Some(link)) = rest.pop() {
                match seen.iter_mut().find(|(k, _)| *k == link) {
                    Some(slot) => slot.1 = Some(path.clone()),
                    None => seen.push((link, Some(path.clone()))),
                }
            }
            continue;
        };
        part_count -= 1;
        if name.is_empty() || name == "." {
            continue;
        }
        if name == ".." {
            path = match path.rfind('/') {
                Some(0) | None => "/".into(),
                Some(i) => path[..i].to_string(),
            };
            continue;
        }
        let newpath = if path == "/" {
            format!("/{name}")
        } else {
            format!("{path}/{name}")
        };
        if newpath.contains('\0') {
            return Err(Error::raised("ValueError"));
        }
        let st = match std::fs::symlink_metadata(&newpath) {
            Ok(st) => st,
            Err(_) => {
                path = newpath;
                continue;
            }
        };
        if !st.file_type().is_symlink() {
            path = newpath;
            continue;
        }
        if let Some((_, cached)) = seen.iter().find(|(k, _)| *k == newpath) {
            match cached {
                Some(resolved) => {
                    path = resolved.clone();
                    continue;
                }
                None => {
                    // A symlink loop: leave it unresolved.
                    path = newpath;
                    continue;
                }
            }
        }
        let target = match std::fs::read_link(&newpath) {
            Ok(t) => t.to_string_lossy().to_string(),
            Err(_) => {
                path = newpath;
                continue;
            }
        };
        if target.starts_with('/') {
            path = "/".into();
        }
        seen.push((newpath.clone(), None));
        rest.push(Some(newpath));
        rest.push(None);
        let parts: Vec<Option<String>> = target
            .split('/')
            .rev()
            .map(|s| Some(s.to_string()))
            .collect();
        part_count += parts.len();
        rest.extend(parts);
    }
    Ok(path)
}

fn fingerprint(text: &J) -> Result<String, Failure> {
    match text {
        J::Str(s) if !crate::py::strip(s).is_empty() => Ok(sha256_hex(s.as_bytes())),
        _ => Err(Failure::Value),
    }
}

/// `_declaration`: describe literal references. Registry defaults and actual job bindings are
/// separate evidence.
fn declaration(
    gate: &str,
    moment: &str,
    value: &J,
    scripts: &J,
) -> Result<Map<String, Value>, Failure> {
    if !gate_match(gate) || !moment_match(moment) {
        return Err(Failure::Value);
    }
    let wrapped;
    let fields = if let J::Str(_) = value {
        wrapped = J::Dict(vec![("level".into(), value.clone())]);
        &wrapped
    } else {
        value
    };
    let J::Dict(items) = fields else {
        return Err(Failure::Value);
    };
    let level = fields.get("level").cloned().unwrap_or(J::Null);
    if !LEVELS.iter().any(|l| level.is(l)) {
        return Err(Failure::Value);
    }
    let mut row = Map::new();
    row.insert("gate".into(), json!(gate));
    row.insert("moment".into(), json!(moment));
    row.insert(
        "level".into(),
        level.to_value().map_err(|_| Failure::Fallback)?,
    );
    row.insert("sha256".into(), json!(digest(value)?));
    let mut unresolved = items
        .iter()
        .any(|(k, _)| !["level", "run", "await", "posted_by"].contains(&k.as_str()));
    if let Some(run) = fields.get("run") {
        row.insert("run_sha256".into(), json!(fingerprint(run)?));
        let command = run.as_str().and_then(|r| scripts.get(r));
        match command {
            Some(J::Str(cmd)) if !crate::py::strip(cmd).is_empty() => {
                row.insert(
                    "script_sha256".into(),
                    json!(fingerprint(&J::Str(cmd.clone()))?),
                );
            }
            _ => unresolved = true,
        }
    }
    if fields.has("await") || fields.has("posted_by") {
        let issuer = fields.get("posted_by").cloned().unwrap_or(J::Null);
        if let Some(text) = fields.get("await") {
            row.insert("await_sha256".into(), json!(fingerprint(text)?));
        }
        if let J::Int(n) = &issuer
            && !n.starts_with('-')
            && n != "0"
        {
            row.insert(
                "posted_by".into(),
                issuer.to_value().map_err(|_| Failure::Fallback)?,
            );
        }
        if fields.has("run") || !row.contains_key("await_sha256") || !row.contains_key("posted_by")
        {
            unresolved = true;
        }
    }
    row.insert("unresolved".into(), json!(unresolved));
    Ok(row)
}

/// Index declared behavior only. A partial parse must never establish parity.
pub fn gate_inventory(raw: &[u8], scripts: &J) -> Result<Option<Value>, Error> {
    let mut result = Map::new();
    result.insert("sha256".into(), json!(sha256_hex(raw)));
    result.insert("declarations".into(), json!([]));
    result.insert("unresolved".into(), json!(0));
    let bump = |result: &mut Map<String, Value>, n: i64| {
        let total = result["unresolved"].as_i64().unwrap_or(0) + n;
        result.insert("unresolved".into(), json!(total));
    };
    let outcome = (|| -> Result<Option<()>, Failure> {
        let config = document(raw, false)?;
        let Some(gates) = config.get("gates") else {
            return Ok(None);
        };
        let J::Dict(gates) = gates else {
            return Err(Failure::Value);
        };
        if let Some((_, runner)) = gates.iter().find(|(k, _)| k == "runner") {
            result.insert("runner_sha256".into(), json!(fingerprint(runner)?));
        }
        let mut gates: Vec<&(String, J)> = gates.iter().collect();
        gates.sort_by(|a, b| a.0.cmp(&b.0));
        for (gate, moments) in gates {
            if gate == "runner" {
                continue;
            }
            let J::Dict(moments) = moments else {
                bump(&mut result, 1);
                continue;
            };
            if moments.is_empty() {
                bump(&mut result, 1);
                continue;
            }
            let mut moments: Vec<&(String, J)> = moments.iter().collect();
            moments.sort_by(|a, b| a.0.cmp(&b.0));
            for (moment, value) in moments {
                if result["declarations"].as_array().map_or(0, Vec::len) >= 1024 {
                    result.insert("truncated".into(), json!(true));
                    return Err(Failure::Value);
                }
                let row = match declaration(gate, moment, value, scripts) {
                    Ok(row) => row,
                    Err(Failure::Value) => {
                        bump(&mut result, 1);
                        continue;
                    }
                    Err(f) => return Err(f),
                };
                let flag = row["unresolved"] == json!(true);
                if let Some(Value::Array(list)) = result.get_mut("declarations") {
                    list.push(Value::Object(row));
                }
                bump(&mut result, i64::from(flag));
            }
        }
        Ok(Some(()))
    })();
    match outcome {
        Ok(None) => return Ok(None),
        Ok(Some(())) => {}
        Err(Failure::Value) => bump(&mut result, 1),
        Err(Failure::Fallback) => {
            return Err(Error::new(
                FALLBACK,
                "gate value outside Rust's exact range",
            ));
        }
    }
    Ok(Some(Value::Object(result)))
}

/// `installation(root, snapshot, sources, unknown)`: declared, locked, installed and applied
/// Lisa versions. `snapshot` maps repository paths to bytes in Python's dict order.
pub fn installation(
    root: &Path,
    snapshot: &[(String, Vec<u8>)],
    sources: &Map<String, Value>,
    unknown: &mut Vec<String>,
) -> Result<Value, Error> {
    let mut result = receipts(snapshot, sources, unknown)?;
    let mut installed_files = Map::new();
    let mut gaps: Vec<String> = Vec::new();
    let root_text = super::ops_writer::pathlib_str(&root.to_string_lossy());
    let obj = |path: &str,
               unknown: &mut Vec<String>,
               installed_files: &mut Map<String, Value>|
     -> Result<J, Error> {
        let mut raw = lookup(snapshot, path).cloned();
        if path.starts_with("node_modules/") {
            let source = super::ops_writer::pathlib_str(&format!("{root_text}/{path}"));
            let resolved = super::ops_writer::pathlib_str(&realpath(&source)?);
            if resolved != source {
                unknown.push(format!("linked version source:{path}"));
                return Ok(J::Dict(Vec::new()));
            }
            match std::fs::metadata(&source) {
                Ok(m) if m.is_file() && m.len() <= 1024 * 1024 => {
                    let bytes = std::fs::read(&source).map_err(os)?;
                    installed_files.insert(path.to_string(), json!(sha256_hex(&bytes)));
                    raw = Some(bytes);
                }
                Ok(_) => unknown.push(format!("unresolved version source:{path}")),
                Err(_) => {}
            }
        }
        if let Some(raw) = raw {
            match document(&raw, path == "bun.lock") {
                Ok(doc) => return Ok(doc),
                Err(Failure::Value) => unknown.push(format!("unresolved version source:{path}")),
                Err(Failure::Fallback) => {
                    return Err(Error::new(FALLBACK, "document outside Rust's exact range"));
                }
            }
        }
        Ok(J::Dict(Vec::new()))
    };
    let manifest = obj("package.json", unknown, &mut installed_files)?;
    let npm = obj("package-lock.json", unknown, &mut installed_files)?;
    let bun = obj("bun.lock", unknown, &mut installed_files)?;
    let mut scripts = manifest
        .get("scripts")
        .cloned()
        .unwrap_or(J::Dict(Vec::new()));
    if !matches!(scripts, J::Dict(_)) {
        unknown.push("unresolved scripts:package.json".into());
        scripts = J::Dict(Vec::new());
    }
    let mut lisa_scripts: Vec<String> = match &scripts {
        J::Dict(items) => items
            .iter()
            .filter(|(_, v)| v.as_str().is_some_and(mentions_lisa))
            .map(|(k, _)| k.clone())
            .collect(),
        _ => Vec::new(),
    };
    lisa_scripts.sort();
    result.insert("lisa_scripts".into(), json!(lisa_scripts));
    if let Some(raw) = lookup(snapshot, GATE_CONFIG)
        && let Some(gates) = gate_inventory(raw, &scripts)?
    {
        result.insert("gates".into(), gates);
        unknown.push(GATE_HOLD.into());
    }
    let mut packages = Map::new();
    for name in NAMES {
        let mut declarations = Map::new();
        let mut locks = Map::new();
        let path = format!("node_modules/{name}");
        let source = format!("{path}/package.json");
        let current = obj(&source, unknown, &mut installed_files)?;
        for section in [
            "dependencies",
            "devDependencies",
            "optionalDependencies",
            "peerDependencies",
        ] {
            let deps = manifest
                .get(section)
                .cloned()
                .unwrap_or(J::Dict(Vec::new()));
            let declared = deps.get(name);
            let valid = match declared {
                None => true,
                Some(J::Str(s)) => request_match(s),
                Some(_) => false,
            };
            if !matches!(deps, J::Dict(_)) || !valid {
                unknown.push("unresolved version source:package.json".into());
            } else if let Some(J::Str(s)) = declared {
                declarations.insert(section.into(), json!(s));
            }
        }
        let resolved = |version: Option<&str>, origin: &str, unknown: &mut Vec<String>| -> Value {
            match version {
                Some(v) if v.chars().count() <= 100 && version_match(v) => json!(v),
                _ => {
                    unknown.push(format!("unresolved version source:{origin}"));
                    Value::Null
                }
            }
        };
        let mut installed = Value::Null;
        if installed_files.contains_key(&source) {
            let identity = current
                .get("name")
                .cloned()
                .unwrap_or_else(|| J::Str((*name).into()));
            if !identity.is(name) {
                unknown.push(format!("package identity mismatch:{source}"));
            } else {
                installed = resolved(current.get("version").and_then(J::as_str), &source, unknown);
            }
        }
        for (lock, table, key) in [
            ("package-lock.json", &npm, path.as_str()),
            ("bun.lock", &bun, name),
        ] {
            let mut entries = table
                .get("packages")
                .cloned()
                .unwrap_or(J::Dict(Vec::new()));
            let mut key = key.to_string();
            if lock == "package-lock.json" && !table.has("packages") {
                entries = table
                    .get("dependencies")
                    .cloned()
                    .unwrap_or(J::Dict(Vec::new()));
                key = (*name).into();
            }
            if !matches!(entries, J::Dict(_)) {
                unknown.push(format!("unresolved version source:{lock}"));
                continue;
            }
            let Some(item) = entries.get(&key) else {
                continue;
            };
            // A version that is not a string is unresolved, as a missing one is.
            let mut value: Option<String> = None;
            if lock == "bun.lock" {
                if let J::List(list) = item
                    && let Some(J::Str(first)) = list.first()
                    && let Some(rest) = first.strip_prefix(&format!("{name}@"))
                {
                    value = Some(rest.to_string());
                }
            } else if let J::Dict(_) = item
                && item.get("name").is_none_or(|n| n.is(name))
            {
                value = item.get("version").and_then(J::as_str).map(str::to_string);
            }
            locks.insert(lock.into(), resolved(value.as_deref(), lock, unknown));
        }
        if declarations.is_empty() && locks.is_empty() && !crate::py::truthy(&installed) {
            continue;
        }
        let declared = only(&declarations.values().cloned().collect::<Vec<_>>());
        let pinned = only(&locks.values().cloned().collect::<Vec<_>>());
        if !declarations.is_empty() && !crate::py::truthy(&declared) {
            unknown.push(format!("conflicting declarations:{name}"));
        }
        if locks.len() > 1 && !crate::py::truthy(&pinned) {
            unknown.push(format!("conflicting locks:{name}"));
        }
        let truthy = crate::py::truthy;
        if truthy(&installed) && truthy(&pinned) && installed != pinned {
            gaps.push(format!("installed differs from lock:{name}"));
        }
        if truthy(&installed) && truthy(&result["receipt"]) && installed != result["receipt"] {
            gaps.push(format!("applied differs from installed:{name}"));
        }
        if truthy(&declared)
            && truthy(&pinned)
            && declared.as_str().is_some_and(version_match)
            && declared != pinned
        {
            gaps.push(format!("declaration differs from lock:{name}"));
        }
        packages.insert(
            (*name).into(),
            json!({"declarations": declarations, "locks": locks, "declared": declared,
                   "pinned": pinned, "installed": installed}),
        );
    }
    if packages.len() > 1 {
        unknown.push("multiple Lisa packages".into());
    }
    for path in ["bun.lockb", "yarn.lock", "pnpm-lock.yaml"] {
        if lookup(snapshot, path).is_some() {
            unknown.push(format!("unresolved version source:{path}"));
        }
    }
    let single = if packages.len() == 1 {
        packages
            .values()
            .next()
            .cloned()
            .unwrap_or_else(|| json!({}))
    } else {
        json!({})
    };
    result.insert("packages".into(), Value::Object(packages));
    result.insert("version_gaps".into(), json!(gaps));
    result.insert("installed_files".into(), Value::Object(installed_files));
    for k in ["declared", "pinned", "installed"] {
        result.insert(k.into(), single.get(k).cloned().unwrap_or(Value::Null));
    }
    Ok(Value::Object(result))
}

#[rustfmt::skip]
const WORD: &[(u32, u32)] = &[
// Generated by engine-rs/mw-engine/tests/vectors/unicode_tables.py word (Python 3.14.3, Unicode 16.0.0).
    (0x30, 0x39), (0x41, 0x5a), (0x5f, 0x5f), (0x61, 0x7a), (0xaa, 0xaa), (0xb2, 0xb3),
    (0xb5, 0xb5), (0xb9, 0xba), (0xbc, 0xbe), (0xc0, 0xd6), (0xd8, 0xf6), (0xf8, 0x2c1),
    (0x2c6, 0x2d1), (0x2e0, 0x2e4), (0x2ec, 0x2ec), (0x2ee, 0x2ee), (0x370, 0x374), (0x376, 0x377),
    (0x37a, 0x37d), (0x37f, 0x37f), (0x386, 0x386), (0x388, 0x38a), (0x38c, 0x38c), (0x38e, 0x3a1),
    (0x3a3, 0x3f5), (0x3f7, 0x481), (0x48a, 0x52f), (0x531, 0x556), (0x559, 0x559), (0x560, 0x588),
    (0x5d0, 0x5ea), (0x5ef, 0x5f2), (0x620, 0x64a), (0x660, 0x669), (0x66e, 0x66f), (0x671, 0x6d3),
    (0x6d5, 0x6d5), (0x6e5, 0x6e6), (0x6ee, 0x6fc), (0x6ff, 0x6ff), (0x710, 0x710), (0x712, 0x72f),
    (0x74d, 0x7a5), (0x7b1, 0x7b1), (0x7c0, 0x7ea), (0x7f4, 0x7f5), (0x7fa, 0x7fa), (0x800, 0x815),
    (0x81a, 0x81a), (0x824, 0x824), (0x828, 0x828), (0x840, 0x858), (0x860, 0x86a), (0x870, 0x887),
    (0x889, 0x88e), (0x8a0, 0x8c9), (0x904, 0x939), (0x93d, 0x93d), (0x950, 0x950), (0x958, 0x961),
    (0x966, 0x96f), (0x971, 0x980), (0x985, 0x98c), (0x98f, 0x990), (0x993, 0x9a8), (0x9aa, 0x9b0),
    (0x9b2, 0x9b2), (0x9b6, 0x9b9), (0x9bd, 0x9bd), (0x9ce, 0x9ce), (0x9dc, 0x9dd), (0x9df, 0x9e1),
    (0x9e6, 0x9f1), (0x9f4, 0x9f9), (0x9fc, 0x9fc), (0xa05, 0xa0a), (0xa0f, 0xa10), (0xa13, 0xa28),
    (0xa2a, 0xa30), (0xa32, 0xa33), (0xa35, 0xa36), (0xa38, 0xa39), (0xa59, 0xa5c), (0xa5e, 0xa5e),
    (0xa66, 0xa6f), (0xa72, 0xa74), (0xa85, 0xa8d), (0xa8f, 0xa91), (0xa93, 0xaa8), (0xaaa, 0xab0),
    (0xab2, 0xab3), (0xab5, 0xab9), (0xabd, 0xabd), (0xad0, 0xad0), (0xae0, 0xae1), (0xae6, 0xaef),
    (0xaf9, 0xaf9), (0xb05, 0xb0c), (0xb0f, 0xb10), (0xb13, 0xb28), (0xb2a, 0xb30), (0xb32, 0xb33),
    (0xb35, 0xb39), (0xb3d, 0xb3d), (0xb5c, 0xb5d), (0xb5f, 0xb61), (0xb66, 0xb6f), (0xb71, 0xb77),
    (0xb83, 0xb83), (0xb85, 0xb8a), (0xb8e, 0xb90), (0xb92, 0xb95), (0xb99, 0xb9a), (0xb9c, 0xb9c),
    (0xb9e, 0xb9f), (0xba3, 0xba4), (0xba8, 0xbaa), (0xbae, 0xbb9), (0xbd0, 0xbd0), (0xbe6, 0xbf2),
    (0xc05, 0xc0c), (0xc0e, 0xc10), (0xc12, 0xc28), (0xc2a, 0xc39), (0xc3d, 0xc3d), (0xc58, 0xc5a),
    (0xc5d, 0xc5d), (0xc60, 0xc61), (0xc66, 0xc6f), (0xc78, 0xc7e), (0xc80, 0xc80), (0xc85, 0xc8c),
    (0xc8e, 0xc90), (0xc92, 0xca8), (0xcaa, 0xcb3), (0xcb5, 0xcb9), (0xcbd, 0xcbd), (0xcdd, 0xcde),
    (0xce0, 0xce1), (0xce6, 0xcef), (0xcf1, 0xcf2), (0xd04, 0xd0c), (0xd0e, 0xd10), (0xd12, 0xd3a),
    (0xd3d, 0xd3d), (0xd4e, 0xd4e), (0xd54, 0xd56), (0xd58, 0xd61), (0xd66, 0xd78), (0xd7a, 0xd7f),
    (0xd85, 0xd96), (0xd9a, 0xdb1), (0xdb3, 0xdbb), (0xdbd, 0xdbd), (0xdc0, 0xdc6), (0xde6, 0xdef),
    (0xe01, 0xe30), (0xe32, 0xe33), (0xe40, 0xe46), (0xe50, 0xe59), (0xe81, 0xe82), (0xe84, 0xe84),
    (0xe86, 0xe8a), (0xe8c, 0xea3), (0xea5, 0xea5), (0xea7, 0xeb0), (0xeb2, 0xeb3), (0xebd, 0xebd),
    (0xec0, 0xec4), (0xec6, 0xec6), (0xed0, 0xed9), (0xedc, 0xedf), (0xf00, 0xf00), (0xf20, 0xf33),
    (0xf40, 0xf47), (0xf49, 0xf6c), (0xf88, 0xf8c), (0x1000, 0x102a), (0x103f, 0x1049), (0x1050, 0x1055),
    (0x105a, 0x105d), (0x1061, 0x1061), (0x1065, 0x1066), (0x106e, 0x1070), (0x1075, 0x1081), (0x108e, 0x108e),
    (0x1090, 0x1099), (0x10a0, 0x10c5), (0x10c7, 0x10c7), (0x10cd, 0x10cd), (0x10d0, 0x10fa), (0x10fc, 0x1248),
    (0x124a, 0x124d), (0x1250, 0x1256), (0x1258, 0x1258), (0x125a, 0x125d), (0x1260, 0x1288), (0x128a, 0x128d),
    (0x1290, 0x12b0), (0x12b2, 0x12b5), (0x12b8, 0x12be), (0x12c0, 0x12c0), (0x12c2, 0x12c5), (0x12c8, 0x12d6),
    (0x12d8, 0x1310), (0x1312, 0x1315), (0x1318, 0x135a), (0x1369, 0x137c), (0x1380, 0x138f), (0x13a0, 0x13f5),
    (0x13f8, 0x13fd), (0x1401, 0x166c), (0x166f, 0x167f), (0x1681, 0x169a), (0x16a0, 0x16ea), (0x16ee, 0x16f8),
    (0x1700, 0x1711), (0x171f, 0x1731), (0x1740, 0x1751), (0x1760, 0x176c), (0x176e, 0x1770), (0x1780, 0x17b3),
    (0x17d7, 0x17d7), (0x17dc, 0x17dc), (0x17e0, 0x17e9), (0x17f0, 0x17f9), (0x1810, 0x1819), (0x1820, 0x1878),
    (0x1880, 0x1884), (0x1887, 0x18a8), (0x18aa, 0x18aa), (0x18b0, 0x18f5), (0x1900, 0x191e), (0x1946, 0x196d),
    (0x1970, 0x1974), (0x1980, 0x19ab), (0x19b0, 0x19c9), (0x19d0, 0x19da), (0x1a00, 0x1a16), (0x1a20, 0x1a54),
    (0x1a80, 0x1a89), (0x1a90, 0x1a99), (0x1aa7, 0x1aa7), (0x1b05, 0x1b33), (0x1b45, 0x1b4c), (0x1b50, 0x1b59),
    (0x1b83, 0x1ba0), (0x1bae, 0x1be5), (0x1c00, 0x1c23), (0x1c40, 0x1c49), (0x1c4d, 0x1c7d), (0x1c80, 0x1c8a),
    (0x1c90, 0x1cba), (0x1cbd, 0x1cbf), (0x1ce9, 0x1cec), (0x1cee, 0x1cf3), (0x1cf5, 0x1cf6), (0x1cfa, 0x1cfa),
    (0x1d00, 0x1dbf), (0x1e00, 0x1f15), (0x1f18, 0x1f1d), (0x1f20, 0x1f45), (0x1f48, 0x1f4d), (0x1f50, 0x1f57),
    (0x1f59, 0x1f59), (0x1f5b, 0x1f5b), (0x1f5d, 0x1f5d), (0x1f5f, 0x1f7d), (0x1f80, 0x1fb4), (0x1fb6, 0x1fbc),
    (0x1fbe, 0x1fbe), (0x1fc2, 0x1fc4), (0x1fc6, 0x1fcc), (0x1fd0, 0x1fd3), (0x1fd6, 0x1fdb), (0x1fe0, 0x1fec),
    (0x1ff2, 0x1ff4), (0x1ff6, 0x1ffc), (0x2070, 0x2071), (0x2074, 0x2079), (0x207f, 0x2089), (0x2090, 0x209c),
    (0x2102, 0x2102), (0x2107, 0x2107), (0x210a, 0x2113), (0x2115, 0x2115), (0x2119, 0x211d), (0x2124, 0x2124),
    (0x2126, 0x2126), (0x2128, 0x2128), (0x212a, 0x212d), (0x212f, 0x2139), (0x213c, 0x213f), (0x2145, 0x2149),
    (0x214e, 0x214e), (0x2150, 0x2189), (0x2460, 0x249b), (0x24ea, 0x24ff), (0x2776, 0x2793), (0x2c00, 0x2ce4),
    (0x2ceb, 0x2cee), (0x2cf2, 0x2cf3), (0x2cfd, 0x2cfd), (0x2d00, 0x2d25), (0x2d27, 0x2d27), (0x2d2d, 0x2d2d),
    (0x2d30, 0x2d67), (0x2d6f, 0x2d6f), (0x2d80, 0x2d96), (0x2da0, 0x2da6), (0x2da8, 0x2dae), (0x2db0, 0x2db6),
    (0x2db8, 0x2dbe), (0x2dc0, 0x2dc6), (0x2dc8, 0x2dce), (0x2dd0, 0x2dd6), (0x2dd8, 0x2dde), (0x2e2f, 0x2e2f),
    (0x3005, 0x3007), (0x3021, 0x3029), (0x3031, 0x3035), (0x3038, 0x303c), (0x3041, 0x3096), (0x309d, 0x309f),
    (0x30a1, 0x30fa), (0x30fc, 0x30ff), (0x3105, 0x312f), (0x3131, 0x318e), (0x3192, 0x3195), (0x31a0, 0x31bf),
    (0x31f0, 0x31ff), (0x3220, 0x3229), (0x3248, 0x324f), (0x3251, 0x325f), (0x3280, 0x3289), (0x32b1, 0x32bf),
    (0x3400, 0x4dbf), (0x4e00, 0xa48c), (0xa4d0, 0xa4fd), (0xa500, 0xa60c), (0xa610, 0xa62b), (0xa640, 0xa66e),
    (0xa67f, 0xa69d), (0xa6a0, 0xa6ef), (0xa717, 0xa71f), (0xa722, 0xa788), (0xa78b, 0xa7cd), (0xa7d0, 0xa7d1),
    (0xa7d3, 0xa7d3), (0xa7d5, 0xa7dc), (0xa7f2, 0xa801), (0xa803, 0xa805), (0xa807, 0xa80a), (0xa80c, 0xa822),
    (0xa830, 0xa835), (0xa840, 0xa873), (0xa882, 0xa8b3), (0xa8d0, 0xa8d9), (0xa8f2, 0xa8f7), (0xa8fb, 0xa8fb),
    (0xa8fd, 0xa8fe), (0xa900, 0xa925), (0xa930, 0xa946), (0xa960, 0xa97c), (0xa984, 0xa9b2), (0xa9cf, 0xa9d9),
    (0xa9e0, 0xa9e4), (0xa9e6, 0xa9fe), (0xaa00, 0xaa28), (0xaa40, 0xaa42), (0xaa44, 0xaa4b), (0xaa50, 0xaa59),
    (0xaa60, 0xaa76), (0xaa7a, 0xaa7a), (0xaa7e, 0xaaaf), (0xaab1, 0xaab1), (0xaab5, 0xaab6), (0xaab9, 0xaabd),
    (0xaac0, 0xaac0), (0xaac2, 0xaac2), (0xaadb, 0xaadd), (0xaae0, 0xaaea), (0xaaf2, 0xaaf4), (0xab01, 0xab06),
    (0xab09, 0xab0e), (0xab11, 0xab16), (0xab20, 0xab26), (0xab28, 0xab2e), (0xab30, 0xab5a), (0xab5c, 0xab69),
    (0xab70, 0xabe2), (0xabf0, 0xabf9), (0xac00, 0xd7a3), (0xd7b0, 0xd7c6), (0xd7cb, 0xd7fb), (0xf900, 0xfa6d),
    (0xfa70, 0xfad9), (0xfb00, 0xfb06), (0xfb13, 0xfb17), (0xfb1d, 0xfb1d), (0xfb1f, 0xfb28), (0xfb2a, 0xfb36),
    (0xfb38, 0xfb3c), (0xfb3e, 0xfb3e), (0xfb40, 0xfb41), (0xfb43, 0xfb44), (0xfb46, 0xfbb1), (0xfbd3, 0xfd3d),
    (0xfd50, 0xfd8f), (0xfd92, 0xfdc7), (0xfdf0, 0xfdfb), (0xfe70, 0xfe74), (0xfe76, 0xfefc), (0xff10, 0xff19),
    (0xff21, 0xff3a), (0xff41, 0xff5a), (0xff66, 0xffbe), (0xffc2, 0xffc7), (0xffca, 0xffcf), (0xffd2, 0xffd7),
    (0xffda, 0xffdc), (0x10000, 0x1000b), (0x1000d, 0x10026), (0x10028, 0x1003a), (0x1003c, 0x1003d), (0x1003f, 0x1004d),
    (0x10050, 0x1005d), (0x10080, 0x100fa), (0x10107, 0x10133), (0x10140, 0x10178), (0x1018a, 0x1018b), (0x10280, 0x1029c),
    (0x102a0, 0x102d0), (0x102e1, 0x102fb), (0x10300, 0x10323), (0x1032d, 0x1034a), (0x10350, 0x10375), (0x10380, 0x1039d),
    (0x103a0, 0x103c3), (0x103c8, 0x103cf), (0x103d1, 0x103d5), (0x10400, 0x1049d), (0x104a0, 0x104a9), (0x104b0, 0x104d3),
    (0x104d8, 0x104fb), (0x10500, 0x10527), (0x10530, 0x10563), (0x10570, 0x1057a), (0x1057c, 0x1058a), (0x1058c, 0x10592),
    (0x10594, 0x10595), (0x10597, 0x105a1), (0x105a3, 0x105b1), (0x105b3, 0x105b9), (0x105bb, 0x105bc), (0x105c0, 0x105f3),
    (0x10600, 0x10736), (0x10740, 0x10755), (0x10760, 0x10767), (0x10780, 0x10785), (0x10787, 0x107b0), (0x107b2, 0x107ba),
    (0x10800, 0x10805), (0x10808, 0x10808), (0x1080a, 0x10835), (0x10837, 0x10838), (0x1083c, 0x1083c), (0x1083f, 0x10855),
    (0x10858, 0x10876), (0x10879, 0x1089e), (0x108a7, 0x108af), (0x108e0, 0x108f2), (0x108f4, 0x108f5), (0x108fb, 0x1091b),
    (0x10920, 0x10939), (0x10980, 0x109b7), (0x109bc, 0x109cf), (0x109d2, 0x10a00), (0x10a10, 0x10a13), (0x10a15, 0x10a17),
    (0x10a19, 0x10a35), (0x10a40, 0x10a48), (0x10a60, 0x10a7e), (0x10a80, 0x10a9f), (0x10ac0, 0x10ac7), (0x10ac9, 0x10ae4),
    (0x10aeb, 0x10aef), (0x10b00, 0x10b35), (0x10b40, 0x10b55), (0x10b58, 0x10b72), (0x10b78, 0x10b91), (0x10ba9, 0x10baf),
    (0x10c00, 0x10c48), (0x10c80, 0x10cb2), (0x10cc0, 0x10cf2), (0x10cfa, 0x10d23), (0x10d30, 0x10d39), (0x10d40, 0x10d65),
    (0x10d6f, 0x10d85), (0x10e60, 0x10e7e), (0x10e80, 0x10ea9), (0x10eb0, 0x10eb1), (0x10ec2, 0x10ec4), (0x10f00, 0x10f27),
    (0x10f30, 0x10f45), (0x10f51, 0x10f54), (0x10f70, 0x10f81), (0x10fb0, 0x10fcb), (0x10fe0, 0x10ff6), (0x11003, 0x11037),
    (0x11052, 0x1106f), (0x11071, 0x11072), (0x11075, 0x11075), (0x11083, 0x110af), (0x110d0, 0x110e8), (0x110f0, 0x110f9),
    (0x11103, 0x11126), (0x11136, 0x1113f), (0x11144, 0x11144), (0x11147, 0x11147), (0x11150, 0x11172), (0x11176, 0x11176),
    (0x11183, 0x111b2), (0x111c1, 0x111c4), (0x111d0, 0x111da), (0x111dc, 0x111dc), (0x111e1, 0x111f4), (0x11200, 0x11211),
    (0x11213, 0x1122b), (0x1123f, 0x11240), (0x11280, 0x11286), (0x11288, 0x11288), (0x1128a, 0x1128d), (0x1128f, 0x1129d),
    (0x1129f, 0x112a8), (0x112b0, 0x112de), (0x112f0, 0x112f9), (0x11305, 0x1130c), (0x1130f, 0x11310), (0x11313, 0x11328),
    (0x1132a, 0x11330), (0x11332, 0x11333), (0x11335, 0x11339), (0x1133d, 0x1133d), (0x11350, 0x11350), (0x1135d, 0x11361),
    (0x11380, 0x11389), (0x1138b, 0x1138b), (0x1138e, 0x1138e), (0x11390, 0x113b5), (0x113b7, 0x113b7), (0x113d1, 0x113d1),
    (0x113d3, 0x113d3), (0x11400, 0x11434), (0x11447, 0x1144a), (0x11450, 0x11459), (0x1145f, 0x11461), (0x11480, 0x114af),
    (0x114c4, 0x114c5), (0x114c7, 0x114c7), (0x114d0, 0x114d9), (0x11580, 0x115ae), (0x115d8, 0x115db), (0x11600, 0x1162f),
    (0x11644, 0x11644), (0x11650, 0x11659), (0x11680, 0x116aa), (0x116b8, 0x116b8), (0x116c0, 0x116c9), (0x116d0, 0x116e3),
    (0x11700, 0x1171a), (0x11730, 0x1173b), (0x11740, 0x11746), (0x11800, 0x1182b), (0x118a0, 0x118f2), (0x118ff, 0x11906),
    (0x11909, 0x11909), (0x1190c, 0x11913), (0x11915, 0x11916), (0x11918, 0x1192f), (0x1193f, 0x1193f), (0x11941, 0x11941),
    (0x11950, 0x11959), (0x119a0, 0x119a7), (0x119aa, 0x119d0), (0x119e1, 0x119e1), (0x119e3, 0x119e3), (0x11a00, 0x11a00),
    (0x11a0b, 0x11a32), (0x11a3a, 0x11a3a), (0x11a50, 0x11a50), (0x11a5c, 0x11a89), (0x11a9d, 0x11a9d), (0x11ab0, 0x11af8),
    (0x11bc0, 0x11be0), (0x11bf0, 0x11bf9), (0x11c00, 0x11c08), (0x11c0a, 0x11c2e), (0x11c40, 0x11c40), (0x11c50, 0x11c6c),
    (0x11c72, 0x11c8f), (0x11d00, 0x11d06), (0x11d08, 0x11d09), (0x11d0b, 0x11d30), (0x11d46, 0x11d46), (0x11d50, 0x11d59),
    (0x11d60, 0x11d65), (0x11d67, 0x11d68), (0x11d6a, 0x11d89), (0x11d98, 0x11d98), (0x11da0, 0x11da9), (0x11ee0, 0x11ef2),
    (0x11f02, 0x11f02), (0x11f04, 0x11f10), (0x11f12, 0x11f33), (0x11f50, 0x11f59), (0x11fb0, 0x11fb0), (0x11fc0, 0x11fd4),
    (0x12000, 0x12399), (0x12400, 0x1246e), (0x12480, 0x12543), (0x12f90, 0x12ff0), (0x13000, 0x1342f), (0x13441, 0x13446),
    (0x13460, 0x143fa), (0x14400, 0x14646), (0x16100, 0x1611d), (0x16130, 0x16139), (0x16800, 0x16a38), (0x16a40, 0x16a5e),
    (0x16a60, 0x16a69), (0x16a70, 0x16abe), (0x16ac0, 0x16ac9), (0x16ad0, 0x16aed), (0x16b00, 0x16b2f), (0x16b40, 0x16b43),
    (0x16b50, 0x16b59), (0x16b5b, 0x16b61), (0x16b63, 0x16b77), (0x16b7d, 0x16b8f), (0x16d40, 0x16d6c), (0x16d70, 0x16d79),
    (0x16e40, 0x16e96), (0x16f00, 0x16f4a), (0x16f50, 0x16f50), (0x16f93, 0x16f9f), (0x16fe0, 0x16fe1), (0x16fe3, 0x16fe3),
    (0x17000, 0x187f7), (0x18800, 0x18cd5), (0x18cff, 0x18d08), (0x1aff0, 0x1aff3), (0x1aff5, 0x1affb), (0x1affd, 0x1affe),
    (0x1b000, 0x1b122), (0x1b132, 0x1b132), (0x1b150, 0x1b152), (0x1b155, 0x1b155), (0x1b164, 0x1b167), (0x1b170, 0x1b2fb),
    (0x1bc00, 0x1bc6a), (0x1bc70, 0x1bc7c), (0x1bc80, 0x1bc88), (0x1bc90, 0x1bc99), (0x1ccf0, 0x1ccf9), (0x1d2c0, 0x1d2d3),
    (0x1d2e0, 0x1d2f3), (0x1d360, 0x1d378), (0x1d400, 0x1d454), (0x1d456, 0x1d49c), (0x1d49e, 0x1d49f), (0x1d4a2, 0x1d4a2),
    (0x1d4a5, 0x1d4a6), (0x1d4a9, 0x1d4ac), (0x1d4ae, 0x1d4b9), (0x1d4bb, 0x1d4bb), (0x1d4bd, 0x1d4c3), (0x1d4c5, 0x1d505),
    (0x1d507, 0x1d50a), (0x1d50d, 0x1d514), (0x1d516, 0x1d51c), (0x1d51e, 0x1d539), (0x1d53b, 0x1d53e), (0x1d540, 0x1d544),
    (0x1d546, 0x1d546), (0x1d54a, 0x1d550), (0x1d552, 0x1d6a5), (0x1d6a8, 0x1d6c0), (0x1d6c2, 0x1d6da), (0x1d6dc, 0x1d6fa),
    (0x1d6fc, 0x1d714), (0x1d716, 0x1d734), (0x1d736, 0x1d74e), (0x1d750, 0x1d76e), (0x1d770, 0x1d788), (0x1d78a, 0x1d7a8),
    (0x1d7aa, 0x1d7c2), (0x1d7c4, 0x1d7cb), (0x1d7ce, 0x1d7ff), (0x1df00, 0x1df1e), (0x1df25, 0x1df2a), (0x1e030, 0x1e06d),
    (0x1e100, 0x1e12c), (0x1e137, 0x1e13d), (0x1e140, 0x1e149), (0x1e14e, 0x1e14e), (0x1e290, 0x1e2ad), (0x1e2c0, 0x1e2eb),
    (0x1e2f0, 0x1e2f9), (0x1e4d0, 0x1e4eb), (0x1e4f0, 0x1e4f9), (0x1e5d0, 0x1e5ed), (0x1e5f0, 0x1e5fa), (0x1e7e0, 0x1e7e6),
    (0x1e7e8, 0x1e7eb), (0x1e7ed, 0x1e7ee), (0x1e7f0, 0x1e7fe), (0x1e800, 0x1e8c4), (0x1e8c7, 0x1e8cf), (0x1e900, 0x1e943),
    (0x1e94b, 0x1e94b), (0x1e950, 0x1e959), (0x1ec71, 0x1ecab), (0x1ecad, 0x1ecaf), (0x1ecb1, 0x1ecb4), (0x1ed01, 0x1ed2d),
    (0x1ed2f, 0x1ed3d), (0x1ee00, 0x1ee03), (0x1ee05, 0x1ee1f), (0x1ee21, 0x1ee22), (0x1ee24, 0x1ee24), (0x1ee27, 0x1ee27),
    (0x1ee29, 0x1ee32), (0x1ee34, 0x1ee37), (0x1ee39, 0x1ee39), (0x1ee3b, 0x1ee3b), (0x1ee42, 0x1ee42), (0x1ee47, 0x1ee47),
    (0x1ee49, 0x1ee49), (0x1ee4b, 0x1ee4b), (0x1ee4d, 0x1ee4f), (0x1ee51, 0x1ee52), (0x1ee54, 0x1ee54), (0x1ee57, 0x1ee57),
    (0x1ee59, 0x1ee59), (0x1ee5b, 0x1ee5b), (0x1ee5d, 0x1ee5d), (0x1ee5f, 0x1ee5f), (0x1ee61, 0x1ee62), (0x1ee64, 0x1ee64),
    (0x1ee67, 0x1ee6a), (0x1ee6c, 0x1ee72), (0x1ee74, 0x1ee77), (0x1ee79, 0x1ee7c), (0x1ee7e, 0x1ee7e), (0x1ee80, 0x1ee89),
    (0x1ee8b, 0x1ee9b), (0x1eea1, 0x1eea3), (0x1eea5, 0x1eea9), (0x1eeab, 0x1eebb), (0x1f100, 0x1f10c), (0x1fbf0, 0x1fbf9),
    (0x20000, 0x2a6df), (0x2a700, 0x2b739), (0x2b740, 0x2b81d), (0x2b820, 0x2cea1), (0x2ceb0, 0x2ebe0), (0x2ebf0, 0x2ee5d),
    (0x2f800, 0x2fa1d), (0x30000, 0x3134a), (0x31350, 0x323af),
];
