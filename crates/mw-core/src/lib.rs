//! Millwright's pure core: decisions and encodings that depend only on their arguments.
//!
//! Stage 0 of the Rust migration (#234): the canonical JSON encoding and SHA-256 digests the Python
//! engine stores, byte for byte, so Rust and Python can share one database while operations move.

use serde_json::{Map, Number, Value};

/// Why a value has no canonical encoding that Python would also produce.
#[derive(Debug, PartialEq, Eq)]
pub enum CanonError {
    /// A number this JSON model cannot hold exactly (an integer beyond 64 bits, read as a float).
    Inexact(String),
}

/// Python's `json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)`.
pub fn canonical(value: &Value) -> Result<String, CanonError> {
    let mut out = String::new();
    write_value(value, &mut out)?;
    Ok(out)
}

fn write_value(value: &Value, out: &mut String) -> Result<(), CanonError> {
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => out.push_str(&number(n)?),
        Value::String(s) => string(s, out),
        Value::Array(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write_value(item, out)?;
            }
            out.push(']');
        }
        Value::Object(map) => object(map, out)?,
    }
    Ok(())
}

fn object(map: &Map<String, Value>, out: &mut String) -> Result<(), CanonError> {
    // Python sorts keys by code point. UTF-8 byte order is the same order.
    let mut keys: Vec<&String> = map.keys().collect();
    keys.sort();
    out.push('{');
    for (i, key) in keys.into_iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        string(key, out);
        out.push(':');
        write_value(&map[key], out)?;
    }
    out.push('}');
    Ok(())
}

fn number(n: &Number) -> Result<String, CanonError> {
    if let Some(i) = n.as_i64() {
        return Ok(i.to_string());
    }
    if let Some(u) = n.as_u64() {
        return Ok(u.to_string());
    }
    // An integer literal beyond 64 bits arrives here as a float and does not round-trip; the
    // differential oracle compares bytes, so such a value is reported, never silently accepted.
    match n.as_f64() {
        Some(f) if f.is_finite() => Ok(python_float(f)),
        _ => Err(CanonError::Inexact(n.to_string())),
    }
}

/// Python's `repr(float)`: shortest round-trip digits, positional for exponents -4..=15, else `d.ddde±XX`.
pub fn python_float(f: f64) -> String {
    let sign = if f.is_sign_negative() { "-" } else { "" };
    if f == 0.0 {
        return format!("{sign}0.0");
    }
    // Rust's `{:e}` gives the same shortest round-trip digits Python uses.
    let sci = format!("{:e}", f.abs());
    let (mantissa, exp) = sci.split_once('e').unwrap_or((&sci, "0"));
    let exp: i32 = exp.parse().unwrap_or(0);
    let digits: String = mantissa.chars().filter(|c| *c != '.').collect();
    let digits = half_even(f.abs(), digits, exp);
    if !(-4..16).contains(&exp) {
        let (first, rest) = digits.split_at(1);
        let frac = if rest.is_empty() {
            String::new()
        } else {
            format!(".{rest}")
        };
        let esign = if exp < 0 { '-' } else { '+' };
        return format!("{sign}{first}{frac}e{esign}{:02}", exp.abs());
    }
    if exp < 0 {
        let zeros = "0".repeat((-exp - 1) as usize);
        return format!("{sign}0.{zeros}{digits}");
    }
    let whole = (exp + 1) as usize;
    if digits.len() <= whole {
        let pad = "0".repeat(whole - digits.len());
        format!("{sign}{digits}{pad}.0")
    } else {
        let (int, frac) = digits.split_at(whole);
        format!("{sign}{int}.{frac}")
    }
}

/// When the exact value lies exactly halfway between two shortest spellings, Python (David Gay's
/// dtoa) keeps the one ending in an even digit; Rust's formatter may round up. Pick Python's.
fn half_even(f: f64, digits: String, exp: i32) -> String {
    let (exact, point) = exact_decimal(f);
    let significant = exact.trim_start_matches('0');
    let lead = exact.len() - significant.len();
    let significant = significant.trim_end_matches('0');
    // The exact value's scientific exponent must match, or this is not the halfway case.
    if (point as i64 - lead as i64 - 1) != i64::from(exp)
        || significant.len() != digits.len() + 1
        || !significant.ends_with('5')
    {
        return digits;
    }
    let lower = &significant[..digits.len()];
    let upper = increment(lower);
    if upper.len() != lower.len() {
        return digits;
    }
    let even = |s: &str| {
        s.bytes()
            .last()
            .is_some_and(|b| (b - b'0').is_multiple_of(2))
    };
    if even(lower) {
        lower.to_string()
    } else {
        upper
    }
}

fn increment(s: &str) -> String {
    let mut bytes = s.as_bytes().to_vec();
    for i in (0..bytes.len()).rev() {
        if bytes[i] == b'9' {
            bytes[i] = b'0';
        } else {
            bytes[i] += 1;
            return String::from_utf8(bytes).unwrap_or_default();
        }
    }
    let mut out = vec![b'1'];
    out.extend(bytes);
    String::from_utf8(out).unwrap_or_default()
}

/// The exact decimal digits of a positive finite double and the position of its decimal point
/// (the number of digits before it).
fn exact_decimal(f: f64) -> (String, usize) {
    let bits = f.to_bits();
    let raw_exp = ((bits >> 52) & 0x7ff) as i32;
    let fraction = bits & ((1u64 << 52) - 1);
    let (mantissa, e2) = if raw_exp == 0 {
        (fraction, -1074)
    } else {
        (fraction | (1 << 52), raw_exp - 1075)
    };
    // Little-endian base 1e9 digits.
    let mut big: Vec<u64> = vec![
        mantissa % 1_000_000_000,
        mantissa / 1_000_000_000 % 1_000_000_000,
        mantissa / 1_000_000_000_000_000_000,
    ];
    let mul = |big: &mut Vec<u64>, by: u64| {
        let mut carry = 0u64;
        for limb in big.iter_mut() {
            let v = *limb * by + carry;
            *limb = v % 1_000_000_000;
            carry = v / 1_000_000_000;
        }
        while carry > 0 {
            big.push(carry % 1_000_000_000);
            carry /= 1_000_000_000;
        }
    };
    let shift = if e2 >= 0 {
        for _ in 0..e2 {
            mul(&mut big, 2);
        }
        0
    } else {
        for _ in 0..-e2 {
            mul(&mut big, 5);
        }
        (-e2) as usize
    };
    while big.len() > 1 && big.last() == Some(&0) {
        big.pop();
    }
    let mut text = big.last().map(|v| v.to_string()).unwrap_or_default();
    for limb in big.iter().rev().skip(1) {
        text.push_str(&format!("{limb:09}"));
    }
    if text.len() <= shift {
        text = "0".repeat(shift - text.len() + 1) + &text;
    }
    let point = text.len() - shift;
    (text, point)
}

/// Python's `ensure_ascii` string encoding: printable ASCII stays, everything else is escaped.
fn string(s: &str, out: &mut String) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            ' '..='~' => out.push(c),
            _ => {
                let mut units = [0u16; 2];
                for unit in c.encode_utf16(&mut units) {
                    out.push_str(&format!("\\u{unit:04x}"));
                }
            }
        }
    }
    out.push('"');
}

/// Lowercase hex SHA-256 of bytes, as Python's `hashlib.sha256(b).hexdigest()`.
pub fn sha256_hex(data: &[u8]) -> String {
    sha256(data).iter().map(|b| format!("{b:02x}")).collect()
}

/// The engine's `digest(obj)`: SHA-256 of the canonical encoding.
pub fn digest(value: &Value) -> Result<String, CanonError> {
    Ok(sha256_hex(canonical(value)?.as_bytes()))
}

/// One stored event's columns, in the order the engine hashes them.
pub struct EventRow<'a> {
    pub kind: &'a Value,
    pub id: &'a Value,
    pub actor: &'a Value,
    pub at: &'a Value,
    pub data: &'a Value,
    pub prev: &'a Value,
    pub hash: &'a str,
}

/// Where an event chain stops matching what the engine would have written.
#[derive(Debug, PartialEq, Eq)]
pub enum ChainError {
    Link { index: usize },
    Hash { index: usize },
    Encoding { index: usize, error: CanonError },
}

/// The engine's `audit.verify`: each event links to the previous hash and hashes its own columns.
/// Returns the count and head hash, as the engine does.
pub fn verify_chain(rows: &[EventRow]) -> Result<(usize, String), ChainError> {
    let mut prev = String::new();
    for (index, row) in rows.iter().enumerate() {
        if row.prev.as_str() != Some(prev.as_str()) {
            return Err(ChainError::Link { index });
        }
        let columns = Value::Array(vec![
            row.kind.clone(),
            row.id.clone(),
            row.actor.clone(),
            row.at.clone(),
            row.data.clone(),
            row.prev.clone(),
        ]);
        let hash = digest(&columns).map_err(|error| ChainError::Encoding { index, error })?;
        if hash != row.hash {
            return Err(ChainError::Hash { index });
        }
        prev = hash;
    }
    Ok((rows.len(), prev))
}

const K: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

/// FIPS 180-4 SHA-256. Kept here so the core needs no dependency beyond serde_json.
pub fn sha256(data: &[u8]) -> [u8; 32] {
    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];
    let mut message = data.to_vec();
    let bits = (data.len() as u64).wrapping_mul(8);
    message.push(0x80);
    while message.len() % 64 != 56 {
        message.push(0);
    }
    message.extend_from_slice(&bits.to_be_bytes());
    for block in message.as_chunks::<64>().0 {
        let mut w = [0u32; 64];
        for (i, word) in block.as_chunks::<4>().0.iter().enumerate() {
            w[i] = u32::from_be_bytes(*word);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ (!e & g);
            let t1 = hh
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(maj);
            hh = g;
            g = f;
            f = e;
            e = d.wrapping_add(t1);
            d = c;
            c = b;
            b = a;
            a = t1.wrapping_add(t2);
        }
        for (slot, add) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) {
            *slot = slot.wrapping_add(add);
        }
    }
    let mut out = [0u8; 32];
    for (i, word) in h.iter().enumerate() {
        out[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    #[allow(
        clippy::excessive_precision,
        reason = "exact halfway ties are the point of this case"
    )]
    fn floats_match_python_repr() {
        for (f, want) in [
            (1.0, "1.0"),
            (0.1, "0.1"),
            (-0.0, "-0.0"),
            (1e16, "1e+16"),
            (1e15, "1000000000000000.0"),
            (0.0001, "0.0001"),
            (0.00001, "1e-05"),
            (1.5e-7, "1.5e-07"),
            (123.456, "123.456"),
            (1e100, "1e+100"),
            (856232291702021.25, "856232291702021.2"),
            (197393452789557.13, "197393452789557.12"),
            (0.5, "0.5"),
            (2.5, "2.5"),
            (1.25, "1.25"),
            (2.5e16, "2.5e+16"),
            (5e-324, "5e-324"),
            (1.7976931348623157e308, "1.7976931348623157e+308"),
        ] {
            assert_eq!(python_float(f), want, "{f}");
        }
    }

    #[test]
    fn strings_and_keys_match_python() {
        let v = json!({"b": "é\u{1F600}\u{7f}\u{1}\"\\\n", "a": [1, -2, 1.5, null, true], "A": {}});
        assert_eq!(
            canonical(&v).unwrap(),
            r#"{"A":{},"a":[1,-2,1.5,null,true],"b":"\u00e9\ud83d\ude00\u007f\u0001\"\\\n"}"#
        );
    }

    #[test]
    fn sha256_known_answers() {
        assert_eq!(
            sha256_hex(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(
            sha256_hex(&[b'a'; 1_000]),
            "41edece42d63e8d9bf515a9ba6932e1c20cbc9f5a5d134645adb5db1b9737ea3"
        );
    }

    #[test]
    fn oversized_integers_do_not_round_trip() {
        // Python would write this integer as is; this model cannot hold it, and the bytes differ.
        let text = "18446744073709551616";
        let v: Value = serde_json::from_str(text).unwrap();
        assert_ne!(canonical(&v).unwrap(), text);
        assert_eq!(
            canonical(&serde_json::from_str("7.32687970638354e+19").unwrap()).unwrap(),
            "7.32687970638354e+19"
        );
    }
}
