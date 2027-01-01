//! `engine/guidance_facts.py`: compare narrowly attributed instruction claims with one in-memory
//! Git snapshot. Helpers only (no operations); `guidance.rs` calls `scan`, and `intent_sources.rs`
//! uses `parse` and `parts`.

use crate::py;
use crate::pylib::json::{self, Invalid, J, Options, PyStr};
use crate::pylib::re::Regex;
use crate::pylib::text;
use serde_json::{Map, Value, json};
use std::sync::LazyLock;

pub const MAX_FILES: usize = 32_768;
pub const MAX_GUIDANCE: usize = 2_000_000;
pub const MAX_CLAIMS: usize = 256;
pub const MAX_LINE: usize = 4096;
pub const MAX_SOURCE: usize = 512_000;
pub const MAX_READ: usize = 4_000_000;

const SOURCE: &str = "<!-- mw-source:";
const MARKER: &str = "<!-- mw-fact:";
static PATH: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[A-Za-z0-9_@.+/-]{1,320}"));
static SHORT: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"([A-Za-z0-9_@.+/-]{1,320})(#[^\s=]*|:[0-9]{1,8})\s*=\s*(.+)"));
static LABEL: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"`?([A-Za-z0-9_@.+/-]{1,310}\.json)`?\s+(version|fontFamily)\s*:\s*(.+)")
});
static VERSION: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+-]+)?"));
static FENCE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^(`{3,}|~{3,})"));

fn detail(code: &str) -> &'static str {
    match code {
        "invalid_excerpt" => {
            "Expected a safe source path and an immediate fenced, nonblank excerpt."
        }
        "stale_excerpt" => "Documented lines are absent from the referenced source.",
        "invalid_fact" => "Invalid fact declaration or unsafe reference.",
        "missing_fact_source" => "Referenced file unavailable in the snapshot.",
        "unreadable_fact_source" => "Referenced JSON is invalid or ambiguous.",
        "missing_fact_pointer" => "Referenced key, array index or line unavailable.",
        "moved_fact" => "Literal found at a different line. Review the reference.",
        "stale_fact" => "Recorded value differs from its referenced source.",
        _ => "Fact review incomplete because the scan reached a resource limit.",
    }
}

/// `_safe`: a relative path of safe characters with no empty, `.` or `..` part.
fn safe(path: Option<&str>) -> bool {
    path.is_some_and(|p| {
        PATH.fullmatch(p).is_some() && p.split('/').all(|part| !matches!(part, "" | "." | ".."))
    })
}

/// `_guidance`: an instruction file whose lines may hold shorthand declarations.
fn guidance(path: &str) -> bool {
    let parts: Vec<&str> = path.split('/').collect();
    let last = text::upper(parts[parts.len() - 1]);
    matches!(last.as_str(), "AGENTS.MD" | "CLAUDE.MD" | "SKILL.MD")
        || (parts[..parts.len() - 1].contains(&"skills") && text::lower(path).ends_with(".md"))
}

/// `_parse`: strict JSON (no repeated keys or constants, exact decimals), at most 64 levels deep.
pub fn parse(text: &str) -> Result<J, Invalid> {
    let (mut depth, mut quoted, mut escaped) = (0i64, false, false);
    for c in text.chars() {
        if quoted {
            if escaped {
                escaped = false;
            } else if c == '\\' {
                escaped = true;
            } else if c == '"' {
                quoted = false;
            }
        } else if c == '"' {
            quoted = true;
        } else if c == '[' || c == '{' {
            depth += 1;
            if depth > 64 {
                return Err(Invalid);
            }
        } else if c == ']' || c == '}' {
            depth -= 1;
        }
    }
    json::loads(
        text,
        Options {
            decimal: true,
            no_constants: true,
            unique_keys: true,
            ..Options::default()
        },
    )
}

fn s(v: &str) -> J {
    J::Str(v.as_bytes().to_vec())
}

fn dict(pairs: Vec<(&str, J)>) -> J {
    J::Dict(
        pairs
            .into_iter()
            .map(|(k, v)| (k.as_bytes().to_vec(), v))
            .collect(),
    )
}

/// `_declaration`: `None` for prose. An explicit malformed declaration is `Err`.
fn declaration(line: &str) -> Result<Option<J>, Invalid> {
    if let Some(rest) = line.strip_prefix(MARKER) {
        let Some(body) = rest.strip_suffix("-->") else {
            return Err(Invalid);
        };
        return parse(body).map(Some);
    }
    let line = if line.starts_with("- ") || line.starts_with("* ") || line.starts_with("+ ") {
        text::strip(&line[2..])
    } else {
        line
    };
    if let Some(m) = SHORT.fullmatch(line) {
        let (source, selector, encoded) = (m.get(1), m.get(2), m.get(3));
        let value = parse(encoded)?;
        if let Some(pointer) = selector.strip_prefix('#') {
            return Ok(Some(dict(vec![
                ("source", s(source)),
                ("pointer", s(pointer)),
                ("equals", value),
            ])));
        }
        let number: i64 = selector[1..].parse().map_err(|_| Invalid)?;
        return Ok(Some(dict(vec![
            ("source", s(source)),
            ("line", J::Int(int(number))),
            ("equals", value),
        ])));
    }
    if let Some(m) = LABEL.fullmatch(line) {
        let (source, field, encoded) = (m.get(1), m.get(2), m.get(3));
        let value = if field == "version" && VERSION.fullmatch(encoded).is_some() {
            s(encoded)
        } else if encoded.starts_with('"') {
            parse(encoded)?
        } else {
            return Ok(None);
        };
        return Ok(Some(dict(vec![
            ("source", s(source)),
            ("pointer", s(&format!("/{field}"))),
            ("equals", value),
        ])));
    }
    Ok(None)
}

fn int(n: i64) -> json::Num {
    match json::loads(&n.to_string(), Options::default()) {
        Ok(J::Int(ref num)) => num.clone(),
        _ => unreachable!("an i64 always parses"),
    }
}

fn replace_bytes(s: &[u8], from: &[u8], to: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(s.len());
    let mut i = 0;
    while i < s.len() {
        if s[i..].starts_with(from) {
            out.extend_from_slice(to);
            i += from.len();
        } else {
            out.push(s[i]);
            i += 1;
        }
    }
    out
}

/// `_parts`: the decoded tokens of a JSON pointer.
pub fn parts(pointer: &J) -> Result<Vec<PyStr>, Invalid> {
    let J::Str(p) = pointer else {
        return Err(Invalid);
    };
    if !p.is_empty() && !p.starts_with(b"/") {
        return Err(Invalid);
    }
    let bad_tilde = p
        .iter()
        .enumerate()
        .any(|(i, &b)| b == b'~' && !matches!(p.get(i + 1), Some(b'0' | b'1')));
    if bad_tilde || p.iter().filter(|&&b| b == b'/').count() > 64 {
        return Err(Invalid);
    }
    Ok(p.split(|&b| b == b'/')
        .skip(1)
        .map(|part| replace_bytes(&replace_bytes(part, b"~1", b"/"), b"~0", b"~"))
        .collect())
}

fn keys(fact: &J) -> Vec<&[u8]> {
    match fact {
        J::Dict(pairs) => {
            let mut k: Vec<&[u8]> = pairs.iter().map(|(k, _)| k.as_slice()).collect();
            k.sort();
            k.dedup();
            k
        }
        _ => Vec::new(),
    }
}

/// `_validate`.
fn validate(fact: &J) -> Result<(), Invalid> {
    if !matches!(fact, J::Dict(_)) || !safe(fact.get("source").and_then(J::as_str)) {
        return Err(Invalid);
    }
    let k = keys(fact);
    let get = |key: &str| fact.get(key).ok_or(Invalid);
    if k == [b"equals".as_slice(), b"pointer", b"source"] {
        parts(get("pointer")?)?;
        if matches!(get("equals")?, J::List(_) | J::Dict(_)) {
            return Err(Invalid);
        }
    } else if k == [b"equals".as_slice(), b"line", b"source"] {
        let ok_line = match get("line")? {
            J::Int(n) => n.as_i64().is_some_and(|l| (1..=100_000_000).contains(&l)),
            _ => false,
        };
        let ok_text = match get("equals")? {
            J::Str(e) => json::nonblank(e) && !e.contains(&b'\n') && !e.contains(&b'\r'),
            _ => false,
        };
        if !(ok_line && ok_text) {
            return Err(Invalid);
        }
    } else {
        return Err(Invalid);
    }
    Ok(())
}

fn normalize(text: &str) -> String {
    text.replace("\r\n", "\n").replace('\r', "\n")
}

/// A fact: a declaration (`J` dict) or a fenced excerpt.
enum Fact {
    Declared(J),
    Excerpt { source: String, excerpt: String },
}

impl Fact {
    fn source(&self) -> &str {
        match self {
            Fact::Declared(j) => j.get("source").and_then(J::as_str).unwrap_or_default(),
            Fact::Excerpt { source, .. } => source,
        }
    }
}

/// `_check`: `None` when the fact holds, else its finding code.
fn check(fact: &Fact, body: &str) -> Option<&'static str> {
    let fact = match fact {
        Fact::Excerpt { excerpt, .. } => {
            let haystack = format!("\n{}\n", normalize(body));
            return if haystack.contains(&format!("\n{excerpt}\n")) {
                None
            } else {
                Some("stale_excerpt")
            };
        }
        Fact::Declared(j) => j,
    };
    let expected = fact.get("equals")?;
    if let Some(J::Int(line)) = fact.get("line") {
        let index = line.as_i64().unwrap_or(0) - 1;
        let normalized = normalize(body);
        let mut lines: Vec<&str> = normalized.split('\n').collect();
        if lines.last() == Some(&"") {
            lines.pop();
        }
        let J::Str(want) = expected else {
            return Some("stale_fact");
        };
        let at = usize::try_from(index).ok();
        if at.is_some_and(|i| i < lines.len() && lines[i].as_bytes() == want.as_slice()) {
            return None;
        }
        if lines
            .iter()
            .filter(|l| l.as_bytes() == want.as_slice())
            .count()
            == 1
        {
            return Some("moved_fact");
        }
        return Some(if at.is_none_or(|i| i >= lines.len()) {
            "missing_fact_pointer"
        } else {
            "stale_fact"
        });
    }
    let Ok(mut actual) = parse(body) else {
        return Some("unreadable_fact_source");
    };
    for key in parts(fact.get("pointer")?).ok()? {
        let next = match &actual {
            J::Dict(pairs) => pairs
                .iter()
                .find(|(k, _)| *k == key)
                .map(|(_, v)| v.clone()),
            J::List(items) => index(&key).and_then(|i| items.get(i).cloned()),
            _ => None,
        };
        match next {
            Some(v) => actual = v,
            None => return Some("missing_fact_pointer"),
        }
    }
    // JSON booleans and numbers differ even though Python equates True and 1.
    let is_bool = |j: &J| matches!(j, J::Bool(_));
    if is_bool(&actual) != is_bool(expected) {
        return Some("stale_fact");
    }
    if actual.py_eq(expected) {
        None
    } else {
        Some("stale_fact")
    }
}

/// `re.fullmatch(r"0|[1-9][0-9]{0,7}", key)` as an index.
fn index(key: &[u8]) -> Option<usize> {
    let ok = key == b"0"
        || (!key.is_empty()
            && key.len() <= 8
            && (b'1'..=b'9').contains(&key[0])
            && key.iter().all(u8::is_ascii_digit));
    if !ok {
        return None;
    }
    std::str::from_utf8(key).ok()?.parse().ok()
}

/// `_excerpt`: the fenced block right after a source marker.
fn excerpt(lines: &[&str], start: usize, marker: &str) -> Option<Fact> {
    if !marker.ends_with("-->") {
        return None;
    }
    let source = text::strip(&marker[SOURCE.len()..marker.len() - 3]);
    if !safe(Some(source)) || start >= lines.len() {
        return None;
    }
    let first = text::strip(lines[start]);
    let m = FENCE.match_(first)?;
    let fence = m.get(1);
    let mark = fence.chars().next()?;
    for end in start + 1..lines.len() {
        let line = text::strip(lines[end]);
        if py::len(line) >= py::len(fence) && line.trim_matches(mark).is_empty() {
            let block = lines[start + 1..end].join("\n");
            return if text::strip(&block).is_empty() {
                None
            } else {
                Some(Fact::Excerpt {
                    source: source.to_string(),
                    excerpt: block,
                })
            };
        }
    }
    None
}

struct Counts {
    declared: usize,
    matched: usize,
    excerpts: usize,
}

fn emit(findings: &mut Vec<Value>, code: &str, path: &str, line: usize, source: &str) {
    findings.push(json!({
        "code": code, "path": path, "line": line, "source": source, "detail": detail(code),
    }));
}

/// `scan(files, coverage)`: findings only. No includes, path resolution, execution or network.
/// `coverage` receives `declared`, `matched` and `excerpts` as Python's dict does.
pub fn scan(files: &Map<String, Value>, coverage: &mut Map<String, Value>) -> Vec<Value> {
    let mut findings: Vec<Value> = Vec::new();
    let mut n = Counts {
        declared: 0,
        matched: 0,
        excerpts: 0,
    };
    scan_into(files, &mut findings, &mut n);
    coverage.insert("declared".into(), json!(n.declared));
    coverage.insert("matched".into(), json!(n.matched));
    coverage.insert("excerpts".into(), json!(n.excerpts));
    findings
}

fn scan_into(files: &Map<String, Value>, findings: &mut Vec<Value>, n: &mut Counts) {
    if files.len() > MAX_FILES {
        emit(findings, "fact_scan_limit", "AGENTS.md", 1, "AGENTS.md");
        return;
    }
    let mut guides: Vec<&String> = Vec::new();
    for (path, body) in files {
        if !text::lower(path).ends_with(".md") {
            continue;
        }
        if guidance(path)
            || body
                .as_str()
                .is_some_and(|b| b.contains(MARKER) || b.contains(SOURCE))
        {
            guides.push(path);
        }
    }
    guides.sort_by(|a, b| (!guidance(a), a.as_str()).cmp(&(!guidance(b), b.as_str())));
    let mut budget = MAX_GUIDANCE;
    let mut read = MAX_READ;
    for path in guides {
        if findings.len() >= MAX_CLAIMS {
            emit(findings, "fact_scan_limit", "AGENTS.md", 1, "AGENTS.md");
            return;
        }
        if !safe(Some(path)) {
            emit(findings, "invalid_fact", "AGENTS.md", 1, "AGENTS.md");
            continue;
        }
        let Some(body_text) = files[path.as_str()]
            .as_str()
            .filter(|t| py::len(t) <= budget)
        else {
            emit(findings, "fact_scan_limit", path, 1, path);
            return;
        };
        budget -= py::len(body_text);
        let mut fence: Option<String> = None;
        let normalized = normalize(body_text);
        let lines: Vec<&str> = normalized.split('\n').collect();
        let shorthand = guidance(path);
        for (index, raw) in lines.iter().enumerate() {
            let number = index + 1;
            let line = text::strip(raw);
            if let Some(f) = &fence {
                let mark = f.chars().next().unwrap_or('`');
                if py::len(line) >= py::len(f) && line.trim_matches(mark).is_empty() {
                    fence = None;
                }
                continue;
            }
            if let Some(m) = FENCE.match_(line) {
                fence = Some(m.get(1).to_string());
                continue;
            }
            if !shorthand && !(line.starts_with(SOURCE) || line.starts_with(MARKER)) {
                continue;
            }
            if py::len(line) > MAX_LINE {
                emit(findings, "fact_scan_limit", path, number, path);
                return;
            }
            let is_excerpt = line.starts_with(SOURCE);
            let fact = if is_excerpt {
                n.excerpts += 1;
                excerpt(&lines, number, line)
            } else {
                match declaration(line) {
                    Ok(None) if !line.starts_with(MARKER) => continue,
                    Ok(Some(j)) if validate(&j).is_ok() => Some(Fact::Declared(j)),
                    // `_validate(None)` raises too, so a marker holding `null` is invalid.
                    Ok(_) | Err(Invalid) => {
                        if !line.starts_with(MARKER) {
                            continue;
                        }
                        None
                    }
                }
            };
            n.declared += 1;
            if n.declared > MAX_CLAIMS || findings.len() >= MAX_CLAIMS {
                emit(findings, "fact_scan_limit", path, number, path);
                return;
            }
            let Some(fact) = fact else {
                let code = if is_excerpt {
                    "invalid_excerpt"
                } else {
                    "invalid_fact"
                };
                emit(findings, code, path, number, path);
                continue;
            };
            let source = fact.source().to_string();
            let Some(body) = files.get(&source).and_then(Value::as_str) else {
                emit(findings, "missing_fact_source", path, number, &source);
                continue;
            };
            if py::len(body) > read.min(MAX_SOURCE) {
                emit(findings, "fact_scan_limit", path, number, &source);
                continue;
            }
            read -= py::len(body);
            match check(&fact, body) {
                Some(code) => emit(findings, code, path, number, &source),
                None => n.matched += 1,
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Vectors recorded from the Python module by `vectors/generate.py`.
    #[test]
    fn matches_python_vectors() {
        let cases: Value =
            serde_json::from_str(include_str!("../../vectors/guidance_facts.json")).unwrap();
        for case in cases.as_array().unwrap() {
            let files = crate::pylib::vector_files(&case["files"]);
            let mut coverage = case["coverage"].as_object().unwrap().clone();
            let findings = scan(&files, &mut coverage);
            let got = json!({"findings": findings, "coverage": coverage});
            assert_eq!(
                mw_core::canonical(&got).unwrap(),
                mw_core::canonical(&case["expected"]).unwrap(),
                "{}",
                case["name"]
            );
        }
    }
}
