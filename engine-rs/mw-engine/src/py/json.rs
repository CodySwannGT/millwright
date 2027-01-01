//! `json.loads` for text Rust may not represent exactly.
//!
//! serde_json parses the same grammar as Python for the JSON the engine writes. Python also accepts
//! `NaN`, `Infinity`, `-Infinity`, lone surrogate escapes, integers of any size and nesting up to
//! the interpreter's recursion limit. Those inputs are reported as `Loads::Unrepresentable` so the
//! caller can hand the request to Python before any effect, or treat it as Python treats a parse
//! failure when an effect has already happened.

use serde_json::Value;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Loads {
    /// Python raises too: the exception's type name (`JSONDecodeError`, `UnicodeDecodeError`).
    Invalid(&'static str),
    /// Python parses this, but not into a value Rust holds exactly.
    Unrepresentable,
}

/// `json.loads(data)` for bytes (UTF-8, with an optional UTF-8 byte order mark).
pub fn loads(data: &[u8]) -> Result<Value, Loads> {
    // json.detect_encoding: UTF-16 and UTF-32 input starts with a zero byte in the first four.
    if data.iter().take(4).any(|b| *b == 0)
        || data.starts_with(&[0xff, 0xfe])
        || data.starts_with(&[0xfe, 0xff])
    {
        return Err(Loads::Unrepresentable);
    }
    let data = data.strip_prefix(&[0xef, 0xbb, 0xbf]).unwrap_or(data);
    let text = std::str::from_utf8(data).map_err(|_| Loads::Invalid("UnicodeDecodeError"))?;
    loads_str(text)
}

/// `json.loads(text)` for a string. A leading byte order mark is an error here, as in Python.
pub fn loads_str(text: &str) -> Result<Value, Loads> {
    if text.starts_with('\u{feff}') {
        return Err(Loads::Invalid("JSONDecodeError"));
    }
    match serde_json::from_str::<Value>(text) {
        Ok(v) => {
            if wide_integer(text) {
                Err(Loads::Unrepresentable)
            } else {
                Ok(v)
            }
        }
        Err(e) => {
            let m = e.to_string();
            if m.contains("recursion limit")
                || m.contains("surrogate")
                || surrogate_escape(text)
                || m.contains("number out of range")
                || text.contains("NaN")
                || text.contains("Infinity")
            {
                Err(Loads::Unrepresentable)
            } else {
                Err(Loads::Invalid("JSONDecodeError"))
            }
        }
    }
}

/// `json.JSONDecoder().raw_decode(text)`: the first value in the text and the byte where it
/// ends. Like Python's, it takes no whitespace before the value.
pub fn raw_decode(text: &str) -> Result<(Value, usize), Loads> {
    if text.starts_with([' ', '\t', '\n', '\r']) {
        return Err(Loads::Invalid("JSONDecodeError"));
    }
    let mut values = serde_json::Deserializer::from_str(text).into_iter::<Value>();
    match values.next() {
        Some(Ok(_)) => {
            let end = values.byte_offset();
            Ok((loads_str(&text[..end])?, end))
        }
        // The same text alone says why it cannot be read.
        Some(Err(_)) | None => Err(loads_str(text)
            .err()
            .unwrap_or(Loads::Invalid("JSONDecodeError"))),
    }
}

/// Does the text hold a `\\uD800`-`\\uDFFF` escape (Python accepts unpaired ones)?
fn surrogate_escape(text: &str) -> bool {
    let b = text.as_bytes();
    (0..b.len().saturating_sub(3)).any(|i| {
        b[i] == b'\\'
            && b[i + 1] == b'u'
            && matches!(b[i + 2], b'd' | b'D')
            && matches!(b[i + 3], b'8' | b'9' | b'a'..=b'f' | b'A'..=b'F')
    })
}

/// Does the text hold an integer literal outside 64 bits, which Python keeps exact?
fn wide_integer(text: &str) -> bool {
    let b = text.as_bytes();
    let mut i = 0;
    let mut in_string = false;
    while i < b.len() {
        let c = b[i];
        if in_string {
            match c {
                b'\\' => i += 1,
                b'"' => in_string = false,
                _ => {}
            }
            i += 1;
            continue;
        }
        if c == b'"' {
            in_string = true;
            i += 1;
            continue;
        }
        if c == b'-' || c.is_ascii_digit() {
            let start = i;
            i += 1;
            while i < b.len()
                && (b[i].is_ascii_digit() || matches!(b[i], b'.' | b'e' | b'E' | b'+' | b'-'))
            {
                i += 1;
            }
            let literal = &text[start..i];
            if !literal.contains(['.', 'e', 'E']) {
                let digits = literal.trim_start_matches('-');
                let fits = if literal.starts_with('-') {
                    literal.parse::<i64>().is_ok()
                } else {
                    digits.parse::<u64>().is_ok()
                };
                if !fits {
                    return true;
                }
            }
            continue;
        }
        i += 1;
    }
    false
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn python_json_edges() {
        assert_eq!(loads(b"{\"a\": [1, 2.5]}").unwrap(), json!({"a": [1, 2.5]}));
        assert_eq!(loads(b"\xef\xbb\xbf[]").unwrap(), json!([]));
        assert_eq!(
            loads_str("\u{feff}[]"),
            Err(Loads::Invalid("JSONDecodeError"))
        );
        assert_eq!(loads(b"{"), Err(Loads::Invalid("JSONDecodeError")));
        assert_eq!(loads(b"\xff"), Err(Loads::Invalid("UnicodeDecodeError")));
        assert_eq!(loads(b"[1] x"), Err(Loads::Invalid("JSONDecodeError")));
        for odd in [
            "NaN",
            "[Infinity]",
            "18446744073709551616",
            "-9223372036854775809",
            "\"\\ud800\"",
        ] {
            assert_eq!(loads_str(odd), Err(Loads::Unrepresentable), "{odd}");
        }
        assert_eq!(
            loads_str("[\"18446744073709551616\", -9223372036854775808]").unwrap(),
            json!(["18446744073709551616", -9223372036854775808i64])
        );
        let deep = format!("{}{}", "[".repeat(200), "]".repeat(200));
        assert_eq!(loads_str(&deep), Err(Loads::Unrepresentable));
    }
}

/// `str(e)` of the `json.JSONDecodeError` that `json.loads(text)` raises, as CPython's C scanner
/// words it; `None` when the text parses.
pub fn error_message(text: &str) -> Option<String> {
    let s: Vec<char> = text.chars().collect();
    let (msg, pos) = if s.first() == Some(&'\u{feff}') {
        ("Unexpected UTF-8 BOM (decode using utf-8-sig)", 0)
    } else {
        let start = skip(&s, 0);
        match value(&s, start) {
            Err(e) => e,
            Ok(end) => {
                let end = skip(&s, end);
                if end == s.len() {
                    return None;
                }
                ("Extra data", end)
            }
        }
    };
    let line = s[..pos].iter().filter(|c| **c == '\n').count() + 1;
    let column = match s[..pos].iter().rposition(|c| *c == '\n') {
        Some(i) => pos - i,
        None => pos + 1,
    };
    Some(format!("{msg}: line {line} column {column} (char {pos})"))
}

type Scan = Result<usize, (&'static str, usize)>;

fn skip(s: &[char], mut i: usize) -> usize {
    while i < s.len() && matches!(s[i], ' ' | '\t' | '\n' | '\r') {
        i += 1;
    }
    i
}

fn word(s: &[char], i: usize, w: &str) -> bool {
    let w: Vec<char> = w.chars().collect();
    s.len() >= i + w.len() && s[i..i + w.len()] == w[..]
}

/// `scan_once`: the end of the value at `i`, or the error; a failure to start a value is
/// "Expecting value" at `i` (`StopIteration`).
fn value(s: &[char], i: usize) -> Scan {
    let Some(&c) = s.get(i) else {
        return Err(("Expecting value", i));
    };
    match c {
        '"' => string(s, i + 1),
        '{' => object(s, i + 1),
        '[' => array(s, i + 1),
        'n' if word(s, i, "null") => Ok(i + 4),
        't' if word(s, i, "true") => Ok(i + 4),
        'f' if word(s, i, "false") => Ok(i + 5),
        'N' if word(s, i, "NaN") => Ok(i + 3),
        'I' if word(s, i, "Infinity") => Ok(i + 8),
        '-' if word(s, i, "-Infinity") => Ok(i + 9),
        _ => number(s, i),
    }
}

fn number(s: &[char], start: usize) -> Scan {
    let digit = |i: usize| s.get(i).is_some_and(char::is_ascii_digit);
    let mut i = start;
    if s.get(i) == Some(&'-') {
        i += 1;
    }
    match s.get(i) {
        Some('1'..='9') => {
            while digit(i) {
                i += 1;
            }
        }
        Some('0') => i += 1,
        _ => return Err(("Expecting value", start)),
    }
    if s.get(i) == Some(&'.') && digit(i + 1) {
        i += 1;
        while digit(i) {
            i += 1;
        }
    }
    if matches!(s.get(i), Some('e' | 'E')) {
        let e = i;
        i += 1;
        if matches!(s.get(i), Some('+' | '-')) {
            i += 1;
        }
        if digit(i) {
            while digit(i) {
                i += 1;
            }
        } else {
            i = e;
        }
    }
    Ok(i)
}

/// `scanstring` from just after the opening quote.
fn string(s: &[char], end: usize) -> Scan {
    let begin = end - 1;
    let mut i = end;
    loop {
        let Some(&c) = s.get(i) else {
            return Err(("Unterminated string starting at", begin));
        };
        match c {
            '"' => return Ok(i + 1),
            '\\' => {
                i += 1;
                let Some(&e) = s.get(i) else {
                    return Err(("Unterminated string starting at", begin));
                };
                if e != 'u' {
                    if !matches!(e, '"' | '\\' | '/' | 'b' | 'f' | 'n' | 'r' | 't') {
                        return Err(("Invalid \\escape", i - 1));
                    }
                    i += 1;
                    continue;
                }
                i += 1;
                let hex = |from: usize| {
                    s.get(from..from + 4)
                        .filter(|h| h.iter().all(char::is_ascii_hexdigit))
                        .map(|h| {
                            u32::from_str_radix(&h.iter().collect::<String>(), 16).unwrap_or(0)
                        })
                };
                if i + 4 >= s.len() {
                    return Err(("Invalid \\uXXXX escape", i - 1));
                }
                let Some(high) = hex(i) else {
                    return Err(("Invalid \\uXXXX escape", i - 1));
                };
                i += 4;
                if (0xd800..0xdc00).contains(&high)
                    && i + 6 < s.len()
                    && s[i] == '\\'
                    && s[i + 1] == 'u'
                {
                    match hex(i + 2) {
                        Some(low) if (0xdc00..0xe000).contains(&low) => i += 6,
                        Some(_) => {}
                        None => return Err(("Invalid \\uXXXX escape", i + 1)),
                    }
                }
            }
            c if (c as u32) < 0x20 => return Err(("Invalid control character at", i)),
            _ => i += 1,
        }
    }
}

fn object(s: &[char], end: usize) -> Scan {
    let mut i = skip(s, end);
    if s.get(i) == Some(&'}') {
        return Ok(i + 1);
    }
    loop {
        if s.get(i) != Some(&'"') {
            return Err(("Expecting property name enclosed in double quotes", i));
        }
        i = skip(s, string(s, i + 1)?);
        if s.get(i) != Some(&':') {
            return Err(("Expecting ':' delimiter", i));
        }
        i = skip(s, value(s, skip(s, i + 1))?);
        match s.get(i) {
            Some('}') => return Ok(i + 1),
            Some(',') => {}
            _ => return Err(("Expecting ',' delimiter", i)),
        }
        let comma = i;
        i = skip(s, i + 1);
        if s.get(i) == Some(&'}') {
            return Err(("Illegal trailing comma before end of object", comma));
        }
    }
}

fn array(s: &[char], end: usize) -> Scan {
    let mut i = skip(s, end);
    if s.get(i) == Some(&']') {
        return Ok(i + 1);
    }
    loop {
        i = skip(s, value(s, i)?);
        match s.get(i) {
            Some(']') => return Ok(i + 1),
            Some(',') => {}
            _ => return Err(("Expecting ',' delimiter", i)),
        }
        let comma = i;
        i = skip(s, i + 1);
        if s.get(i) == Some(&']') {
            return Err(("Illegal trailing comma before end of array", comma));
        }
    }
}

#[cfg(test)]
mod message_tests {
    use super::error_message;

    #[test]
    fn decode_messages_match_python() {
        let corpus: Vec<String> = [
            "",
            " ",
            "\n\n  x",
            "{",
            "[",
            "]",
            "}",
            "{]",
            "[}",
            "nul",
            "tru",
            "fals",
            "-",
            "--1",
            "01",
            "1.",
            "1.e5",
            "1e",
            "1e+",
            "-0",
            "1 2",
            "[1 2]",
            "[1,]",
            "[1,,2]",
            "[,1]",
            "{\"a\"}",
            "{\"a\":}",
            "{\"a\":1,}",
            "{\"a\":1 \"b\":2}",
            "{a:1}",
            "{\"a\" 1}",
            "{\"a\":1,\"b\"",
            "\"abc",
            "\"a\\",
            "\"a\\x\"",
            "\"a\\u12\"",
            "\"a\\u12g4\"",
            "\"a\\u1234",
            "\"a\\u1234\"x",
            "\"\\ud800\\u12\"",
            "\"\\ud800\\uzzzz\"",
            "\"\\ud800\\udc00\"",
            "\"\\ud800x\"",
            "\"a\tb\"",
            "\"a\nb\"",
            "[1,\n2,\n]",
            "{\n\"a\": [1, 2,\n}",
            "\u{feff}{}",
            "{} x",
            "[]]",
            "NaNx",
            "-Inf",
            "Infinity1",
            "[\"\\u00e9\", é]",
            "é",
            "\"é\\q\"",
            "{\"a\":{\"b\":[1,{\"c\":}]}}",
            "[1,\r\n\t]",
            "  {  \"a\"  :  1  ,  }  ",
            "1e5.",
            "0x10",
            "+1",
            ".5",
            "[-]",
            "{\"a\":-}",
            "\"\\",
            "\"\\u",
            "\"\\u1",
            "\"\\u123",
            "\"\\u1234\\",
            "\"\\ud800\\",
            "\"\\ud800\\u",
            "\"\\ud800\\udc0",
            "\"\\ud800\\udc00",
            "null null",
            "true]",
            "{\"version\": 1",
            "ok",
        ]
        .iter()
        .map(|s| s.to_string())
        .collect();
        let code = "import json, sys\nout = []\nfor s in json.load(sys.stdin):\n    try:\n        json.loads(s)\n        out.append(None)\n    except json.JSONDecodeError as e:\n        out.append(str(e))\nprint(json.dumps(out))\n";
        let input = serde_json::to_vec(&corpus).expect("json");
        let dir = std::env::temp_dir();
        let out = crate::ops::twin::run_python(&["-c", code], &input, &dir);
        let want: Vec<Option<String>> = serde_json::from_slice(&out).expect("python output");
        for (text, want) in corpus.iter().zip(&want) {
            assert_eq!(&error_message(text), want, "{text:?}");
        }
    }
}
