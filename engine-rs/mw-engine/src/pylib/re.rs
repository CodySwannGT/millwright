//! Python `re` patterns on `fancy_regex`, translated so they match exactly what Python matches.
//!
//! Python and Rust agree on leftmost-first matching and on most syntax. They differ in what the
//! translation rewrites: `\w`, `\d`, `\s` and `\b` use Python's own character classes
//! (`super::tables`); `$` also matches before a final newline; `re.IGNORECASE` matches `i` with
//! `İ` and `ı` (Rust's case folding does not), so letters are expanded here instead of using
//! Rust's `(?i)`. Byte patterns (`rb"..."`) are ASCII-only and run on the bytes read as Latin-1.
//! Unsupported syntax (back references, non-ASCII letters under IGNORECASE) and a pattern that does
//! not parse panic when the pattern is made, which the module tests exercise for every pattern.
//! The `search`, `match` and `fullmatch` forms are built on first use: with Python's character
//! classes each build costs up to 20 ms, and most patterns only ever use one form.
//!
//! Dependency `fancy-regex` (=0.22.0): Python patterns here use look-ahead and look-behind, which
//! the `regex` crate lacks; fancy-regex adds them and backtracks like Python's engine.

use super::tables::{DIGIT, SPACE, WORD};
use std::fmt::Write as _;
use std::sync::{LazyLock, OnceLock};

/// A compiled Python pattern, with its `search`, `match` and `fullmatch` forms.
#[derive(Debug)]
pub struct Regex {
    body: String,
    // Built on first use. Python's character classes make each of them cost up to 20 ms.
    search: OnceLock<fancy_regex::Regex>,
    start: OnceLock<fancy_regex::Regex>,
    full: OnceLock<fancy_regex::Regex>,
    bytes: bool,
}

/// One match: byte offsets into the searched text, by group.
#[derive(Debug, Clone)]
pub struct Match<'t> {
    text: &'t str,
    groups: Vec<Option<(usize, usize)>>,
    names: Vec<(String, usize)>,
}

impl<'t> Match<'t> {
    /// `m[0]`.
    pub fn as_str(&self) -> &'t str {
        self.group(0).unwrap_or_default()
    }

    /// `m[i]`; `None` for a group that did not take part.
    pub fn group(&self, i: usize) -> Option<&'t str> {
        self.groups
            .get(i)
            .copied()
            .flatten()
            .map(|(a, b)| &self.text[a..b])
    }

    /// `m[i]`, or `""` for a group that did not take part.
    pub fn get(&self, i: usize) -> &'t str {
        self.group(i).unwrap_or_default()
    }

    /// `m["name"]`.
    pub fn name(&self, name: &str) -> Option<&'t str> {
        let i = self.names.iter().find(|(n, _)| n == name)?.1;
        self.group(i)
    }

    /// `m.start()`, in bytes.
    pub fn start(&self) -> usize {
        self.groups[0].map_or(0, |g| g.0)
    }

    /// `m.end()`, in bytes.
    pub fn end(&self) -> usize {
        self.groups[0].map_or(0, |g| g.1)
    }

    /// `m.groups()`.
    pub fn groups(&self) -> Vec<Option<&'t str>> {
        (1..self.groups.len()).map(|i| self.group(i)).collect()
    }
}

fn build(pattern: &str) -> fancy_regex::Regex {
    fancy_regex::RegexBuilder::new(pattern)
        // Python has no backtracking limit.
        .backtrack_limit(usize::MAX)
        // Nor a size limit: Python's `\w` is a large class, and counted repeats of it are large.
        .delegate_size_limit(1 << 30)
        .build()
        .unwrap_or_else(|e| panic!("pattern {pattern:?}: {e}"))
}

impl Regex {
    /// `re.compile(pattern)`.
    pub fn new(pattern: &str) -> Regex {
        Regex::with(pattern, false, false)
    }

    /// `re.compile(pattern, re.I)`.
    pub fn icase(pattern: &str) -> Regex {
        Regex::with(pattern, true, false)
    }

    /// `re.compile(rb"...", flags)`: ASCII classes and case, searched with `search_bytes`.
    pub fn bytes(pattern: &str, ignorecase: bool) -> Regex {
        Regex::with(pattern, ignorecase, true)
    }

    fn with(pattern: &str, ignorecase: bool, bytes: bool) -> Regex {
        let body = translate(pattern, ignorecase, bytes);
        // Refuse a pattern that does not parse now, when it is made, never on first use.
        if let Err(e) = fancy_regex::Expr::parse_tree(&format!(r"\A(?:{body})\z")) {
            panic!("pattern {pattern:?}: {e}");
        }
        Regex {
            body,
            search: OnceLock::new(),
            start: OnceLock::new(),
            full: OnceLock::new(),
            bytes,
        }
    }

    fn run<'t>(re: &fancy_regex::Regex, text: &'t str, pos: usize) -> Option<Match<'t>> {
        // The backtracking limit is off, so the only runtime error cannot happen.
        let caps = re.captures_from_pos(text, pos).ok()??;
        let groups = (0..caps.len())
            .map(|i| caps.get(i).map(|m| (m.start(), m.end())))
            .collect();
        let names = re
            .capture_names()
            .enumerate()
            .filter_map(|(i, n)| n.map(|n| (n.to_string(), i)))
            .collect();
        Some(Match {
            text,
            groups,
            names,
        })
    }

    /// `p.search(text)`.
    pub fn search<'t>(&self, text: &'t str) -> Option<Match<'t>> {
        Regex::run(self.search.get_or_init(|| build(&self.body)), text, 0)
    }

    /// `bool(p.search(text))`.
    pub fn is_match(&self, text: &str) -> bool {
        self.search
            .get_or_init(|| build(&self.body))
            .is_match(text)
            .unwrap_or(false)
    }

    /// `p.match(text)`.
    pub fn match_<'t>(&self, text: &'t str) -> Option<Match<'t>> {
        Regex::run(
            self.start
                .get_or_init(|| build(&format!(r"\A(?:{})", self.body))),
            text,
            0,
        )
    }

    /// `p.fullmatch(text)`.
    pub fn fullmatch<'t>(&self, text: &'t str) -> Option<Match<'t>> {
        Regex::run(
            self.full
                .get_or_init(|| build(&format!(r"\A(?:{})\z", self.body))),
            text,
            0,
        )
    }

    /// `p.finditer(text)`, for patterns that never match the empty string.
    pub fn finditer<'t>(&self, text: &'t str) -> Vec<Match<'t>> {
        let mut out = Vec::new();
        let mut pos = 0;
        while pos <= text.len() {
            let Some(m) = Regex::run(self.search.get_or_init(|| build(&self.body)), text, pos)
            else {
                break;
            };
            pos = if m.end() > m.start() {
                m.end()
            } else {
                // An empty match: Python moves on by one character.
                m.end() + text[m.end()..].chars().next().map_or(1, char::len_utf8)
            };
            out.push(m);
        }
        out
    }

    /// `p.findall(text)` for a pattern with one group.
    pub fn findall<'t>(&self, text: &'t str) -> Vec<&'t str> {
        self.finditer(text).iter().map(|m| m.get(1)).collect()
    }

    /// `p.sub("", text)`.
    pub fn remove(&self, text: &str) -> String {
        let mut out = String::new();
        let mut last = 0;
        for m in self.finditer(text) {
            out.push_str(&text[last..m.start()]);
            last = m.end();
        }
        out.push_str(&text[last..]);
        out
    }

    /// `p.split(text)[0]`.
    pub fn split_first<'t>(&self, text: &'t str) -> &'t str {
        match self.search(text) {
            Some(m) => &text[..m.start()],
            None => text,
        }
    }

    /// `bool(p.search(data))` for a bytes pattern.
    pub fn search_bytes(&self, data: &[u8]) -> bool {
        assert!(self.bytes, "a str pattern searched bytes");
        let text: String = data.iter().map(|&b| char::from(b)).collect();
        self.is_match(&text)
    }
}

fn ranges(table: &[(u32, u32)]) -> String {
    let mut s = String::new();
    for &(a, b) in table {
        if a == b {
            let _ = write!(s, "\\x{{{a:x}}}");
        } else {
            let _ = write!(s, "\\x{{{a:x}}}-\\x{{{b:x}}}");
        }
    }
    s
}

static UNICODE_CLASSES: LazyLock<[String; 3]> =
    LazyLock::new(|| [ranges(WORD), ranges(DIGIT), ranges(SPACE)]);
const ASCII_CLASSES: [&str; 3] = ["0-9A-Z_a-z", "0-9", "\\t-\\r "];

/// The ranges of `\w`, `\d` or `\s` (by escape letter, lowercase).
fn category(letter: char, bytes: bool) -> &'static str {
    let i = match letter {
        'w' => 0,
        'd' => 1,
        _ => 2,
    };
    if bytes {
        ASCII_CLASSES[i]
    } else {
        &UNICODE_CLASSES[i]
    }
}

fn literal(c: char, out: &mut String) {
    if c.is_ascii_alphanumeric() || c == '_' || (!c.is_ascii() && !c.is_control()) {
        out.push(c);
    } else {
        let _ = write!(out, "\\x{{{:x}}}", c as u32);
    }
}

/// The characters Python's IGNORECASE treats as equal to an ASCII letter.
fn case_variants(c: char) -> Vec<char> {
    if !c.is_ascii_alphabetic() {
        return vec![c];
    }
    let lower = c.to_ascii_lowercase();
    let mut v = vec![lower, lower.to_ascii_uppercase()];
    match lower {
        'i' => v.extend(['\u{130}', '\u{131}']),
        'k' => v.push('\u{212a}'),
        's' => v.push('\u{17f}'),
        _ => {}
    }
    v
}

struct Translator<'p> {
    p: Vec<char>,
    i: usize,
    icase: bool,
    bytes: bool,
    out: String,
    _src: &'p str,
}

/// Translate Python pattern syntax to `fancy_regex` syntax with Python's meaning.
pub fn translate(pattern: &str, ignorecase: bool, bytes: bool) -> String {
    let mut t = Translator {
        p: pattern.chars().collect(),
        i: 0,
        icase: ignorecase,
        bytes,
        out: String::new(),
        _src: pattern,
    };
    // A leading global flag group, as `(?i)`.
    if t.p.starts_with(&['(', '?', 'i', ')']) {
        t.icase = true;
        t.i = 4;
    }
    t.run();
    t.out
}

impl Translator<'_> {
    fn peek(&self, k: usize) -> Option<char> {
        self.p.get(self.i + k).copied()
    }

    fn word(&self) -> String {
        format!("[{}]", category('w', self.bytes))
    }

    fn run(&mut self) {
        while let Some(c) = self.peek(0) {
            self.i += 1;
            match c {
                '\\' => self.escape(),
                '[' => self.class(),
                '$' => self.out.push_str("(?=\\n?\\z)"),
                '^' => self.out.push_str("\\A"),
                '.' => self.out.push_str(if self.bytes { "[^\\n]" } else { "." }),
                '(' => self.group(),
                ')' | '|' | '*' | '+' | '?' => self.out.push(c),
                '{' => self.brace(),
                c if self.icase && c.is_ascii_alphabetic() => self.letters(c),
                c => self.literal_char(c),
            }
        }
    }

    fn literal_char(&mut self, c: char) {
        assert!(
            !(self.icase && !c.is_ascii() && c.is_alphabetic()),
            "non-ASCII letter under IGNORECASE"
        );
        assert!(
            !(self.bytes && !c.is_ascii()),
            "non-ASCII in a bytes pattern"
        );
        literal(c, &mut self.out);
    }

    fn letters(&mut self, c: char) {
        self.out.push('[');
        for v in case_variants(c) {
            literal(v, &mut self.out);
        }
        self.out.push(']');
    }

    fn brace(&mut self) {
        // A repetition `{m}`, `{m,}` or `{m,n}`; any other brace is a literal.
        let rest: String = self.p[self.i..].iter().collect();
        let end = rest.find('}');
        let valid = end.is_some_and(|e| {
            let inner = &rest[..e];
            let mut parts = inner.splitn(2, ',');
            let a = parts.next().unwrap_or("");
            let b = parts.next();
            !a.is_empty()
                && a.bytes().all(|x| x.is_ascii_digit())
                && b.is_none_or(|b| b.bytes().all(|x| x.is_ascii_digit()))
        });
        if let (true, Some(e)) = (valid, end) {
            self.out.push('{');
            self.out.push_str(&rest[..e]);
            self.out.push('}');
            self.i += rest[..e].chars().count() + 1;
        } else {
            literal('{', &mut self.out);
        }
    }

    fn group(&mut self) {
        if self.peek(0) != Some('?') {
            self.out.push('(');
            return;
        }
        let rest: String = self.p[self.i..].iter().take(4).collect();
        for prefix in ["?:", "?=", "?!", "?<=", "?<!"] {
            if rest.starts_with(prefix) {
                self.out.push('(');
                self.out.push_str(prefix);
                self.i += prefix.len();
                return;
            }
        }
        if rest.starts_with("?P<") {
            self.out.push_str("(?P<");
            self.i += 3;
            while let Some(c) = self.peek(0) {
                self.i += 1;
                self.out.push(c);
                if c == '>' {
                    break;
                }
            }
            return;
        }
        panic!("unsupported group syntax in {:?}", self._src);
    }

    fn escape(&mut self) {
        let c = self.peek(0).expect("trailing backslash");
        self.i += 1;
        let word = self.word();
        match c {
            'w' | 'd' | 's' => {
                let _ = write!(self.out, "[{}]", category(c, self.bytes));
            }
            'W' | 'D' | 'S' => {
                let _ = write!(
                    self.out,
                    "[^{}]",
                    category(c.to_ascii_lowercase(), self.bytes)
                );
            }
            'b' => {
                let _ = write!(self.out, "(?:(?<={word})(?!{word})|(?<!{word})(?={word}))");
            }
            'B' => {
                let _ = write!(self.out, "(?:(?<={word})(?={word})|(?<!{word})(?!{word}))");
            }
            'A' => self.out.push_str("\\A"),
            'Z' => self.out.push_str("\\z"),
            'n' => self.out.push_str("\\n"),
            't' => self.out.push_str("\\t"),
            'r' => self.out.push_str("\\r"),
            'f' => self.out.push_str("\\f"),
            'v' => self.out.push_str("\\v"),
            c if c.is_ascii_alphanumeric() => panic!("unsupported escape \\{c}"),
            c => self.literal_char(c),
        }
    }

    /// One escape or character inside a class, as a set item.
    fn class_item(&mut self) -> Item {
        let c = self.peek(0).expect("unterminated class");
        self.i += 1;
        if c != '\\' {
            return Item::Char(c);
        }
        let e = self.peek(0).expect("trailing backslash");
        self.i += 1;
        match e {
            'w' | 'd' | 's' => Item::Category(e, false),
            'W' | 'D' | 'S' => Item::Category(e.to_ascii_lowercase(), true),
            'n' => Item::Char('\n'),
            't' => Item::Char('\t'),
            'r' => Item::Char('\r'),
            'f' => Item::Char('\x0c'),
            'v' => Item::Char('\x0b'),
            e if e.is_ascii_alphanumeric() => panic!("unsupported class escape \\{e}"),
            e => Item::Char(e),
        }
    }

    fn class(&mut self) {
        let negated = self.peek(0) == Some('^');
        if negated {
            self.i += 1;
        }
        let mut items: Vec<Item> = Vec::new();
        let mut first = true;
        loop {
            let c = self.peek(0).expect("unterminated class");
            if c == ']' && !first {
                self.i += 1;
                break;
            }
            first = false;
            let item = self.class_item();
            // A range `a-b`, unless `-` ends the class.
            if let Item::Char(a) = item
                && self.peek(0) == Some('-')
                && self.peek(1).is_some_and(|x| x != ']')
            {
                self.i += 1;
                match self.class_item() {
                    Item::Char(b) => items.push(Item::Range(a, b)),
                    other => {
                        items.push(Item::Char(a));
                        items.push(Item::Char('-'));
                        items.push(other);
                    }
                }
                continue;
            }
            items.push(item);
        }
        let mut s = String::from("[");
        if negated {
            s.push('^');
        }
        for item in &items {
            match *item {
                Item::Char(c) => {
                    assert!(!(self.bytes && !c.is_ascii()), "non-ASCII in a bytes class");
                    let chars = if self.icase {
                        case_variants(c)
                    } else {
                        vec![c]
                    };
                    for v in chars {
                        literal(v, &mut s);
                    }
                }
                Item::Range(a, b) => {
                    literal(a, &mut s);
                    s.push('-');
                    literal(b, &mut s);
                    if self.icase {
                        assert!(b.is_ascii(), "non-ASCII range under IGNORECASE");
                        for x in a..=b {
                            if x.is_ascii_alphabetic() {
                                for v in case_variants(x) {
                                    literal(v, &mut s);
                                }
                            }
                        }
                    }
                }
                Item::Category(k, neg) => {
                    let _ = write!(
                        s,
                        "[{}{}]",
                        if neg { "^" } else { "" },
                        category(k, self.bytes)
                    );
                }
            }
        }
        s.push(']');
        self.out.push_str(&s);
    }
}

#[derive(Clone, Copy)]
enum Item {
    Char(char),
    Range(char, char),
    Category(char, bool),
}

#[cfg(test)]
mod tests {
    #[test]
    fn a_pattern_that_cannot_work_fails_when_it_is_made() {
        // Each of these panics in `Regex::new` itself, before any form is built or searched.
        for pattern in ["(a", "a)", "[a", r"(?P<x>a)(?P=x)", r"\1", "a**"] {
            let made = std::panic::catch_unwind(|| super::Regex::new(pattern));
            assert!(made.is_err(), "{pattern:?} was accepted");
        }
        let fine = super::Regex::new(r"(?<=a)b\w+");
        assert!(fine.search("abc").is_some());
        assert!(fine.fullmatch("bc").is_none());
    }

    use super::*;

    #[test]
    fn python_meanings() {
        // `$` before a final newline, and only there.
        assert!(Regex::new("a$").is_match("a\n"));
        assert!(!Regex::new("a$").is_match("a\n\n"));
        assert!(Regex::new("a$").fullmatch("a\n").is_none());
        // IGNORECASE: dotless and dotted i, Kelvin and long s.
        assert!(Regex::icase("[a-z]").fullmatch("İ").is_some());
        assert!(Regex::icase("[^a-z]").fullmatch("ı").is_none());
        assert!(Regex::icase("k").fullmatch("\u{212a}").is_some());
        // Python's \w excludes combining marks and includes other numbers.
        assert!(Regex::new(r"e\b").is_match("e\u{301}"));
        assert!(Regex::new(r"\w").fullmatch("½").is_some());
        assert!(Regex::new(r"\s").fullmatch("\x1c").is_some());
        assert!(Regex::new(r"(?<!\w)ab(?!\w)").is_match("é ab."));
        // Bytes patterns stay ASCII.
        assert!(!Regex::bytes(r"\w", false).search_bytes("é".as_bytes()));
        assert!(Regex::bytes(r"(?<!\w)lint(?!\w)", true).search_bytes(b"x LINT y"));
        let m = Regex::new(r"(?P<mode>a+)(b)?").search("xaa").unwrap();
        assert_eq!(
            (m.name("mode"), m.group(2), m.start()),
            (Some("aa"), None, 1)
        );
        assert_eq!(
            Regex::new("{a}x{1,2}").fullmatch("{a}xx").map(|m| m.end()),
            Some(5)
        );
    }
}
