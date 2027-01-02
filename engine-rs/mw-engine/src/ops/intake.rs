//! `engine/intake.py`: find out whether an agent new to a project could run it, and write down
//! what it was missing.
//!
//! Each round belongs to a session that has never seen the project. It tries work the team
//! already finished, from the code as it stood before. Another session grades the attempts.
//! Only then does the first session see everything and repair what let it down. Claims of
//! readiness are recorded and never counted. Nothing here grants permission or edits a repository.
//!
//! Python's `csv` module (the question sheet) is ported here, with the excel dialect only.

use super::guardrail_answers::{self as evidence, Cited, Places, Rows};
use super::intake_words as words;
use super::{delivery, delivery_checks, delivery_inputs, ops_writer};
use crate::py;
use crate::pylib::casefold::casefold;
use crate::pylib::path::realpath;
use crate::pylib::printable::isprintable;
use crate::pylib::re::Regex;
use crate::pylib::text;
use mw_core::{canonical, digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, now, require, uid};
use serde_json::{Map, Value, json};
use std::collections::{BTreeSet, HashMap, HashSet};
use std::fs;
use std::io::Read as _;
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::LazyLock;

pub const OPS: &[&str] = &[
    "intake.status",
    "intake.past",
    "intake.tasks",
    "intake.begin",
    "intake.attempt",
    "intake.compare",
    "intake.grade",
    "intake.repair",
    "intake.finish",
    "intake.sheet",
    "intake.answer",
    "intake.propose",
    "intake.settle",
    "intake.note",
];

pub const OWNER: super::Owner = super::Owner {
    module: "intake",
    ops: OPS,
    calls: &[],
    handle,
};

const NEEDED: i64 = 2; // clean rounds in a row
const PER_ROUND: usize = 2; // finished tasks each new session tries
const AGE: i64 = 180 * 86400; // after this, ask a fresh session again
const SOURCES: usize = 40; // per page
const LEVELS: [&str; 3] = ["high", "medium", "low"];
const RESULTS: [&str; 3] = ["done", "failed", "blocked"];
const OPEN: [&str; 3] = ["trying", "tried", "graded"];
/// What a question asks a person for.
const KINDS: [&str; 3] = ["fact", "access", "tool"];
const FINISHED: [&str; 2] = ["completed", "observing"];
const FILE: usize = 64 << 10;
const PATCH: usize = 96 << 10;
const SHEET: u64 = 1 << 20;
const REPORT: u64 = 8 << 20;
const SOURCE: u64 = 512 << 20;
const BATCH: u64 = 16 << 20;
const COLUMNS: [&str; 10] = [
    "Id",
    "Version",
    "How much it matters",
    "Question",
    "What goes wrong if nobody answers",
    "Our best guess (may be wrong)",
    "Where we looked",
    "What someone said before, and why we ask again",
    "Your answer (or: nobody knows)",
    "Answered by",
];

static UNKNOWN: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(
        r"(?:nobody|no one|no-one)(?: here)? knows(?:[ ,]+(?:sorry|yet|unfortunately|any ?more|here|for (?:sure|certain)))*[.! ]*",
    )
});

/// One person not knowing is not the same as nobody knowing, and naming who to ask is not an
/// answer. A word list misses some, so intake.answer also hands back what it recorded for
/// important questions to be read. (`\u2019`, `\u2013` and `\u2014` are written as characters.)
static NO_ANSWER: LazyLock<Regex> = LazyLock::new(|| {
    let who = r"(?:(?:the|our) )?[\w'’]+(?: [\w'’]+)?";
    Regex::icase(&[
        r"(?!.*\bbut\b)(?:(?:i|we)(?:['’](?:m|re|ve)| am| are| have)?(?: got)? )?",
        r"(?:(?:really )?(?:do not|don.?t) (?:really )?know(?! of\b)|not sure|unsure|no idea|no clue|idk|dunno)\b",
        r"[^.,;]{0,40}(?:, (?:ask|try|check with) [\w ]{1,30})?[.!? ]*",
        r"|(?:unknown|tbd|tbc|to ?do|n/?a|[?.\-–—]+",
        r"|(?:(?:i|we)(?:['’]| wi)ll |will |let me )?check(?:ing)?)",
        r"(?:[ ,]+sorry)?[.!? ]*",
        r"|(?:nobody|no one|no-one) ",
        r"(?:.{1,60} knows|knows (?:but|except|besides|outside|other than|apart from) .{1,60})[.! ]*",
        r"|(?:please )?(?:ask|check with|talk to|speak to) ",
        who,
        r"[.! ]*",
        r"|(?:only .{1,40} knows?|",
        who,
        r" (?:knows|(?:would|might|may) know))[.! ]*",
    ]
    .concat())
});

/// `_HIDDEN`: control, bidirectional and tag characters. Surrogates cannot occur in Rust text.
pub(crate) fn hidden(c: char) -> bool {
    let n = c as u32;
    matches!(n, 0x00..=0x08 | 0x0b | 0x0c | 0x0e..=0x1f | 0x7f..=0x9f | 0x202a..=0x202e
        | 0x2066..=0x2069 | 0xe0000..=0xe007f)
}

/// Common shapes only. A person still has to keep credentials out of what they write.
pub(crate) static KEY: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"-----BEGIN [A-Z ]*PRIVATE KEY|\bxox[abeoprs]-[A-Za-z0-9-]{10,}|\bgithub_pat_\w{20,}",
        r"|\bgh[opsur]_\w{30,}|\bglpat-[\w-]{16,}|\bAIza[\w-]{30,}|\b[rs]k_live_\w{10,}",
        r"|\b(?:outside|inspect):[0-9a-f]{64}",
    ))
});

/// Ordinary code and its fixtures hold these too, so a patch may. What someone writes down may not.
pub(crate) static CREDENTIAL: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?i)(?<![a-z0-9])((?:pass(?:word|wd|phrase|code)|pwd|token|secret|(?:api|access|secret|private|signing)[ _-]?key)",
        r#"(?: for [\w ]{1,30})?)[\"'`*]*\s*(?:is|=|:|\|)\s*[\"'`]?"#,
        // Naming a place, a format or a piece of code is the point. Only the value itself is refused.
        r"(?!1password|(?:arn|op|ssm|vault|https?):|[<${/]|at-|hmac|jwt|[bs]crypt|argon|[\w.-]{0,80}[\[(]|\d+-[a-z]+\b(?!-)",
        r"|(?:[\w.-]{1,80}/){1,9}[\w-]{1,80}\.\w|(?:base|sha-?|md|utf-?|oauth|ed|x|rsa?-?|hs|es|aes-?)\d)",
        r#"(?=[^\s\"'`]{0,200}\d)(?=[^\s\"'`]{0,200}[a-z])[^\s\"'`]{6,}"#,
        r"|(?<![a-z0-9+.-])[a-z][a-z0-9+.-]{0,20}://[^\s/:@]{0,200}:",
        r"(?![<${*]|(?:pass(?:word)?|pwd|secret|example|changeme|x+|\.+)@)[^\s/@]{1,200}@",
        r"|\bbearer\s{1,9}(?=[\w.~+/-]{0,200}\d)[\w.~+/-]{16,}|\b[rs]k_test_\w{10,}",
        r"|\beyJ[\w-]{8,400}\.eyJ[\w-]{8,}",
    ))
});

static LINK: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"https://[^\s@?#]{3,300}"));
static LOG: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(
        r"(?:^|/)(?:change ?-?_?log|changes|history|news|release[-_ ]?notes|releases)\.mdc?$",
    )
});

// ---- Small Python helpers.

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn text(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

fn is(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

fn one_of(v: &Value, options: &[&str]) -> bool {
    options.iter().any(|o| is(v, o))
}

fn has(v: &Value, key: &str) -> bool {
    v.as_object().is_some_and(|m| m.contains_key(key))
}

fn obj(v: &Value) -> Result<&Map<String, Value>, Error> {
    v.as_object().ok_or_else(|| Error::raised("AttributeError"))
}

/// `core.safe(s)` for a value of any type.
fn safe(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => {
            mw_store::safe(s)?;
            Ok(s.clone())
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

/// `name.partition("/")`: (before, after).
fn partition(name: &str) -> (&str, &str) {
    match name.split_once('/') {
        Some((a, b)) => (a, b),
        None => (name, ""),
    }
}

/// `{k: v, ...}` as a JSON object, in order.
fn object(pairs: Vec<(&str, Value)>) -> Value {
    Value::Object(pairs.into_iter().map(|(k, v)| (k.to_string(), v)).collect())
}

/// `dict(base, **updates)`.
fn with(base: &Value, updates: Vec<(&str, Value)>) -> Value {
    py::merge(base, object(updates))
}

fn put(c: &Store, kind: &str, id: &str, data: &Value, expected: &Value) -> Result<Value, Error> {
    let expected = expected
        .as_i64()
        .ok_or_else(|| Error::new(FALLBACK, "revision is not a 64-bit integer"))?;
    c.put(kind, id, obj(data)?, Some(expected))
}

fn mirror<'a>(p: &'a Value, repo: &str) -> Result<&'a Value, Error> {
    py::at(py::at(p, "mirrors")?, repo)
}

/// `_git(mirror, *args, binary=True, data=...)`.
fn git_raw(root: &Value, args: &[&str], data: Option<&[u8]>) -> Result<Vec<u8>, Error> {
    delivery::git_bytes(text(root)?, args, data)
}

/// `_git(mirror, *args)`: decoded and stripped.
fn git(root: &Value, args: &[&str]) -> Result<String, Error> {
    let out = git_raw(root, args, None)?;
    Ok(py::strip(py::decode(&out)?).to_string())
}

/// `bytes.split()`: ASCII whitespace.
fn bytes_split(b: &[u8]) -> Vec<&[u8]> {
    b.split(|c| matches!(c, b' ' | b'\t' | b'\n' | b'\r' | b'\x0b' | b'\x0c'))
        .filter(|s| !s.is_empty())
        .collect()
}

fn int(s: &str) -> Result<i64, Error> {
    py::strip(s)
        .parse::<i64>()
        .map_err(|_| Error::raised("ValueError"))
}

fn key(project: &Value, name: &Value) -> Result<String, Error> {
    hash(&json!([project, name]))
}

fn pid(p: &Value) -> Result<&Value, Error> {
    py::at(p, "id")
}

// ---- Text people and sessions send.

/// `_plain(value, limit, code)`: text of a reasonable size with no key-shaped value. A patch can
/// hold any character that Git can.
fn plain<'a>(value: &'a Value, limit: usize, code: &str) -> Result<&'a str, Error> {
    let ok = matches!(value, Value::String(s) if !py::strip(s).is_empty() && !s.contains('\0'));
    require(ok, code, "Text is required.")?;
    let s = value.as_str().unwrap_or_default();
    require(
        s.len() <= limit,
        code,
        &format!("Keep this under {limit} bytes."),
    )?;
    require(
        !delivery_checks::SECRET.is_match(s.as_bytes()) && !KEY.is_match(s),
        "credential_text",
        words::CREDENTIAL,
    )?;
    Ok(s)
}

/// `_prose(value, limit, code)`.
fn prose<'a>(value: &'a Value, limit: usize, code: &str) -> Result<&'a str, Error> {
    let s = plain(value, limit, code)?;
    require(
        !s.chars().any(hidden),
        code,
        "Remove control or hidden characters.",
    )?;
    if let Some(found) = CREDENTIAL.search(s) {
        let tail = match found.group(1) {
            Some(name) if !name.is_empty() => format!(" Look after '{name}'."),
            _ => String::new(),
        };
        return Err(Error::new(
            "credential_text",
            format!("{}{tail}", words::CREDENTIAL),
        ));
    }
    Ok(s)
}

/// `_load(value, limit, code)`: read a file somebody else wrote. Never follow a link to something
/// they could not read themselves.
pub(crate) fn load(value: &Value, limit: u64, code: &str) -> Result<Vec<u8>, Error> {
    let path = match value {
        Value::String(s) if s.starts_with('/') => s,
        _ => return Err(Error::new("absolute_file_required", "")),
    };
    py::path_arg(path)?;
    let cannot = || Error::new(code, format!("Cannot read {path}"));
    let mut file = fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
        .map_err(|_| cannot())?;
    let meta = file.metadata().map_err(|_| cannot())?;
    require(meta.is_file() && meta.len() <= limit, code, "")?;
    let mut data = Vec::new();
    (&mut file)
        .take(limit)
        .read_to_end(&mut data)
        .map_err(|_| cannot())?;
    Ok(data)
}

/// `_items(value, limit, required, optional, code)`.
fn items<'a>(
    value: &'a Value,
    limit: usize,
    required: &[&str],
    optional: &[&str],
    code: &str,
) -> Result<&'a Vec<Value>, Error> {
    let list = match value {
        Value::Array(a) if a.len() <= limit => a,
        _ => {
            return Err(Error::new(code, format!("Send a list of at most {limit}.")));
        }
    };
    for row in list {
        let ok = match row {
            Value::Object(m) => {
                required.iter().all(|k| m.contains_key(*k))
                    && m.keys()
                        .all(|k| required.contains(&k.as_str()) || optional.contains(&k.as_str()))
            }
            _ => false,
        };
        let mut message = format!("Each row needs {}", required.join(", "));
        if !optional.is_empty() {
            message.push_str(&format!(" and may have {}", optional.join(", ")));
        }
        message.push('.');
        require(ok, code, &message)?;
    }
    Ok(list)
}

// ---- Records.

/// `rounds(c, project)`.
pub fn rounds(c: &Store, project: &Value) -> Result<Vec<Value>, Error> {
    let mut rows = Vec::new();
    for r in c.all("intake_round")? {
        if py::eq(py::at(&r, "project")?, project) {
            rows.push(r);
        }
    }
    sorted(rows, |r| Ok(vec![py::at(r, "number")?.clone()]))
}

/// `sorted(rows, key=...)` with tuple keys, raising TypeError where Python cannot compare them.
fn sorted(
    rows: Vec<Value>,
    key: impl Fn(&Value) -> Result<Vec<Value>, Error>,
) -> Result<Vec<Value>, Error> {
    let mut keyed = Vec::new();
    for r in rows {
        keyed.push((key(&r)?, r));
    }
    let mut failed = false;
    keyed.sort_by(|a, b| {
        for (x, y) in a.0.iter().zip(&b.0) {
            if py::eq(x, y) {
                continue;
            }
            return py::cmp(x, y).unwrap_or_else(|| {
                failed = true;
                std::cmp::Ordering::Equal
            });
        }
        std::cmp::Ordering::Equal
    });
    if failed {
        return Err(Error::raised("TypeError"));
    }
    Ok(keyed.into_iter().map(|(_, r)| r).collect())
}

fn level(v: &Value) -> Result<usize, Error> {
    LEVELS
        .iter()
        .position(|l| is(v, l))
        .ok_or_else(|| Error::raised("ValueError"))
}

/// `questions(c, project)`.
pub fn questions(c: &Store, project: &Value) -> Result<Vec<Value>, Error> {
    let mut rows = Vec::new();
    for q in c.all("intake_question")? {
        if py::eq(py::at(&q, "project")?, project) {
            rows.push(q);
        }
    }
    sorted(rows, |q| {
        Ok(vec![
            json!(level(py::at(q, "importance")?)?),
            py::at(q, "asked")?.clone(),
            py::at(q, "key")?.clone(),
        ])
    })
}

/// `told(q)`: what a person said, still in use while somebody asks again. "Nobody knows" says
/// nothing to use.
pub fn told(q: &Value) -> Result<Option<String>, Error> {
    let answer = py::get(q, "answer", &Value::Null)?;
    if !py::truthy(answer) || is(py::at(q, "state")?, "withdrawn") {
        return Ok(None);
    }
    let s = text(answer)?;
    Ok(UNKNOWN.fullmatch(s).is_none().then(|| s.to_string()))
}

/// `_record(c, project)`.
fn record_of(c: &Store, project: &Value) -> Result<Value, Error> {
    match c.get_value("intake", project)? {
        Some(r) if py::truthy(&r) => Ok(r),
        _ => Ok(json!({"project": project, "tasks": [], "outsiders": [], "files": {}, "rev": 0})),
    }
}

fn files_of(record: &Value) -> Result<&Map<String, Value>, Error> {
    obj(py::at(record, "files")?)
}

fn tasks_of(record: &Value) -> Result<Vec<Value>, Error> {
    py::iterate(py::at(record, "tasks")?)
}

/// `_live(rows)`.
fn live(rows: &[Value]) -> Result<Option<Value>, Error> {
    for r in rows {
        if one_of(py::at(r, "state")?, &OPEN) {
            return Ok(Some(r.clone()));
        }
    }
    Ok(None)
}

/// `_unseen(record, rows)`: a session that stopped before reporting learned nothing anyone kept.
/// Its tasks are still untried.
fn unseen(record: &Value, rows: &[Value]) -> Result<Vec<Value>, Error> {
    let mut seen: Vec<Value> = Vec::new();
    for r in rows {
        if py::truthy(py::get(r, "attempts", &Value::Null)?) || one_of(py::at(r, "state")?, &OPEN) {
            for task in py::iterate(py::at(r, "tasks")?)? {
                py::hashable(&task)?;
                seen.push(task);
            }
        }
    }
    let mut out = Vec::new();
    for t in tasks_of(record)? {
        let id = py::at(&t, "id")?;
        py::hashable(id)?;
        if !seen.iter().any(|s| py::eq(s, id)) {
            out.push(t);
        }
    }
    Ok(out)
}

// ---- What is written so far.

/// `_oid(data, like)`.
fn oid(data: &[u8], like: &Value) -> Result<String, Error> {
    let mut blob = format!("blob {}\0", data.len()).into_bytes();
    blob.extend_from_slice(data);
    let sha1 = py::len(text(like)?) == 40;
    Ok(if sha1 {
        super::github_attempt::sha1_hex(&blob)
    } else {
        sha256_hex(&blob)
    })
}

type Heads = HashMap<String, Option<String>>;

/// `_heads(p, names, pins)`: the blob each named file has at those commits, or None. A repository
/// that cannot be read is left out.
fn heads(p: &Value, names: &[String], pins: &Map<String, Value>) -> Result<Heads, Error> {
    let mut found = HashMap::new();
    let repos: BTreeSet<&str> = names
        .iter()
        .map(|n| partition(n).0)
        .filter(|r| pins.contains_key(*r))
        .collect();
    for repo in repos {
        let prefix = format!("{repo}/");
        let paths: Vec<String> = names
            .iter()
            .filter(|n| n.starts_with(&prefix))
            .map(|n| partition(n).1.to_string())
            .collect();
        let root = mirror(p, repo)?;
        let mut run =
            |root: &Value, args: &[Value], data: Option<&[u8]>| delivery::git_fn(root, args, data);
        let rows = match delivery_inputs::identities(root, &pins[repo], &paths, &mut run) {
            Ok(rows) => rows,
            Err(e) if evidence::unreadable(&e) => continue,
            Err(e) => return Err(e),
        };
        for (path, row) in rows {
            let head = match row {
                Some(entry) if !entry.is_empty() => {
                    let parts = bytes_split(&entry);
                    let part = parts.get(2).ok_or_else(|| Error::raised("IndexError"))?;
                    Some(py::decode(part)?.to_string())
                }
                _ => None,
            };
            found.insert(format!("{repo}/{path}"), head);
        }
    }
    Ok(found)
}

fn opt_str(v: &Value) -> Option<String> {
    v.as_str().map(str::to_string)
}

type State = &'static str;
type Placed = Vec<(String, State)>;

fn state_of<'a>(places: &'a Placed, name: &str) -> Option<&'a str> {
    places.iter().find(|(n, _)| n == name).map(|(_, s)| *s)
}

/// `_placed(c, p, record, pins)`: compare each draft with the repository. Once a page has landed,
/// what people do with it wins. Never guess whether a changed file is our page after a review.
/// Somebody who can read both says so.
fn placed(
    c: &Store,
    p: &Value,
    record: &Value,
    pins: &Map<String, Value>,
) -> Result<Placed, Error> {
    let files = files_of(record)?;
    let names: Vec<String> = files.keys().cloned().collect();
    let heads = heads(p, &names, pins)?;
    let mut result: Vec<(String, Option<State>)> = Vec::new();
    let mut ours: HashMap<String, (Option<String>, Vec<String>)> = HashMap::new();
    for (name, row) in files {
        if !heads.contains_key(name) {
            result.push((name.clone(), Some("unavailable")));
            continue;
        }
        let like = pins
            .get(partition(name).0)
            .ok_or_else(|| Error::raised("KeyError"))?;
        let written = written_oids(c, row, like)?;
        let state = (heads[name] == written.0).then_some("landed");
        ours.insert(name.clone(), written);
        result.push((name.clone(), state));
    }
    let open: Vec<String> = result
        .iter()
        .filter(|(_, s)| s.is_none())
        .map(|(n, _)| n.clone())
        .collect();
    let mut past: HashMap<String, Vec<Option<String>>> = HashMap::new();
    for (name, oid) in past_versions(p, record, &open, pins)? {
        past.entry(name).or_default().push(oid);
    }
    let empty = Vec::new();
    for slot in result.iter_mut().filter(|(_, s)| s.is_none()) {
        let name = &slot.0;
        let row = &files[name];
        let (draft, earlier) = &ours[name];
        let seen = past.get(name).unwrap_or(&empty);
        let base = opt_str(py::at(row, "base")?);
        let head = &heads[name];
        let state = if has(row, "settled") || *draft == base || seen.contains(draft) {
            if head.is_some() { "edited" } else { "removed" }
        } else {
            // An older version may land first. Going back from it is somebody's decision, like any
            // other text.
            let sequence: Vec<Option<String>> = std::iter::once(base.clone())
                .chain(earlier.iter().cloned().map(Some))
                .collect();
            let order = |oid: &Option<String>| sequence.iter().rposition(|x| x == oid);
            let mut distinct: Vec<&Option<String>> = Vec::new();
            for x in &sequence {
                if !distinct.contains(&x) {
                    distinct.push(x);
                }
            }
            let mut reached: Vec<&Option<String>> = vec![&base, head];
            reached.extend(seen.iter());
            let max = reached
                .iter()
                .map(|oid| order(oid).unwrap_or(distinct.len() + 20))
                .max()
                .unwrap_or(0);
            if Some(max) == order(head) {
                "draft"
            } else {
                "conflict"
            }
        };
        slot.1 = Some(state);
    }
    Ok(result
        .into_iter()
        .map(|(n, s)| (n, s.unwrap_or("conflict")))
        .collect())
}

/// `_written_oids(c, row, like)`: the page as intake last wrote it, and the versions intake wrote
/// before that. An older one may land first.
fn written_oids(
    c: &Store,
    row: &Value,
    like: &Value,
) -> Result<(Option<String>, Vec<String>), Error> {
    let draft = match py::at(row, "text")? {
        t if py::truthy(t) => Some(oid(&c.read_artifact(text(t)?)?, like)?),
        _ => None,
    };
    let mut earlier = Vec::new();
    for t in py::iterate(py::at(row, "earlier")?)? {
        earlier.push(oid(&c.read_artifact(text(&t)?)?, like)?);
    }
    Ok((draft, earlier))
}

/// `_past(p, record, names, pins)`: versions these files have had since each page was written, up
/// to those commits. None means deleted. A path that is not UTF-8 can never name a page, so it is
/// left out.
fn past_versions(
    p: &Value,
    record: &Value,
    names: &[String],
    pins: &Map<String, Value>,
) -> Result<Vec<(String, Option<String>)>, Error> {
    let files = files_of(record)?;
    let mut found: Vec<(String, Option<String>)> = Vec::new();
    let mut groups: Vec<((String, Value), Vec<String>)> = Vec::new();
    for name in names {
        let since = py::at(&files[name], "since")?.clone();
        let group = (partition(name).0.to_string(), since);
        match groups
            .iter_mut()
            .find(|(g, _)| g.0 == group.0 && g.1 == group.1)
        {
            Some((_, members)) => members.push(name.clone()),
            None => groups.push((group, vec![name.clone()])),
        }
    }
    for ((repo, since), group) in groups {
        let Some(pin) = pins.get(&repo) else {
            continue;
        };
        let range = format!("{}..{}", text(&since)?, text(pin)?);
        let mut args: Vec<String> = [
            "log",
            "-m",
            "--raw",
            "-z",
            "--no-abbrev",
            "--no-renames",
            "--format=",
        ]
        .iter()
        .map(|s| s.to_string())
        .collect();
        args.push(range);
        args.push("--".into());
        args.extend(
            group
                .iter()
                .map(|name| format!(":(literal){}", partition(name).1)),
        );
        let args: Vec<&str> = args.iter().map(String::as_str).collect();
        let out = match git_raw(mirror(p, &repo)?, &args, None) {
            Ok(out) => out,
            Err(e) if evidence::unreadable(&e) => continue,
            Err(e) => return Err(e),
        };
        let rows: Vec<&[u8]> = out.split(|b| *b == 0).collect();
        for pair in rows.windows(2) {
            let (meta, path) = (pair[0], pair[1]);
            let trimmed = &meta[meta
                .iter()
                .position(|b| !b" \t\n\r\x0b\x0c".contains(b))
                .unwrap_or(meta.len())..];
            if trimmed.starts_with(b":") {
                let parts = bytes_split(meta);
                let oid = py::decode(parts.get(3).ok_or_else(|| Error::raised("IndexError"))?)?;
                let Ok(path) = std::str::from_utf8(path) else {
                    continue;
                };
                let oid = (!oid.trim_matches('0').is_empty()).then(|| oid.to_string());
                let entry = (format!("{repo}/{path}"), oid);
                if !found.contains(&entry) {
                    found.push(entry);
                }
            }
        }
    }
    Ok(found)
}

/// `_had(p, repo, revision, path, oid)`: whether a file already had this content at some point up
/// to that commit. Unreadable history counts as yes.
fn had(p: &Value, repo: &str, revision: &Value, path: &str, oid: &str) -> Result<bool, Error> {
    let find = format!("--find-object={oid}");
    let literal = format!(":(literal){path}");
    let run = || -> Result<bool, Error> {
        let args = [
            "log",
            "-1",
            "-m",
            "--format=%H",
            &find,
            text(revision)?,
            "--",
            &literal,
        ];
        Ok(!git(mirror(p, repo)?, &args)?.is_empty())
    };
    match run() {
        Ok(v) => Ok(v),
        Err(e) if evidence::unreadable(&e) => Ok(true),
        Err(e) => Err(e),
    }
}

/// `_ancestor(p, repo, older, newer)`.
fn ancestor(p: &Value, repo: &str, older: &Value, newer: &str) -> Result<bool, Error> {
    let run = || -> Result<(), Error> {
        git(
            mirror(p, repo)?,
            &["merge-base", "--is-ancestor", text(older)?, newer],
        )?;
        Ok(())
    };
    match run() {
        Ok(()) => Ok(true),
        Err(e) if evidence::unreadable(&e) => Ok(false),
        Err(e) => Err(e),
    }
}

/// `_until(p, repo, revision, at)`: the commit a repository was at by that time, or None.
fn until(p: &Value, repo: &str, revision: &Value, at: i64) -> Result<Option<String>, Error> {
    let age = format!("--min-age={at}");
    let found = git(mirror(p, repo)?, &["rev-list", "-1", &age, text(revision)?])?;
    Ok((!found.is_empty()).then_some(found))
}

/// `_touched(p, name, pins)`: when people last changed a page, the commit and its time.
fn touched(p: &Value, name: &str, pins: &Map<String, Value>) -> Result<(String, i64), Error> {
    let (repo, path) = partition(name);
    let pin = pins.get(repo).ok_or_else(|| Error::raised("KeyError"))?;
    let literal = format!(":(literal){path}");
    let found = git(
        mirror(p, repo)?,
        &["log", "-1", "--format=%H %ct", text(pin)?, "--", &literal],
    )?;
    let parts = py::split(&found);
    let commit = parts.first().ok_or_else(|| Error::raised("IndexError"))?;
    let at = parts.get(1).ok_or_else(|| Error::raised("IndexError"))?;
    Ok((commit.to_string(), int(at)?))
}

/// `evidence._places(rows)`: line numbers by mark.
fn marks(rows: &Rows) -> HashMap<String, Vec<i64>> {
    let mut places: HashMap<String, Vec<i64>> = HashMap::new();
    for (no, (_, mark)) in rows.iter().enumerate() {
        places.entry(mark.clone()).or_default().push(no as i64 + 1);
    }
    places
}

/// `_kept_up(c, p, name, item, pins)`: whether people last changed an edited page after what it
/// cites had already changed.
fn kept_up(
    c: &Store,
    p: &Value,
    name: &str,
    item: &Value,
    pins: &Map<String, Value>,
) -> Result<bool, Error> {
    enum Seen {
        Done(bool),
        Lines(HashMap<Cited, Rows>, HashSet<Cited>, Cited),
    }
    let run = || -> Result<Seen, Error> {
        let (commit, at) = touched(p, name, pins)?;
        if is(py::at(item, "kind")?, "answer") {
            let q = c.need("intake_question", &key(pid(p)?, py::at(item, "id")?)?)?;
            let later = json!(at + 1);
            return Ok(Seen::Done(py::le(
                py::get(&q, "answered", &later)?,
                &json!(at),
            )?));
        }
        let repo = text(py::at(item, "repo")?)?.to_string();
        let then = if name.starts_with(&format!("{repo}/")) {
            Some(commit)
        } else {
            let pin = pins.get(&repo).ok_or_else(|| Error::raised("KeyError"))?;
            until(p, &repo, pin, at)?
        };
        let mut at_pins = Map::new();
        if let Some(then) = then.filter(|t| !t.is_empty()) {
            at_pins.insert(repo.clone(), json!(then));
        }
        let cited = (repo, text(py::at(item, "path")?)?.to_string());
        let (found, unreadable) = evidence::lines(p, &at_pins, &BTreeSet::from([cited.clone()]))?;
        Ok(Seen::Lines(found, unreadable, cited))
    };
    match run() {
        Ok(Seen::Done(v)) => Ok(v),
        Ok(Seen::Lines(found, unreadable, cited)) => {
            if !unreadable.is_empty() {
                return Ok(false);
            }
            let empty = Vec::new();
            lacks(found.get(&cited).unwrap_or(&empty), item)
        }
        Err(e) if evidence::unreadable(&e) => Ok(false),
        Err(e) => Err(e),
    }
}

/// `_lacks(rows, item)`.
fn lacks(rows: &Rows, item: &Value) -> Result<bool, Error> {
    let mark = py::at(item, "mark")?;
    let count = mark
        .as_str()
        .and_then(|m| marks(rows).get(m).map(Vec::len))
        .unwrap_or(0);
    py::lt(&json!(count), py::at(item, "copies")?)
}

/// `SOURCE_KINDS.get(kind)`.
fn source_kind(kind: &str) -> Option<&'static [&'static str]> {
    Some(match kind {
        "source" => &["kind", "repo", "path", "line"],
        "commit" => &["kind", "repo", "revision"],
        "answer" => &["kind", "id"],
        "link" => &["kind", "ref"],
        "said" => &["kind", "ref"],
        _ => return None,
    })
}

const SOURCE_FIELDS: [&str; 6] = ["id", "line", "path", "ref", "repo", "revision"];

/// `_sources(c, p, pins, items)`.
fn sources(
    c: &Store,
    p: &Value,
    pins: &Map<String, Value>,
    list: &[Value],
) -> Result<Vec<Value>, Error> {
    require(
        !list.is_empty(),
        "source_required",
        "Cite where this comes from: a line, a commit, a link, a ticket or a review, or a person's answer.",
    )?;
    let mut result = Vec::new();
    let mut lines = Vec::new();
    for item in list {
        let Value::Object(m) = item else {
            return Err(Error::new("invalid_source", ""));
        };
        let kind = m.get("kind").and_then(Value::as_str);
        let shape = kind.and_then(source_kind).is_some_and(|fields| {
            m.len() == fields.len() && fields.iter().all(|f| m.contains_key(*f))
        });
        require(shape, "invalid_source", "")?;
        match kind.unwrap_or_default() {
            "source" => {
                let revision = match &m["repo"] {
                    Value::String(repo) => pins.get(repo).cloned().unwrap_or(Value::Null),
                    _ => Value::Null,
                };
                lines.push(with(item, vec![("revision", revision)]));
                continue;
            }
            "commit" => {
                let ok = matches!(&m["repo"], Value::String(r) if pins.contains_key(r));
                require(ok, "invalid_source", "")?;
                let revision = commit(p, text(&m["repo"])?, &m["revision"])?;
                result.push(with(item, vec![("revision", json!(revision))]));
            }
            "answer" => {
                let q = c.get("intake_question", &key(pid(p)?, &m["id"])?)?;
                let said = match &q {
                    Some(q) if py::truthy(q) => told(q)?,
                    _ => None,
                };
                let Some(said) = said else {
                    return Err(Error::new("no_such_answer", py::str(&m["id"])));
                };
                result.push(with(item, vec![("mark", json!(hash(&json!(said))?))]));
            }
            "said" => {
                // A ticket, a review or a message. It may have no address that others can open.
                let said = py::split(prose(&m["ref"], 300, "invalid_source")?).join(" ");
                result.push(with(item, vec![("ref", json!(said))]));
            }
            _ => {
                let ok = matches!(&m["ref"], Value::String(r) if LINK.fullmatch(r).is_some());
                require(
                    ok,
                    "invalid_source",
                    "A link starts with https:// and has no query. Without one, use said and name the place.",
                )?;
                let link = prose(&m["ref"], 400, "invalid_source")?.to_string();
                result.push(with(item, vec![("ref", json!(link))]));
            }
        }
    }
    let mut seen = HashSet::new();
    for item in list {
        seen.insert(canonical(item).map_err(|_| Error::raised("ValueError"))?);
    }
    require(seen.len() == list.len(), "duplicate_source", "")?;
    for chunk in lines.chunks(8) {
        result.extend(evidence::evidence(
            c,
            p,
            pins,
            &Value::Array(chunk.to_vec()),
        )?);
    }
    Ok(result)
}

/// `_lost(c, p, record, pins, places)`: name what each page relied on that has since changed or
/// can no longer be read.
fn lost(
    c: &Store,
    p: &Value,
    record: &Value,
    pins: &Map<String, Value>,
    places: &Placed,
) -> Result<Vec<(String, Vec<Value>)>, Error> {
    let files = files_of(record)?;
    let mut active = Vec::new();
    for (name, row) in files {
        if py::truthy(py::at(row, "text")?) && state_of(places, name) != Some("removed") {
            active.push((name, row));
        }
    }
    let mut cited: BTreeSet<Cited> = BTreeSet::new();
    for (_, row) in &active {
        for s in py::iterate(py::at(row, "sources")?)? {
            if is(py::at(&s, "kind")?, "source") {
                cited.insert((
                    text(py::at(&s, "repo")?)?.to_string(),
                    text(py::at(&s, "path")?)?.to_string(),
                ));
            }
        }
    }
    let (found, unreadable) = evidence::lines(p, pins, &cited)?;
    let index = Places {
        found: found
            .iter()
            .map(|(k, rows)| (k.clone(), marks(rows)))
            .collect(),
        unreadable,
    };
    let mut result = Vec::new();
    for (name, row) in active {
        let state = state_of(places, name).ok_or_else(|| Error::raised("KeyError"))?;
        let mut gone = Vec::new();
        if state == "unavailable" {
            gone.push(
                json!({"kind": "repository", "repo": partition(name).0, "status": "unavailable"}),
            );
        }
        for item in py::iterate(py::at(row, "sources")?)? {
            let kind = py::at(&item, "kind")?;
            let change = if is(kind, "source") {
                let now_ = evidence::observe(
                    &item,
                    pins,
                    &index,
                    &[],
                    &HashMap::new(),
                    &[],
                    &super::host_settings::Settings::new(),
                )?;
                let status = py::at(&now_, "status")?;
                if is(status, "holds") {
                    continue;
                }
                let repo = text(py::at(&item, "repo")?)?;
                let path = text(py::at(&item, "path")?)?;
                let cites = format!("{repo}/{path}");
                if is(status, "gone") && files.contains_key(&cites) {
                    let like = pins.get(repo).ok_or_else(|| Error::raised("KeyError"))?;
                    let (draft, earlier) = written_oids(c, &files[&cites], like)?;
                    let head = heads(p, std::slice::from_ref(&cites), pins)?
                        .get(&cites)
                        .cloned()
                        .flatten();
                    let ours = head == draft || head.as_ref().is_some_and(|h| earlier.contains(h));
                    // Intake changed that line itself, so landing the page is not news. Going back
                    // to a version from before the line was cited is.
                    if ours {
                        let back = match &head {
                            Some(h) => had(p, repo, py::at(&item, "revision")?, path, h)?,
                            None => false,
                        };
                        if !back {
                            continue;
                        }
                    }
                }
                let mut change = Map::new();
                for k in ["kind", "repo", "path", "line", "status"] {
                    change.insert(k.into(), py::at(&now_, k)?.clone());
                }
                Value::Object(change)
            } else if is(kind, "answer") {
                let q = c.need("intake_question", &key(pid(p)?, py::at(&item, "id")?)?)?;
                if py::eq(&json!(hash(&json!(told(&q)?))?), py::at(&item, "mark")?) {
                    continue;
                }
                json!({"kind": "answer", "id": py::at(&item, "id")?, "status": "changed"})
            } else {
                continue;
            };
            if state != "edited"
                || is(&change["status"], "unavailable")
                || !kept_up(c, p, name, &item, pins)?
            {
                gone.push(change);
            }
        }
        if !gone.is_empty() {
            result.push((name.clone(), gone));
        }
    }
    Ok(result)
}

// ---- Where intake stands.

/// `p.get("joined", ())`: the repositories that joined the project after it began.
fn joined_repos(p: &Value) -> Result<Vec<String>, Error> {
    match p.get("joined") {
        None => Ok(Vec::new()),
        Some(Value::Object(m)) => Ok(m.keys().cloned().collect()),
        Some(_) => Err(Error::raised("TypeError")),
    }
}

/// `_streak(rows, joined)`: clean rounds in a row, as far back as each of them had every
/// repository that the project has now.
fn streak(rows: &[Value], joined: &[String]) -> Result<i64, Error> {
    let mut count = 0;
    let empty = json!({});
    for row in rows.iter().rev() {
        let grade = py::get(row, "grade", &empty)?;
        if py::truthy(py::get(grade, "clean", &Value::Null)?) {
            let pins = obj(py::at(row, "pins")?)?;
            if joined.iter().any(|name| !pins.contains_key(name)) {
                break;
            }
            count += 1;
        } else if py::truthy(py::get(row, "grade", &Value::Null)?)
            || (py::truthy(py::get(row, "attempts", &Value::Null)?)
                && !one_of(py::at(row, "state")?, &OPEN))
        {
            // Work nobody graded could hide a wrong guess. Only a round still under way gets to wait.
            break;
        }
    }
    Ok(count)
}

struct Verdict {
    streak: i64,
    blocking: Vec<Value>,
    unheard: Vec<Value>,
    last: Option<Value>,
    done: bool,
}

/// `_verdict(rows, asked)`: evidence only. What a session says about its own readiness never
/// enters here.
fn verdict(rows: &[Value], asked: &[Value], joined: &[String]) -> Result<Verdict, Error> {
    let streak = streak(rows, joined)?;
    let mut blocking = Vec::new();
    for q in asked {
        if is(py::at(q, "state")?, "open") && is(py::at(q, "importance")?, "high") {
            blocking.push(py::at(q, "key")?.clone());
        }
    }
    let mut last = None;
    for r in rows.iter().rev() {
        if py::truthy(py::get(r, "grade", &Value::Null)?) {
            last = Some(r.clone());
            break;
        }
    }
    // An important answer nobody has written down yet has not been tested by anyone.
    let mut unheard = Vec::new();
    for q in asked {
        let Some(said) = told(q)? else {
            continue;
        };
        if !is(py::at(q, "weight")?, "high") {
            continue;
        }
        let Some(last) = &last else {
            continue;
        };
        let heard = obj(py::at(last, "heard")?)?;
        let k = py::at(q, "key")?;
        py::hashable(k)?;
        let was = k
            .as_str()
            .and_then(|k| heard.get(k))
            .unwrap_or(&Value::Null);
        if !py::eq(was, &json!(hash(&json!(said))?)) {
            unheard.push(k.clone());
        }
    }
    let done = streak >= NEEDED && blocking.is_empty() && unheard.is_empty();
    Ok(Verdict {
        streak,
        blocking,
        unheard,
        last,
        done,
    })
}

fn began(r: &Value) -> Result<i64, Error> {
    py::at(r, "began")?
        .as_i64()
        .ok_or_else(|| Error::new(FALLBACK, "round start is not an integer"))
}

/// `ready(c, p)`: the last graded round when two in a row were clean and nothing important has
/// changed since.
pub fn ready(c: &Store, p: &Value) -> Result<Option<Value>, Error> {
    let rows = rounds(c, pid(p)?)?;
    if rows.is_empty() {
        return Ok(None);
    }
    let v = verdict(&rows, &questions(c, pid(p)?)?, &joined_repos(p)?)?;
    let Some(last) = v.last.filter(|_| v.done) else {
        return Ok(None);
    };
    if now() - began(&last)? > AGE {
        return Ok(None);
    }
    let record = record_of(c, pid(p)?)?;
    let pins = evidence::pins(p)?;
    let places = placed(c, p, &record, &pins)?;
    if places.iter().any(|(_, s)| *s == "conflict")
        || !lost(c, p, &record, &pins, &places)?.is_empty()
    {
        return Ok(None);
    }
    Ok(Some(last))
}

/// `_unchecked(c, p, since)`: finished work that changed no written page and has no note saying
/// none was needed.
fn unchecked(c: &Store, p: &Value, since: &Value) -> Result<Vec<Value>, Error> {
    let mut noted: Vec<Value> = Vec::new();
    for n in c.all("intake_note")? {
        if py::eq(py::at(&n, "project")?, pid(p)?) {
            let t = py::at(&n, "ticket")?.clone();
            py::hashable(&t)?;
            noted.push(t);
        }
    }
    let mut result = Vec::new();
    for t in c.all("ticket")? {
        if !py::eq(py::at(&t, "project")?, pid(p)?) || !one_of(py::at(&t, "state")?, &FINISHED) {
            continue;
        }
        let id = py::at(&t, "id")?;
        py::hashable(id)?;
        if noted.iter().any(|n| py::eq(n, id)) || py::lt(py::at(&t, "updated")?, since)? {
            continue;
        }
        // Advice changes nothing in the project.
        if py::truthy(py::get(&t, "consultation", &Value::Null)?) {
            continue;
        }
        let none = json!({});
        let candidate = match py::get(&t, "candidate", &Value::Null)? {
            id if py::truthy(id) => c.get_value("candidate", id)?.unwrap_or(none.clone()),
            _ => none.clone(),
        };
        let mut written = false;
        for paths in obj(py::get(&candidate, "changed", &none)?)?.values() {
            for path in py::iterate(paths)? {
                let path = path
                    .as_str()
                    .ok_or_else(|| Error::raised("AttributeError"))?;
                let lower = text::lower(path);
                if (lower.ends_with(".md") || lower.ends_with(".mdc")) && !LOG.is_match(path) {
                    written = true;
                    break;
                }
            }
            if written {
                break;
            }
        }
        if !written {
            result.push(py::at(&t, "id")?.clone());
        }
    }
    Ok(result)
}

/// `_allowed(rows, asked)`: access or tools that a person has answered about since the last
/// session began.
fn allowed(rows: &[Value], asked: &[Value]) -> Result<Vec<Value>, Error> {
    let began = match rows.last() {
        Some(r) => py::at(r, "began")?.clone(),
        None => json!(0),
    };
    let (mut out, fact) = (Vec::new(), json!("fact"));
    for q in asked {
        let kind = py::get(q, "kind", &fact)?;
        if !is(kind, "fact")
            && is(py::at(q, "state")?, "answered")
            && py::le(&began, py::at(q, "answered")?)?
        {
            out.push(py::at(q, "key")?.clone());
        }
    }
    Ok(out)
}

/// `_places(rows)`: what sessions have read about the project's past, and what they could not.
/// The latest word about a place counts.
fn past_places(rows: &[Value]) -> Result<Value, Error> {
    let mut found: Vec<(String, Value)> = Vec::new();
    for r in rows {
        let none = json!([]);
        for row in py::iterate(py::get(r, "past", &none)?)? {
            let place = casefold(text(py::at(&row, "place")?)?);
            let kept = with(&row, vec![("round", py::at(r, "number")?.clone())]);
            match found.iter_mut().find(|(k, _)| *k == place) {
                Some(entry) => entry.1 = kept,
                None => found.push((place, kept)),
            }
        }
    }
    let (mut read, mut not_read) = (Vec::new(), Vec::new());
    for (_, x) in found {
        if has(&x, "why") {
            not_read.push(x);
        } else {
            read.push(json!({"place": py::at(&x, "place")?, "round": py::at(&x, "round")?}));
        }
    }
    Ok(json!({"read": read, "not_read": not_read}))
}

#[allow(clippy::too_many_arguments)]
/// `_untried(p, record, rows)`: repositories that joined the project, as long as no session was
/// graded on work in them.
fn untried(p: &Value, record: &Value, rows: &[Value]) -> Result<Vec<String>, Error> {
    if rows.is_empty() {
        return Ok(Vec::new());
    }
    let mut graded = Vec::new();
    for r in rows {
        if py::truthy(py::get(r, "grade", &Value::Null)?) {
            graded.extend(py::iterate(py::at(r, "tasks")?)?);
        }
    }
    let mut tried = HashSet::new();
    for t in tasks_of(record)? {
        let id = py::at(&t, "id")?;
        if graded.iter().any(|g| py::eq(g, id)) {
            tried.insert(text(py::at(&t, "repo")?)?.to_string());
        }
    }
    let mut out: Vec<String> = joined_repos(p)?
        .into_iter()
        .filter(|name| !tried.contains(name))
        .collect();
    out.sort();
    Ok(out)
}

#[allow(clippy::too_many_arguments)]
fn steps(
    live: Option<&Value>,
    v: &Verdict,
    unseen: usize,
    lost: &[(String, Vec<Value>)],
    places: &Placed,
    unchecked: &[Value],
    old: bool,
    allowed: &[Value],
    untried: &[String],
) -> Result<Vec<Value>, Error> {
    let mut out = Vec::new();
    if let Some(live) = live {
        let state = py::at(live, "state")?;
        let action = if is(state, "trying") {
            if tried(live)?.is_empty() {
                "attempt"
            } else {
                "next"
            }
        } else if is(state, "tried") {
            "grade"
        } else if is(state, "graded") {
            "repair"
        } else {
            return Err(Error::raised("KeyError"));
        };
        out.push(
            json!({"do": action, "owner": "agent", "round": py::at(live, "id")?,
                        "why": words::step(action)}),
        );
    }
    if !v.blocking.is_empty() {
        out.push(
            json!({"do": "answer", "owner": "human", "questions": v.blocking,
                        "why": words::step("answer")}),
        );
    }
    if !lost.is_empty() {
        let mut files: Vec<&String> = lost.iter().map(|(n, _)| n).collect();
        files.sort();
        out.push(json!({"do": "correct", "owner": "agent", "files": files, "why": words::step("correct")}));
    }
    let mut conflicts: Vec<&String> = places
        .iter()
        .filter(|(_, s)| *s == "conflict")
        .map(|(n, _)| n)
        .collect();
    conflicts.sort();
    if !conflicts.is_empty() {
        out.push(
            json!({"do": "reconcile", "owner": "agent", "files": conflicts,
                        "why": words::step("reconcile")}),
        );
    }
    let due = !v.done || old || !lost.is_empty() || !conflicts.is_empty();
    if due && !allowed.is_empty() {
        out.push(
            json!({"do": "arrange", "owner": "agent", "questions": allowed,
                        "why": words::step("arrange")}),
        );
    }
    let short = (NEEDED - v.streak).max(1) * PER_ROUND as i64 - unseen as i64;
    if due && short > 0 {
        let mut row =
            json!({"do": "tasks", "owner": "agent", "count": short, "why": words::step("tasks")});
        if !untried.is_empty() {
            row["repositories"] = json!(untried);
            row["why"] = json!(format!("{} {}", words::NEW, words::step("tasks")));
        }
        out.push(row);
    }
    if due && unseen >= PER_ROUND && live.is_none() {
        let why = if !v.unheard.is_empty() {
            "ingest"
        } else if v.done {
            "old"
        } else {
            "round"
        };
        out.push(json!({"do": "round", "owner": "agent", "why": words::step(why)}));
    }
    let mut drafts: Vec<&String> = places
        .iter()
        .filter(|(_, s)| *s == "draft")
        .map(|(n, _)| n)
        .collect();
    drafts.sort();
    if !drafts.is_empty() && v.done {
        out.push(json!({"do": "propose", "owner": "agent", "files": drafts, "why": words::step("propose")}));
    }
    if !unchecked.is_empty() {
        out.push(
            json!({"do": "check", "owner": "agent", "tickets": unchecked[..unchecked.len().min(20)],
                        "count": unchecked.len(), "why": words::step("check")}),
        );
    }
    Ok(out)
}

/// `_public_question(q)`.
fn public_question(q: &Value) -> Result<Value, Error> {
    let m = obj(q)?;
    let mut out = Map::new();
    for k in [
        "key",
        "kind",
        "version",
        "ask",
        "matters",
        "importance",
        "guess",
        "looked",
        "state",
        "answer",
        "by",
        "answered",
        "rated",
        "reopen",
        "why",
        "settled",
    ] {
        if let Some(v) = m.get(k).filter(|v| !v.is_null()) {
            out.insert(k.into(), v.clone());
        }
    }
    Ok(Value::Object(out))
}

/// `status(c, p)`.
pub fn status(c: &Store, p: &Value) -> Result<Value, Error> {
    let record = record_of(c, pid(p)?)?;
    let rows = rounds(c, pid(p)?)?;
    let asked = questions(c, pid(p)?)?;
    let pins = evidence::pins(p)?;
    let places = placed(c, p, &record, &pins)?;
    let lost = lost(c, p, &record, &pins, &places)?;
    let joined = joined_repos(p)?;
    let untried = untried(p, &record, &rows)?;
    let v = verdict(&rows, &asked, &joined)?;
    let unseen = unseen(&record, &rows)?;
    let live = live(&rows)?;
    let old = match (&v.last, v.done) {
        (Some(last), true) => now() - began(last)? > AGE,
        _ => false,
    };
    let mut started: Option<Value> = None;
    for r in &rows {
        let b = py::at(r, "began")?;
        if started
            .as_ref()
            .is_none_or(|s| py::lt(b, s).unwrap_or(false))
        {
            started = Some(b.clone());
        }
    }
    let unchecked = match &started {
        Some(s) if py::truthy(s) => {
            let since = match &v.last {
                Some(last) => py::at(last, "began")?.clone(),
                None => s.clone(),
            };
            unchecked(c, p, &since)?
        }
        _ => Vec::new(),
    };
    let stale = old || !lost.is_empty() || places.iter().any(|(_, s)| *s == "conflict");
    // It was ready with the repositories it had then.
    let grown = !v.done && !joined.is_empty() && verdict(&rows, &asked, &[])?.done;
    let state = if rows.is_empty() {
        "not_started"
    } else if grown {
        "recheck"
    } else if !v.done {
        "in_progress"
    } else if stale {
        "recheck"
    } else {
        "ready"
    };
    let mut counts = Map::new();
    for name in ["open", "answered", "nobody_knows", "withdrawn"] {
        let mut n = 0;
        for q in &asked {
            if is(py::at(q, "state")?, name) {
                n += 1;
            }
        }
        counts.insert(name.into(), json!(n));
    }
    let mut list = Vec::new();
    for q in &asked {
        if !is(py::at(q, "state")?, "answered") {
            list.push(public_question(q)?);
        }
    }
    counts.insert("list".into(), Value::Array(list));
    let files = files_of(&record)?;
    let mut untested: Vec<String> = Vec::new();
    if let Some(last) = &v.last {
        for (name, row) in files {
            let none = json!({});
            let settled_at = py::get(py::get(row, "settled", &none)?, "at", &json!(-1))?.clone();
            if py::eq(py::at(row, "round")?, py::at(last, "id")?)
                || py::le(py::at(last, "began")?, &settled_at)?
            {
                untested.push(name.clone());
            }
        }
    }
    untested.sort();
    let mut names: Vec<&String> = files.keys().collect();
    names.sort();
    let mut pages = Map::new();
    for name in names {
        let row = &files[name];
        let text = py::at(row, "text")?;
        let mut page = object(vec![
            (
                "state",
                json!(state_of(&places, name).ok_or_else(|| Error::raised("KeyError"))?),
            ),
            ("why", py::at(row, "why")?.clone()),
            ("remove", json!(!py::truthy(text))),
            ("evidence", text.clone()),
            (
                "changed_sources",
                json!(
                    lost.iter()
                        .find(|(n, _)| n == name)
                        .map(|(_, g)| g.clone())
                        .unwrap_or_default()
                ),
            ),
        ]);
        if let Some(settled) = row.get("settled") {
            page["settled"] = settled.clone();
        }
        pages.insert(name.clone(), page);
    }
    let allowed = allowed(&rows, &asked)?;
    let next = steps(
        live.as_ref(),
        &v,
        unseen.len(),
        &lost,
        &places,
        &unchecked,
        old,
        &allowed,
        &untried,
    )?;
    let summaries: Vec<Value> = rows.iter().map(summary).collect::<Result<_, _>>()?;
    let past = past_places(&rows)?;
    Ok(object(vec![
        ("schema", json!(1)),
        ("project", pid(p)?.clone()),
        ("state", json!(state)),
        ("clean_rounds", json!(v.streak.min(NEEDED))),
        ("needed", json!(NEEDED)),
        ("next", Value::Array(next)),
        ("rounds", Value::Array(summaries)),
        (
            "tasks",
            json!({"rev": py::at(&record, "rev")?, "chosen": tasks_of(&record)?.len(), "untried": unseen.len()}),
        ),
        ("untested_repositories", json!(untried)),
        ("questions", Value::Object(counts)),
        ("past", past),
        ("untested_pages", json!(untested)),
        ("files", Value::Object(pages)),
        ("limits", json!(words::LIMITS)),
    ]))
}

fn len_of(v: &Value) -> Result<usize, Error> {
    match v {
        Value::Array(a) => Ok(a.len()),
        Value::Object(m) => Ok(m.len()),
        Value::String(s) => Ok(py::len(s)),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `_summary(r)`.
fn summary(r: &Value) -> Result<Value, Error> {
    let empty = json!({});
    let grade = match py::get(r, "grade", &Value::Null)? {
        g if py::truthy(g) => g,
        _ => &empty,
    };
    let none = json!([]);
    let mut results = Vec::new();
    for x in py::iterate(py::get(grade, "results", &none)?)? {
        results.push(
            json!({"task": py::at(&x, "task")?, "result": py::at(&x, "result")?,
                            "wrong": len_of(py::at(&x, "wrong")?)?}),
        );
    }
    Ok(object(vec![
        ("id", py::at(r, "id")?.clone()),
        ("rev", py::at(r, "rev")?.clone()),
        ("number", py::at(r, "number")?.clone()),
        ("state", py::at(r, "state")?.clone()),
        ("began", py::at(r, "began")?.clone()),
        ("clean", py::get(grade, "clean", &Value::Null)?.clone()),
        ("new_work", json!(len_of(py::at(r, "new_work")?)?)),
        (
            "claimed_ready",
            py::get(r, "claimed_ready", &Value::Null)?.clone(),
        ),
        ("files", json!(len_of(py::get(r, "files", &none)?)?)),
        ("results", Value::Array(results)),
    ]))
}

/// `dict(base, **extra)` for a summary and an output description.
fn joined(base: Value, extra: Value) -> Value {
    py::merge(&base, extra)
}

// ---- Folders handed to sessions.

/// `json.dumps(value, indent=1, ensure_ascii=False).encode()`.
fn pretty(v: &Value) -> Vec<u8> {
    py::dumps(
        v,
        &py::Dumps {
            indent: Some(1),
            unicode: true,
            ..Default::default()
        },
    )
    .into_bytes()
}

/// `mkdir(parents=True, exist_ok=True)` under the controller's umask (0o077).
fn make_dirs(path: &Path) -> std::io::Result<()> {
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(path)
}

/// `_place(folder, path, data, executable)`.
pub(crate) fn place(
    folder: &Path,
    path: &str,
    data: &[u8],
    executable: bool,
) -> std::io::Result<()> {
    let parts: Vec<&str> = path
        .split('/')
        .filter(|p| !p.is_empty() && *p != ".")
        .collect();
    let target = folder.join(parts.join("/"));
    // An older snapshot can hold a file where a folder is needed now, or the reverse.
    for i in (1..parts.len()).rev() {
        let parent = folder.join(parts[..i].join("/"));
        if parent.is_file() {
            fs::remove_file(&parent)?;
        }
    }
    if target.is_dir() {
        fs::remove_dir_all(&target)?;
    }
    if let Some(parent) = target.parent() {
        make_dirs(parent)?;
    }
    fs::write(&target, data)?;
    fs::set_permissions(
        &target,
        fs::Permissions::from_mode(if executable { 0o700 } else { 0o600 }),
    )
}

fn placed_ok(folder: &Path, path: &str, data: &[u8]) -> Result<(), Error> {
    place(folder, path, data, false).map_err(|e| py::os_error(&e))
}

type Listing = (Vec<(String, bool, Vec<u8>, u64)>, Vec<String>);

/// `_listing(p, repo, revision)`: one commit's ordinary files, and the names of what a session
/// does not get. Refuse a snapshot that is too big. A name that is not UTF-8 goes to Python.
fn listing(p: &Value, repo: &str, revision: &str) -> Result<Listing, Error> {
    let none = json!({});
    let omitted = py::get(py::at(p, "policy")?, "omit_private", &none)?;
    let preserved = py::get(py::get(p, "preserved_assets", &none)?, repo, &none)?;
    let out = git_raw(mirror(p, repo)?, &["ls-tree", "-rzl", revision], None)?;
    let mut entries: Vec<&[u8]> = out.split(|b| *b == 0).collect();
    entries.pop();
    let (mut rows, mut total, mut skipped) = (Vec::new(), 0u64, Vec::new());
    for row in entries {
        let tab = row
            .iter()
            .position(|b| *b == b'\t')
            .ok_or_else(|| Error::raised("ValueError"))?;
        let (meta, path) = (&row[..tab], &row[tab + 1..]);
        let fields = bytes_split(meta);
        let [mode, kind, oid, size] = fields[..] else {
            return Err(Error::raised("ValueError"));
        };
        let Ok(path) = std::str::from_utf8(path).map(str::to_string) else {
            // A packet travels between filesystems. List the exact name
            // before opening the blob or trying a lossy filesystem path.
            let hex: String = path.iter().map(|b| format!("{b:02x}")).collect();
            skipped.push(format!("non-UTF-8 path (hex) {hex}"));
            continue;
        };
        let odd = path
            .split('/')
            .any(|part| matches!(part, "" | "." | ".." | ".git"));
        if !(mode == b"100644" || mode == b"100755")
            || kind != b"blob"
            || evidence::private(&path)
            || py::within(omitted, &json!(format!("{repo}/{path}")))?
            || py::within(preserved, &json!(path))?
            || odd
        {
            skipped.push(path);
            continue;
        }
        let size: u64 = int(py::decode(size)?)?
            .try_into()
            .map_err(|_| Error::raised("ValueError"))?;
        total += size;
        rows.push((path, mode == b"100755", oid.to_vec(), size));
    }
    require(
        total <= SOURCE && rows.len() <= 50000,
        "source_budget",
        "The project was too big to hand out then.",
    )?;
    Ok((rows, skipped))
}

/// `_export(p, repo, revision, folder)`: write one commit's ordinary files, without history, links
/// or private files. Name what was left out.
pub(crate) fn export(
    p: &Value,
    repo: &str,
    revision: &str,
    folder: &Path,
) -> Result<Vec<String>, Error> {
    let (mut rows, mut skipped) = listing(p, repo, revision)?;
    while !rows.is_empty() {
        let mut batch = Vec::new();
        let mut size = 0u64;
        while let Some(last) = rows.last() {
            if !(batch.is_empty() || size + last.3 <= BATCH) {
                break;
            }
            let row = rows.pop().expect("a row");
            size += row.3;
            batch.push(row);
        }
        let input: Vec<u8> = batch
            .iter()
            .flat_map(|(_, _, oid, _)| oid.iter().copied().chain(*b"\n"))
            .collect();
        let data = git_raw(mirror(p, repo)?, &["cat-file", "--batch"], Some(&input))?;
        let mut start = 0usize;
        for (path, executable, oid, length) in batch {
            start += oid.len() + b" blob ".len() + length.to_string().len() + 1;
            let end = (start + length as usize).min(data.len());
            let body = &data[start.min(data.len())..end.max(start.min(data.len()))];
            if let Err(e) = place(folder, &path, body, executable) {
                // This computer cannot hold a file with that name. Anything else, such as a full
                // disk, is a failure.
                if !matches!(
                    e.raw_os_error(),
                    Some(libc::EILSEQ | libc::EINVAL | libc::ENAMETOOLONG)
                ) {
                    return Err(py::os_error(&e));
                }
                skipped.push(path);
            }
            start += length as usize + 1;
        }
    }
    Ok(skipped)
}

/// `_add_pages(c, p, record, task, new, folder)`: add what is written down to an older snapshot,
/// without showing the finished work.
///
/// A page the project already had by then stays as it was. Otherwise a session gets today's
/// version. When the work is new, or changed the page itself, it gets the page as intake wrote
/// it, because people may have added the answer. Other repositories are read as they were before
/// the work began, for the same reason. A draft that people replaced or removed, or that is still
/// in dispute, is never shown: nobody may end up working from it.
fn add_pages(
    c: &Store,
    p: &Value,
    record: &Value,
    task: &Value,
    new: bool,
    folder: &Path,
) -> Result<(), Error> {
    let rows = files_of(record)?;
    let pins = evidence::pins(p)?;
    let places = placed(c, p, record, &pins)?;
    let today = if new {
        Vec::new()
    } else {
        written(c, p, record, &pins)?
    };
    let task_repo = text(py::at(task, "repo")?)?;
    let base = py::at(task, "base")?;
    let began = int(&git(
        mirror(p, task_repo)?,
        &["log", "-1", "--format=%ct", text(base)?],
    )?)?;
    let repos: BTreeSet<&str> = rows.keys().map(|n| partition(n).0).collect();
    let pages = folder.parent().unwrap_or(folder);
    for repo in repos {
        let prefix = format!("{repo}/");
        let names: Vec<String> = rows
            .keys()
            .filter(|n| n.starts_with(&prefix))
            .cloned()
            .collect();
        let own = repo == task_repo;
        let when: Option<String> = if own {
            Some(text(base)?.to_string())
        } else if let Some(pin) = pins.get(repo) {
            until(p, repo, pin, began)?
        } else {
            None
        };
        let mut at = Map::new();
        if let Some(when) = when.as_ref().filter(|w| !w.is_empty()) {
            at.insert(repo.to_string(), json!(when));
        }
        let then = heads(p, &names, &at)?;
        let past = past_versions(p, record, &names, &at)?;
        let after = if own {
            let mut done = Map::new();
            done.insert(repo.to_string(), py::at(task, "done")?.clone());
            heads(p, &names, &done)?
        } else {
            then.clone()
        };
        let mut newer: Vec<(Value, bool)> = Vec::new();
        for name in &names {
            let since = py::at(&rows[name], "since")?;
            if newer.iter().any(|(s, _)| s == since) {
                continue;
            }
            let value = match when.as_deref().filter(|w| !w.is_empty()) {
                Some(w) => ancestor(p, repo, since, w)?,
                None => false,
            };
            newer.push((since.clone(), value));
        }
        for name in &names {
            let row = &rows[name];
            let path = partition(name).1;
            let draft = match py::at(row, "text")? {
                t if py::truthy(t) => Some(c.read_artifact(text(t)?)?),
                _ => None,
            };
            let (oid, earlier) = written_oids(c, row, base)?;
            let row_base = opt_str(py::at(row, "base")?);
            let now_head = then.get(name).cloned().flatten();
            let replaces =
                now_head == row_base || now_head.as_ref().is_some_and(|h| earlier.contains(h));
            let early = new || after.get(name).cloned().flatten() != now_head;
            let state = state_of(&places, name).ok_or_else(|| Error::raised("KeyError"))?;
            let dropped = has(row, "settled") || matches!(state, "conflict" | "removed");
            let changed = !replaces || (state == "edited" && now_head != row_base);
            let since = py::at(row, "since")?;
            let is_newer = newer
                .iter()
                .find(|(s, _)| s == since)
                .is_some_and(|(_, v)| *v);
            let shown_before = draft.is_some() && past.contains(&(name.clone(), oid.clone()));
            if shown_before || (early && dropped) || (is_newer && changed) {
                if !own && let Some(h) = &now_head {
                    let data = git_raw(mirror(p, repo)?, &["cat-file", "blob", h], None)?;
                    placed_ok(pages, &format!("pages/{name}"), &data)?;
                }
                continue;
            }
            let text = if early {
                draft
            } else {
                match today.iter().find(|(n, _)| n == name) {
                    Some((_, data)) => data.clone(),
                    None => draft,
                }
            };
            match text {
                Some(data) if own => placed_ok(folder, path, &data)?,
                Some(data) => placed_ok(pages, &format!("pages/{name}"), &data)?,
                None if own && folder.join(path).is_file() => {
                    fs::remove_file(folder.join(path)).map_err(|e| py::os_error(&e))?;
                }
                None => {}
            }
        }
    }
    Ok(())
}

/// A repository path and its text today; None means removed.
type Written = (String, Option<Vec<u8>>);

/// `_written(c, p, record, pins)`: what is written down today, by repository path. None means
/// removed.
fn written(
    c: &Store,
    p: &Value,
    record: &Value,
    pins: &Map<String, Value>,
) -> Result<Vec<Written>, Error> {
    let places = placed(c, p, record, pins)?;
    let files = files_of(record)?;
    let names: Vec<String> = files.keys().cloned().collect();
    let heads = heads(p, &names, pins)?;
    let mut result = Vec::new();
    for (name, row) in files {
        if state_of(&places, name) == Some("draft") {
            let data = match py::at(row, "text")? {
                t if py::truthy(t) => Some(c.read_artifact(text(t)?)?),
                _ => None,
            };
            result.push((name.clone(), data));
        } else if let Some(head) = heads.get(name) {
            let data = match head {
                Some(h) => Some(git_raw(
                    mirror(p, partition(name).0)?,
                    &["cat-file", "blob", h],
                    None,
                )?),
                None => None,
            };
            result.push((name.clone(), data));
        }
    }
    Ok(result)
}

/// `_pages(c, p, root, drafts)`: write today's pages. A draft the repository changed under is kept
/// apart, so nobody's work is lost.
fn pages(c: &Store, p: &Value, root: &Path, drafts: bool) -> Result<Vec<String>, Error> {
    let record = record_of(c, pid(p)?)?;
    let pins = evidence::pins(p)?;
    for (name, data) in written(c, p, &record, &pins)? {
        if let Some(data) = data {
            placed_ok(root, &format!("pages/{name}"), &data)?;
        }
    }
    let files = files_of(&record)?;
    let mut kept = Vec::new();
    for (name, state) in placed(c, p, &record, &pins)? {
        if drafts && state == "conflict" && py::truthy(py::at(&files[&name], "text")?) {
            kept.push(name);
        }
    }
    for name in &kept {
        let data = c.read_artifact(text(py::at(&files[name], "text")?)?)?;
        placed_ok(root, &format!("drafts/{name}"), &data)?;
    }
    Ok(kept)
}

/// `Path(s).parent` for a normalized absolute path.
fn parent_of(path: &Path) -> PathBuf {
    path.parent()
        .map_or_else(|| PathBuf::from("/"), Path::to_path_buf)
}

/// `a.is_relative_to(b)` for resolved paths.
fn relative_to(a: &str, b: &str) -> bool {
    a == b || b == "/" || a.starts_with(&format!("{b}/"))
}

/// `_outside(c, path)`.
fn outside(c: &Store, path: &Path) -> Result<(), Error> {
    let parent = parent_of(path);
    let shown = parent.to_string_lossy().to_string();
    require(
        parent.is_dir(),
        "output_folder_missing",
        &py::slice(&shown, None, Some(300)),
    )?;
    let home = realpath(&c.home.to_string_lossy());
    require(
        !relative_to(&realpath(&shown), &home),
        "output_inside_factory",
        "",
    )
}

/// `_output(c, value)`.
fn output(c: &Store, value: &Value) -> Result<PathBuf, Error> {
    let s = match value {
        Value::String(s) if s.starts_with('/') => s,
        _ => return Err(Error::new("absolute_output_required", "")),
    };
    let path = PathBuf::from(ops_writer::pathlib_str(s));
    outside(c, &path)?;
    require(fs::symlink_metadata(&path).is_err(), "output_exists", "")?;
    py::path_arg(s)?;
    fs::DirBuilder::new()
        .mode(0o700)
        .create(&path)
        .map_err(|e| py::os_error(&e))?;
    Ok(path)
}

/// `with _folder(c, value) as root:`: remove the folder again when anything fails inside.
fn folder<T>(
    c: &Store,
    value: &Value,
    body: impl FnOnce(&Path) -> Result<T, Error>,
) -> Result<(T, PathBuf), Error> {
    let root = output(c, value)?;
    match body(&root) {
        Ok(v) => Ok((v, root)),
        Err(e) => {
            let _ = fs::remove_dir_all(&root);
            Err(e)
        }
    }
}

fn shown(path: &Path) -> Value {
    json!(path.to_string_lossy())
}

/// `_packet(c, p, record, r, asked, output)`: write the next task alone. A later snapshot already
/// holds the finished version of an earlier one.
fn packet(
    c: &Store,
    p: &Value,
    record: &Value,
    r: &Value,
    asked: &[Value],
    out: &Value,
) -> Result<Value, Error> {
    let done = tried(r)?;
    let mut task = None;
    'find: for name in py::iterate(py::at(r, "tasks")?)? {
        if done.iter().any(|d| py::eq(d, &name)) {
            continue;
        }
        for t in tasks_of(record)? {
            if py::eq(py::at(&t, "id")?, &name) {
                task = Some(t);
                break 'find;
            }
        }
    }
    let task = task.ok_or_else(|| Error::raised("StopIteration"))?;
    let (result, root) = folder(c, out, |root| {
        // Git looks upward. From inside a checkout, one command shows the finished work.
        let resolved = PathBuf::from(realpath(&root.to_string_lossy()));
        let inside = resolved
            .ancestors()
            .skip(1)
            .any(|parent| fs::metadata(parent.join(".git")).is_ok());
        require(
            !inside,
            "output_inside_repository",
            "Choose a folder that is not inside a Git checkout.",
        )?;
        let project = root.join("project");
        fs::DirBuilder::new()
            .mode(0o700)
            .create(&project)
            .map_err(|e| py::os_error(&e))?;
        let repo = text(py::at(&task, "repo")?)?;
        let base = text(py::at(&task, "base")?)?;
        let skipped = match export(p, repo, base, &project) {
            Ok(skipped) => skipped,
            Err(e) if py::is_error(&e) || py::raised(&e, "TimeoutExpired") => {
                let code = if py::is_error(&e) {
                    e.code.clone()
                } else {
                    "source_unavailable".into()
                };
                let first = if py::truthy(py::get(r, "attempts", &Value::Null)?) {
                    "Close this round with intake.finish and abandoned. Then drop"
                } else {
                    "Drop"
                };
                return Err(Error::new(
                    &code,
                    format!(
                        "Task {} cannot be exported. {first} it with intake.tasks and choose another.",
                        py::str(py::at(&task, "id")?)
                    ),
                ));
            }
            Err(e) => return Err(e),
        };
        let id = py::at(&task, "id")?;
        let new = py::iterate(py::at(r, "new_work")?)?
            .iter()
            .any(|n| py::eq(n, id));
        add_pages(c, p, record, &task, new, &project)?;
        let guide = words::packet(&task, asked, &skipped, root.join("pages").is_dir())?;
        placed_ok(root, "README.md", guide.as_bytes())?;
        Ok(skipped.len())
    })?;
    Ok(json!({"output": shown(&root), "task": py::at(&task, "id")?, "left_out": result}))
}

/// `_tried(r)`.
fn tried(r: &Value) -> Result<Vec<Value>, Error> {
    let none = json!([]);
    let mut out = Vec::new();
    for row in py::iterate(py::get(r, "attempts", &none)?)? {
        let task = py::at(&row, "task")?.clone();
        py::hashable(&task)?;
        out.push(task);
    }
    Ok(out)
}

/// `_fresh_work(p, rows, tasks)`: tasks finished after every session that wrote pages had stopped
/// reading.
fn fresh_work(p: &Value, rows: &[Value], tasks: &[Value]) -> Result<Vec<Value>, Error> {
    let last = rows.iter().rev().find(|r| has(r, "read"));
    let Some(last) = last else {
        return tasks.iter().map(|t| Ok(py::at(t, "id")?.clone())).collect();
    };
    let read = obj(py::at(last, "read")?)?;
    let ended = py::at(last, "ended")?;
    let mut later: HashMap<String, HashSet<String>> = HashMap::new();
    for t in tasks {
        let repo = text(py::at(t, "repo")?)?;
        if later.contains_key(repo) {
            continue;
        }
        let head = format!("refs/heads/{}", text(py::at(p, "branch")?)?);
        let was_read = read.contains_key(repo);
        let since = read
            .get(repo)
            .map(|v| Ok::<_, Error>(format!("^{}", text(v)?)))
            .transpose()?;
        let mut args = vec!["log", "--format=%H %ct", head.as_str()];
        if let Some(since) = &since {
            args.push(since);
        }
        let found = match git(mirror(p, repo)?, &args) {
            Ok(found) => found,
            Err(e) if py::is_error(&e) => String::new(), // Rewritten history cannot show what came later.
            Err(e) => return Err(e),
        };
        // Work that waited on another branch was there to read, even if it was merged later.
        let mut commits = HashSet::new();
        for row in py::splitlines(&found) {
            let parts = py::split(row);
            let first = parts.first().ok_or_else(|| Error::raised("IndexError"))?;
            if !was_read {
                commits.insert(first.to_string());
                continue;
            }
            let at = int(parts.get(1).ok_or_else(|| Error::raised("IndexError"))?)?;
            if py::le(ended, &json!(at))? {
                commits.insert(parts[0].to_string());
            }
        }
        later.insert(repo.to_string(), commits);
    }
    let mut out = Vec::new();
    for t in tasks {
        let holds = match py::get_opt(t, "holds")? {
            Some(h) => py::iterate(h)?,
            None => vec![py::at(t, "done")?.clone()],
        };
        let commits = &later[text(py::at(t, "repo")?)?];
        if holds
            .iter()
            .all(|h| h.as_str().is_some_and(|h| commits.contains(h)))
        {
            out.push(py::at(t, "id")?.clone());
        }
    }
    Ok(out)
}

/// `_oldest_first(p, tasks)`: a commit always has more history behind it than anything it
/// contains.
fn oldest_first(p: &Value, tasks: Vec<Value>) -> Result<Vec<Value>, Error> {
    sorted(tasks, |t| {
        let repo = text(py::at(t, "repo")?)?;
        let count = git(
            mirror(p, repo)?,
            &["rev-list", "--count", text(py::at(t, "done")?)?],
        )?;
        // Work that left no change shows in no folder, so it waits.
        Ok(vec![json!(has(t, "did")), json!(int(&count)?)])
    })
}

/// `begin(c, p, a)`.
fn begin(c: &mut Store, p: &Value, a: &Value) -> Result<Value, Error> {
    let record = record_of(c, pid(p)?)?;
    let rows = rounds(c, pid(p)?)?;
    let asked = questions(c, pid(p)?)?;
    let session = safe(py::at(a, "session")?)?;
    if let Some(live) = live(&rows)? {
        // The same session comes back here for its next task, or for a folder it lost.
        require(
            is(py::at(&live, "session")?, &session) && is(py::at(&live, "state")?, "trying"),
            "round_in_progress",
            &py::str(py::at(&live, "id")?),
        )?;
        let head = summary(&live)?;
        let out = packet(c, p, &record, &live, &asked, py::at(a, "output")?)?;
        return Ok(joined(head, out));
    }
    let mut used: Vec<Value> = py::iterate(py::at(&record, "outsiders")?)?;
    for r in &rows {
        used.push(py::at(r, "session")?.clone());
    }
    for u in &used {
        py::hashable(u)?;
    }
    require(
        !used.iter().any(|u| is(u, &session)),
        "session_already_used",
        "Start a session that has not picked tasks, graded or taken a round here.",
    )?;
    let untried = unseen(&record, &rows)?;
    let fresh = fresh_work(p, &rows, &untried)?;
    let in_fresh = |t: &Value| -> Result<bool, Error> {
        let id = py::at(t, "id")?;
        Ok(fresh.iter().any(|f| py::eq(f, id)))
    };
    let mut ordered: Vec<(bool, Value)> = Vec::new();
    for t in untried {
        ordered.push((!in_fresh(&t)?, t));
    }
    ordered.sort_by_key(|(stale, _)| *stale);
    let chosen: Vec<Value> = ordered
        .into_iter()
        .take(PER_ROUND)
        .map(|(_, t)| t)
        .collect();
    let tasks = oldest_first(p, chosen)?;
    require(
        tasks.len() == PER_ROUND,
        "tasks_required",
        &format!(
            "A round needs {PER_ROUND} tasks that no session has tried. Choose more finished work with intake.tasks."
        ),
    )?;
    let mut heard = Map::new();
    for q in &asked {
        if let Some(said) = told(q)? {
            heard.insert(
                text(py::at(q, "key")?)?.to_string(),
                json!(hash(&json!(said))?),
            );
        }
    }
    let mut ids = Vec::new();
    let mut new_work = Vec::new();
    for t in &tasks {
        let id = py::at(t, "id")?.clone();
        if in_fresh(t)? {
            new_work.push(id.clone());
        }
        ids.push(id);
    }
    let r = object(vec![
        ("project", pid(p)?.clone()),
        ("number", json!(rows.len() + 1)),
        ("session", json!(session)),
        ("state", json!("trying")),
        ("began", json!(now())),
        ("heard", Value::Object(heard)),
        ("tasks", Value::Array(ids)),
        ("new_work", Value::Array(new_work)),
        ("pins", Value::Object(evidence::pins(p)?)),
        (
            "instructions",
            json!(hash(&json!([words::TRY, words::REPAIR]))?),
        ),
    ]);
    let out = packet(c, p, &record, &r, &asked, py::at(a, "output")?)?;
    let saved = put(c, "intake_round", &uid(), &r, &json!(0))?;
    Ok(joined(summary(&saved)?, out))
}

// ---- Try, grade, repair.

/// `_round(c, a, *states)`.
fn round(c: &Store, a: &Value, states: &[&str]) -> Result<(Value, Value), Error> {
    let r = c.need("intake_round", &safe(py::at(a, "round")?)?)?;
    let expected = py::at(a, "expected")?;
    let ok = matches!(expected, Value::Number(n) if n.is_i64() || n.is_u64())
        && py::eq(py::at(&r, "rev")?, expected);
    require(ok, "stale_revision", "")?;
    let state = py::at(&r, "state")?;
    require(one_of(state, states), "wrong_step", &py::str(state))?;
    let p = c.need_value("project", py::at(&r, "project")?)?;
    Ok((r, p))
}

/// `attempt(c, a)`.
fn attempt(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let (r, _) = round(c, a, &["trying"])?;
    let done = tried(&r)?;
    let mut due = None;
    for name in py::iterate(py::at(&r, "tasks")?)? {
        if !done.iter().any(|d| py::eq(d, &name)) {
            due = Some(name);
            break;
        }
    }
    let due = due.ok_or_else(|| Error::raised("StopIteration"))?;
    require(
        py::eq(py::at(a, "task")?, &due),
        "wrong_task",
        &py::str(&due),
    )?;
    let guesses = py::at(a, "guesses")?;
    let ok = matches!(guesses, Value::Array(g) if g.len() <= 40);
    require(ok, "invalid_intake", "")?;
    let summary_text = prose(py::at(a, "summary")?, 8000, "invalid_intake")?;
    let mut kept = Vec::new();
    for g in guesses.as_array().into_iter().flatten() {
        kept.push(json!(prose(g, 1000, "invalid_intake")?));
    }
    let mut item = object(vec![
        ("task", due),
        ("summary", json!(summary_text)),
        ("guesses", Value::Array(kept)),
    ]);
    let patch = py::get(a, "patch", &Value::Null)?;
    if py::truthy(patch) {
        let blob = c.blob(plain(patch, PATCH, "invalid_intake")?.as_bytes())?;
        item["patch"] = json!(blob);
    }
    let none = json!([]);
    let mut attempts = py::iterate(py::get(&r, "attempts", &none)?)?;
    attempts.push(item);
    let left = len_of(py::at(&r, "tasks")?)? as i64 - attempts.len() as i64;
    let next = with(
        &r,
        vec![
            ("attempts", Value::Array(attempts)),
            ("state", json!(if left != 0 { "trying" } else { "tried" })),
        ],
    );
    let saved = put(
        c,
        "intake_round",
        text(py::at(&r, "id")?)?,
        &next,
        py::at(&r, "rev")?,
    )?;
    Ok(joined(summary(&saved)?, json!({"tasks_left": left})))
}

/// `compare(c, a)`: what a grader needs. Refuse while the session could still be working on the
/// tasks.
fn compare(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let r = c.need("intake_round", &safe(py::at(a, "round")?)?)?;
    let p = c.need_value("project", py::at(&r, "project")?)?;
    require(
        !is(py::at(&r, "state")?, "trying") && py::truthy(py::get(&r, "attempts", &Value::Null)?),
        "attempts_first",
        "",
    )?;
    let mut tasks: Vec<(Value, Value)> = Vec::new();
    for t in tasks_of(&record_of(c, pid(&p)?)?)? {
        let id = py::at(&t, "id")?.clone();
        py::hashable(&id)?;
        match tasks.iter_mut().find(|(k, _)| py::eq(k, &id)) {
            Some(slot) => slot.1 = t,
            None => tasks.push((id, t)),
        }
    }
    let mut rows = Vec::new();
    for x in py::iterate(py::at(&r, "attempts")?)? {
        let name = py::at(&x, "task")?;
        py::hashable(name)?;
        let t = tasks
            .iter()
            .find(|(k, _)| py::eq(k, name))
            .map(|(_, t)| t)
            .ok_or_else(|| Error::raised("KeyError"))?;
        let repo = py::at(t, "repo")?;
        py::hashable(repo)?;
        let mirrors = obj(py::at(&p, "mirrors")?)?;
        let root = repo
            .as_str()
            .and_then(|r| mirrors.get(r))
            .cloned()
            .unwrap_or(Value::Null);
        rows.push(with(t, vec![("mirror", root), ("attempt", x.clone())]));
    }
    let asked = questions(c, pid(&p)?)?;
    let ((), root) = folder(c, py::at(a, "output")?, |root| {
        pages(c, &p, root, false)?;
        for row in rows.iter_mut() {
            let patch = row["attempt"].get("patch").cloned().unwrap_or(Value::Null);
            if py::truthy(&patch) {
                if let Some(m) = row["attempt"].as_object_mut() {
                    m.shift_remove("patch");
                }
                let data = c.read_artifact(text(&patch)?)?;
                let name = format!("{}.patch", text(py::at(row, "id")?)?);
                placed_ok(root, &name, &data)?;
            }
        }
        placed_ok(root, "tasks.json", &pretty(&Value::Array(rows.clone())))?;
        placed_ok(root, "README.md", words::judge(&asked)?.as_bytes())?;
        Ok(())
    })?;
    Ok(joined(summary(&r)?, json!({"output": shown(&root)})))
}

/// `grade(c, a)`.
fn grade(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let (r, p) = round(c, a, &["tried"])?;
    let session = safe(py::at(a, "session")?)?;
    for x in rounds(c, pid(&p)?)? {
        let s = py::at(&x, "session")?;
        py::hashable(s)?;
        require(
            !is(s, &session),
            "own_work",
            "A session that took a round here cannot grade one.",
        )?;
    }
    let rows = items(
        py::at(a, "results")?,
        PER_ROUND,
        &["task", "result", "wrong"],
        &["note"],
        "invalid_intake",
    )?;
    each(rows, &r)?;
    for row in rows {
        require(one_of(&row["result"], &RESULTS), "invalid_intake", "")?;
        for item in items(
            &row["wrong"],
            40,
            &["guess", "truth"],
            &[],
            "invalid_intake",
        )? {
            prose(&item["guess"], 1000, "invalid_intake")?;
            prose(&item["truth"], 1000, "invalid_intake")?;
        }
        if let Some(note) = row.get("note") {
            prose(note, 2000, "invalid_intake")?;
        }
    }
    let clean = rows
        .iter()
        .all(|row| is(&row["result"], "done") && !py::truthy(&row["wrong"]));
    let record = record_of(c, pid(&p)?)?;
    let outsiders = merged_sessions(&record, &session)?;
    put(
        c,
        "intake",
        text(pid(&p)?)?,
        &with(&record, vec![("outsiders", outsiders)]),
        py::at(&record, "rev")?,
    )?;
    let done = json!({"results": rows, "clean": clean, "by": session, "at": now()});
    let next = with(
        &r,
        vec![
            ("state", json!("graded")),
            ("seen", Value::Object(evidence::pins(&p)?)),
            ("grade", done),
        ],
    );
    summary(&put(
        c,
        "intake_round",
        text(py::at(&r, "id")?)?,
        &next,
        py::at(&r, "rev")?,
    )?)
}

/// `sorted({*record["outsiders"], session})`.
fn merged_sessions(record: &Value, session: &str) -> Result<Value, Error> {
    let mut all: Vec<String> = Vec::new();
    for s in py::iterate(py::at(record, "outsiders")?)? {
        all.push(text(&s)?.to_string());
    }
    all.push(session.to_string());
    all.sort();
    all.dedup();
    Ok(json!(all))
}

/// `_each(rows, r)`.
fn each(rows: &[Value], r: &Value) -> Result<(), Error> {
    let mut names: Vec<String> = Vec::new();
    let mut ok = true;
    for row in rows {
        match &row["task"] {
            Value::String(s) => names.push(s.clone()),
            _ => ok = false,
        }
    }
    if ok {
        let mut want: Vec<Value> = py::iterate(py::at(r, "tasks")?)?;
        let mut failed = false;
        want.sort_by(|a, b| {
            py::cmp(a, b).unwrap_or_else(|| {
                failed = true;
                std::cmp::Ordering::Equal
            })
        });
        if failed {
            return Err(Error::raised("TypeError"));
        }
        names.sort();
        let got: Vec<Value> = names.iter().map(|n| json!(n)).collect();
        ok = got.len() == want.len() && got.iter().zip(&want).all(|(a, b)| py::eq(a, b));
    }
    require(ok, "every_task_once", "")
}

/// `repair(c, a)`: everything the session that tried needs to fix what let it down.
fn repair(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let r = c.need("intake_round", &safe(py::at(a, "round")?)?)?;
    let p = c.need_value("project", py::at(&r, "project")?)?;
    let state = py::at(&r, "state")?;
    require(is(state, "graded"), "wrong_step", &py::str(state))?;
    let chosen = py::iterate(py::at(&r, "tasks")?)?;
    let mut tried: Vec<Value> = Vec::new();
    for t in tasks_of(&record_of(c, pid(&p)?)?)? {
        let id = py::at(&t, "id")?;
        if py::value::member(&chosen, id)? {
            match tried.iter_mut().find(|x| py::eq(&x["id"], id)) {
                Some(x) => *x = t,
                None => tried.push(t),
            }
        }
    }
    // The history shows a finished change. What else the team did stands nowhere but here.
    let mut results = Vec::new();
    for row in py::iterate(py::at(py::at(&r, "grade")?, "results")?)? {
        let task = py::at(&row, "task")?;
        let t = tried
            .iter()
            .find(|x| py::eq(&x["id"], task))
            .ok_or_else(|| Error::raised("KeyError"))?;
        results.push(match t.get("did") {
            Some(did) => with(&row, vec![("did", did.clone())]),
            None => row,
        });
    }
    // Read before anything is written, so that what only Python can read declines before any
    // effect. Python reads it after the pages and grade.json, which nothing here reads.
    let before = super::intake_past::view(c, &p, &tried)?;
    let ((), root) = folder(c, py::at(a, "output")?, |root| {
        let kept = pages(c, &p, root, true)?;
        placed_ok(root, "grade.json", &pretty(&Value::Array(results)))?;
        placed_ok(root, "past.json", &pretty(&before))?;
        let asked = questions(c, pid(&p)?)?;
        placed_ok(
            root,
            "README.md",
            words::fix(&p, &asked, &kept, Some(&before))?.as_bytes(),
        )?;
        Ok(())
    })?;
    // Remember the version this session starts from, so a later change by the team is noticed and
    // not lost.
    let next = with(&r, vec![("seen", Value::Object(evidence::pins(&p)?))]);
    let saved = put(
        c,
        "intake_round",
        text(py::at(&r, "id")?)?,
        &next,
        py::at(&r, "rev")?,
    )?;
    Ok(joined(summary(&saved)?, json!({"output": shown(&root)})))
}

// ---- Finished work to try again.

/// `_commit(p, repo, revision)`.
fn commit(p: &Value, repo: &str, revision: &Value) -> Result<String, Error> {
    let ok = match revision {
        Value::String(s) => {
            (s.len() == 40 || s.len() == 64)
                && s.bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        }
        _ => false,
    };
    require(ok, "invalid_revision", "")?;
    let revision = text(revision)?;
    let head = format!("refs/heads/{}", text(py::at(p, "branch")?)?);
    match git(
        mirror(p, repo)?,
        &["merge-base", "--is-ancestor", revision, &head],
    ) {
        Ok(_) => Ok(revision.to_string()),
        Err(e) if py::is_error(&e) => Err(Error::new("unknown_revision", revision)),
        Err(e) => Err(e),
    }
}

/// `choose_tasks(c, p, a)`.
fn choose_tasks(c: &mut Store, p: &Value, a: &Value) -> Result<Value, Error> {
    let record = record_of(c, pid(p)?)?;
    let taken = rounds(c, pid(p)?)?;
    let zero = json!(0);
    require(
        py::eq(py::at(&record, "rev")?, py::get(a, "expected", &zero)?),
        "stale_revision",
        "",
    )?;
    let session = safe(py::at(a, "session")?)?;
    for r in &taken {
        let s = py::at(r, "session")?;
        py::hashable(s)?;
        require(!is(s, &session), "session_already_used", "")?;
    }
    let none = json!([]);
    let rows = items(
        py::get(a, "tasks", &none)?,
        64,
        &["id", "repo", "ask"],
        &["done", "at", "did"],
        "invalid_intake",
    )?;
    let drop = py::get(a, "drop", &none)?;
    let ok = (!rows.is_empty() || py::truthy(drop))
        && matches!(drop, Value::Array(d) if d.iter().all(Value::is_string));
    require(ok, "invalid_intake", "")?;
    let drop: Vec<&str> = drop
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .collect();
    let untried: Vec<Value> = unseen(&record, &taken)?
        .iter()
        .map(|t| py::at(t, "id").cloned())
        .collect::<Result<_, _>>()?;
    require(
        drop.iter().all(|d| untried.iter().any(|u| is(u, d))),
        "task_in_use",
        "Only a task that no session has tried can be dropped.",
    )?;
    let mut kept = Vec::new();
    for t in tasks_of(&record)? {
        let id = py::at(&t, "id")?;
        py::hashable(id)?;
        if !id.as_str().is_some_and(|id| drop.contains(&id)) {
            kept.push(t);
        }
    }
    require(kept.len() + rows.len() <= 256, "invalid_intake", "")?;
    let mut known: HashSet<String> = HashSet::new();
    for t in &kept {
        known.insert(casefold(
            py::at(t, "id")?
                .as_str()
                .ok_or_else(|| Error::raised("AttributeError"))?,
        ));
    }
    let mut added: Vec<Value> = Vec::new();
    for row in rows {
        let id = safe(&row["id"])?;
        require(!known.contains(&casefold(&id)), "duplicate_task", &id)?;
        let repo = match &row["repo"] {
            Value::String(r) if obj(py::at(p, "mirrors")?)?.contains_key(r) => r.as_str(),
            _ => return Err(Error::new("invalid_intake", "")),
        };
        let mut rest: Vec<&str> = obj(row)?
            .keys()
            .map(String::as_str)
            .filter(|k| !matches!(*k, "id" | "repo" | "ask"))
            .collect();
        rest.sort_unstable();
        require(
            rest == ["done"] || rest == ["at", "did"],
            "invalid_intake",
            "A finished change needs done. Other work needs at, the commit the project was at, and did.",
        )?;
        if has(row, "did") {
            // Work that left no change, such as a release, an alert or a monthly job.
            let at = commit(p, repo, &row["at"])?;
            listing(p, repo, &at)?;
            let did = prose(&row["did"], 8000, "invalid_intake")?;
            let ask = prose(&row["ask"], 4000, "invalid_intake")?;
            let change = hash(&json!([casefold(&py::split(did).join(" "))]))?;
            let task = object(vec![
                ("id", row["id"].clone()),
                ("repo", json!(repo)),
                ("done", json!(at)),
                ("base", json!(at)),
                ("did", json!(did)),
                ("ask", json!(ask)),
                ("change", json!(change)),
            ]);
            for other in kept.iter().chain(added.iter()) {
                require(
                    !py::eq(py::at(other, "change")?, &task["change"]),
                    "duplicate_task",
                    &id,
                )?;
            }
            known.insert(casefold(&id));
            added.push(task);
            continue;
        }
        let done = commit(p, repo, &row["done"])?;
        let root = mirror(p, repo)?;
        let listed = git(root, &["rev-list", "--parents", "-n", "1", &done])?;
        let parents: Vec<&str> = py::split(&listed).into_iter().skip(1).collect();
        require(!parents.is_empty(), "nothing_before_this", &id)?;
        // Where a change sits in a file does not matter. What it changes does.
        let diff = git_raw(
            root,
            &["diff", "--binary", "--no-renames", parents[0], &done],
            None,
        )?;
        let lines: Vec<&[u8]> = diff.split(|b| *b == b'\n').collect();
        let kept_lines: Vec<Value> = lines
            .iter()
            .filter(|l| {
                !l.is_empty()
                    && !l.starts_with(b" ")
                    && !l.starts_with(b"@@")
                    && !l.starts_with(b"index ")
            })
            .map(|l| json!(l.iter().map(|b| format!("{b:02x}")).collect::<String>()))
            .collect();
        let change = hash(&Value::Array(kept_lines))?;
        require(
            !(lines.len() == 1 && lines[0].is_empty()),
            "nothing_changed",
            &id,
        )?;
        listing(p, repo, parents[0])?;
        // A merge brings in commits. Trying one and then the other is trying the same work twice.
        let merged: Vec<String> = if parents.len() > 1 {
            let range = format!("{}..{done}", parents[0]);
            py::split(&git(root, &["rev-list", "--max-count=2000", &range])?)
                .into_iter()
                .map(str::to_string)
                .collect()
        } else {
            Vec::new()
        };
        let holds = if merged.is_empty() {
            vec![done.clone()]
        } else {
            merged.clone()
        };
        let ask = prose(&row["ask"], 4000, "invalid_intake")?;
        let mut task = object(vec![
            ("id", row["id"].clone()),
            ("repo", json!(repo)),
            ("done", json!(done)),
            ("base", json!(parents[0])),
            ("change", json!(change)),
            ("ask", json!(ask)),
        ]);
        if !merged.is_empty() {
            task["holds"] = json!(holds);
        }
        for other in kept.iter().chain(added.iter()) {
            if !is(py::at(other, "repo")?, repo) || has(other, "did") {
                continue;
            }
            let none = json!([]);
            let other_holds = py::iterate(py::get(other, "holds", &none)?)?;
            let other_done = py::at(other, "done")?;
            require(
                !py::eq(py::at(other, "change")?, &task["change"])
                    && !holds.iter().any(|h| is(other_done, h))
                    && !other_holds.iter().any(|h| is(h, &done)),
                "duplicate_task",
                &id,
            )?;
        }
        known.insert(casefold(&id));
        added.push(task);
    }
    let added_count = added.len();
    let mut all = kept;
    all.extend(added);
    let next = with(
        &record,
        vec![
            ("tasks", Value::Array(all)),
            ("outsiders", merged_sessions(&record, &session)?),
        ],
    );
    let saved = put(c, "intake", text(pid(p)?)?, &next, py::at(&record, "rev")?)?;
    let mut dropped: Vec<&str> = drop.clone();
    dropped.sort();
    dropped.dedup();
    Ok(json!({"project": pid(p)?, "rev": saved["rev"],
              "tasks": {"chosen": len_of(&saved["tasks"])?, "added": added_count, "dropped": dropped.len()}}))
}

// ---- Drafts and questions.

/// `_page(p, row)`.
fn page(p: &Value, row: &Value) -> Result<String, Error> {
    let mirrors = obj(py::at(p, "mirrors")?)?;
    let repo = &row["repo"];
    let ok = matches!(repo, Value::String(r) if mirrors.contains_key(r)) && row["path"].is_string();
    require(ok, "invalid_file", "")?;
    let repo = text(repo)?;
    let path = text(&row["path"])?;
    let parts: Vec<&str> = path.split('/').collect();
    let lower = text::lower(path);
    let ok = isprintable(path)
        && parts.iter().all(|part| part.len() <= 200)
        && py::len(path) <= 300
        && (lower.ends_with(".md") || lower.ends_with(".mdc"))
        && !parts
            .iter()
            .any(|part| matches!(*part, "" | "." | ".." | ".git"))
        && !path.contains('\\');
    require(
        ok,
        "invalid_file",
        "Written context is Markdown inside the repository. Send code comments through normal work.",
    )?;
    let name = format!("{repo}/{path}");
    // What the page says is checked. A page about where credentials live is worth having.
    let none = json!({});
    let omitted = py::get(py::at(p, "policy")?, "omit_private", &none)?;
    let preserved = py::get(py::get(p, "preserved_assets", &none)?, repo, &none)?;
    require(
        !delivery_checks::PRIVATE.is_match(path)
            && !py::within(omitted, &json!(name))?
            && !py::within(preserved, &json!(path))?,
        "private_file",
        "",
    )?;
    Ok(name)
}

/// What `_ask` and `_withdraw` return: the saved question, or why it was set aside.
enum Asked {
    Saved,
    Aside(&'static str),
}

/// `_withdraw(c, p, r, prior, row)`: close a question that turned out not to need a person.
/// Return why not when a session cannot decide that.
fn withdraw(
    c: &Store,
    p: &Value,
    r: &Value,
    prior: Option<&Value>,
    row: &Value,
) -> Result<Asked, Error> {
    let m = obj(row)?;
    let ok = m.contains_key("id")
        && m.contains_key("withdraw")
        && m.keys()
            .all(|k| matches!(k.as_str(), "id" | "withdraw" | "sources"));
    require(ok, "invalid_question", "")?;
    let why = prose(&m["withdraw"], 1000, "invalid_intake")?;
    let Some(prior) = prior.filter(|q| py::truthy(q)) else {
        return Ok(Asked::Aside("not_open"));
    };
    let state = py::at(prior, "state")?;
    if !is(state, "open") {
        // Somebody may have answered while the session was working.
        return Ok(Asked::Aside(if is(state, "withdrawn") {
            "not_open"
        } else {
            "already_answered"
        }));
    }
    let answer = py::get(prior, "answer", &Value::Null)?;
    if has(prior, "rated") && (is(py::at(prior, "importance")?, "high") || !py::truthy(answer)) {
        return Ok(Asked::Aside("person_decides"));
    }
    let id = key(pid(p)?, &m["id"])?;
    if py::truthy(answer) {
        // Someone already answered. Not asking again leaves what they said in place.
        let mut rest = obj(prior)?.clone();
        rest.shift_remove("reopen");
        let state = if UNKNOWN.fullmatch(text(py::at(prior, "answer")?)?).is_some() {
            "nobody_knows"
        } else {
            "answered"
        };
        let next = with(&Value::Object(rest), vec![("state", json!(state))]);
        put(c, "intake_question", &id, &next, py::at(prior, "rev")?)?;
        return Ok(Asked::Saved);
    }
    // Nobody should be able to finish intake by taking an important question away without showing
    // why.
    let none = json!([]);
    let list = items(
        m.get("sources").unwrap_or(&none),
        SOURCES,
        &["kind"],
        &SOURCE_FIELDS,
        "invalid_intake",
    )?;
    if is(py::at(prior, "importance")?, "high")
        && list.iter().all(|i| one_of(&i["kind"], &["link", "said"]))
    {
        return Ok(Asked::Aside("source_required"));
    }
    let settled = if list.is_empty() {
        Vec::new()
    } else {
        sources(c, p, obj(py::at(r, "seen")?)?, list)?
    };
    let next = with(
        prior,
        vec![
            ("state", json!("withdrawn")),
            ("why", json!(why)),
            ("settled", Value::Array(settled)),
        ],
    );
    put(c, "intake_question", &id, &next, py::at(prior, "rev")?)?;
    Ok(Asked::Saved)
}

/// `_ask(c, p, r, row)`: record one question. Return why not when it is set aside, so it never
/// costs the rest of a report.
fn ask(c: &Store, p: &Value, r: &Value, row: &Value) -> Result<Asked, Error> {
    let valid = match row {
        Value::Object(m) => match m.get("id") {
            Some(Value::String(id)) => {
                let b = id.as_bytes();
                !b.is_empty()
                    && b.len() <= 64
                    && (b[0].is_ascii_lowercase() || b[0].is_ascii_digit())
                    && b[1..]
                        .iter()
                        .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'-')
            }
            _ => false,
        },
        _ => false,
    };
    require(valid, "invalid_question", "")?;
    let m = obj(row)?;
    let id = key(pid(p)?, &m["id"])?;
    let prior = c.get("intake_question", &id)?;
    if m.contains_key("withdraw") {
        return withdraw(c, p, r, prior.as_ref(), row);
    }
    let fields = [
        "id",
        "ask",
        "matters",
        "importance",
        "guess",
        "looked",
        "reopen",
        "kind",
    ];
    let fact = json!("fact");
    let ok = ["id", "ask", "matters", "importance"]
        .iter()
        .all(|k| m.contains_key(*k))
        && m.keys().all(|k| fields.contains(&k.as_str()))
        && one_of(&m["importance"], &LEVELS)
        && one_of(m.get("kind").unwrap_or(&fact), &KINDS);
    require(ok, "invalid_question", "")?;
    let prior = prior.filter(py::truthy);
    let replied = match &prior {
        Some(q) => py::truthy(py::get(q, "answer", &Value::Null)?),
        None => false,
    };
    let prior_open = match &prior {
        Some(q) => is(py::at(q, "state")?, "open"),
        None => false,
    };
    if replied && !prior_open && !m.contains_key("reopen") {
        return Ok(Asked::Aside("already_answered"));
    }
    let asks_for = match &prior {
        Some(q) => py::get(q, "kind", &fact)?.clone(),
        None => fact.clone(),
    };
    let kind = m.get("kind").cloned().unwrap_or_else(|| asks_for.clone());
    if let Some(q) = &prior
        && told(&with(q, vec![("state", json!("open"))]))?.is_some()
        && !py::eq(&kind, &asks_for)
    {
        // What somebody answered stays what it was asked for. Otherwise a yes could come to mean
        // something else.
        return Ok(Asked::Aside("needs_its_own_id"));
    }
    // Once a person has replied, asking again is allowed and only a person can make it hold things
    // up.
    let mut importance = if replied && is(&m["importance"], "high") {
        json!("medium")
    } else {
        m["importance"].clone()
    };
    if let Some(q) = &prior
        && prior_open
        && is(py::at(q, "importance")?, "high")
    {
        importance = json!("high"); // Only a person can say that it matters less.
    }
    let mut data = Map::new();
    if let Some(q) = &prior {
        for k in ["answer", "by", "answered", "rated", "weight", "before"] {
            if let Some(v) = obj(q)?.get(k) {
                data.insert(k.into(), v.clone());
            }
        }
        if replied && !prior_open && is(py::at(q, "importance")?, "high") {
            data.shift_remove("rated"); // That rating was met by the answer. Asking again is a new decision.
        }
        if data.contains_key("rated") {
            importance = py::at(q, "importance")?.clone();
        }
    }
    let asked = match &prior {
        Some(q) => py::at(q, "asked")?.clone(),
        None => json!(now()),
    };
    let question = prose(&m["ask"], 600, "invalid_intake")?;
    let matters = prose(&m["matters"], 600, "invalid_intake")?;
    for (k, v) in [
        ("project", pid(p)?.clone()),
        ("key", m["id"].clone()),
        ("state", json!("open")),
        ("round", py::at(r, "id")?.clone()),
        ("importance", importance),
        ("asked", asked),
        ("ask", json!(question)),
        ("matters", json!(matters)),
    ] {
        data.insert(k.into(), v);
    }
    require(
        text::rstrip(question).ends_with('?'),
        "invalid_question",
        "",
    )?;
    if !is(&kind, "fact") {
        data.insert("kind".into(), kind);
    }
    for field in ["guess", "looked", "reopen"] {
        if let Some(v) = m.get(field) {
            let said = prose(v, 1000, "invalid_intake")?;
            data.insert(field.into(), json!(said));
        }
    }
    // An answer belongs to the wording people saw. "Yes" to an older guess is not an answer to a new
    // one.
    let version = match &prior {
        Some(q) => {
            let same = !m.contains_key("reopen")
                && ["ask", "guess", "kind"].iter().all(|k| {
                    py::eq(
                        obj(q).ok().and_then(|o| o.get(*k)).unwrap_or(&Value::Null),
                        data.get(*k).unwrap_or(&Value::Null),
                    )
                });
            py::add(py::at(q, "version")?, &json!(i64::from(!same)))?
        }
        None => json!(1),
    };
    data.insert("version".into(), version);
    let expected = match &prior {
        Some(q) => py::at(q, "rev")?.clone(),
        None => json!(0),
    };
    put(c, "intake_question", &id, &Value::Object(data), &expected)?;
    Ok(Asked::Saved)
}

/// `_list(value)`.
fn listed(value: &Value) -> Result<&Vec<Value>, Error> {
    match value {
        Value::Array(l) if l.len() <= 40 => Ok(l),
        _ => Err(Error::new("invalid_intake", "Send a list of at most 40.")),
    }
}

/// `_went(field, rows)`: places that a session read or could not read. One that cannot be kept is
/// named, so that it is easy to mend.
fn went(field: &str, rows: Vec<Value>) -> Result<Vec<Value>, Error> {
    let dash = json!("-");
    for (no, row) in rows.iter().enumerate() {
        let checked = prose(py::at(row, "place")?, 300, "invalid_intake")
            .and_then(|_| prose(py::get(row, "why", &dash)?, 600, "invalid_intake"));
        if let Err(e) = checked {
            if !py::is_error(&e) {
                return Err(e);
            }
            return Err(Error::new(
                &e.code,
                format!("{field}, entry {}: {}", no + 1, e.text()),
            ));
        }
    }
    Ok(rows)
}

/// `finish(c, a)`.
fn finish(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let m = obj(a)?;
    if m.contains_key("abandoned") {
        let (r, _) = round(c, a, &OPEN)?;
        let ok = m.len() == 3
            && ["round", "expected", "abandoned"]
                .iter()
                .all(|k| m.contains_key(*k));
        require(ok, "invalid_intake", "")?;
        // A grade already given still counts, so walking away cannot hide a wrong guess.
        let ended = now();
        let why = prose(&m["abandoned"], 1000, "invalid_intake")?;
        let next = with(
            &r,
            vec![
                ("state", json!("abandoned")),
                ("ended", json!(ended)),
                ("why", json!(why)),
            ],
        );
        return summary(&put(
            c,
            "intake_round",
            text(py::at(&r, "id")?)?,
            &next,
            py::at(&r, "rev")?,
        )?);
    }
    let (r, p) = round(c, a, &["graded"])?;
    require(
        matches!(m.get("ready"), Some(Value::Bool(_))),
        "invalid_intake",
        "",
    )?;
    let pins = evidence::pins(&p)?;
    let at = now();
    let none = json!([]);
    let rows = items(
        m.get("files").unwrap_or(&none),
        64,
        &["repo", "path", "text", "why"],
        &["sources"],
        "invalid_file",
    )?;
    let mut names = Vec::new();
    for row in rows {
        names.push(page(&p, row)?);
    }
    let record = record_of(c, pid(&p)?)?;
    let seen = obj(py::at(&r, "seen")?)?.clone();
    let existing = files_of(&record)?;
    // Two names that differ only by case are one file on many computers.
    let distinct: HashSet<&String> = names.iter().collect();
    let mut every: HashSet<&String> = distinct.clone();
    every.extend(existing.keys());
    let folded: HashSet<String> = every.iter().map(|n| casefold(n)).collect();
    require(
        names.len() == distinct.len() && folded.len() == every.len(),
        "duplicate_file",
        "",
    )?;
    require(every.len() <= 256, "file_limit", "")?;
    let heads = heads(&p, &names, &seen)?;
    let mut files = existing.clone();
    for (name, row) in names.iter().zip(rows) {
        let repo = text(&row["repo"])?;
        require(heads.contains_key(name), "source_unavailable", repo)?;
        let fallback = json!({"text": null, "earlier": []});
        let prior = files.get(name).cloned().unwrap_or(fallback);
        let mut earlier = py::iterate(py::at(&prior, "earlier")?)?;
        let prior_text = py::at(&prior, "text")?;
        if py::truthy(prior_text) {
            earlier.push(prior_text.clone());
        }
        let skip = earlier.len().saturating_sub(20);
        let earlier: Vec<Value> = earlier.into_iter().skip(skip).collect();
        let why = prose(&row["why"], 600, "invalid_intake")?;
        let head = heads[name].clone();
        let since = seen
            .get(repo)
            .cloned()
            .ok_or_else(|| Error::raised("KeyError"))?;
        let mut page = object(vec![
            ("why", json!(why)),
            ("at", json!(at)),
            ("round", py::at(&r, "id")?.clone()),
            ("base", json!(head)),
            ("since", since),
            ("text", Value::Null),
            ("sources", json!([])),
            ("earlier", Value::Array(earlier)),
        ]);
        if row["text"].is_null() {
            let draft = files
                .get(name)
                .map(|f| py::get(f, "text", &Value::Null).cloned())
                .transpose()?
                .unwrap_or(Value::Null);
            require(
                head.is_some() || py::truthy(&draft),
                "nothing_to_remove",
                name,
            )?;
            if head.is_none() {
                files.shift_remove(name);
                continue;
            }
        } else {
            let list = items(
                row.get("sources").unwrap_or(&none),
                SOURCES,
                &["kind"],
                &SOURCE_FIELDS,
                "invalid_intake",
            )?;
            let blob = c.blob(prose(&row["text"], FILE, "invalid_intake")?.as_bytes())?;
            page["text"] = json!(blob);
            page["sources"] = Value::Array(sources(c, &p, &seen, list)?);
        }
        files.insert(name.clone(), page);
    }
    let questions_arg = m.get("questions").unwrap_or(&none);
    let list = match questions_arg {
        Value::Array(l) if l.len() <= 100 => l,
        _ => return Err(Error::new("invalid_question", "")),
    };
    let mut ids = HashSet::new();
    for row in list {
        let shown = match row {
            Value::Object(o) => o.get("id").cloned().unwrap_or(Value::Null),
            other => other.clone(),
        };
        ids.insert(canonical(&shown).map_err(|_| Error::raised("ValueError"))?);
    }
    require(ids.len() == list.len(), "duplicate_question", "")?;
    let read: Vec<Value> = listed(m.get("read").unwrap_or(&none))?
        .iter()
        .map(|place| json!({"place": place}))
        .collect();
    let mut past = went("read", read)?;
    let not_read = items(
        m.get("not_read").unwrap_or(&none),
        40,
        &["place", "why"],
        &[],
        "invalid_intake",
    )?;
    past.extend(went("not_read", not_read.to_vec())?);
    let mut asked = Vec::new();
    let mut aside = Vec::new();
    for row in list {
        match ask(c, &p, &r, row)? {
            Asked::Saved => asked.push(row["id"].clone()),
            Asked::Aside(why) => aside.push(json!({"id": row["id"], "why": why})),
        }
    }
    put(
        c,
        "intake",
        text(pid(&p)?)?,
        &with(&record, vec![("files", Value::Object(files))]),
        py::at(&record, "rev")?,
    )?;
    let next = with(
        &r,
        vec![
            ("state", json!("finished")),
            ("ended", json!(at)),
            ("files", json!(names)),
            ("questions", Value::Array(asked)),
            ("read", Value::Object(pins)),
            ("past", Value::Array(past)),
            ("claimed_ready", m["ready"].clone()),
        ],
    );
    put(
        c,
        "intake_round",
        text(py::at(&r, "id")?)?,
        &next,
        py::at(&r, "rev")?,
    )?;
    let mut result = status(c, &p)?;
    result["set_aside"] = Value::Array(aside);
    Ok(result)
}

// ---- Questions for people.

/// `_cell(value)`: a spreadsheet runs a cell that starts like a formula. This text came from a
/// repository.
fn cell(value: &str) -> String {
    if value.starts_with(['=', '+', '-', '@', '\t', '\r']) {
        format!("'{value}")
    } else {
        value.to_string()
    }
}

/// `csv.writer(stream).writerow(row)` with the excel dialect.
fn write_row(out: &mut String, row: &[String]) {
    let cells: Vec<String> = row
        .iter()
        .map(|field| {
            if field.contains([',', '"', '\r', '\n']) {
                format!("\"{}\"", field.replace('"', "\"\""))
            } else {
                field.clone()
            }
        })
        .collect();
    out.push_str(&cells.join(","));
    out.push_str("\r\n");
}

/// `sheet(c, p, a)`.
fn sheet(c: &mut Store, p: &Value, a: &Value) -> Result<Value, Error> {
    let mut asked = Vec::new();
    for q in questions(c, pid(p)?)? {
        if is(py::at(&q, "state")?, "open") {
            asked.push(q);
        }
    }
    let mut out = String::new();
    write_row(&mut out, &COLUMNS.map(str::to_string));
    for q in &asked {
        let answer = py::get(q, "answer", &Value::Null)?;
        let mut before = if py::truthy(answer) {
            format!("{}: {}", py::str(py::at(q, "by")?), py::str(answer))
        } else {
            String::new()
        };
        if !before.is_empty() && has(q, "reopen") {
            before.push_str("\nWe ask again because: ");
            before.push_str(text(py::at(q, "reopen")?)?);
        }
        let empty = json!("");
        let mut asks = text(py::at(q, "ask")?)?.to_string();
        let kind = py::get(q, "kind", &Value::Null)?;
        py::hashable(kind)?;
        if let Some(yes) = kind.as_str().and_then(words::a_yes) {
            asks.push('\n');
            asks.push_str(yes);
        }
        let mut cells = vec![cell(&asks)];
        for k in ["matters", "guess", "looked"] {
            cells.push(cell(text(py::get(q, k, &empty)?)?));
        }
        cells.push(cell(&before));
        let importance = text(py::at(q, "importance")?)?;
        let first: String = importance.chars().take(1).collect();
        let first = if first.is_empty() {
            return Err(Error::raised("IndexError"));
        } else {
            first
        };
        let mut row = vec![
            py::str(py::at(q, "key")?),
            format!("{}{first}", py::str(py::at(q, "version")?)),
            importance.to_string(),
        ];
        row.extend(cells);
        row.extend([String::new(), String::new()]);
        write_row(&mut out, &row);
    }
    let Some(target) = a.get("output") else {
        return Ok(json!({"questions": asked.len(), "csv": out}));
    };
    let path = match target {
        Value::String(s) if s.starts_with('/') => PathBuf::from(ops_writer::pathlib_str(s)),
        _ => return Err(Error::new("absolute_output_required", "")),
    };
    outside(c, &path)?;
    py::path_arg(&path.to_string_lossy())?;
    // The mark makes spreadsheet programs read accents and quotes correctly.
    let data = format!("\u{feff}{out}");
    match ops_writer::write(&path, data.as_bytes(), true) {
        Ok(()) => {}
        Err(e) if py::raised(&e, "FileExistsError") => return Err(Error::new("output_exists", "")),
        Err(e) => return Err(e),
    }
    Ok(json!({"questions": asked.len(), "output": shown(&path)}))
}

/// `csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)` with the excel dialect.
fn read_rows(text: &str, delimiter: char) -> Result<Vec<Vec<String>>, Error> {
    const LIMIT: usize = 131_072;
    #[derive(PartialEq, Clone, Copy)]
    enum S {
        StartRecord,
        StartField,
        InField,
        InQuoted,
        QuoteInQuoted,
        EatCrnl,
    }
    // Lines as universal newlines split them, with their endings.
    let mut lines: Vec<&str> = Vec::new();
    let (bytes, mut start, mut i) = (text.as_bytes(), 0, 0);
    while i < bytes.len() {
        match bytes[i] {
            b'\n' => {
                lines.push(&text[start..=i]);
                start = i + 1;
            }
            b'\r' => {
                let end = if bytes.get(i + 1) == Some(&b'\n') {
                    i + 1
                } else {
                    i
                };
                lines.push(&text[start..=end]);
                i = end;
                start = end + 1;
            }
            _ => {}
        }
        i += 1;
    }
    if start < bytes.len() {
        lines.push(&text[start..]);
    }
    let csv_error = || Error::raised("Error");
    let mut rows = Vec::new();
    let mut fields: Vec<String> = Vec::new();
    let mut field = String::new();
    let mut field_len = 0usize;
    let mut state = S::StartRecord;
    let mut lines = lines.into_iter();
    loop {
        let Some(line) = lines.next() else {
            if field_len != 0 || state == S::InQuoted {
                fields.push(std::mem::take(&mut field));
                rows.push(std::mem::take(&mut fields));
            }
            break;
        };
        let add = |field: &mut String, field_len: &mut usize, ch: char| -> Result<(), Error> {
            if *field_len >= LIMIT {
                return Err(csv_error());
            }
            field.push(ch);
            *field_len += 1;
            Ok(())
        };
        for ch in line.chars().map(Some).chain(std::iter::once(None)) {
            let eol = ch.is_none();
            let c = ch.unwrap_or('\0');
            let newline = !eol && (c == '\n' || c == '\r');
            if state == S::StartRecord {
                if eol {
                    continue;
                }
                if newline {
                    state = S::EatCrnl;
                    continue;
                }
                state = S::StartField;
            }
            match state {
                S::StartField => {
                    if newline || eol {
                        fields.push(std::mem::take(&mut field));
                        field_len = 0;
                        state = if eol { S::StartRecord } else { S::EatCrnl };
                    } else if c == '"' {
                        state = S::InQuoted;
                    } else if c == delimiter {
                        fields.push(std::mem::take(&mut field));
                        field_len = 0;
                    } else {
                        add(&mut field, &mut field_len, c)?;
                        state = S::InField;
                    }
                }
                S::InField => {
                    if newline || eol {
                        fields.push(std::mem::take(&mut field));
                        field_len = 0;
                        state = if eol { S::StartRecord } else { S::EatCrnl };
                    } else if c == delimiter {
                        fields.push(std::mem::take(&mut field));
                        field_len = 0;
                        state = S::StartField;
                    } else {
                        add(&mut field, &mut field_len, c)?;
                    }
                }
                S::InQuoted => {
                    if eol {
                    } else if c == '"' {
                        state = S::QuoteInQuoted;
                    } else {
                        add(&mut field, &mut field_len, c)?;
                    }
                }
                S::QuoteInQuoted => {
                    if !eol && c == '"' {
                        add(&mut field, &mut field_len, c)?;
                        state = S::InQuoted;
                    } else if !eol && c == delimiter {
                        fields.push(std::mem::take(&mut field));
                        field_len = 0;
                        state = S::StartField;
                    } else if newline || eol {
                        fields.push(std::mem::take(&mut field));
                        field_len = 0;
                        state = if eol { S::StartRecord } else { S::EatCrnl };
                    } else {
                        add(&mut field, &mut field_len, c)?;
                        state = S::InField;
                    }
                }
                S::EatCrnl => {
                    if newline {
                    } else if eol {
                        state = S::StartRecord;
                    } else {
                        return Err(csv_error());
                    }
                }
                S::StartRecord => {}
            }
        }
        if state == S::StartRecord {
            rows.push(std::mem::take(&mut fields));
        }
    }
    Ok(rows)
}

/// `_rows(value)`: the answers in a spreadsheet as exported.
fn sheet_rows(value: &Value) -> Result<Vec<Value>, Error> {
    let data = load(value, SHEET, "invalid_sheet")?;
    let data = data
        .strip_prefix(b"\xef\xbb\xbf".as_slice())
        .unwrap_or(&data);
    let text = std::str::from_utf8(data).map_err(|_| {
        Error::new(
            "invalid_sheet",
            "Save the spreadsheet as CSV UTF-8 and try again.",
        )
    })?;
    let first = text.split('\n').next().unwrap_or_default();
    let mut delimiter = ',';
    let mut best = first.matches(',').count();
    for d in [';', '\t'] {
        let n = first.matches(d).count();
        if n > best {
            best = n;
            delimiter = d;
        }
    }
    let rows = read_rows(text, delimiter)?;
    require(!rows.is_empty(), "invalid_sheet", "")?;
    let head: Vec<&str> = rows[0].iter().map(|c| py::strip(c)).collect();
    let used = [0usize, 1, 2, 8, 9];
    require(
        used.iter().all(|i| head.contains(&COLUMNS[*i])),
        "invalid_sheet",
        "Keep the first row as exported.",
    )?;
    let places: Vec<usize> = used
        .iter()
        .map(|i| head.iter().position(|h| *h == COLUMNS[*i]).unwrap_or(0))
        .collect();
    let mut out = Vec::new();
    for row in &rows[1..] {
        let cells: Vec<&str> = places
            .iter()
            .map(|i| row.get(*i).map_or("", |c| py::strip(c)))
            .collect();
        let (ident, version, matters, answer, by) =
            (cells[0], cells[1], cells[2], cells[3], cells[4]);
        // The version also carries the rating as exported, so only a person's edit counts as one.
        let seen = version_mark(version);
        let matters = casefold(matters);
        let rated = !matters.is_empty()
            && match &seen {
                None => true,
                Some((_, mark)) => !matters.starts_with(*mark),
            };
        if !ident.is_empty() && (!answer.is_empty() || rated) {
            let mut row = object(vec![
                ("id", json!(ident)),
                ("version", json!(seen.as_ref().map_or(-1, |(n, _)| *n))),
                ("by", json!(by)),
            ]);
            if rated {
                row["importance"] = json!(matters);
            }
            if !answer.is_empty() {
                row["answer"] = json!(answer);
            }
            out.push(row);
        }
    }
    Ok(out)
}

/// `re.fullmatch(r"([0-9]{1,9})([hml])", version)`: the number and the rating letter.
fn version_mark(version: &str) -> Option<(i64, char)> {
    let mark = version.chars().last()?;
    let digits = &version[..version.len() - mark.len_utf8()];
    let ok = matches!(mark, 'h' | 'm' | 'l')
        && (1..=9).contains(&digits.len())
        && digits.bytes().all(|b| b.is_ascii_digit());
    ok.then(|| (digits.parse().unwrap_or(0), mark))
}

/// `answer(c, p, a)`: record what people said. One unusable row never loses the rest of somebody's
/// spreadsheet.
fn answer(c: &mut Store, p: &Value, a: &Value) -> Result<Value, Error> {
    let m = obj(a)?;
    require(
        m.contains_key("answers") != m.contains_key("file"),
        "invalid_intake",
        "",
    )?;
    let rows: Vec<Value> = match m.get("file") {
        Some(file) => sheet_rows(file)?,
        None => items(
            &m["answers"],
            256,
            &["id", "version", "by"],
            &["answer", "importance", "replace"],
            "invalid_intake",
        )?
        .clone(),
    };
    let (mut recorded, mut skipped, mut important) = (Vec::new(), Vec::new(), Vec::new());
    for row in &rows {
        match answer_row(c, p, row) {
            Ok(None) => {}
            Ok(Some(important_answer)) => {
                recorded.push(row["id"].clone());
                if let Some(said) = important_answer {
                    important.push(json!({"id": row["id"], "answer": said}));
                }
            }
            Err(e) if py::is_error(&e) => {
                skipped.push(
                    json!({"id": py::slice(&py::str(&row["id"]), None, Some(64)), "why": e.code}),
                );
            }
            Err(e) => return Err(e),
        }
    }
    let mut open = 0;
    for q in questions(c, pid(p)?)? {
        if is(py::at(&q, "state")?, "open") {
            open += 1;
        }
    }
    Ok(json!({"recorded": recorded, "skipped": skipped, "important": important, "open": open}))
}

/// One row of `answer`: `None` when nothing changed, else the answer to hand back when it matters.
fn answer_row(c: &mut Store, p: &Value, row: &Value) -> Result<Option<Option<String>>, Error> {
    let id = key(pid(p)?, &row["id"])?;
    let q = c.get("intake_question", &id)?;
    let q = match q {
        Some(q) if py::truthy(&q) && !is(py::at(&q, "state")?, "withdrawn") => q,
        _ => return Err(Error::new("unknown_question", "")),
    };
    let r = obj(row)?;
    let mut changes = Map::new();
    if let Some(importance) = r.get("importance")
        && (!has(&q, "rated") || !py::eq(importance, py::at(&q, "importance")?))
    {
        require(one_of(importance, &LEVELS), "invalid_importance", "")?;
        changes.insert("importance".into(), importance.clone());
    }
    if let Some(said) = r.get("answer") {
        let said = py::strip(prose(said, 4000, "invalid_intake")?).to_string();
        let said = if said.contains('\n') {
            said
        } else {
            py::split(&said).join(" ")
        };
        let state = if UNKNOWN.fullmatch(&said).is_some() {
            "nobody_knows"
        } else {
            "answered"
        };
        require(
            state == "nobody_knows" || NO_ANSWER.fullmatch(&said).is_none(),
            "not_an_answer",
            "",
        )?;
        let same = is(py::at(&q, "state")?, state)
            && py::eq(py::get(&q, "answer", &Value::Null)?, &json!(said));
        if !same {
            changes.insert("state".into(), json!(state));
            changes.insert("answer".into(), json!(said));
            changes.insert("answered".into(), json!(now()));
        }
    }
    if changes.is_empty() {
        return Ok(None);
    }
    let by = py::strip(prose(
        r.get("by").unwrap_or(&Value::Null),
        120,
        "name_required",
    )?)
    .to_string();
    // Two people can disagree. Keep what the first one said until somebody decides between them.
    let mine = |name: &str| -> Result<bool, Error> {
        if r.get("replace") == Some(&Value::Bool(true)) {
            return Ok(true);
        }
        let who = py::at(&q, name)?
            .as_str()
            .ok_or_else(|| Error::raised("AttributeError"))?;
        Ok(casefold(who) == casefold(&by))
    };
    // A question asked again invites a new answer. Somebody else not knowing does not undo the
    // first one.
    let defended = is(py::at(&q, "state")?, "answered")
        || (told(&q)?.is_some() && changes.get("state").is_some_and(|s| is(s, "nobody_knows")));
    require(
        !changes.contains_key("answer") || !defended || mine("by")?,
        "answered_by_someone_else",
        "",
    )?;
    require(
        !changes.contains_key("importance") || !has(&q, "rated") || mine("rated")?,
        "rated_by_someone_else",
        "",
    )?;
    let version = r.get("version").unwrap_or(&Value::Null);
    let ok = matches!(version, Value::Number(n) if n.is_i64() || n.is_u64())
        && py::eq(py::at(&q, "version")?, version);
    require(ok, "question_changed", "")?;
    // Once a person says how much something matters, no session can change it.
    if changes.contains_key("importance") {
        changes.insert("rated".into(), json!(by));
    }
    if changes.contains_key("answer") {
        changes.insert("by".into(), json!(by));
    }
    // Asking again lowers the rating. An answer that mattered still has to reach a new session.
    let importance = py::at(&q, "importance")?;
    let earlier: Vec<&Value> = if has(&q, "rated") {
        vec![importance]
    } else {
        vec![py::get(&q, "weight", importance)?, importance]
    };
    let weight = match changes.get("importance").filter(|v| py::truthy(v)) {
        Some(v) => v.clone(),
        None => {
            let mut best = earlier[0];
            for e in &earlier[1..] {
                if level(e)? < level(best)? {
                    best = e;
                }
            }
            level(best)?;
            best.clone()
        }
    };
    changes.insert("weight".into(), weight);
    if changes.contains_key("answer") && told(&q)?.is_some() {
        let none = json!([]);
        let mut before = py::iterate(py::get(&q, "before", &none)?)?;
        let mut kept = Map::new();
        for k in ["answer", "by", "answered"] {
            kept.insert(k.into(), py::at(&q, k)?.clone());
        }
        before.push(Value::Object(kept));
        let skip = before.len().saturating_sub(20);
        changes.insert(
            "before".into(),
            Value::Array(before.into_iter().skip(skip).collect()),
        );
    }
    let next = py::merge(&q, Value::Object(changes.clone()));
    put(c, "intake_question", &id, &next, py::at(&q, "rev")?)?;
    let important = is(changes.get("state").unwrap_or(&Value::Null), "answered")
        && is(&changes["weight"], "high");
    Ok(Some(important.then(|| {
        changes["answer"].as_str().unwrap_or_default().to_string()
    })))
}

// ---- Keep it true.

/// `propose(c, p, a)`: write the drafts where someone can put them on a branch. The usual review
/// decides what lands.
fn propose(c: &mut Store, p: &Value, a: &Value) -> Result<Value, Error> {
    let record = record_of(c, pid(p)?)?;
    let pins = evidence::pins(p)?;
    let mut places = placed(c, p, &record, &pins)?;
    let mut conflicts: Vec<String> = places
        .iter()
        .filter(|(_, s)| *s == "conflict")
        .map(|(n, _)| n.clone())
        .collect();
    conflicts.sort();
    places.sort_by(|a, b| a.0.cmp(&b.0));
    let files = files_of(&record)?;
    let drafts: Vec<(&String, &Value)> = places
        .iter()
        .filter(|(_, s)| *s == "draft")
        .map(|(n, _)| (n, &files[n]))
        .collect();
    let listed = py::slice(&conflicts.join(", "), None, Some(400));
    let code = if conflicts.is_empty() {
        "nothing_to_propose"
    } else {
        "repository_changed"
    };
    require(!drafts.is_empty(), code, &listed)?;
    let ((), root) = folder(c, py::at(a, "output")?, |root| {
        for (name, row) in &drafts {
            let t = py::at(row, "text")?;
            if py::truthy(t) {
                placed_ok(root, name, &c.read_artifact(text(t)?)?)?;
            }
        }
        Ok(())
    })?;
    let mut remove = Vec::new();
    let mut whys = Map::new();
    for (name, row) in &drafts {
        if !py::truthy(py::at(row, "text")?) {
            remove.push(json!(name));
        }
        whys.insert((*name).clone(), py::at(row, "why")?.clone());
    }
    let state = status(c, p)?["state"].clone();
    Ok(object(vec![
        ("output", shown(&root)),
        ("bases", Value::Object(pins)),
        ("conflicts", json!(conflicts)),
        ("remove", Value::Array(remove)),
        ("files", Value::Object(whys)),
        ("state", state),
        ("approval", json!("required")),
    ]))
}

/// `settle(c, p, a)`: somebody compared both versions of a page and the repository's is right. The
/// draft stays on record. A new wording says nothing about whether the rule behind it still
/// holds, so that takes a second look.
fn settle(c: &mut Store, p: &Value, a: &Value) -> Result<Value, Error> {
    let record = record_of(c, pid(p)?)?;
    let names = py::at(a, "files")?;
    let pins = evidence::pins(p)?;
    let names: Vec<String> = match names {
        Value::Array(list) if !list.is_empty() && list.iter().all(Value::is_string) => list
            .iter()
            .map(|n| n.as_str().unwrap_or_default().to_string())
            .collect(),
        _ => return Err(Error::new("invalid_file", "")),
    };
    let checked = a.get("checked").unwrap_or(&Value::Bool(false));
    require(checked.is_boolean(), "invalid_intake", "")?;
    let places = placed(c, p, &record, &pins)?;
    let wrong: Vec<&String> = names
        .iter()
        .filter(|n| state_of(&places, n) != Some("conflict"))
        .collect();
    require(
        wrong.is_empty(),
        "not_in_conflict",
        &py::slice(
            &wrong
                .iter()
                .map(|s| s.as_str())
                .collect::<Vec<_>>()
                .join(", "),
            None,
            Some(400),
        ),
    )?;
    let heads = heads(p, &names, &pins)?;
    let lost = lost(c, p, &record, &pins, &places)?;
    let doubtful: Vec<&String> = names
        .iter()
        .filter(|n| heads.get(*n).is_some_and(Option::is_some) && lost.iter().any(|(l, _)| l == *n))
        .collect();
    require(
        checked == &Value::Bool(true) || doubtful.is_empty(),
        "source_changed",
        &format!(
            "Something these pages cite has changed. Check that the repository's version is still true, then \
             send checked:true. {}",
            py::slice(
                &doubtful
                    .iter()
                    .map(|s| s.as_str())
                    .collect::<Vec<_>>()
                    .join(", "),
                None,
                Some(300)
            )
        ),
    )?;
    let why = prose(py::at(a, "why")?, 1000, "invalid_intake")?;
    let done = json!({"why": why, "at": now()});
    let mut files = Map::new();
    for (name, row) in files_of(&record)? {
        let row = if names.contains(name) {
            with(row, vec![("settled", done.clone())])
        } else {
            row.clone()
        };
        files.insert(name.clone(), row);
    }
    put(
        c,
        "intake",
        text(pid(p)?)?,
        &with(&record, vec![("files", Value::Object(files))]),
        py::at(&record, "rev")?,
    )?;
    status(c, p)
}

/// `note(c, p, a)`.
fn note(c: &mut Store, p: &Value, a: &Value) -> Result<Value, Error> {
    let t = c.need("ticket", &safe(py::at(a, "ticket")?)?)?;
    require(py::eq(py::at(&t, "project")?, pid(p)?), "scope", "")?;
    let result = py::at(a, "result")?;
    require(
        one_of(py::at(&t, "state")?, &FINISHED) && one_of(result, &["nothing", "updated"]),
        "invalid_intake",
        "",
    )?;
    let id = key(pid(p)?, py::at(&t, "id")?)?;
    let prior = c.get("intake_note", &id)?.unwrap_or(json!({}));
    let zero = json!(0);
    let why = prose(py::at(a, "why")?, 1000, "invalid_intake")?;
    let data =
        json!({"project": pid(p)?, "ticket": py::at(&t, "id")?, "result": result, "why": why});
    put(c, "intake_note", &id, &data, py::get(&prior, "rev", &zero)?)
}

// ---- Requests.

/// `FIELDS[op]`: required and optional arguments.
fn fields(op: &str) -> (&'static [&'static str], &'static [&'static str]) {
    match op {
        "intake.tasks" => (&["project", "session"], &["tasks", "drop", "expected"]),
        "intake.begin" => (&["project", "session", "output"], &[]),
        "intake.attempt" => (
            &["round", "expected", "task", "summary", "guesses"],
            &["patch"],
        ),
        "intake.compare" => (&["round", "output"], &[]),
        "intake.grade" => (&["round", "expected", "session", "results"], &[]),
        "intake.repair" => (&["round", "output"], &[]),
        "intake.finish" => (
            &["round", "expected"],
            &[
                "files",
                "questions",
                "ready",
                "abandoned",
                "read",
                "not_read",
            ],
        ),
        "intake.past" => (&["project"], &[]),
        "intake.status" => (&["project"], &[]),
        "intake.sheet" => (&["project"], &["output"]),
        "intake.answer" => (&["project"], &["answers", "file"]),
        "intake.propose" => (&["project", "output"], &[]),
        "intake.settle" => (&["project", "files", "why"], &["checked"]),
        "intake.note" => (&["project", "ticket", "result", "why"], &[]),
        _ => (&[], &[]),
    }
}

/// `ROWS[name]` for a nested row.
fn inner_fields(name: &str, x: &Value) -> Vec<&'static str> {
    match name {
        "results" => vec!["task", "result", "wrong", "note"],
        "files" => vec!["repo", "path", "text", "why", "sources"],
        "questions" => vec![
            "id",
            "ask",
            "matters",
            "importance",
            "guess",
            "looked",
            "reopen",
            "withdraw",
            "sources",
            "kind",
        ],
        "not_read" => vec!["place", "why"],
        "wrong" => vec!["guess", "truth"],
        _ => {
            let kind = match x {
                Value::Object(m) => py::str(m.get("kind").unwrap_or(&Value::Null)),
                _ => String::new(),
            };
            source_kind(&kind).map_or(vec!["kind"], <[&str]>::to_vec)
        }
    }
}

/// `keep(row, fields, where)` in `_reported`.
fn keep(row: &Value, fields: &[&str], place: &str, extra: &mut BTreeSet<String>) -> Value {
    let Value::Object(m) = row else {
        return row.clone();
    };
    let mut out = Map::new();
    for (k, v) in m {
        if fields.contains(&k.as_str()) {
            out.insert(k.clone(), v.clone());
        } else {
            extra.insert(format!("{place}{k}"));
        }
    }
    for name in [
        "results",
        "files",
        "questions",
        "not_read",
        "wrong",
        "sources",
    ] {
        if let Some(Value::Array(list)) = out.get(name) {
            let kept = list
                .iter()
                .map(|x| keep(x, &inner_fields(name, x), &format!("{place}{name}."), extra))
                .collect();
            out.insert(name.into(), Value::Array(kept));
        }
    }
    Value::Object(out)
}

/// `_reported(op, a)`: take the session's own file as it is. It can never choose the round, the
/// step or who it was.
fn reported(op: &str, a: &Value) -> Result<(Value, Vec<String>), Error> {
    require(
        matches!(op, "intake.attempt" | "intake.grade" | "intake.finish"),
        "invalid_intake",
        "",
    )?;
    let invalid = || Error::new("invalid_report", "The report is not valid JSON.");
    let data = match load(py::at(a, "report")?, REPORT, "invalid_report") {
        Ok(data) => data,
        Err(e) if py::raised(&e, "ValueError") => return Err(invalid()),
        Err(e) => return Err(e),
    };
    let data = match py::json::loads(&data) {
        Ok(v) => v,
        Err(py::json::Loads::Invalid(_)) => return Err(invalid()),
        Err(py::json::Loads::Unrepresentable) => {
            return Err(Error::new(FALLBACK, "a report Rust cannot hold exactly"));
        }
    };
    let data = if op == "intake.grade" {
        json!({"results": data})
    } else {
        data
    };
    let args = obj(a)?;
    let ok = match &data {
        Value::Object(m) => !m.keys().any(|k| {
            matches!(
                k.as_str(),
                "round" | "expected" | "session" | "abandoned" | "report"
            ) || args.contains_key(k)
        }),
        _ => false,
    };
    require(ok, "invalid_report", "")?;
    let (required, optional) = fields(op);
    let all: Vec<&str> = required.iter().chain(optional).copied().collect();
    let mut extra = BTreeSet::new();
    let Value::Object(mut merged) = keep(&data, &all, "", &mut extra) else {
        return Err(Error::raised("TypeError"));
    };
    for (k, v) in args {
        if k != "report" {
            merged.insert(k.clone(), v.clone());
        }
    }
    Ok((Value::Object(merged), extra.into_iter().take(20).collect()))
}

/// `handle(c, op, a)`.
pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    require(c.role == "owner", "denied", "")?;
    let (a, ignored) = if has(a, "report") {
        reported(op, a)?
    } else {
        (a.clone(), Vec::new())
    };
    let (required, optional) = fields(op);
    let m = obj(&a)?;
    let ok = required.iter().all(|k| m.contains_key(*k))
        && m.keys()
            .all(|k| required.contains(&k.as_str()) || optional.contains(&k.as_str()));
    let mut wanted: Vec<&str> = required.to_vec();
    wanted.sort();
    let mut may: Vec<&str> = optional.to_vec();
    may.sort();
    let message = format!(
        "Needs {}{}.",
        wanted.join(", "),
        if may.is_empty() {
            String::new()
        } else {
            format!(". May have {}", may.join(", "))
        }
    );
    require(ok, "invalid_intake", &message)?;
    if required.contains(&"round") {
        let result = match op {
            "intake.attempt" => attempt(c, &a)?,
            "intake.compare" => compare(c, &a)?,
            "intake.grade" => grade(c, &a)?,
            "intake.repair" => repair(c, &a)?,
            _ => finish(c, &a)?,
        };
        return Ok(if ignored.is_empty() {
            result
        } else {
            py::merge(&result, json!({"ignored": ignored}))
        });
    }
    let p = c.need("project", &safe(py::at(&a, "project")?)?)?;
    match op {
        "intake.status" => status(c, &p),
        "intake.past" => super::intake_past::view(c, &p, &[]),
        "intake.tasks" => choose_tasks(c, &p, &a),
        "intake.begin" => begin(c, &p, &a),
        "intake.sheet" => sheet(c, &p, &a),
        "intake.answer" => answer(c, &p, &a),
        "intake.propose" => propose(c, &p, &a),
        "intake.settle" => settle(c, &p, &a),
        _ => note(c, &p, &a),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit;

    fn unhex(s: &str) -> Vec<u8> {
        (0..s.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap())
            .collect()
    }

    fn strings(v: &Value) -> Vec<String> {
        v.as_array()
            .unwrap()
            .iter()
            .map(|s| s.as_str().unwrap().to_string())
            .collect()
    }

    fn call(name: &str, a: &[Value], scratch: &Path) -> Result<Value, Error> {
        let list = |v: &Value| v.as_array().unwrap().clone();
        let names = |v: &Value| -> Vec<String> {
            list(v)
                .iter()
                .map(|n| n.as_str().unwrap().to_string())
                .collect()
        };
        let size = |v: &Value| v.as_u64().unwrap() as usize;
        Ok(match name {
            "unknown" => json!(UNKNOWN.fullmatch(text(&a[0])?).is_some()),
            "no_answer" => json!(NO_ANSWER.fullmatch(text(&a[0])?).is_some()),
            "plain" => json!(plain(&a[0], size(&a[1]), text(&a[2])?)?),
            "prose" => json!(prose(&a[0], size(&a[1]), text(&a[2])?)?),
            "cell" => json!(cell(text(&a[0])?)),
            "csv_write" => {
                let mut out = String::new();
                for row in list(&a[0]) {
                    write_row(&mut out, &strings(&row));
                }
                json!(out)
            }
            "sheet_rows" => {
                let path = scratch.join("sheet.csv");
                fs::write(&path, unhex(text(&a[0])?)).unwrap();
                Value::Array(sheet_rows(&json!(path.to_str().unwrap()))?)
            }
            "items" => {
                let required = strings(&a[2]);
                let optional = strings(&a[3]);
                let required: Vec<&str> = required.iter().map(String::as_str).collect();
                let optional: Vec<&str> = optional.iter().map(String::as_str).collect();
                Value::Array(items(&a[0], size(&a[1]), &required, &optional, text(&a[4])?)?.clone())
            }
            "page" => json!(page(&a[0], &a[1])?),
            "told" => json!(told(&a[0])?),
            "public_question" => public_question(&a[0])?,
            "words.packet" => json!(words::packet(
                &a[0],
                &list(&a[1]),
                &strings(&a[2]),
                a[3].as_bool().unwrap()
            )?),
            "words.judge" => json!(words::judge(&list(&a[0]))?),
            "words.fix" => json!(words::fix(&a[0], &list(&a[1]), &strings(&a[2]), a.get(3))?),
            "words.step" => json!(words::step(text(&a[0])?)),
            "words.const" => json!(match text(&a[0])? {
                "TRY" => words::TRY,
                "REPAIR" => words::REPAIR,
                "GRADE" => words::GRADE,
                "LIMITS" => words::LIMITS,
                "CREDENTIAL" => words::CREDENTIAL,
                _ => words::WORKER,
            }),
            "summary" => summary(&a[0])?,
            "streak" => json!(streak(&list(&a[0]), &names(&a[1]))?),
            "verdict" => {
                let v = verdict(&list(&a[0]), &list(&a[1]), &names(&a[2]))?;
                json!([v.streak, v.blocking, v.unheard, v.last, v.done])
            }
            "oid" => json!(oid(&unhex(text(&a[0])?), &a[1])?),
            other => panic!("no Rust call for {other}"),
        })
    }

    /// Text rules, the spreadsheet and the words, against `vectors/gen_intake.py`.
    #[test]
    fn helpers_match_python() {
        let scratch = std::env::temp_dir().join(format!("mw-intake-{}", std::process::id()));
        fs::create_dir_all(&scratch).unwrap();
        for case in testkit::vectors("intake") {
            let args = case["args"].as_array().unwrap();
            let got = call(case["fn"].as_str().unwrap(), args, &scratch);
            testkit::check(&case, got);
        }
        let _ = fs::remove_dir_all(&scratch);
    }

    #[test]
    fn patterns_compile() {
        for re in [&*UNKNOWN, &*NO_ANSWER, &*KEY, &*CREDENTIAL, &*LINK, &*LOG] {
            let _ = re.is_match("x");
        }
    }

    #[test]
    fn version_marks() {
        assert_eq!(version_mark("3h"), Some((3, 'h')));
        assert_eq!(version_mark("h"), None);
        assert_eq!(version_mark("1234567890m"), None);
        assert_eq!(version_mark("12x"), None);
    }

    #[test]
    fn csv_reader_reads_quotes_and_blank_lines() {
        let rows = read_rows("a,\"b,c\"\r\n\r\n\"d\"\"e\",f\n\"g\nh\",i", ',').unwrap();
        assert_eq!(
            rows,
            vec![
                vec!["a".to_string(), "b,c".into()],
                vec![],
                vec!["d\"e".into(), "f".into()],
                vec!["g\nh".into(), "i".into()],
            ]
        );
    }
}
