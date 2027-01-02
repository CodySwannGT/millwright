//! Python `str` methods whose results differ from Rust's: whitespace is `str.isspace()` (which
//! includes the ASCII separators U+001C..U+001F), `splitlines` breaks on eleven separators, and
//! `title` uses titlecase mappings, and case mappings follow Python's Unicode version rather than
//! Rust's.

use super::tables::{
    ALPHA, CASE_IGNORABLE, CASED, DIGIT, LOWER, SPACE, TITLE, UPPER, UPPERCASE, WORD,
};

fn within(table: &[(u32, u32)], c: char) -> bool {
    let c = c as u32;
    table
        .binary_search_by(|&(a, b)| {
            if b < c {
                std::cmp::Ordering::Less
            } else if a > c {
                std::cmp::Ordering::Greater
            } else {
                std::cmp::Ordering::Equal
            }
        })
        .is_ok()
}

/// `c.isspace()`, also `\s` in a `str` pattern.
pub fn is_space(c: char) -> bool {
    within(SPACE, c)
}

/// `\w` in a `str` pattern: `c.isalnum() or c == "_"`.
pub fn is_word(c: char) -> bool {
    within(WORD, c)
}

/// `c.isalpha()`.
pub fn is_alpha(c: char) -> bool {
    within(ALPHA, c)
}

/// `s.isalpha()`: not empty, and only letters.
pub fn isalpha(s: &str) -> bool {
    !s.is_empty() && s.chars().all(is_alpha)
}

/// `s.isdecimal()`: not empty, and only decimal digits (`\d`).
pub fn isdecimal(s: &str) -> bool {
    !s.is_empty() && s.chars().all(|c| digit(c).is_some())
}

/// `s.isupper()`: at least one cased character, and every cased one in upper case.
pub fn isupper(s: &str) -> bool {
    let mut any = false;
    for c in s.chars() {
        if within(CASED, c) {
            if !within(UPPERCASE, c) {
                return false;
            }
            any = true;
        }
    }
    any
}

/// The value of a `\d` character, as `int()` reads it.
pub fn digit(c: char) -> Option<u32> {
    let n = c as u32;
    DIGIT
        .iter()
        .find(|&&(a, b)| a <= n && n <= b)
        .map(|&(a, _)| (n - a) % 10)
}

/// `s.strip()`.
pub fn strip(s: &str) -> &str {
    s.trim_matches(is_space)
}

/// `s.lstrip()`.
pub fn lstrip(s: &str) -> &str {
    s.trim_start_matches(is_space)
}

/// `s.rstrip()`.
pub fn rstrip(s: &str) -> &str {
    s.trim_end_matches(is_space)
}

/// `s.strip(chars)`.
pub fn strip_chars<'a>(s: &'a str, chars: &str) -> &'a str {
    s.trim_matches(|c| chars.contains(c))
}

/// `s.lstrip(chars)`.
pub fn lstrip_chars<'a>(s: &'a str, chars: &str) -> &'a str {
    s.trim_start_matches(|c| chars.contains(c))
}

/// `s.rstrip(chars)`.
pub fn rstrip_chars<'a>(s: &'a str, chars: &str) -> &'a str {
    s.trim_end_matches(|c| chars.contains(c))
}

/// `s.split()`: runs of whitespace separate, no empty items.
pub fn split(s: &str) -> Vec<&str> {
    s.split(is_space).filter(|x| !x.is_empty()).collect()
}

/// `s.split(sep, 1)[0]`.
pub fn before<'a>(s: &'a str, sep: &str) -> &'a str {
    s.split_once(sep).map_or(s, |(a, _)| a)
}

fn line_break(c: char) -> bool {
    matches!(
        c,
        '\n' | '\r'
            | '\x0b'
            | '\x0c'
            | '\x1c'
            | '\x1d'
            | '\x1e'
            | '\u{85}'
            | '\u{2028}'
            | '\u{2029}'
    )
}

/// `s.splitlines()`: no line ends, and no empty item after a final line break.
pub fn splitlines(s: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let mut start = 0;
    let mut chars = s.char_indices().peekable();
    while let Some((i, c)) = chars.next() {
        if line_break(c) {
            out.push(&s[start..i]);
            let mut end = i + c.len_utf8();
            if c == '\r'
                && let Some(&(_, '\n')) = chars.peek()
            {
                chars.next();
                end += 1;
            }
            start = end;
        }
    }
    if start < s.len() {
        out.push(&s[start..]);
    }
    out
}

fn mapping(table: &'static [(u32, &'static str)], c: char) -> Option<&'static str> {
    table
        .binary_search_by_key(&(c as u32), |&(k, _)| k)
        .ok()
        .map(|i| table[i].1)
}

fn cased(c: char) -> bool {
    within(CASED, c)
}

/// CPython's `handle_capital_sigma`: a capital sigma ends a word when a cased character precedes
/// it and none follows, skipping case-ignorable characters both ways.
fn final_sigma(chars: &[char], i: usize) -> bool {
    let before = chars[..i]
        .iter()
        .rev()
        .find(|&&c| !within(CASE_IGNORABLE, c));
    let after = chars[i + 1..].iter().find(|&&c| !within(CASE_IGNORABLE, c));
    before.is_some_and(|&c| cased(c)) && !after.is_some_and(|&c| cased(c))
}

fn lower_at(chars: &[char], i: usize, out: &mut String) {
    let c = chars[i];
    if c == '\u{3a3}' {
        out.push(if final_sigma(chars, i) {
            '\u{3c2}'
        } else {
            '\u{3c3}'
        });
    } else {
        match mapping(LOWER, c) {
            Some(m) => out.push_str(m),
            None => out.push(c),
        }
    }
}

/// `s.lower()`.
pub fn lower(s: &str) -> String {
    let chars: Vec<char> = s.chars().collect();
    let mut out = String::with_capacity(s.len());
    for i in 0..chars.len() {
        lower_at(&chars, i, &mut out);
    }
    out
}

/// `s.upper()`.
pub fn upper(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match mapping(UPPER, c) {
            Some(m) => out.push_str(m),
            None => out.push(c),
        }
    }
    out
}

/// `s.title()`: titlecase after an uncased character, lowercase after a cased one.
pub fn title(s: &str) -> String {
    let chars: Vec<char> = s.chars().collect();
    let mut out = String::with_capacity(s.len());
    let mut previous_cased = false;
    for (i, &c) in chars.iter().enumerate() {
        if previous_cased {
            lower_at(&chars, i, &mut out);
        } else if let Some(t) = mapping(TITLE, c).or_else(|| mapping(UPPER, c)) {
            out.push_str(t);
        } else {
            out.push(c);
        }
        previous_cased = cased(c);
    }
    out
}

/// `s.count(sub)` for a non-empty `sub`.
pub fn count(s: &str, sub: &str) -> usize {
    s.matches(sub).count()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn python_str_methods() {
        assert_eq!(strip("\x1c a \u{3000}"), "a");
        assert_eq!(splitlines("a\r\nb\rc\x0bd\n"), ["a", "b", "c", "d"]);
        assert_eq!(splitlines("\n\nx"), ["", "", "x"]);
        assert_eq!(split(" a\x1fb  c "), ["a", "b", "c"]);
        assert_eq!(title("abc1def o'neil ǆx ßa"), "Abc1Def O'Neil ǅx Ssa");
        assert_eq!(digit('٣'), Some(3));
        assert_eq!(digit('x'), None);
        assert!(is_word('½') && !is_word('\u{301}'));
    }

    /// Case mappings recorded from Python's `str` by `vectors/generate.py`, for every code point.
    #[test]
    fn matches_python_case_tables() {
        let t: serde_json::Value =
            serde_json::from_str(include_str!("../../vectors/text.json")).unwrap();
        for (key, f) in [("lower", lower as fn(&str) -> String), ("upper", upper)] {
            let changed: std::collections::HashMap<u32, &str> = t[key]
                .as_array()
                .unwrap()
                .iter()
                .map(|p| (p[0].as_u64().unwrap() as u32, p[1].as_str().unwrap()))
                .collect();
            for c in (0..0x110000u32).filter_map(char::from_u32) {
                let s = c.to_string();
                let want = changed.get(&(c as u32)).copied().unwrap_or(&s);
                assert_eq!(f(&s), want, "{key} U+{:04X}", c as u32);
            }
        }
        for row in t["strings"].as_array().unwrap() {
            let s = row[0].as_str().unwrap();
            assert_eq!(title(s), row[1].as_str().unwrap(), "title {s:?}");
            assert_eq!(lower(s), row[2].as_str().unwrap(), "lower {s:?}");
            assert_eq!(upper(s), row[3].as_str().unwrap(), "upper {s:?}");
        }
    }
}
