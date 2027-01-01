//! `engine/prose.py`: what a project's own documents say, in whole paragraphs with the headings
//! above them. Positions and lengths are counted in characters, as Python counts them.

use super::credential_text;
use super::knowledge::words as knowledge_words;
use crate::py::{self, Dumps};
use crate::pylib::casefold::casefold;
use crate::pylib::re::Regex;
use crate::pylib::text;
use mw_store::Error;
use serde_json::{Map, Value, json};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::sync::LazyLock;

pub const FILES: &[&str] = &[".md", ".mdx", ".rst", ".adoc"];
pub const KIND: &str = "prose";
pub const LONGEST: usize = 1000;
pub const TITLE: usize = 200;
pub const TRAIL: usize = 300;

static WORD: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[^\W_]+"));
static ITEM: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(?:[-*+]|\d{1,9}[.)])\s+"));
static HEADING: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(#{1,6}|={1,6})\s+(\S.*)"));
static FENCE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(`{3,}|~{3,})(.*)"));

/// These stand in nearly every sentence, so a text that shares only them with a question says
/// nothing about it.
const FILLER: &str = "a about am an and any are as at be been being but by can could did do does each every for from had has have he her here him his
how i if in into is it its may me might much many must my of off on or our out over shall she should so some such than that the their them then there these
they this those to too up us was we were what when where which who whom whose why will with would you your
aber als auf aus bei beim das dem den der des dich dir du ein eine einem einen einer eines er es f\u{fc}r ich ihr im ist kann mein mit nach oder sich sie sind
soll und uns unser vom von wann warum was wer wie wir wo zu zum zur
au aux avec ce ces cette dans de des du elle est et il ils je la le les leur leurs nous o\u{f9} par pour quand que quel quelle qui sa ses sont sur un une vous
al como cu\u{e1}l cu\u{e1}ndo d\u{f3}nde el en es esta este hay las lo los nos para por qu\u{e9} qui\u{e9}n se su sus un una y";

fn filler(word: &str) -> bool {
    FILLER.split_whitespace().any(|w| w == word)
}

fn chars(s: &str) -> usize {
    s.chars().count()
}

/// `s[:n]` in characters.
fn head(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}

/// `s[-n:]` in characters.
fn tail(s: &str, n: usize) -> String {
    let count = chars(s);
    s.chars().skip(count.saturating_sub(n)).collect()
}

/// `set(words(query).split())` with knowledge's `words`.
fn word_set(query: &Value) -> BTreeSet<String> {
    knowledge_words(query)
        .split(' ')
        .filter(|w| !w.is_empty())
        .map(String::from)
        .collect()
}

/// `telling(query, words)`: the words of a question that say what it is about. All of them when
/// it has no others.
///
/// US, IT and WHO in capitals are names and no filler. They keep their capitals and match only the
/// same.
pub fn telling(query: &Value) -> BTreeSet<String> {
    let asked = word_set(query);
    let mut names = BTreeSet::new();
    if let Value::String(q) = query
        && (text::upper(q) != *q || asked.len() == 1)
    {
        // Not when somebody writes everything in capitals.
        for m in WORD.finditer(q) {
            let word = m.as_str();
            if chars(word) > 1 && text::isupper(word) && filler(&casefold(word)) {
                names.insert(word.to_string());
            }
        }
    }
    let told: BTreeSet<String> = asked
        .iter()
        .filter(|w| !filler(w))
        .cloned()
        .chain(names)
        .collect();
    if told.is_empty() { asked } else { told }
}

/// `named(values, asked)`: the names in capitals among the asked words that stand in one of the
/// values in the same form.
pub fn named(values: &[&Value], asked: &BTreeSet<String>) -> BTreeSet<String> {
    let names: BTreeSet<&String> = asked.iter().filter(|w| casefold(w) != **w).collect();
    let mut out = BTreeSet::new();
    if names.is_empty() {
        return out;
    }
    for value in values {
        let flat = match value {
            Value::String(s) => s.clone(),
            other => py::dumps(
                other,
                &Dumps {
                    unicode: true,
                    ..Dumps::default()
                },
            )
            .replace("\\n", " "),
        };
        for m in WORD.finditer(&flat) {
            if names.iter().any(|n| n.as_str() == m.as_str()) {
                out.insert(m.as_str().to_string());
            }
        }
    }
    out
}

/// `_HISS`: after these an "e" comes before the "s": boxes, matches.
const HISS: [&str; 5] = ["s", "x", "z", "ch", "sh"];

fn hisses(word: &str) -> bool {
    HISS.iter().any(|h| word.ends_with(h))
}

/// `word[:-n]` in characters.
fn drop_last(word: &str, n: usize) -> &str {
    let keep = word.chars().count().saturating_sub(n);
    let end = word.char_indices().nth(keep).map_or(word.len(), |(i, _)| i);
    &word[..end]
}

/// `forms(asked)`: the same words for one and for many. Who asks about refunds means what is
/// written about a refund.
pub fn forms(asked: &BTreeSet<String>) -> BTreeSet<String> {
    let mut found = BTreeSet::new();
    for word in asked {
        if chars(word) < 3 || !text::isalpha(word) || *word != casefold(word) {
            continue;
        }
        found.insert(format!("{word}{}", if hisses(word) { "es" } else { "s" }));
        if word.ends_with('y') {
            found.insert(format!("{}ies", drop_last(word, 1)));
        }
        if word.ends_with("ies") {
            found.insert(format!("{}y", drop_last(word, 3)));
        }
        if word.ends_with('s') && !["ss", "us", "is"].iter().any(|e| word.ends_with(e)) {
            found.insert(drop_last(word, 1).to_string());
            if word.ends_with("es") && hisses(drop_last(word, 2)) {
                found.insert(drop_last(word, 2).to_string());
            }
        }
    }
    found
        .into_iter()
        .filter(|w| chars(w) > 2 && !asked.contains(w) && !filler(w))
        .collect()
}

/// `missing(asked, page)`: the words of a question that a page does not have, so that a reader
/// sees how far the page answers it.
pub fn missing(asked: &BTreeSet<String>, page: &HashMap<String, usize>) -> Vec<String> {
    asked
        .iter()
        .filter(|w| {
            let one = BTreeSet::from([w.to_string()]);
            !(page.contains_key(w.as_str()) || forms(&one).iter().any(|f| page.contains_key(f)))
        })
        .cloned()
        .collect()
}

/// One piece of a document.
#[derive(Debug, Clone, PartialEq)]
pub struct Piece {
    pub line: usize,
    pub end: usize,
    /// The headings it stands under. A heading is the last of its own.
    pub above: Vec<String>,
    pub text: String,
    /// title, text, item, row or code
    pub form: &'static str,
    pub indent: usize,
}

#[derive(Clone, Copy, PartialEq)]
enum Style {
    Md,
    Rst,
    Adoc,
}

/// `_Reader`: go through a document once. The time depends only on its size, whatever a line
/// holds.
struct Reader {
    style: Style,
    found: Vec<Piece>,
    held: Vec<String>,
    start: usize,
    form: &'static str,
    indent: usize,
    titles: Vec<(usize, String)>,
    marks: Vec<(char, bool)>,
    over: Option<(char, usize)>,
    fence: Option<String>,
    table: bool,
}

fn lstrip_len(line: &str) -> usize {
    chars(line) - chars(text::lstrip(line))
}

fn same_chars(s: &str) -> bool {
    let mut it = s.chars();
    match it.next() {
        Some(first) => it.all(|c| c == first),
        None => false,
    }
}

impl Reader {
    fn new(style: Style) -> Reader {
        Reader {
            style,
            found: Vec::new(),
            held: Vec::new(),
            start: 0,
            form: "text",
            indent: 0,
            titles: Vec::new(),
            marks: Vec::new(),
            over: None,
            fence: None,
            table: false,
        }
    }

    fn add(&mut self, number: usize, text: String, form: &'static str, indent: usize) {
        if self.held.is_empty() {
            self.start = number;
            self.form = form;
            self.indent = indent;
        }
        self.held.push(text);
    }

    fn flush(&mut self, end: usize) {
        let joined = self.held.join("\n");
        let text = text::rstrip(&joined);
        if !text.is_empty() {
            self.found.push(Piece {
                line: self.start,
                end,
                above: self.titles.iter().map(|(_, n)| n.clone()).collect(),
                text: text.to_string(),
                form: self.form,
                indent: self.indent,
            });
        }
        self.held.clear();
        self.form = "text";
    }

    fn title(&mut self, level: usize, name: &str, shown: &str, start: usize, end: usize) {
        self.held.clear();
        self.form = "text";
        if chars(name) > TITLE {
            // Too long for a heading, and still worth finding.
            self.add(start, name.to_string(), "text", 0);
            self.flush(end);
        }
        self.titles.retain(|(l, _)| *l < level);
        self.titles.push((level, head(name, TITLE)));
        self.found.push(Piece {
            line: start,
            end,
            above: self.titles.iter().map(|(_, n)| n.clone()).collect(),
            text: head(shown, TITLE),
            form: "title",
            indent: 0,
        });
    }

    /// The level that a line such as ===== gives to the text above it, if it does.
    fn underlined(&mut self, mark: &str) -> Option<usize> {
        let name = self.held.join(" ");
        let first = mark.chars().next()?;
        if name.is_empty() || self.form != "text" || chars(mark) < 2 || chars(&name) > TITLE {
            return None;
        }
        match self.style {
            Style::Md => {
                return match first {
                    '=' => Some(1),
                    '-' => Some(2),
                    _ => None,
                };
            }
            _ if self.held.len() > 1 => return None,
            Style::Adoc => {
                let n0 = name.chars().next()?;
                let fits = chars(&name).abs_diff(chars(mark)) <= 2 && !"[.".contains(n0);
                return if fits {
                    "=-~^+".find(first).map(|i| i + 1)
                } else {
                    None
                };
            }
            Style::Rst => {}
        }
        if chars(mark) < 4.min(chars(&name)) {
            return None;
        }
        let kind = (
            first,
            self.over == Some((first, self.start.wrapping_sub(1))),
        );
        if !self.marks.contains(&kind) {
            self.marks.push(kind);
        }
        self.marks.iter().position(|k| *k == kind).map(|i| i + 1)
    }

    /// A line without a letter or digit ends a paragraph, or says what the text above it is.
    fn rule(&mut self, number: usize, text: &str) {
        let same = same_chars(text);
        let first = text.chars().next().unwrap_or_default();
        if let Some(level) = if same { self.underlined(text) } else { None } {
            let name = self.held.join(" ");
            let start = self.start;
            self.title(level, &name, &name, start, number);
        } else if same || self.form != "text" {
            self.flush(number - 1);
            if self.style == Style::Adoc && same && "-.".contains(first) && chars(text) > 3 {
                self.fence = Some(text.to_string());
            }
        }
        // Any other such line belongs to a table that has no outer lines, so its rows stay with
        // their header.
        self.over = if same { Some((first, number)) } else { None };
    }

    fn heading(&self, line: &str, text: &str) -> Option<(usize, String)> {
        if self.style == Style::Rst || lstrip_len(line) >= 4 {
            return None;
        }
        let found = HEADING.match_(text)?;
        let marks = found.get(1);
        if marks.starts_with('=') && self.style != Style::Adoc {
            return None;
        }
        let name = text::rstrip(found.get(2)).to_string();
        let bare = name.trim_end_matches(['#', '=']);
        let shown = if bare != name && bare.chars().last().is_none_or(text::is_space) {
            text::rstrip(bare).to_string()
        } else {
            name.clone()
        };
        Some((chars(marks), shown))
    }

    fn read(mut self, body: &str) -> Vec<Piece> {
        let lines = text::splitlines(body);
        let first = self.front(&lines);
        for (i, line) in lines.iter().enumerate().skip(first) {
            let number = i + 1;
            let line = *line;
            let text = text::strip(line);
            if let Some(fence) = self.fence.clone() {
                let f0 = fence.chars().next().unwrap_or_default();
                if !text.is_empty() && text.chars().all(|c| c == f0) && chars(text) >= chars(&fence)
                {
                    self.flush(number - 1);
                    self.fence = None;
                } else if !text.is_empty() || !self.held.is_empty() {
                    self.add(number, text::rstrip(line).to_string(), "code", 0);
                }
                continue;
            }
            if self.style != Style::Rst {
                let unlisted = sub_first(&ITEM, text);
                if let Some(found) = FENCE.match_(&unlisted)
                    && !found.get(2).contains('`')
                {
                    self.flush(number - 1);
                    self.fence = Some(found.get(1).to_string());
                    continue;
                }
            }
            if text.is_empty() {
                if !self.table {
                    self.flush(number - 1);
                }
            } else if !text.chars().any(is_alnum) {
                self.rule(number, text);
            } else if let Some((level, name)) = self.heading(line, text) {
                self.table = false;
                self.flush(number - 1);
                self.title(level, &name, text, number, number);
            } else {
                let form = if text.starts_with('|') {
                    "row"
                } else if ITEM.match_(text).is_some() {
                    "item"
                } else {
                    "text"
                };
                if form != "text" {
                    self.flush(number - 1);
                }
                self.add(number, text.to_string(), form, lstrip_len(line));
                let low = text::lower(text);
                self.table = !low.contains("</table") && (self.table || low.starts_with("<table"));
            }
        }
        self.flush(lines.len());
        self.found
    }

    /// The settings between two --- lines at the top. Return how many lines they take.
    fn front(&mut self, lines: &[&str]) -> usize {
        if self.style != Style::Md || lines.is_empty() || text::rstrip(lines[0]) != "---" {
            return 0;
        }
        let end = lines
            .iter()
            .enumerate()
            .skip(1)
            .find(|(_, l)| matches!(text::rstrip(l), "---" | "..."))
            .map_or(0, |(i, _)| i + 1);
        let upto = end.saturating_sub(1).max(1);
        for (i, line) in lines.iter().enumerate().take(upto).skip(1) {
            let stripped = text::strip(line);
            if !stripped.is_empty() {
                self.add(i + 1, stripped.to_string(), "text", 0);
            }
        }
        self.flush(end.wrapping_sub(1));
        end
    }
}

/// `str.isalnum()` of one character: `\w` without `_`.
fn is_alnum(c: char) -> bool {
    text::is_word(c) && c != '_'
}

/// `pattern.sub("", text, 1)`.
fn sub_first(pattern: &Regex, text: &str) -> String {
    match pattern.search(text) {
        Some(m) => format!("{}{}", &text[..m.start()], &text[m.end()..]),
        None => text.to_string(),
    }
}

/// `read(body, path)`: the pieces of a document in order. A list item, a table row and a block of
/// code stand alone.
pub fn read(body: &str, path: &str) -> Vec<Piece> {
    let low = text::lower(path);
    let style = if low.ends_with(".rst") {
        Style::Rst
    } else if low.ends_with(".adoc") {
        Style::Adoc
    } else {
        Style::Md
    };
    Reader::new(style).read(body)
}

/// `near(found)`: each piece, and whether a credential is named in its section or in a heading
/// above it.
///
/// A value often stands apart from its name: in the next paragraph, in a table column, or below a
/// heading. What stands above the first subheading counts for the subsections too, but there only
/// for a few lone words, tables and commands.
pub fn near(found: Vec<Piece>) -> Vec<(Piece, bool)> {
    let mut out = Vec::new();
    let mut above: Vec<Vec<String>> = Vec::new();
    let mut section: Vec<Piece> = Vec::new();
    let told = |section: &mut Vec<Piece>,
                above: &mut Vec<Vec<String>>,
                out: &mut Vec<(Piece, bool)>| {
        let at = section[0].above.clone();
        above.retain(|other| {
            at.len() >= other.len() && at[..other.len()] == other[..] && at != *other
        });
        let titled = at.iter().any(|t| credential_text::near(t));
        let own = section.iter().any(|p| credential_text::near(&p.text));
        for piece in section.drain(..) {
            let lone =
                piece.form == "row" || piece.form == "code" || text::split(&piece.text).len() < 8;
            let named = titled || own || !above.is_empty() && lone;
            out.push((piece, named));
        }
        if own {
            above.push(at);
        }
    };
    for piece in found {
        if !section.is_empty() && piece.form == "title" {
            told(&mut section, &mut above, &mut out);
        }
        section.push(piece);
    }
    if !section.is_empty() {
        told(&mut section, &mut above, &mut out);
    }
    out
}

/// `_cut(text, code)`: the parts of a long text, each with the number of lines before it.
fn cut(text: &str, code: bool) -> Vec<(usize, String)> {
    let original: Vec<char> = text.chars().collect();
    let flat: Vec<char> = if code {
        original.clone()
    } else {
        original
            .iter()
            .map(|&c| if c == '\n' { ' ' } else { c })
            .collect()
    };
    let lines_before = |upto: usize| original[..upto].iter().filter(|&&c| c == '\n').count();
    let string = |s: &[char]| s.iter().collect::<String>();
    let mut out = Vec::new();
    let mut start = 0;
    while flat.len() - start > LONGEST {
        let marks: &[&[char]] = if code {
            &[&['\n']]
        } else {
            &[&['.', ' '], &[' ']]
        };
        let limit = (start + LONGEST).min(flat.len());
        let mut at_cut = start + LONGEST;
        for mark in marks {
            // `flat.rfind(mark, start, start + LONGEST) > start`
            let found = (start..=limit.saturating_sub(mark.len()))
                .rev()
                .find(|&i| flat[i..i + mark.len()] == **mark);
            if let Some(at) = found
                && at > start
            {
                at_cut = at + 1;
                break;
            }
        }
        out.push((
            lines_before(start),
            text::strip(&string(&flat[start..at_cut])).to_string(),
        ));
        let window = string(&flat[at_cut..(at_cut + 100).min(flat.len())]);
        let kept = if code {
            window.trim_start_matches('\n').to_string()
        } else {
            text::lstrip(&window).to_string()
        };
        start = at_cut + (chars(&window) - chars(&kept));
    }
    let rest = string(&flat[start..]);
    if !text::strip(&rest).is_empty() {
        let shown = if code {
            text::rstrip(&rest)
        } else {
            text::strip(&rest)
        };
        out.push((lines_before(start), shown.to_string()));
    }
    out
}

/// `rows(...)`: the paragraphs, the headings and the lines beside a credential.
pub type Rows = (Vec<Value>, Vec<Value>, BTreeSet<usize>);

/// `rows(ref, body)`: the searchable pieces, the headings, and the lines near a credential. Rows
/// marked `near` still need `hide`.
pub fn rows(reference: &Map<String, Value>, body: &str) -> Result<Rows, Error> {
    let path = reference
        .get("path")
        .ok_or_else(|| Error::raised("KeyError"))?
        .as_str()
        .ok_or_else(|| Error::raised("AttributeError"))?;
    let (mut pieces, mut titles, mut lines) = (Vec::new(), Vec::new(), BTreeSet::new());
    for (piece, named) in near(read(body, path)) {
        if named {
            lines.extend(piece.line..=piece.end);
        }
        let mut row = reference.clone();
        if piece.form == "title" {
            row.insert("line".into(), json!(piece.line));
            row.insert("text".into(), json!(piece.text));
            row.insert("kind".into(), json!("observed"));
            if named {
                row.insert("near".into(), json!(true));
            }
            titles.push(Value::Object(row));
            continue;
        }
        let heading = tail(&piece.above.join(" > "), TRAIL);
        for (down, part) in cut(&piece.text, piece.form == "code") {
            let mut row = reference.clone();
            row.insert("line".into(), json!(piece.line + down));
            row.insert("text".into(), json!(part));
            row.insert("heading".into(), json!(heading));
            row.insert("kind".into(), json!(KIND));
            if named {
                row.insert("near".into(), json!(true));
            }
            pieces.push(Value::Object(row));
        }
    }
    Ok((pieces, titles, lines))
}

fn text_of<'a>(row: &'a Value, key: &str) -> Result<&'a str, Error> {
    py::item(row, key)?
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))
}

/// `rank(found, query, words, limit, also)`: the pieces that fit best. A rare word says more than a
/// common one, in any language with spaces between words (BM25).
///
/// `also` holds other names for what was asked. They count half, so the words somebody used come
/// first. Python sums each page's weights in the order of a set of strings, which its hash seed
/// decides; Rust takes them sorted, and Python's compensated sum makes the order matter only in the
/// last bit.
pub fn rank(
    found: &[Value],
    query: &Value,
    limit: usize,
    also: &BTreeSet<String>,
) -> Result<Vec<Value>, Error> {
    let asked = telling(query);
    let terms: BTreeSet<String> = asked.iter().chain(also.iter()).cloned().collect();
    let mut pages: Vec<(&Value, HashMap<String, usize>, usize)> = Vec::new();
    for row in found {
        let heading = match py::get(row, "heading", &json!(""))? {
            Value::String(s) => s.clone(),
            _ => return Err(Error::raised("TypeError")),
        };
        let joined = [text_of(row, "text")?, text_of(row, "path")?, &heading].join(" ");
        let mut page: HashMap<String, usize> = HashMap::new();
        let words = knowledge_words(&json!(joined));
        for w in words.split(' ').filter(|w| !w.is_empty()) {
            *page.entry(w.to_string()).or_default() += 1;
        }
        for w in named(&[&json!(joined)], &asked) {
            *page.entry(w).or_default() += 1;
        }
        let total = page.values().sum();
        pages.push((row, page, total));
    }
    if pages.is_empty() || terms.is_empty() {
        return Ok(Vec::new());
    }
    let n_pages = pages.len();
    let mut weight: BTreeMap<&String, f64> = BTreeMap::new();
    for term in &terms {
        let n = pages
            .iter()
            .filter(|(_, p, _)| p.contains_key(term))
            .count();
        if n > 0 {
            let idf = (1.0 + (n_pages as f64 - n as f64 + 0.5) / (n as f64 + 0.5)).ln();
            weight.insert(term, idf * if asked.contains(term) { 1.0 } else { 0.5 });
        }
    }
    let usual = pages.iter().map(|(_, _, t)| *t).sum::<usize>() as f64 / n_pages as f64;
    let phrase = format!(" {} ", knowledge_words(query));
    let mut scored = Vec::new();
    for (row, page, total) in &pages {
        let mut parts = Vec::new();
        for (term, w) in &weight {
            if let Some(&count) = page.get(*term) {
                let c = count as f64;
                parts.push(json!(
                    w * c * 2.2 / (c + 1.2 * (0.25 + 0.75 * *total as f64 / usual))
                ));
            }
        }
        let score = py::sum(parts.iter())?.as_f64().unwrap_or(0.0);
        if score != 0.0 {
            let lacks = missing(&asked, page);
            let own = format!(" {} ", knowledge_words(py::item(row, "text")?));
            let key = (
                if own.contains(&phrase) { -1 } else { 0 },
                -score,
                text_of(row, "repo")?.to_string(),
                text_of(row, "path")?.to_string(),
                py::item(row, "line")?
                    .as_i64()
                    .ok_or_else(|| Error::raised("TypeError"))?,
                text_of(row, "text")?.to_string(),
            );
            let out = if lacks.is_empty() {
                (*row).clone()
            } else {
                let Value::Object(mut r) = (*row).clone() else {
                    return Err(Error::raised("TypeError"));
                };
                r.insert("missing".into(), json!(lacks));
                Value::Object(r)
            };
            scored.push((key, out));
        }
    }
    scored.sort_by(|a, b| {
        let (x, y) = (&a.0, &b.0);
        x.0.cmp(&y.0)
            .then(x.1.total_cmp(&y.1))
            .then_with(|| x.2.cmp(&y.2))
            .then_with(|| x.3.cmp(&y.3))
            .then(x.4.cmp(&y.4))
            .then_with(|| x.5.cmp(&y.5))
    });
    Ok(scored.into_iter().take(limit).map(|(_, r)| r).collect())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::twin::{root, run_python};

    /// Documents of this repository, and made-up ones for each style and edge.
    fn documents() -> Vec<(String, String)> {
        let root = root();
        let mut docs = Vec::new();
        let mut paths: Vec<std::path::PathBuf> =
            ["README.md", "AGENTS.md", "SECURITY.md", "INTERFACE.md"]
                .iter()
                .map(|p| root.join(p))
                .collect();
        for dir in ["docs", "docs/millwright", "skills"] {
            if let Ok(entries) = std::fs::read_dir(root.join(dir)) {
                let mut more: Vec<_> = entries
                    .filter_map(|e| e.ok().map(|e| e.path()))
                    .filter(|p| {
                        p.extension()
                            .is_some_and(|x| ["md", "mdx", "rst", "adoc"].iter().any(|e| x == *e))
                    })
                    .collect();
                more.sort();
                docs.extend(more.into_iter().take(40));
            }
        }
        paths.extend(docs);
        let mut out: Vec<(String, String)> = paths
            .iter()
            .filter_map(|p| {
                let body = std::fs::read_to_string(p).ok()?;
                Some((
                    p.strip_prefix(&root).ok()?.to_string_lossy().into_owned(),
                    body,
                ))
            })
            .collect();
        let long = "word ".repeat(260) + "end. " + &"more ".repeat(300);
        let code = (0..400)
            .map(|i| format!("line {i} of code"))
            .collect::<Vec<_>>()
            .join("\n");
        for (path, body) in [
            (
                "a.md",
                "---\ntitle: x\nkey: y\n---\n# Top\n\nText under top.\n\n## Secrets\n\nThe password is on paper.\n\n| a | b |\n|---|---|\n| token | 123 |\n\n### Deeper\n\nshort one\n\nA long paragraph that has many words in it and goes on.\n",
            ),
            (
                "b.md",
                "Title\n=====\n\nSub\n---\n\n- item one\n- item two\n  continued\n1. first\n2) second\n\n```sh\nexport TOKEN=abc\n\n```\n\n~~~\ncode\n~~~\n<table>\n\n<tr><td>x</td></tr>\n</table>\nafter\n",
            ),
            (
                "c.rst",
                "Title\n=====\n\nText.\n\nSection\n-------\n\nMore text.\n\n=====\nOver\n=====\n\nBody.\n\n----\n\n# not a heading\n",
            ),
            (
                "d.adoc",
                "= Doc\n\n== Part\n\nText.\n\nTitle\n-----\n\n----\ncode block\n----\n\n....\nliteral\n....\n",
            ),
            (
                "e.md",
                "# Heading ##\n\n# Heading #x\n\n#NoSpace\n\n    # indented\n\n# \n\n## Trailing ###   \n",
            ),
            ("f.md", &format!("# Long\n\n{long}\n\n```\n{code}\n```\n")),
            (
                "g.md",
                &format!("{}\n{}\n", "x".repeat(300), "=".repeat(300)),
            ),
            (
                "h.MD",
                "no heading\r\nline two\u{2028}line three\n\n* a\n+ b\n",
            ),
            ("i.md", ""),
            ("j.md", "---\nno end\nstill\n"),
        ] {
            out.push((path.to_string(), body.to_string()));
        }
        out
    }

    #[test]
    fn forms_match_python() {
        // One word at a time and all together: singular and plural forms, hissing endings, words
        // too short or not lowercase letters, filler, and the words that `missing` looks for.
        let words = [
            "refunds",
            "refund",
            "box",
            "boxes",
            "match",
            "matches",
            "wish",
            "wishes",
            "buzz",
            "policy",
            "policies",
            "bus",
            "class",
            "analysis",
            "its",
            "yes",
            "ties",
            "tie",
            "as",
            "us",
            "ox",
            "Refunds",
            "caf\u{e9}s",
            "na\u{ef}ve",
            "x2s",
            "data",
            "fees",
            "sees",
            "lies",
            "ies",
            "ss",
            "\u{3c3}\u{3bf}\u{3c6}\u{3af}\u{3b1}s",
            "stra\u{df}es",
            "ies",
            "sys",
            "quizzes",
            "these",
            "was",
        ];
        let page: HashMap<String, usize> = [
            "refund", "boxes", "match", "wish", "policies", "class", "tie", "fee", "quiz",
        ]
        .iter()
        .map(|w| (w.to_string(), 1))
        .collect();
        let script = "import json, sys\nsys.path.insert(0, 'engine')\nimport prose\n\
             d = json.load(sys.stdin)\n\
             out = [sorted(prose.forms({w})) for w in d['words']]\n\
             out.append(sorted(prose.forms(set(d['words']))))\n\
             out.append(prose.missing(set(d['words']), d['page']))\n\
             print(json.dumps(out))\n";
        let input = json!({"words": words.to_vec(), "page": page}).to_string();
        let out = run_python(&["-c", script], input.as_bytes(), &root());
        let want: Value = serde_json::from_slice(&out).expect("json");
        let mut got: Vec<Value> = words
            .iter()
            .map(|w| json!(forms(&BTreeSet::from([w.to_string()]))))
            .collect();
        let all: BTreeSet<String> = words.iter().map(|w| w.to_string()).collect();
        got.push(json!(forms(&all)));
        got.push(json!(missing(&all, &page)));
        assert_eq!(Value::Array(got), want);
    }

    #[test]
    fn matches_python() {
        let docs = documents();
        let queries = [
            "How do I release?",
            "What is the WHO rule for US users",
            "IT",
            "the and of",
            "PASSWORD ROTATION",
            "token",
            "Agents look up what the factory knows",
            "",
        ];
        let script = "import json, sys\nsys.path.insert(0, 'engine')\nimport prose, knowledge\n\
             d = json.load(sys.stdin)\nall_rows = []\n\
             for path, body in d['docs']:\n\
             \x20   ref = dict(repo='app', path=path, revision='r')\n\
             \x20   found, titles, lines = prose.rows(ref, body)\n\
             \x20   all_rows += found\n\
             \x20   pieces = [[p.line, p.end, list(p.above), p.text, p.form, p.indent] for p in prose.read(body, path)]\n\
             \x20   print(json.dumps(dict(pieces=pieces, found=found, titles=titles, lines=sorted(lines))))\n\
             for q in d['queries']:\n\
             \x20   asked = prose.telling(q, knowledge.words)\n\
             \x20   print(json.dumps(dict(telling=sorted(asked), named=sorted(prose.named([q, 'WHO and US', ['IT', {'k': 'US'}]], asked)), \
             rank=prose.rank(all_rows, q, knowledge.words, 12), also=prose.rank(all_rows, q, knowledge.words, 5, {'release', 'agent'}))))\n";
        let input = json!({"docs": docs, "queries": queries}).to_string();
        let out = run_python(&["-c", script], input.as_bytes(), &root());
        let expected: Vec<Value> = String::from_utf8(out)
            .expect("utf-8")
            .lines()
            .map(|l| serde_json::from_str(l).expect("json"))
            .collect();
        assert_eq!(expected.len(), docs.len() + queries.len(), "python output");
        let mut differ = Vec::new();
        let mut all_rows = Vec::new();
        for ((path, body), want) in docs.iter().zip(&expected) {
            let mut reference = Map::new();
            reference.insert("repo".into(), json!("app"));
            reference.insert("path".into(), json!(path));
            reference.insert("revision".into(), json!("r"));
            let (found, titles, lines) = rows(&reference, body).expect("rows");
            all_rows.extend(found.clone());
            let pieces: Vec<Value> = read(body, path)
                .into_iter()
                .map(|p| json!([p.line, p.end, p.above, p.text, p.form, p.indent]))
                .collect();
            let got = json!({"pieces": pieces, "found": found, "titles": titles, "lines": lines});
            for k in ["pieces", "found", "titles", "lines"] {
                if got[k] != want[k] {
                    differ.push(format!(
                        "{path} {k}:\n  python {}\n  rust   {}",
                        want[k], got[k]
                    ));
                }
            }
        }
        for (q, want) in queries.iter().zip(&expected[docs.len()..]) {
            let q = json!(q);
            let asked = telling(&q);
            let who = json!("WHO and US");
            let list = json!(["IT", {"k": "US"}]);
            let also: BTreeSet<String> = ["release".to_string(), "agent".to_string()].into();
            let got = json!({
                "telling": asked,
                "named": named(&[&q, &who, &list], &asked),
                "rank": rank(&all_rows, &q, 12, &BTreeSet::new()).expect("rank"),
                "also": rank(&all_rows, &q, 5, &also).expect("rank"),
            });
            for k in ["telling", "named", "rank", "also"] {
                if got[k] != want[k] {
                    differ.push(format!(
                        "{q} {k}:\n  python {}\n  rust   {}",
                        want[k], got[k]
                    ));
                }
            }
        }
        assert!(
            differ.is_empty(),
            "{} differ:\n{}",
            differ.len(),
            differ
                .iter()
                .take(8)
                .map(|d| d.chars().take(1500).collect::<String>())
                .collect::<Vec<_>>()
                .join("\n")
        );
    }
}
