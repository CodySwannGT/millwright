//! `engine/intake_past.py`: where a project's past is kept: its tickets, its pull requests, and
//! the finished changes that name one.
//!
//! The factory only points. A session reads there what it is allowed to read, with the tools it
//! has. Nothing here is fetched.

use super::{credential_text, delivery, guardrail_answers, intake, signals, trackers};
use crate::py;
use crate::pylib::re::Regex;
use crate::pylib::text;
use mw_store::{Error, FALLBACK, Store};
use serde_json::{Map, Value, json};
use std::sync::LazyLock;

pub const COMMITS: usize = 3000;
pub const CHANGES: usize = 200;
pub const OF_ONE: usize = 20;
/// So much of a message is read. Most names stand in its first line or at its end.
const START: usize = 4000;
const END: usize = 2000;

static NUMBER: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[#!][1-9]\d{0,6}\b(?!\.\d)"));
/// In front of a number: another repository.
static PATH: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\w.-]+(?:/[\w.-]+){1,5}"));
static NAMED: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?<![\w&/#])(?:(?:PR|MR|[Pp]ull [Rr]equest|[Mm]erge [Rr]equest) [1-9]\d{0,6}|(?P<team>[A-Z][A-Z0-9]{1,9})-[1-9]\d{0,6})\b(?!\.\d)",
        // In a link, the word before the number says what it is.
        r"|(?<=/)(?:pull|pulls|pull-requests|pullrequest|merge_requests|issues|issue|work_items|browse)/",
        r"(?:[1-9]\d{0,6}|(?P<linked>[A-Z][A-Z0-9]{1,9}-[1-9]\d{0,6}))\b",
    ))
});
/// Written like a ticket of a team, and never one.
static NO_TEAM: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        "AES|COVID|CVE|CWE|EC|ES|FY[0-9]*|GPT|H[12]|HTTP|IEC|IEEE|ISO|KB|MD|PEP|Q[1-4]|RFC|RS|RSA|SHA|SLA|TLS|UTF|WCAG",
    )
});
static SHORT: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?:[\w.-]+@)?([\w.-]+\.[a-z]+):(?!//)([^\s:]+)"));
static TIDY: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\w./~+-]{3,300}"));

/// `str.isalnum()` of one character.
fn isalnum(ch: char) -> bool {
    text::is_word(ch) && ch != '_'
}

/// `s[:n]` in characters.
fn head(s: &str, n: usize) -> &str {
    s.char_indices().nth(n).map_or(s, |(i, _)| &s[..i])
}

/// `s[-n:]` in characters.
fn tail(s: &str, n: usize) -> &str {
    let count = s.chars().count();
    if count <= n {
        return s;
    }
    s.char_indices().nth(count - n).map_or("", |(i, _)| &s[i..])
}

fn leaks(text: &str) -> bool {
    !credential_text::values(text).is_empty()
}

/// `numbers(message)`: tickets and pull requests that a commit message names, in the common
/// ways. A hint, not a link. Positions are in bytes, which sort as Python's characters do.
pub fn numbers(message: &str) -> Vec<String> {
    let cut;
    let message = if message.chars().count() > START + END {
        cut = format!("{}\n{}", head(message, START), tail(message, END));
        cut.as_str()
    } else {
        message
    };
    let mut found: Vec<(usize, String)> = Vec::new();
    for m in NAMED.finditer(message) {
        if NO_TEAM.fullmatch(m.name("team").unwrap_or("")).is_some() {
            continue;
        }
        let name = m
            .name("linked")
            .filter(|s| !s.is_empty())
            .unwrap_or(m.as_str());
        found.push((m.start(), name.to_string()));
    }
    for m in NUMBER.finditer(message) {
        // Going back from the sign reads no letter twice. A search for the path from its start
        // would, for every letter.
        let mut start = m.start();
        while let Some(ch) = message[..start].chars().next_back() {
            if !(isalnum(ch) || "_./-".contains(ch)) {
                break;
            }
            start -= ch.len_utf8();
        }
        let path = message[start..m.start()].trim_start_matches(['.', '-']);
        let before = message[..start].chars().next_back();
        if !matches!(before, Some('&' | '#')) && (path.is_empty() || PATH.fullmatch(path).is_some())
        {
            let name = if leaks(path) {
                m.as_str().to_string()
            } else {
                format!("{path}{}", m.as_str())
            };
            found.push((start, name));
        }
    }
    found.sort();
    let mut names: Vec<String> = Vec::new();
    for (_, name) in found {
        if !names.contains(&name) {
            names.push(name);
        }
    }
    names.truncate(10);
    names
}

/// `str(Path(a, b))` for POSIX paths.
fn joined(a: &str, b: &str) -> String {
    let whole = if b.starts_with('/') {
        b.to_string()
    } else if b.is_empty() {
        a.to_string()
    } else {
        format!("{a}/{b}")
    };
    let root = if whole.starts_with("//") && !whole.starts_with("///") {
        "//"
    } else if whole.starts_with('/') {
        "/"
    } else {
        ""
    };
    let parts: Vec<&str> = whole
        .split('/')
        .filter(|x| !x.is_empty() && *x != ".")
        .collect();
    if root.is_empty() && parts.is_empty() {
        return ".".into();
    }
    format!("{root}{}", parts.join("/"))
}

/// `address(path)`: where people find this repository. The mirror often comes from a checkout,
/// and that one knows the address.
pub fn address(path: &str) -> Result<Option<String>, Error> {
    let mut path = path.to_string();
    for _ in 0..4 {
        let found = match delivery::git(&path, &["config", "--local", "--get", "remote.origin.url"])
        {
            Ok(found) => found,
            Err(e) if guardrail_answers::unreadable(&e) => return Ok(None),
            Err(e) => return Err(e),
        };
        if !found.contains("://")
            && let Some(short) = SHORT.fullmatch(&found)
        {
            return Ok(tidy(&format!("{}/{}", short.get(1), short.get(2))));
        }
        if found.contains("://") && !found.starts_with("file:") {
            let url = match signals::urlsplit(&found, true) {
                Ok(url) => url,
                Err(e) if py::raised(&e, "ValueError") => return Ok(None),
                Err(e) => return Err(e),
            };
            if url.netloc.contains('[') {
                // Python checks a bracketed host. An IPv6 address has a colon, which no address
                // here keeps, and anything else is not valid: both give none. Only another
                // kind of bracketed host could count.
                return match url.hostname() {
                    Some(host) if !host.contains(':') => {
                        Err(Error::new(FALLBACK, "bracketed host"))
                    }
                    _ => Ok(None),
                };
            }
            if !url.netloc.is_ascii() {
                return Err(Error::new(FALLBACK, "non-ASCII host"));
            }
            return Ok(url
                .hostname()
                .and_then(|host| tidy(&format!("{host}{}", url.path))));
        }
        path = joined(&path, found.strip_prefix("file://").unwrap_or(&found));
    }
    Ok(None)
}

fn tidy(text: &str) -> Option<String> {
    let text = text.trim_matches('/');
    let text = text.strip_suffix(".git").unwrap_or(text);
    (TIDY.fullmatch(text).is_some() && !leaks(text)).then(|| text.to_string())
}

/// `_log(mirror, *which)`: each commit, its time and what its message says.
fn log(mirror: &str, which: &[&str]) -> Result<Vec<(String, i64, String)>, Error> {
    let mut args = vec!["log", "-z", "--format=%H %ct %B"];
    args.extend_from_slice(which);
    let out = delivery::git_bytes(mirror, &args, None)?;
    let decoded = String::from_utf8_lossy(&out);
    let mut rows = Vec::new();
    for entry in decoded.split('\0') {
        let mut parts = entry.splitn(3, ' ');
        let revision = parts.next().unwrap_or("").to_string();
        let at = parts.next().unwrap_or("");
        let message = parts.next().unwrap_or("").to_string();
        if !at.is_empty() && at.chars().all(|ch| text::digit(ch).is_some()) {
            let n = crate::pylib::http_client::py_int(at)
                .and_then(|n| i64::try_from(n).ok())
                .ok_or_else(|| Error::new(FALLBACK, "commit time beyond 64 bits"))?;
            rows.push((revision, n, message));
        }
    }
    Ok(rows)
}

fn title(message: &str) -> String {
    let first = message.split('\n').next().unwrap_or("");
    let shown: String = head(first, 2000)
        .chars()
        .filter(|&ch| !intake::hidden(ch))
        .collect();
    let title = py::split(&shown).join(" ");
    if leaks(&title) {
        String::new()
    } else {
        head(&title, 200).to_string()
    }
}

fn mirrors(p: &Value) -> Result<Vec<(String, String)>, Error> {
    let Value::Object(m) = py::item(p, "mirrors")? else {
        return Err(Error::raised("AttributeError"));
    };
    let mut out = Vec::new();
    for (repo, mirror) in m {
        let mirror = mirror.as_str().ok_or_else(|| Error::raised("TypeError"))?;
        out.push((repo.clone(), mirror.to_string()));
    }
    out.sort();
    Ok(out)
}

/// What `changes` returns: the changes shown, how many name one, how many commits were read and
/// the repositories that could not be read.
pub type Changes = (Vec<Value>, usize, usize, Vec<String>);

/// `changes(p, tasks=())`: finished changes that name a ticket or a pull request: those of the
/// given tasks first, then the newest.
pub fn changes(p: &Value, tasks: &[Value]) -> Result<Changes, Error> {
    let (mut rows, mut total, mut unreadable) = (Vec::new(), 0, Vec::new());
    let branch = py::item(p, "branch")?
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))?;
    for (repo, mirror) in mirrors(p)? {
        // A merge can hold hundreds of commits. Its own and the last few lead to where people
        // talked about it.
        let mut first: Vec<(String, Value)> = Vec::new();
        for task in tasks {
            if py::within(task, &json!("did"))? || !py::eq(py::item(task, "repo")?, &json!(repo)) {
                continue;
            }
            let mut revisions = vec![py::item(task, "done")?.clone()];
            if let Some(holds) = py::get_opt(task, "holds")? {
                revisions.extend(py::iterate(holds)?.into_iter().take(OF_ONE));
            }
            for revision in revisions {
                let revision = revision
                    .as_str()
                    .ok_or_else(|| Error::new(FALLBACK, "revision not text"))?;
                let id = py::item(task, "id")?.clone();
                match first.iter_mut().find(|(r, _)| r == revision) {
                    Some(entry) => entry.1 = id,
                    None => first.push((revision.to_string(), id)),
                }
            }
        }
        let head = format!("refs/heads/{branch}");
        let mut found = match log(&mirror, &["-n", &COMMITS.to_string(), &head]) {
            Ok(found) => found,
            Err(e) if guardrail_answers::unreadable(&e) => {
                unreadable.push(repo);
                continue;
            }
            Err(e) => return Err(e),
        };
        total += found.len();
        let older: Vec<&str> = first
            .iter()
            .map(|(r, _)| r.as_str())
            .filter(|r| !found.iter().any(|(seen, _, _)| seen == r))
            .collect();
        if !older.is_empty() {
            let mut which = vec!["--no-walk"];
            which.extend(older);
            match log(&mirror, &which) {
                Ok(more) => found.extend(more),
                // A rewritten history no longer has them. The rest still helps.
                Err(e) if guardrail_answers::unreadable(&e) => {}
                Err(e) => return Err(e),
            }
        }
        for (revision, at, message) in found {
            let named = numbers(&message);
            if named.is_empty() {
                continue;
            }
            let mut row = Map::new();
            row.insert("repo".into(), json!(repo));
            row.insert("commit".into(), json!(revision));
            row.insert("at".into(), json!(at));
            row.insert("names".into(), json!(named));
            row.insert("title".into(), json!(title(&message)));
            if let Some((_, id)) = first.iter().find(|(r, _)| *r == revision) {
                row.insert("task".into(), id.clone());
            }
            rows.push(Value::Object(row));
        }
    }
    // A stable sort, as Python's: tasks first, then the newest.
    rows.sort_by_key(|row| (row.get("task").is_none(), -row["at"].as_i64().unwrap_or(0)));
    let named = rows.len();
    rows.truncate(CHANGES);
    Ok((rows, named, total, unreadable))
}

/// `view(c, p, tasks=())`.
pub fn view(c: &Store, p: &Value, tasks: &[Value]) -> Result<Value, Error> {
    let (found, named, total, unreadable) = changes(p, tasks)?;
    let mut lists = Vec::new();
    for key in trackers::of(p)? {
        let Some(route) = c.get_value("route", &key)?.filter(py::truthy) else {
            continue;
        };
        let target = py::get_opt(&route, "target")?;
        if matches!(target, Some(Value::String(_))) {
            lists.push(json!({"id": key, "provider": py::item(&route, "provider")?,
                              "where": target}));
        }
    }
    let mut repositories = Vec::new();
    for (repo, mirror) in mirrors(p)? {
        let mut row = json!({"repo": repo});
        if let Some(where_) = address(&mirror)? {
            row["address"] = json!(where_);
        }
        repositories.push(row);
    }
    let mut out = json!({"repositories": repositories, "issues": lists, "changes": found,
                         "named": named, "looked_through": total});
    if !unreadable.is_empty() {
        out["unreadable"] = json!(unreadable);
    }
    Ok(out)
}
