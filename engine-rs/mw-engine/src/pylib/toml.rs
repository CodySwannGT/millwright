//! Whether Python's `tomllib.loads` (Python 3.14, TOML 1.0) accepts a document, ported from
//! `tomllib/_parser.py` and `_re.py` as a validator: the same grammar, namespace rules, date
//! checks and `int()` digit limit, without building Python values.
//!
//! Python also fails with `RecursionError` on deep nesting, at a depth that depends on its call
//! stack. This port counts `tomllib`'s Python frames and stops at Python's default limit of 1000,
//! with `CALLER_FRAMES` calibrated so `quality_inventory.inventory` called directly agrees exactly
//! (494 nested arrays pass and 495 fail; 329 nested inline tables pass and 330 fail). A caller
//! with a deeper Python stack lowers Python's bound by about one level per two (arrays) or three
//! (inline tables) frames, so documents nested within a few levels of the bound may differ.

use super::re::Regex;
use std::collections::{HashMap, HashSet};
use std::sync::LazyLock;

const CALLER_FRAMES: usize = 9;
const RECURSION_LIMIT: usize = 1000;
const INT_MAX_STR_DIGITS: usize = 4300;

const TIME: &str = r"([01][0-9]|2[0-3]):([0-5][0-9]):([0-5][0-9])(?:\.([0-9]{1,6})[0-9]*)?";
static NUMBER: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"0(?:x[0-9A-Fa-f](?:_?[0-9A-Fa-f])*|b[01](?:_?[01])*|o[0-7](?:_?[0-7])*)",
        r"|[+-]?(?:0|[1-9](?:_?[0-9])*)(?P<floatpart>(?:\.[0-9](?:_?[0-9])*)?(?:[eE][+-]?[0-9](?:_?[0-9])*)?)"
    ))
});
static LOCALTIME: LazyLock<Regex> = LazyLock::new(|| Regex::new(TIME));
static DATETIME: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(&format!(
        r"([0-9]{{4}})-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])(?:[Tt ]{TIME}(?:([Zz])|([+-])([01][0-9]|2[0-3]):([0-5][0-9]))?)?"
    ))
});

struct Invalid;
type R<T> = Result<T, Invalid>;

const FROZEN: u8 = 1;
const EXPLICIT_NEST: u8 = 2;

#[derive(Default)]
struct FlagNode {
    flags: u8,
    recursive: u8,
    nested: HashMap<String, FlagNode>,
}

#[derive(Default)]
struct Flags {
    root: HashMap<String, FlagNode>,
    pending: HashSet<(Vec<String>, u8)>,
}

impl Flags {
    fn add_pending(&mut self, key: &[String], flag: u8) {
        self.pending.insert((key.to_vec(), flag));
    }

    fn finalize_pending(&mut self) {
        for (key, flag) in std::mem::take(&mut self.pending) {
            self.set(&key, flag, false);
        }
    }

    fn unset_all(&mut self, key: &[String]) {
        let mut cont = &mut self.root;
        for k in &key[..key.len() - 1] {
            match cont.get_mut(k) {
                Some(node) => cont = &mut node.nested,
                None => return,
            }
        }
        cont.remove(&key[key.len() - 1]);
    }

    fn set(&mut self, key: &[String], flag: u8, recursive: bool) {
        let mut cont = &mut self.root;
        for k in &key[..key.len() - 1] {
            cont = &mut cont.entry(k.clone()).or_default().nested;
        }
        let node = cont.entry(key[key.len() - 1].clone()).or_default();
        if recursive {
            node.recursive |= flag;
        } else {
            node.flags |= flag;
        }
    }

    fn is(&self, key: &[String], flag: u8) -> bool {
        if key.is_empty() {
            return false;
        }
        let mut cont = &self.root;
        for k in &key[..key.len() - 1] {
            let Some(inner) = cont.get(k) else {
                return false;
            };
            if inner.recursive & flag != 0 {
                return true;
            }
            cont = &inner.nested;
        }
        cont.get(&key[key.len() - 1])
            .is_some_and(|n| (n.flags | n.recursive) & flag != 0)
    }
}

/// A parsed value, as far as the namespace rules need it.
#[derive(Clone)]
enum Node {
    Table(HashMap<String, Node>),
    List(Vec<Node>),
    Scalar,
}

/// `NestedDict.get_or_create_nest`.
fn nest<'a>(
    root: &'a mut HashMap<String, Node>,
    key: &[String],
    access_lists: bool,
) -> R<&'a mut HashMap<String, Node>> {
    let mut cont = root;
    for k in key {
        let mut node = cont
            .entry(k.clone())
            .or_insert_with(|| Node::Table(HashMap::new()));
        if access_lists && let Node::List(items) = node {
            // Python indexes `[-1]`; an empty list raises IndexError, which tomllib does not catch.
            node = items.last_mut().ok_or(Invalid)?;
        }
        match node {
            Node::Table(t) => cont = t,
            _ => return Err(Invalid),
        }
    }
    Ok(cont)
}

/// `NestedDict.append_nest_to_list`.
fn append_nest_to_list(root: &mut HashMap<String, Node>, key: &[String]) -> R<()> {
    let cont = nest(root, &key[..key.len() - 1], true)?;
    let last = &key[key.len() - 1];
    match cont.get_mut(last) {
        Some(Node::List(items)) => items.push(Node::Table(HashMap::new())),
        Some(_) => return Err(Invalid),
        None => {
            cont.insert(last.clone(), Node::List(vec![Node::Table(HashMap::new())]));
        }
    }
    Ok(())
}

struct Parser<'s> {
    src: &'s str,
    b: &'s [u8],
}

fn ctrl(c: u8) -> bool {
    c < 32 || c == 127
}

fn bare(c: u8) -> bool {
    c.is_ascii_alphanumeric() || c == b'-' || c == b'_'
}

impl Parser<'_> {
    fn at(&self, pos: usize) -> Option<u8> {
        self.b.get(pos).copied()
    }

    fn starts(&self, pos: usize, s: &str) -> bool {
        self.b
            .get(pos..)
            .is_some_and(|r| r.starts_with(s.as_bytes()))
    }

    fn skip(&self, mut pos: usize, newline: bool) -> usize {
        while let Some(c) = self.at(pos) {
            if c == b' ' || c == b'\t' || (newline && c == b'\n') {
                pos += 1;
            } else {
                break;
            }
        }
        pos
    }

    /// `skip_until`: the index of `expect`, refusing the characters `illegal` reports before it.
    fn skip_until(
        &self,
        pos: usize,
        expect: &str,
        illegal: impl Fn(u8) -> bool,
        error_on_eof: bool,
    ) -> R<usize> {
        let new_pos = match self.src.get(pos..).and_then(|r| r.find(expect)) {
            Some(i) => pos + i,
            None if error_on_eof => return Err(Invalid),
            None => self.b.len(),
        };
        if self.b[pos.min(new_pos)..new_pos]
            .iter()
            .any(|&c| illegal(c))
        {
            return Err(Invalid);
        }
        Ok(new_pos)
    }

    fn skip_comment(&self, pos: usize) -> R<usize> {
        if self.at(pos) == Some(b'#') {
            return self.skip_until(pos + 1, "\n", |c| ctrl(c) && c != b'\t', false);
        }
        Ok(pos)
    }

    fn skip_comments_and_array_ws(&self, mut pos: usize) -> R<usize> {
        loop {
            let before = pos;
            pos = self.skip(pos, true);
            pos = self.skip_comment(pos)?;
            if pos == before {
                return Ok(pos);
            }
        }
    }

    fn key_part(&self, pos: usize) -> R<(usize, String)> {
        match self.at(pos) {
            Some(c) if bare(c) => {
                let mut end = pos;
                while self.at(end).is_some_and(bare) {
                    end += 1;
                }
                Ok((end, self.src[pos..end].to_string()))
            }
            Some(b'\'') => self.literal_str(pos),
            Some(b'"') => self.basic_str(pos + 1, false),
            _ => Err(Invalid),
        }
    }

    fn key(&self, pos: usize) -> R<(usize, Vec<String>)> {
        let (mut pos, part) = self.key_part(pos)?;
        let mut key = vec![part];
        pos = self.skip(pos, false);
        while self.at(pos) == Some(b'.') {
            pos = self.skip(pos + 1, false);
            let (p, part) = self.key_part(pos)?;
            key.push(part);
            pos = self.skip(p, false);
        }
        Ok((pos, key))
    }

    fn literal_str(&self, pos: usize) -> R<(usize, String)> {
        let start = pos + 1;
        let end = self.skip_until(start, "'", |c| ctrl(c) && c != b'\t', true)?;
        Ok((end + 1, self.src[start..end].to_string()))
    }

    fn hex_char(&self, pos: usize, len: usize) -> R<(usize, String)> {
        let digits = self.b.get(pos..pos + len).ok_or(Invalid)?;
        if !digits.iter().all(u8::is_ascii_hexdigit) {
            return Err(Invalid);
        }
        let v = u32::from_str_radix(std::str::from_utf8(digits).map_err(|_| Invalid)?, 16)
            .map_err(|_| Invalid)?;
        let c = char::from_u32(v).ok_or(Invalid)?;
        Ok((pos + len, c.to_string()))
    }

    fn escape(&self, mut pos: usize, multiline: bool) -> R<(usize, String)> {
        let id = self.b.get(pos..pos + 2).unwrap_or(&self.b[pos..]);
        pos += 2;
        if multiline && matches!(id, b"\\ " | b"\\\t" | b"\\\n") {
            if id != b"\\\n" {
                pos = self.skip(pos, false);
                match self.at(pos) {
                    None => return Ok((pos, String::new())),
                    Some(b'\n') => pos += 1,
                    Some(_) => return Err(Invalid),
                }
            }
            return Ok((self.skip(pos, true), String::new()));
        }
        let replacement = match id {
            b"\\u" => return self.hex_char(pos, 4),
            b"\\U" => return self.hex_char(pos, 8),
            b"\\b" => "\u{8}",
            b"\\t" => "\t",
            b"\\n" => "\n",
            b"\\f" => "\u{c}",
            b"\\r" => "\r",
            b"\\\"" => "\"",
            b"\\\\" => "\\",
            _ => return Err(Invalid),
        };
        Ok((pos, replacement.to_string()))
    }

    /// `parse_basic_str` from just after the opening quote(s).
    fn basic_str(&self, mut pos: usize, multiline: bool) -> R<(usize, String)> {
        let mut result = String::new();
        let mut start = pos;
        loop {
            let c = self.at(pos).ok_or(Invalid)?;
            if c == b'"' {
                if !multiline {
                    result.push_str(&self.src[start..pos]);
                    return Ok((pos + 1, result));
                }
                if self.starts(pos, "\"\"\"") {
                    result.push_str(&self.src[start..pos]);
                    return Ok((pos + 3, result));
                }
                pos += 1;
                continue;
            }
            if c == b'\\' {
                result.push_str(&self.src[start..pos]);
                let (p, s) = self.escape(pos, multiline)?;
                result.push_str(&s);
                pos = p;
                start = pos;
                continue;
            }
            if ctrl(c) && c != b'\t' && !(multiline && c == b'\n') {
                return Err(Invalid);
            }
            pos += 1;
        }
    }

    fn multiline_str(&self, mut pos: usize, literal: bool) -> R<usize> {
        pos += 3;
        if self.at(pos) == Some(b'\n') {
            pos += 1;
        }
        let delim = if literal {
            let end = self.skip_until(pos, "'''", |c| ctrl(c) && c != b'\t' && c != b'\n', true)?;
            pos = end + 3;
            b'\''
        } else {
            pos = self.basic_str(pos, true)?.0;
            b'"'
        };
        // At most two extra quotes when the closing run is four or five long.
        for _ in 0..2 {
            if self.at(pos) != Some(delim) {
                return Ok(pos);
            }
            pos += 1;
        }
        Ok(pos)
    }

    fn array(&self, pos: usize, depth: usize) -> R<(usize, Node)> {
        let mut pos = self.skip_comments_and_array_ws(pos + 1)?;
        let mut items = Vec::new();
        if self.at(pos) == Some(b']') {
            return Ok((pos + 1, Node::List(items)));
        }
        loop {
            let (p, v) = self.value(pos, depth + 2)?;
            items.push(v);
            pos = self.skip_comments_and_array_ws(p)?;
            match self.at(pos) {
                Some(b']') => return Ok((pos + 1, Node::List(items))),
                Some(b',') => {}
                _ => return Err(Invalid),
            }
            pos = self.skip_comments_and_array_ws(pos + 1)?;
            if self.at(pos) == Some(b']') {
                return Ok((pos + 1, Node::List(items)));
            }
        }
    }

    fn inline_table(&self, pos: usize, depth: usize) -> R<(usize, Node)> {
        let mut pos = self.skip(pos + 1, false);
        let mut data: HashMap<String, Node> = HashMap::new();
        let mut flags = Flags::default();
        if self.at(pos) == Some(b'}') {
            return Ok((pos + 1, Node::Table(data)));
        }
        loop {
            let (p, key, value) = self.key_value_pair(pos, depth + 2)?;
            if flags.is(&key, FROZEN) {
                return Err(Invalid);
            }
            let (parent, stem) = key.split_at(key.len() - 1);
            let cont = nest(&mut data, parent, false)?;
            if cont.contains_key(&stem[0]) {
                return Err(Invalid);
            }
            let container = matches!(value, Node::Table(_) | Node::List(_));
            cont.insert(stem[0].clone(), value);
            pos = self.skip(p, false);
            match self.at(pos) {
                Some(b'}') => return Ok((pos + 1, Node::Table(data))),
                Some(b',') => {}
                _ => return Err(Invalid),
            }
            if container {
                flags.set(&key, FROZEN, true);
            }
            pos = self.skip(pos + 1, false);
        }
    }

    fn key_value_pair(&self, pos: usize, depth: usize) -> R<(usize, Vec<String>, Node)> {
        let (pos, key) = self.key(pos)?;
        if self.at(pos) != Some(b'=') {
            return Err(Invalid);
        }
        let pos = self.skip(pos + 1, false);
        let (pos, value) = self.value(pos, depth + 1)?;
        Ok((pos, key, value))
    }

    /// `parse_value`; `depth` counts Python frames.
    fn value(&self, pos: usize, depth: usize) -> R<(usize, Node)> {
        if depth + CALLER_FRAMES >= RECURSION_LIMIT {
            // RecursionError, which inventory reports as invalid TOML.
            return Err(Invalid);
        }
        match self.at(pos) {
            Some(b'"') => {
                return if self.starts(pos, "\"\"\"") {
                    Ok((self.multiline_str(pos, false)?, Node::Scalar))
                } else {
                    Ok((self.basic_str(pos + 1, false)?.0, Node::Scalar))
                };
            }
            Some(b'\'') => {
                return if self.starts(pos, "'''") {
                    Ok((self.multiline_str(pos, true)?, Node::Scalar))
                } else {
                    Ok((self.literal_str(pos)?.0, Node::Scalar))
                };
            }
            Some(b't') if self.starts(pos, "true") => return Ok((pos + 4, Node::Scalar)),
            Some(b'f') if self.starts(pos, "false") => return Ok((pos + 5, Node::Scalar)),
            Some(b'[') => return self.array(pos, depth),
            Some(b'{') => return self.inline_table(pos, depth),
            _ => {}
        }
        let rest = &self.src[pos..];
        if let Some(m) = DATETIME.match_(rest) {
            let n = |i: usize| m.get(i).parse::<u32>().unwrap_or(0);
            let (year, month, day) = (n(1), n(2), n(3));
            if !valid_date(year, month, day) {
                return Err(Invalid);
            }
            return Ok((pos + m.end(), Node::Scalar));
        }
        if let Some(m) = LOCALTIME.match_(rest) {
            return Ok((pos + m.end(), Node::Scalar));
        }
        if let Some(m) = NUMBER.match_(rest) {
            let text = m.as_str();
            let float = m.name("floatpart").is_some_and(|f| !f.is_empty());
            let digits = text.bytes().filter(u8::is_ascii_digit).count();
            if !float
                && !text.starts_with("0x")
                && !text.starts_with("0o")
                && !text.starts_with("0b")
                && digits > INT_MAX_STR_DIGITS
            {
                // int() refuses more than 4300 decimal digits (ValueError).
                return Err(Invalid);
            }
            return Ok((pos + m.end(), Node::Scalar));
        }
        for special in ["inf", "nan", "-inf", "+inf", "-nan", "+nan"] {
            if self.starts(pos, special) {
                return Ok((pos + special.len(), Node::Scalar));
            }
        }
        Err(Invalid)
    }
}

fn valid_date(year: u32, month: u32, day: u32) -> bool {
    let leap = year.is_multiple_of(4) && (!year.is_multiple_of(100) || year.is_multiple_of(400));
    let days = match month {
        2 if leap => 29,
        2 => 28,
        4 | 6 | 9 | 11 => 30,
        _ => 31,
    };
    (1..=9999).contains(&year) && (1..=12).contains(&month) && (1..=days).contains(&day)
}

fn document(s: &str) -> R<()> {
    let src = s.replace("\r\n", "\n");
    let p = Parser {
        src: &src,
        b: src.as_bytes(),
    };
    let mut pos = 0;
    let mut data: HashMap<String, Node> = HashMap::new();
    let mut flags = Flags::default();
    let mut header: Vec<String> = Vec::new();
    loop {
        pos = p.skip(pos, false);
        let Some(c) = p.at(pos) else { break };
        if c == b'\n' {
            pos += 1;
            continue;
        }
        if bare(c) || c == b'"' || c == b'\'' {
            pos = key_value_rule(&p, pos, &mut data, &mut flags, &header)?;
            pos = p.skip(pos, false);
        } else if c == b'[' {
            flags.finalize_pending();
            let list = p.at(pos + 1) == Some(b'[');
            let (q, key) = p.key(p.skip(pos + if list { 2 } else { 1 }, false))?;
            if list {
                if flags.is(&key, FROZEN) {
                    return Err(Invalid);
                }
                flags.unset_all(&key);
                flags.set(&key, EXPLICIT_NEST, false);
                append_nest_to_list(&mut data, &key)?;
                if !p.starts(q, "]]") {
                    return Err(Invalid);
                }
                pos = q + 2;
            } else {
                if flags.is(&key, EXPLICIT_NEST) || flags.is(&key, FROZEN) {
                    return Err(Invalid);
                }
                flags.set(&key, EXPLICIT_NEST, false);
                nest(&mut data, &key, true)?;
                if !p.starts(q, "]") {
                    return Err(Invalid);
                }
                pos = q + 1;
            }
            header = key;
            pos = p.skip(pos, false);
        } else if c != b'#' {
            return Err(Invalid);
        }
        pos = p.skip_comment(pos)?;
        match p.at(pos) {
            None => break,
            Some(b'\n') => pos += 1,
            Some(_) => return Err(Invalid),
        }
    }
    Ok(())
}

fn key_value_rule(
    p: &Parser,
    pos: usize,
    data: &mut HashMap<String, Node>,
    flags: &mut Flags,
    header: &[String],
) -> R<usize> {
    // loads -> key_value_rule -> parse_key_value_pair -> parse_value.
    let (pos, key, value) = p.key_value_pair(pos, 2)?;
    let (parent, stem) = key.split_at(key.len() - 1);
    let absolute = |k: &[String]| [header, k].concat();
    for i in 1..key.len() {
        let cont_key = absolute(&key[..i]);
        if flags.is(&cont_key, EXPLICIT_NEST) {
            return Err(Invalid);
        }
        flags.add_pending(&cont_key, EXPLICIT_NEST);
    }
    let abs_parent = absolute(parent);
    if flags.is(&abs_parent, FROZEN) {
        return Err(Invalid);
    }
    let cont = nest(data, &abs_parent, true)?;
    if cont.contains_key(&stem[0]) {
        return Err(Invalid);
    }
    if matches!(value, Node::Table(_) | Node::List(_)) {
        flags.set(&absolute(&key), FROZEN, true);
    }
    cont.insert(stem[0].clone(), value);
    Ok(pos)
}

/// `tomllib.loads(text)` succeeds.
pub fn valid(text: &str) -> bool {
    document(text).is_ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tomllib_acceptance() {
        for ok in [
            "a = 1\n[b]\nc = \"x\" # note\n[[d]]\ne = 2020-02-29\n[[d]]\nf = 0x1_f",
            "a.b = 1\na.c = [1, {x = 2}]\n\"q\".'r' = '''\nline'''",
            "t = 07:32:00\ndt = 1979-05-27T07:32:00.999999-07:00\nf = -inf\ng = 1_000.5e+3",
            "s = \"\"\"a \\\n   b\"\"\"\"\"",
        ] {
            assert!(valid(ok), "{ok}");
        }
        for bad in [
            "a = {b = 1,}",
            "a = {\nb = 1}",
            "a = \"\\e\"",
            "a = 1979-05-27T07:32Z",
            "a = 2021-02-29",
            "a = 0000-01-01",
            "a = 1\na = 2",
            "[a]\n[a]",
            "a = [1]\n[[a]]",
            "a.b = 1\n[a]",
            "a = 01",
            "a = \"\u{7f}\"",
        ] {
            assert!(!valid(bad), "{bad}");
        }
        assert!(valid(&format!("a = {}", "1".repeat(4300))));
        assert!(!valid(&format!("a = {}", "1".repeat(4301))));
        let arrays = |n: usize| format!("a = {}{}", "[".repeat(n), "]".repeat(n));
        let tables = |n: usize| format!("a = {}1{}", "{b=".repeat(n), "}".repeat(n));
        assert!(valid(&arrays(494)) && !valid(&arrays(495)));
        assert!(valid(&tables(329)) && !valid(&tables(330)));
    }

    /// Validity recorded from `tomllib` by `vectors/generate.py`: a battery and seeded mutations.
    #[test]
    fn matches_python_vectors() {
        let cases: serde_json::Value =
            serde_json::from_str(include_str!("../../vectors/toml.json")).unwrap();
        let wrong: Vec<&str> = cases
            .as_array()
            .unwrap()
            .iter()
            .filter(|c| valid(c["text"].as_str().unwrap()) != c["valid"].as_bool().unwrap())
            .map(|c| c["text"].as_str().unwrap())
            .collect();
        assert!(wrong.is_empty(), "{} differ: {wrong:?}", wrong.len());
    }
}
