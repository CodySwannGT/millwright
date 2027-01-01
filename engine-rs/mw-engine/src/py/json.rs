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
