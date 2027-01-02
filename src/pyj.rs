//! Python values decoded from JSON (`mw_engine::pylib::json::J`) for the ported operator scripts:
//! building them, Python's truthiness, and `json.dumps(v, sort_keys=True, separators=(",", ":"),
//! allow_nan=False)` with ASCII escapes, as `factory_common.encode` and `mcp_stdio.encode` write.

use mw_engine::py;
pub use mw_engine::pylib::json::{J, Num, Options};

/// A text value.
pub fn s(text: &str) -> J {
    J::Str(text.as_bytes().to_vec())
}

/// A dict, in the order given.
pub fn dict(pairs: Vec<(&str, J)>) -> J {
    J::Dict(
        pairs
            .into_iter()
            .map(|(k, v)| (k.as_bytes().to_vec(), v))
            .collect(),
    )
}

/// An int, normalized as the decoder stores one: no trailing zeros (they go in the exponent) and
/// zero unsigned.
pub fn int(n: i64) -> J {
    let text = n.unsigned_abs().to_string();
    let digits = text.trim_end_matches('0');
    if digits.is_empty() {
        return J::Int(Num {
            neg: false,
            digits: "0".into(),
            exp: 0,
        });
    }
    J::Int(Num {
        neg: n < 0,
        digits: digits.into(),
        exp: (text.len() - digits.len()) as i128,
    })
}

/// `bool(v)`.
pub fn truthy(v: &J) -> bool {
    match v {
        J::Null => false,
        J::Bool(b) => *b,
        J::Int(n) | J::Float(n) => n.digits != "0",
        J::Const(_) => true, // NaN and the infinities.
        J::Str(x) => !x.is_empty(),
        J::List(x) => !x.is_empty(),
        J::Dict(x) => !x.is_empty(),
    }
}

/// `isinstance(v, dict)`.
pub fn is_dict(v: &J) -> bool {
    matches!(v, J::Dict(_))
}

/// The keys of a dict, once each, in first-seen order.
pub fn keys(v: &J) -> Vec<&[u8]> {
    let mut out: Vec<&[u8]> = Vec::new();
    if let J::Dict(pairs) = v {
        for (k, _) in pairs {
            if !out.contains(&k.as_slice()) {
                out.push(k);
            }
        }
    }
    out
}

/// `key in v` for a dict.
pub fn has(v: &J, key: &str) -> bool {
    v.get(key).is_some()
}

/// `ValueError` from `json.dumps(..., allow_nan=False)`: a float out of range.
#[derive(Debug)]
pub struct OutOfRange;

/// `json.dumps(v, sort_keys=True, separators=(",", ":"), allow_nan=False)`. Iterative, so the
/// deepest value a reply can hold needs no stack.
pub fn encode(v: &J) -> Result<String, OutOfRange> {
    enum Task<'a> {
        Value(&'a J),
        Key(&'a [u8]),
        Text(&'static str),
    }
    let mut out = String::new();
    let mut stack = vec![Task::Value(v)];
    while let Some(task) = stack.pop() {
        let v = match task {
            Task::Text(t) => {
                out.push_str(t);
                continue;
            }
            Task::Key(k) => {
                string(k, &mut out);
                continue;
            }
            Task::Value(v) => v,
        };
        match v {
            J::Null => out.push_str("null"),
            J::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
            J::Int(n) => {
                if n.neg {
                    out.push('-');
                }
                out.push_str(&n.digits);
                if n.digits != "0" {
                    for _ in 0..n.exp {
                        out.push('0');
                    }
                }
            }
            J::Float(n) => {
                // float(text): correctly rounded, as Rust's parse is.
                let text = format!("{}{}e{}", if n.neg { "-" } else { "" }, n.digits, n.exp);
                let f: f64 = text.parse().map_err(|_| OutOfRange)?;
                if !f.is_finite() {
                    return Err(OutOfRange);
                }
                out.push_str(&py::float_repr(f));
            }
            J::Const(_) => return Err(OutOfRange),
            J::Str(x) => string(x, &mut out),
            J::List(items) => {
                out.push('[');
                stack.push(Task::Text("]"));
                for (i, item) in items.iter().enumerate().rev() {
                    stack.push(Task::Value(item));
                    if i > 0 {
                        stack.push(Task::Text(","));
                    }
                }
            }
            J::Dict(pairs) => {
                // One entry per key, the last value, sorted by code point (which WTF-8 keeps).
                let mut seen: Vec<(&Vec<u8>, &J)> = Vec::new();
                for (k, v) in pairs {
                    match seen.iter_mut().find(|(k2, _)| *k2 == k) {
                        Some(slot) => slot.1 = v,
                        None => seen.push((k, v)),
                    }
                }
                seen.sort_by(|a, b| a.0.cmp(b.0));
                out.push('{');
                stack.push(Task::Text("}"));
                for (i, (k, v)) in seen.into_iter().enumerate().rev() {
                    stack.push(Task::Value(v));
                    stack.push(Task::Text(":"));
                    stack.push(Task::Key(k));
                    if i > 0 {
                        stack.push(Task::Text(","));
                    }
                }
            }
        }
    }
    Ok(out)
}

/// `json.dumps(v, indent=2)` (Python's defaults otherwise: insertion order, `NaN` and the
/// infinities by name, ASCII escapes). A repeated key keeps its first place and its last value,
/// as Python's dict does.
pub fn dumps_indent(v: &J) -> String {
    fn go(v: &J, level: usize, out: &mut String) {
        let pad = |out: &mut String, level: usize| {
            out.push('\n');
            out.push_str(&"  ".repeat(level));
        };
        match v {
            J::Null => out.push_str("null"),
            J::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
            J::Int(n) => {
                if n.neg {
                    out.push('-');
                }
                out.push_str(&n.digits);
                if n.digits != "0" {
                    for _ in 0..n.exp {
                        out.push('0');
                    }
                }
            }
            J::Float(n) => {
                let text = format!("{}{}e{}", if n.neg { "-" } else { "" }, n.digits, n.exp);
                let f: f64 = text.parse().unwrap_or(f64::NAN);
                if f.is_nan() {
                    out.push_str("NaN");
                } else if f.is_infinite() {
                    out.push_str(if f > 0.0 { "Infinity" } else { "-Infinity" });
                } else {
                    out.push_str(&py::float_repr(f));
                }
            }
            J::Const(name) => out.push_str(name),
            J::Str(x) => string(x, out),
            J::List(items) if items.is_empty() => out.push_str("[]"),
            J::List(items) => {
                out.push('[');
                for (i, item) in items.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    pad(out, level + 1);
                    go(item, level + 1, out);
                }
                pad(out, level);
                out.push(']');
            }
            J::Dict(pairs) if pairs.is_empty() => out.push_str("{}"),
            J::Dict(pairs) => {
                let mut seen: Vec<(&Vec<u8>, &J)> = Vec::new();
                for (k, v) in pairs {
                    match seen.iter_mut().find(|(k2, _)| *k2 == k) {
                        Some(slot) => slot.1 = v,
                        None => seen.push((k, v)),
                    }
                }
                out.push('{');
                for (i, (k, v)) in seen.into_iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    pad(out, level + 1);
                    string(k, out);
                    out.push_str(": ");
                    go(v, level + 1, out);
                }
                pad(out, level);
                out.push('}');
            }
        }
    }
    let mut out = String::new();
    go(v, 0, &mut out);
    out
}

/// A JSON string with `ensure_ascii`: only space through `~` stay as they are.
fn string(x: &[u8], out: &mut String) {
    out.push('"');
    let mut i = 0;
    while i < x.len() {
        // WTF-8: UTF-8 that may also hold lone surrogates as three-byte sequences.
        let b = x[i];
        let (cp, n) = if b < 0x80 {
            (u32::from(b), 1)
        } else if b < 0xe0 {
            ((u32::from(b & 0x1f) << 6) | u32::from(x[i + 1] & 0x3f), 2)
        } else if b < 0xf0 {
            (
                (u32::from(b & 0x0f) << 12)
                    | (u32::from(x[i + 1] & 0x3f) << 6)
                    | u32::from(x[i + 2] & 0x3f),
                3,
            )
        } else {
            (
                (u32::from(b & 0x07) << 18)
                    | (u32::from(x[i + 1] & 0x3f) << 12)
                    | (u32::from(x[i + 2] & 0x3f) << 6)
                    | u32::from(x[i + 3] & 0x3f),
                4,
            )
        };
        i += n;
        match cp {
            0x22 => out.push_str("\\\""),
            0x5c => out.push_str("\\\\"),
            0x0a => out.push_str("\\n"),
            0x0d => out.push_str("\\r"),
            0x09 => out.push_str("\\t"),
            0x08 => out.push_str("\\b"),
            0x0c => out.push_str("\\f"),
            0x20..=0x7e => out.push(char::from(cp as u8)),
            0x10000.. => {
                let v = cp - 0x10000;
                out.push_str(&format!(
                    "\\u{:04x}\\u{:04x}",
                    0xd800 + (v >> 10),
                    0xdc00 + (v & 0x3ff)
                ));
            }
            _ => out.push_str(&format!("\\u{cp:04x}")),
        }
    }
    out.push('"');
}

/// The serde value that holds `j` exactly, for the engine's ports: `None` for an integer beyond
/// 64 bits, a lone surrogate, `NaN` or an infinity, or nesting deeper than 512.
pub fn exact(j: &J) -> Option<serde_json::Value> {
    use serde_json::Value;
    fn go(j: &J, depth: usize) -> Option<Value> {
        if depth > 512 {
            return None;
        }
        Some(match j {
            J::Null => Value::Null,
            J::Bool(b) => Value::Bool(*b),
            J::Int(n) => {
                let text = format!(
                    "{}{}{}",
                    if n.neg { "-" } else { "" },
                    n.digits,
                    "0".repeat(usize::try_from(n.exp).ok()?.min(40))
                );
                match (text.parse::<i64>(), text.parse::<u64>()) {
                    (Ok(i), _) => Value::from(i),
                    (_, Ok(u)) => Value::from(u),
                    _ => return None,
                }
            }
            J::Float(n) => {
                let text = format!("{}{}e{}", if n.neg { "-" } else { "" }, n.digits, n.exp);
                let f: f64 = text.parse().ok()?;
                Value::Number(serde_json::Number::from_f64(f)?)
            }
            J::Const(_) => return None,
            J::Str(t) => Value::String(String::from_utf8(t.clone()).ok()?),
            J::List(items) => Value::Array(
                items
                    .iter()
                    .map(|x| go(x, depth + 1))
                    .collect::<Option<_>>()?,
            ),
            J::Dict(pairs) => {
                let mut m = serde_json::Map::new();
                for (k, v) in pairs {
                    m.insert(String::from_utf8(k.clone()).ok()?, go(v, depth + 1)?);
                }
                Value::Object(m)
            }
        })
    }
    go(j, 0)
}

/// `json.loads(bytes)` as Python reads a reply: `None` where Python raises ValueError, or where
/// the bytes hold a lone surrogate Rust cannot keep.
/// A float zero keeps its sign, as Python's float does.
pub fn loads_bytes(data: &[u8], o: Options) -> Option<J> {
    let o = Options {
        signed_zero: true,
        ..o
    };
    let decoded = mw_engine::pylib::json::decode(data).ok()?;
    if decoded.surrogates {
        return None;
    }
    mw_engine::pylib::json::loads(&decoded.text, o).ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn enc(text: &str) -> String {
        let o = Options {
            signed_zero: true,
            ..Options::default()
        };
        let j = mw_engine::pylib::json::loads(text, o).unwrap();
        encode(&j).unwrap_or_else(|_| "ValueError".into())
    }

    #[test]
    fn encodes_as_python() {
        // Expected values from Python 3.14:
        // json.dumps(json.loads(t), sort_keys=True, separators=(",", ":"), allow_nan=False)
        for (text, want) in [
            (
                r#"{"b":1,"a":[true,null,-0,1.5e3,1e16,0.1]}"#,
                r#"{"a":[true,null,0,1500.0,1e+16,0.1],"b":1}"#,
            ),
            (
                r#""é\u0000\u007f\ud800 😀~""#,
                r#""\u00e9\u0000\u007f\ud800 \ud83d\ude00~""#,
            ),
            (r#"{"a":1,"a":2}"#, r#"{"a":2}"#),
            ("12345678901234567890123", "12345678901234567890123"),
            ("-100", "-100"),
            ("[-0.0,0.0,-0e5,-0,0e-3]", "[-0.0,0.0,-0.0,0,0.0]"),
            ("1e400", "ValueError"),
            ("NaN", "ValueError"),
            (
                r#"{"\ue000":1,"\ud800":2,"z":3}"#,
                r#"{"z":3,"\ud800":2,"\ue000":1}"#,
            ),
        ] {
            assert_eq!(enc(text), want, "{text}");
        }
        assert_eq!(encode(&int(0)).unwrap(), "0");
        assert_eq!(encode(&int(-120)).unwrap(), "-120");
    }
}
