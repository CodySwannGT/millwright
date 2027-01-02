//! `engine/guardrail_answers.py`: what covers each need on a project, who says so and whether
//! anyone has seen it work. Helper-only: `guardrails` calls `view`, `assess` and `choose`.
//!
//! An agent examines the project and records an answer. The controller checks the cited evidence
//! again on every read and adds what it enforces itself. It never infers an answer from a tool
//! name, and no answer changes policy or readiness.

use super::guardrail_corrections as corrections;
use super::guardrail_outcome as outcome;
use super::guardrail_questions::{self as questions, AREAS};
use super::{
    assurance, delivery_cases, delivery_checks, host_settings, quality, quality_inventory,
};
use crate::py;
use crate::pylib::printable::isprintable;
use crate::pylib::re::Regex;
use crate::pylib::text;
use mw_core::{canonical, digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, now, require};
use serde_json::{Map, Value, json};
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::sync::LazyLock;

pub const KIND: &str = "guardrail_answer";
pub(crate) const STATES: [&str; 5] = ["covered", "partial", "missing", "unknown", "not_needed"];
const IMPORTANCE: [&str; 3] = ["high", "medium", "low"];
/// Seen by the factory, seen and reported by someone, written in the source, or only said.
const GRADES: [&str; 4] = ["verified", "observed", "declared", "stated"];
const STEPS: [&str; 8] = [
    "refresh", "recheck", "approve", "choose", "offer", "ask", "look", "wait",
];
const PEOPLE: [&str; 3] = ["human", "agent", "unknown"];
const CLOSED: [&str; 3] = ["cancelled", "rejected", "superseded"];
pub(crate) const YEAR: i64 = 400 * 86400;
const FILE: u64 = 1 << 20;
const CUSTOM: usize = 64;
pub const ITEMS: usize = 8;

static QUESTION: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[a-z]+\.[a-z][a-z0-9-]{0,47}"));
static REF: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\s@?#]"));

/// `OWNERS.get(step, "agent")`.
fn owner(step: &str) -> &'static str {
    match step {
        "approve" | "choose" | "ask" => "human",
        "wait" => "none",
        _ => "agent",
    }
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn is(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

fn one_of(v: &Value, options: &[&str]) -> bool {
    options.iter().any(|o| is(v, o))
}

pub(crate) fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

/// `UNREADABLE`: `(Error, OSError, ValueError, subprocess.TimeoutExpired)`, never a fallback.
pub fn unreadable(e: &Error) -> bool {
    py::is_error(e)
        || ["OSError", "ValueError", "TimeoutExpired"]
            .iter()
            .any(|c| py::raised(e, c))
}

/// `core.safe(s)` for a value of any type.
fn safe(v: &Value) -> Result<&str, Error> {
    match v {
        Value::String(s) => {
            mw_store::safe(s)?;
            Ok(s)
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

/// `_text(value, limit, code)`.
pub(crate) fn text_value<'a>(value: &'a Value, limit: usize, code: &str) -> Result<&'a str, Error> {
    text_named(value, limit, code, "A text here")
}

/// `_text(value, limit, code, name)`.
pub(crate) fn text_named<'a>(
    value: &'a Value,
    limit: usize,
    code: &str,
    name: &str,
) -> Result<&'a str, Error> {
    let ok = match value {
        Value::String(s) => {
            text::strip(s) == s
                && !s.is_empty()
                && py::len(s) <= limit
                && isprintable(s)
                && !delivery_checks::SECRET.is_match(s.as_bytes())
        }
        _ => false,
    };
    require(
        ok,
        code,
        &format!("{name} takes 1 to {limit} characters on one line, without a credential."),
    )?;
    Ok(value.as_str().unwrap_or_default())
}

/// `key(project, question)`.
pub fn key(project: &Value, question: &Value) -> Result<String, Error> {
    hash(&json!([project, question]))
}

/// `delivery.git(repo, *args, binary=True, data=data)`: Git's stdout bytes.
fn delivery_git(repo: &Value, args: &[String], data: Option<&[u8]>) -> Result<Vec<u8>, Error> {
    let repo = repo.as_str().ok_or_else(|| Error::raised("TypeError"))?;
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    super::delivery::git_bytes(repo, &args, data)
}

/// `_pins(p)`: each mirror's branch head, skipping one that cannot be read.
pub fn pins(p: &Value) -> Result<Map<String, Value>, Error> {
    let mut pins = Map::new();
    let Value::Object(mirrors) = py::at(p, "mirrors")? else {
        return Err(Error::raised("AttributeError"));
    };
    for (name, root) in mirrors {
        let branch = py::at(p, "branch")?;
        let Value::String(branch) = branch else {
            return Err(Error::raised("TypeError"));
        };
        let args = [
            "rev-parse".to_string(),
            "--verify".to_string(),
            format!("refs/heads/{branch}"),
        ];
        let head = delivery_git(root, &args, None)
            .and_then(|out| Ok(text::strip(py::decode(&out)?).to_string()));
        match head {
            Ok(head) => {
                pins.insert(name.clone(), json!(head));
            }
            Err(e) if unreadable(&e) => continue,
            Err(e) => return Err(e),
        }
    }
    Ok(pins)
}

pub type Cited = (String, String);
pub type Rows = Vec<(Vec<u8>, String)>;

/// `_lines(p, pins, cited)`: read only the cited blobs at the pinned commit. A link or private file
/// is never evidence. A damaged file makes its own citations unavailable and leaves the rest of the
/// report readable.
pub fn lines(
    p: &Value,
    pins: &Map<String, Value>,
    cited: &BTreeSet<Cited>,
) -> Result<(HashMap<Cited, Rows>, HashSet<Cited>), Error> {
    let mut found = HashMap::new();
    let mut missing = HashSet::new();
    let repos: BTreeSet<&String> = cited.iter().map(|(r, _)| r).collect();
    for repo in repos {
        let paths: Vec<String> = cited
            .iter()
            .filter(|(r, _)| r == repo)
            .map(|(_, p)| p.clone())
            .collect();
        if !pins.contains_key(repo) {
            missing.extend(paths.iter().map(|path| (repo.clone(), path.clone())));
            continue;
        }
        match blobs(p, pins, repo, &paths) {
            Ok(rows) => found.extend(rows),
            Err(e) if unreadable(&e) => {
                for path in &paths {
                    match blobs(p, pins, repo, std::slice::from_ref(path)) {
                        Ok(rows) => found.extend(rows),
                        Err(e) if unreadable(&e) => {
                            missing.insert((repo.clone(), path.clone()));
                        }
                        Err(e) => return Err(e),
                    }
                }
            }
            Err(e) => return Err(e),
        }
    }
    Ok((found, missing))
}

/// `_blobs(p, pins, repo, paths)`.
fn blobs(
    p: &Value,
    pins: &Map<String, Value>,
    repo: &str,
    paths: &[String],
) -> Result<Vec<(Cited, Rows)>, Error> {
    let mirror = py::value::getitem(py::at(p, "mirrors")?, repo)?;
    let pin = pins
        .get(repo)
        .and_then(Value::as_str)
        .ok_or_else(|| Error::raised("TypeError"))?;
    let mut args = vec![
        "ls-tree".to_string(),
        "-zl".to_string(),
        pin.to_string(),
        "--".to_string(),
    ];
    args.extend(paths.iter().cloned());
    let rows = delivery_git(mirror, &args, None)?;
    let mut blobs: Vec<(String, Vec<u8>, u64)> = Vec::new();
    let mut parts: Vec<&[u8]> = rows.split(|b| *b == 0).collect();
    parts.pop();
    for row in parts {
        let tab = row
            .iter()
            .position(|b| *b == b'\t')
            .ok_or_else(|| Error::raised("ValueError"))?;
        let (meta, path) = (&row[..tab], &row[tab + 1..]);
        let fields: Vec<&[u8]> = meta
            .split(|b| b.is_ascii_whitespace())
            .filter(|f| !f.is_empty())
            .collect();
        let [mode, kind, oid, size] = fields[..] else {
            return Err(Error::raised("ValueError"));
        };
        let size: u64 = std::str::from_utf8(size)
            .ok()
            .and_then(|s| s.parse().ok())
            .ok_or_else(|| Error::raised("ValueError"))?;
        if (mode == b"100644" || mode == b"100755") && kind == b"blob" && size <= FILE {
            blobs.push((py::decode(path)?.to_string(), oid.to_vec(), size));
        }
    }
    let data = if blobs.is_empty() {
        Vec::new()
    } else {
        let input: Vec<u8> = blobs
            .iter()
            .flat_map(|(_, oid, _)| oid.iter().copied().chain(*b"\n"))
            .collect();
        delivery_git(
            mirror,
            &["cat-file".to_string(), "--batch".to_string()],
            Some(&input),
        )?
    };
    let mut found = Vec::new();
    let mut start = 0usize;
    for (path, oid, size) in blobs {
        start += oid.len() + b" blob ".len() + size.to_string().len() + 1;
        let end = (start + size as usize).min(data.len());
        let body = &data[start.min(data.len())..end];
        if !body.contains(&0) {
            found.push(((repo.to_string(), path), rows_of(body)));
        }
        start += size as usize + 1;
    }
    Ok(found)
}

const ASCII_SPACE: &[u8] = b" \t\n\r\x0b\x0c";

fn bytes_strip(b: &[u8]) -> &[u8] {
    let start = b
        .iter()
        .position(|c| !ASCII_SPACE.contains(c))
        .unwrap_or(b.len());
    let end = b
        .iter()
        .rposition(|c| !ASCII_SPACE.contains(c))
        .map_or(start, |i| i + 1);
    &b[start..end.max(start)]
}

/// `bytes.splitlines()`: `\n`, `\r` and `\r\n` only.
fn bytes_lines(b: &[u8]) -> Vec<&[u8]> {
    let mut out = Vec::new();
    let mut start = 0;
    let mut i = 0;
    while i < b.len() {
        match b[i] {
            b'\n' => {
                out.push(&b[start..i]);
                start = i + 1;
            }
            b'\r' => {
                out.push(&b[start..i]);
                if b.get(i + 1) == Some(&b'\n') {
                    i += 1;
                }
                start = i + 1;
            }
            _ => {}
        }
        i += 1;
    }
    if start < b.len() {
        out.push(&b[start..]);
    }
    out
}

fn word_byte(b: &u8) -> bool {
    b.is_ascii_alphanumeric() || *b == b'_'
}

/// `re.fullmatch(rb"\[[^\[\]]+\]|\[\[[^\[\]]+\]\]", line)`: a TOML or INI table heading.
fn heading(line: &[u8]) -> bool {
    let plain = |inner: &[u8]| !inner.is_empty() && !inner.iter().any(|b| *b == b'[' || *b == b']');
    let n = line.len();
    (n >= 3 && line[0] == b'[' && line[n - 1] == b']' && plain(&line[1..n - 1]))
        || (n >= 5 && line.starts_with(b"[[") && line.ends_with(b"]]") && plain(&line[2..n - 2]))
}

/// `_rows(body)`: pair each line with a digest of the line and the less-indented lines that
/// enclose it. The same command in another job is a different line. Moving or reindenting a block
/// is not.
fn rows_of(body: &[u8]) -> Rows {
    let mut rows = Vec::new();
    let mut above: Vec<(i64, String)> = Vec::new();
    for raw in bytes_lines(body) {
        let line = bytes_strip(raw);
        if line.is_empty() {
            rows.push((Vec::new(), String::new()));
            continue;
        }
        // `raw.expandtabs()`: columns restart at each line, tabs reach the next multiple of 8.
        let mut indent = 0i64;
        for b in raw {
            match b {
                b'\t' => indent += 8 - indent % 8,
                b' ' | b'\n' | b'\r' | b'\x0b' | b'\x0c' => indent += 1,
                _ => break,
            }
        }
        let table = indent == 0 && heading(line);
        let level = if table { -1 } else { indent };
        while above.last().is_some_and(|a| a.0 >= level) {
            above.pop();
        }
        let mut input = above
            .last()
            .map(|a| a.1.clone())
            .unwrap_or_default()
            .into_bytes();
        input.push(b'\n');
        input.extend_from_slice(line);
        let mark = sha256_hex(&input);
        rows.push((line.to_vec(), mark.clone()));
        if line.iter().any(word_byte) && !line.starts_with(b"#") && !line.starts_with(b"//") {
            // A TOML or INI heading encloses the lines after it without indenting them.
            above.push((level, mark));
        }
    }
    rows
}

/// `_registered(p)`: registered local and remote checks and configured quality rules.
fn registered(p: &Value) -> Result<Vec<Value>, Error> {
    let policy = py::at(p, "policy")?;
    let mut out: Vec<Value> = assurance::local_checks(policy)?
        .keys()
        .map(|k| json!(k))
        .collect();
    let mut add = |v: Value| -> Result<(), Error> {
        py::hashable(&v)?;
        if !out.iter().any(|x| py::eq(x, &v)) {
            out.push(v);
        }
        Ok(())
    };
    let empty = json!([]);
    for row in py::iterate(py::get(policy, "remote_checks", &empty)?)? {
        if let Value::Object(m) = &row
            && let Some(id) = m.get("id")
        {
            add(id.clone())?;
        }
    }
    let none = json!({});
    for rule in quality::owners(py::get(policy, "quality", &none)?)?.keys() {
        add(json!(rule))?;
    }
    Ok(out)
}

/// `except (Error, KeyError, TypeError, ValueError)`.
fn caught_lookup(e: &Error) -> bool {
    py::is_error(e)
        || ["KeyError", "TypeError", "ValueError"]
            .iter()
            .any(|c| py::raised(e, c))
}

fn set_of(items: &[Value]) -> Result<Vec<Value>, Error> {
    let mut out: Vec<Value> = Vec::new();
    for x in items {
        py::hashable(x)?;
        if !out.iter().any(|y| py::eq(x, y)) {
            out.push(x.clone());
        }
    }
    Ok(out)
}

fn member(set: &[Value], x: &Value) -> bool {
    set.iter().any(|y| py::eq(x, y))
}

/// `_survivors(c, p, names)`: which of these checks missed a planted fault that no later
/// measurement has caught, on any revision. A later commit ends the credit for a pass. It does not
/// repair a check that missed. Each case answers for itself, so one case passing cannot excuse
/// another. Renaming a check or taking it out of the policy does not repair it either.
pub fn survivors(c: &Store, p: &Value, names: &BTreeSet<String>) -> Result<Vec<String>, Error> {
    let specs = assurance::local_checks(py::at(p, "policy")?)?;
    let project = py::sql_param(py::at(p, "id")?)?;
    const KEPT: &str =
        "FROM records WHERE kind='check_baseline' AND json_extract(data,'$.project')=?";
    let recent: Vec<String> = if names.is_empty() {
        Vec::new()
    } else {
        ids(
            c,
            &format!(
                "SELECT id {KEPT} AND (instr(data,'\"survived\"') OR instr(data,'\"detected\"')) \
                 ORDER BY rowid DESC LIMIT 24"
            ),
            std::slice::from_ref(&project),
        )?
    };
    let mut loaded: HashMap<String, Value> = HashMap::new();
    let mut results: BTreeMap<String, Vec<(Value, Value)>> =
        names.iter().map(|n| (n.clone(), Vec::new())).collect();
    let empty = json!({});
    let none = json!([]);
    let mut required: BTreeMap<String, Vec<Value>> = BTreeMap::new();
    for name in names {
        let spec = specs.get(name).unwrap_or(&empty);
        let cases = py::iterate(py::get(spec, "cases", &none)?)?;
        required.insert(name.clone(), set_of(&cases)?);
    }
    let mut open_: BTreeSet<String> = BTreeSet::new();
    for name in names {
        let known = results.get_mut(name).expect("name");
        if !measured(c, &recent, name, &required[name], known, &mut loaded)? {
            open_.insert(name.clone());
        }
    }
    // Recent runs may not have measured a check, so its last results can be further back. Only a
    // miss matters there.
    let mut owed: BTreeSet<String> = BTreeSet::new();
    if !open_.is_empty() {
        let sql = format!("SELECT data {KEPT} AND instr(data,'\"survived\"')");
        let mut stmt = c.db().prepare(&sql).map_err(py::sql_error)?;
        let mut rows = stmt
            .query(rusqlite::params![project.clone()])
            .map_err(py::sql_error)?;
        while let Some(row) = rows.next().map_err(py::sql_error)? {
            let data: String = row.get(0).map_err(py::sql_error)?;
            for name in &open_ {
                if !owed.contains(name)
                    && data.contains(&py::dumps(&json!(name), &py::Dumps::default()))
                {
                    owed.insert(name.clone());
                }
            }
            if owed == open_ {
                break;
            }
        }
    }
    for name in &owed {
        let quoted = py::dumps(&json!(name), &py::Dumps::default());
        let older = ids(
            c,
            &format!("SELECT id {KEPT} AND instr(data,?) ORDER BY rowid DESC LIMIT 200"),
            &[project.clone(), rusqlite::types::Value::Text(quoted)],
        )?;
        let older: Vec<String> = older.into_iter().filter(|i| !recent.contains(i)).collect();
        let known = results.get_mut(name).expect("name");
        measured(c, &older, name, &required[name], known, &mut loaded)?;
    }
    // A renamed or removed case has yet to prove anything. Until it does, the earlier miss stands.
    let mut missed = Vec::new();
    for (name, known) in &results {
        let req = &required[name];
        let lookup = |case: &Value| known.iter().find(|(k, _)| py::eq(k, case)).map(|(_, v)| v);
        let survived = if !req.is_empty() && req.iter().all(|r| lookup(r).is_some()) {
            req.iter()
                .any(|r| lookup(r).is_some_and(|v| is(v, "survived")))
        } else {
            known.iter().any(|(_, v)| is(v, "survived"))
        };
        if survived {
            missed.push(name.clone());
        }
    }
    Ok(missed)
}

/// The `id` column of a query on `records`.
fn ids(c: &Store, sql: &str, params: &[rusqlite::types::Value]) -> Result<Vec<String>, Error> {
    let mut stmt = c.db().prepare(sql).map_err(py::sql_error)?;
    let rows = stmt
        .query_map(rusqlite::params_from_iter(params.iter()), |r| {
            r.get::<_, String>(0)
        })
        .map_err(py::sql_error)?;
    rows.collect::<Result<_, _>>().map_err(py::sql_error)
}

/// `_measured(c, baselines, name, required, known, loaded)`: collect each case's latest result,
/// newest first. Say when nothing older could still matter.
fn measured(
    c: &Store,
    baselines: &[String],
    name: &str,
    required: &[Value],
    known: &mut Vec<(Value, Value)>,
    loaded: &mut HashMap<String, Value>,
) -> Result<bool, Error> {
    let empty = json!([]);
    for id in baselines {
        if !loaded.contains_key(id) {
            let baseline = c.need("check_baseline", id)?;
            loaded.insert(id.clone(), baseline);
        }
        let baseline = &loaded[id];
        let test = delivery_cases::single(baseline, &json!(name))?;
        if !py::truthy(&test) || py::truthy(py::get(&test, "cached", &Value::Null)?) {
            continue;
        }
        let attempt = (|| -> Result<(Vec<Value>, Vec<Value>), Error> {
            let measured = set_of(&py::iterate(py::get(&test, "expected", &empty)?)?)?;
            let mut cases = required.to_vec();
            for m in &measured {
                if !member(&cases, m) {
                    cases.push(m.clone());
                }
            }
            let mut failed = false;
            cases.sort_by(|a, b| {
                py::cmp(a, b).unwrap_or_else(|| {
                    failed = true;
                    std::cmp::Ordering::Equal
                })
            });
            if failed {
                return Err(Error::raised("TypeError"));
            }
            let seen = delivery_cases::observe(baseline, &json!({"check": name, "cases": cases}))?;
            Ok((measured, seen))
        })();
        let (measured, seen) = match attempt {
            Ok(v) => v,
            Err(e) if caught_lookup(&e) => continue,
            Err(e) => return Err(e),
        };
        for item in &seen {
            let mutation = py::at(item, "mutation")?;
            if one_of(mutation, &["survived", "detected"]) {
                let case = py::at(item, "case")?.clone();
                py::hashable(&case)?;
                if !known.iter().any(|(k, _)| py::eq(k, &case)) {
                    known.push((case, mutation.clone()));
                }
            }
        }
        if !required.is_empty()
            && required
                .iter()
                .all(|r| known.iter().any(|(k, _)| py::eq(k, r)))
        {
            return Ok(true);
        }
        if !measured.is_empty() {
            let mut all = true;
            for i in &seen {
                let case = py::at(i, "case")?;
                py::hashable(case)?;
                if member(&measured, case) && !is(py::at(i, "mutation")?, "detected") {
                    all = false;
                    break;
                }
            }
            if all {
                // Every case caught its fault here, so nothing older is still owed.
                return Ok(true);
            }
        }
    }
    Ok(false)
}

/// `_private(path)`.
pub fn private(path: &str) -> bool {
    delivery_checks::PRIVATE.is_match(path) || quality_inventory::PRIVATE.is_match(path)
}

/// `_citable(p, item)`: refuse a place that can never be evidence, before anything is read from it.
pub fn citable(p: &Value, item: &Value) -> Result<(), Error> {
    let path = text_value(
        item.get("path").unwrap_or(&Value::Null),
        400,
        "invalid_evidence",
    )?;
    let repo = item.get("repo").unwrap_or(&Value::Null);
    let line = item.get("line").unwrap_or(&Value::Null);
    let ok = repo.is_string()
        && py::within(py::at(p, "mirrors")?, repo)?
        && is_int(line)
        && py::lt(&json!(0), line)?
        && !path.starts_with('/')
        && !path
            .split('/')
            .any(|part| matches!(part, "" | "." | ".." | ".git"));
    require(ok, "invalid_evidence", "")?;
    let repo = repo.as_str().unwrap_or_default();
    let empty = json!({});
    let omitted = py::get(py::at(p, "policy")?, "omit_private", &empty)?;
    require(
        !private(path) && !py::within(omitted, &json!(format!("{repo}/{path}")))?,
        "private_file",
        "",
    )
}

const SOURCE_FIELDS: [&str; 5] = ["kind", "line", "path", "repo", "revision"];
const CHECK_FIELDS: [&str; 2] = ["id", "kind"];
const RUN_FIELDS: [&str; 5] = ["at", "caught", "kind", "ref", "until"];
const STATEMENT_FIELDS: [&str; 5] = ["at", "from", "kind", "note", "until"];
const HOST_FIELDS: [&str; 4] = ["kind", "repo", "setting", "value"];

fn fields_of(kind: &str) -> Option<&'static [&'static str]> {
    Some(match kind {
        "source" => &SOURCE_FIELDS,
        "check" => &CHECK_FIELDS,
        "run" => &RUN_FIELDS,
        "statement" => &STATEMENT_FIELDS,
        "host" => &HOST_FIELDS,
        _ => return None,
    })
}

/// `_runs(value)`: when something cited here runs, and whether it stops the work. What nobody
/// could tell is left out.
fn runs(value: &Value) -> Result<(), Error> {
    let moments: Vec<&str> = questions::MOMENTS.iter().map(|(m, _)| *m).collect();
    let ok = match value {
        Value::Object(m) => {
            let when = m.get("when");
            m.contains_key("when")
                && m.keys()
                    .all(|k| ["when", "stops", "skippable", "every_days"].contains(&k.as_str()))
                && match when {
                    Some(Value::Array(when)) => {
                        !when.is_empty()
                            && when.iter().all(Value::is_string)
                            && when.iter().enumerate().all(|(i, w)| !when[..i].contains(w))
                            && when
                                .iter()
                                .all(|w| moments.contains(&w.as_str().unwrap_or_default()))
                    }
                    _ => false,
                }
                && ["stops", "skippable"]
                    .iter()
                    .all(|k| m.get(*k).is_none_or(Value::is_boolean))
        }
        _ => false,
    };
    require(
        ok,
        "invalid_runs",
        &format!(
            "runs has when, a list from {}, and may have stops and skippable.",
            moments.join(", ")
        ),
    )?;
    let ok = match value.get("every_days") {
        None => true,
        Some(days) => {
            value["when"]
                .as_array()
                .is_some_and(|w| w.iter().any(|x| x == "schedule"))
                && is_int(days)
                && py::lt(&json!(0), days)?
                && py::le(days, &json!(YEAR / 86400))?
        }
    };
    require(
        ok,
        "invalid_runs",
        "every_days goes with schedule, 1 to 400.",
    )
}

/// `_evidence(c, p, pins, items)`: validate new evidence. Keep a digest of a cited line, never its
/// text.
pub fn evidence(
    c: &Store,
    p: &Value,
    pins: &Map<String, Value>,
    items: &Value,
) -> Result<Vec<Value>, Error> {
    let most = format!("Give at most {ITEMS} items.");
    let Value::Array(items) = items else {
        return Err(Error::new("invalid_evidence", most));
    };
    require(items.len() <= ITEMS, "invalid_evidence", &most)?;
    for item in items {
        let known = match item {
            Value::Object(m) => match m.get("kind") {
                Some(Value::String(kind)) => fields_of(kind),
                _ => None,
            },
            _ => None,
        };
        let Some(fields) = known else {
            return Err(Error::new(
                "invalid_evidence",
                "kind is one of source, check, run, statement, host.",
            ));
        };
        let kind = item["kind"].as_str().unwrap_or_default();
        let m = item.as_object().into_iter().flatten();
        let given: Vec<&String> = m.map(|(k, _)| k).filter(|k| *k != "runs").collect();
        let shape =
            given.len() == fields.len() && fields.iter().all(|f| given.iter().any(|g| g == f));
        let takes: Vec<&str> = fields.iter().copied().filter(|f| *f != "kind").collect();
        require(
            shape,
            "invalid_evidence",
            &format!("{kind} takes {}.", takes.join(", ")),
        )?;
        if let Some(when) = item.get("runs") {
            runs(when)?;
        }
        if kind == "source" {
            citable(p, item)?;
            let repo = item["repo"].as_str().unwrap_or_default();
            require(
                py::eq(&item["revision"], pins.get(repo).unwrap_or(&Value::Null)),
                "stale_source",
                repo,
            )?;
        } else if kind == "check" {
            text_value(&item["id"], 200, "invalid_evidence")?;
        } else if kind != "host" {
            let at = &item["at"];
            let until = &item["until"];
            let t = now();
            let ok = is_int(at)
                && is_int(until)
                && py::lt(&json!(0), at)?
                && py::le(at, &json!(t + 30))?
                && py::lt(&json!(t), until)?
                && py::le(until, &py::add(at, &json!(YEAR))?)?;
            require(
                ok,
                "invalid_evidence_dates",
                "at is when it happened. until is still ahead and at most 400 days after at.",
            )?;
            if kind == "run" {
                let reference = text_value(&item["ref"], 300, "invalid_evidence")?;
                require(
                    !REF.is_match(reference)
                        && one_of(&item["caught"], &["planted", "real", "nothing"]),
                    "invalid_evidence",
                    "ref has no spaces, @, ? or #. caught is planted, real or nothing.",
                )?;
            } else {
                text_value(&item["note"], 300, "invalid_evidence")?;
                require(
                    one_of(&item["from"], &["client", "vendor"]),
                    "invalid_evidence",
                    "",
                )?;
            }
        }
    }
    let mut seen = HashSet::new();
    for item in items {
        seen.insert(canonical(item).map_err(|_| Error::raised("ValueError"))?);
    }
    require(seen.len() == items.len(), "duplicate_evidence", "")?;
    let cited: BTreeSet<Cited> = items
        .iter()
        .filter(|i| is(&i["kind"], "source"))
        .map(|i| {
            (
                i["repo"].as_str().unwrap_or_default().to_string(),
                i["path"].as_str().unwrap_or_default().to_string(),
            )
        })
        .collect();
    let (found, _) = lines(p, pins, &cited)?;
    let names: BTreeSet<String> = items
        .iter()
        .filter(|i| is(&i["kind"], "check"))
        .map(|i| i["id"].as_str().unwrap_or_default().to_string())
        .collect();
    let missed = survivors(c, p, &names)?;
    let settings = if items.iter().any(|i| is(&i["kind"], "host")) {
        host_settings::current(c, p)?
    } else {
        host_settings::Settings::new()
    };
    let mut result = Vec::new();
    for item in items {
        let mut item = item.clone();
        if is(&item["kind"], "source") {
            let place = (
                item["repo"].as_str().unwrap_or_default().to_string(),
                item["path"].as_str().unwrap_or_default().to_string(),
            );
            let empty = Vec::new();
            let rows = found.get(&place).unwrap_or(&empty);
            let path = place.1.clone();
            let no = item["line"]
                .as_i64()
                .ok_or_else(|| Error::new(FALLBACK, "wide line"))?;
            require(
                no as usize <= rows.len(),
                "evidence_missing",
                &format!("{path} has no line {no}."),
            )?;
            let (line, mark) = &rows[no as usize - 1];
            require(
                String::from_utf8_lossy(line)
                    .chars()
                    .filter(|ch| text::is_word(*ch))
                    .count()
                    >= 3,
                "weak_evidence",
                &path,
            )?;
            require(!delivery_checks::SECRET.is_match(line), "private_file", "")?;
            let copies = rows.iter().filter(|r| r.1 == *mark).count();
            item["mark"] = json!(mark);
            item["copies"] = json!(copies);
        } else if is(&item["kind"], "check") {
            let id = item["id"].clone();
            let id_text = id.as_str().unwrap_or_default().to_string();
            require(member(&registered(p)?, &id), "evidence_missing", &id_text)?;
            // A miss the author already knew about is part of the answer, not news.
            item["missed"] = json!(missed.contains(&id_text));
        } else if is(&item["kind"], "host") {
            item = host_settings::cite(&settings, &item)?;
        }
        result.push(item);
    }
    Ok(result)
}

/// `lines` as `view` keeps them: line numbers by mark, and the citations that could not be read.
pub struct Places {
    pub found: HashMap<Cited, HashMap<String, Vec<i64>>>,
    pub unreadable: HashSet<Cited>,
}

/// `{name: _places(rows) for name, rows in found.items()}, unreadable`.
pub fn places(found: HashMap<Cited, Rows>, unreadable: HashSet<Cited>) -> Places {
    let mut places = Places {
        found: HashMap::new(),
        unreadable,
    };
    for (name, rows) in found {
        let mut marks: HashMap<String, Vec<i64>> = HashMap::new();
        for (no, (_, mark)) in rows.iter().enumerate() {
            marks.entry(mark.clone()).or_default().push(no as i64 + 1);
        }
        places.found.insert(name, marks);
    }
    places
}

/// `_when(evidence)`: when the safeguards that still hold run, earliest first. Empty means that
/// nobody wrote it down.
fn when(evidence: &[Value]) -> Result<Vec<&'static str>, Error> {
    let mut found: Vec<Value> = Vec::new();
    for row in evidence {
        if !is(py::at(row, "status")?, "holds") {
            continue;
        }
        let empty = json!({});
        let runs = py::get(row, "runs", &empty)?;
        let none = json!([]);
        for w in py::iterate(py::get(runs, "when", &none)?)? {
            py::hashable(&w)?;
            found.push(w);
        }
    }
    Ok(questions::MOMENTS
        .iter()
        .map(|(m, _)| *m)
        .filter(|m| found.iter().any(|w| w == m))
        .collect())
}

/// `_observe(item, pins, lines, registered, controls, missed, settings)`: what the same citation
/// supports now.
pub fn observe(
    item: &Value,
    pins: &Map<String, Value>,
    places: &Places,
    registered: &[Value],
    controls: &HashMap<String, Vec<Value>>,
    missed: &[String],
    settings: &host_settings::Settings,
) -> Result<Value, Error> {
    let kind = py::at(item, "kind")?;
    let (mut status, mut grade) = ("holds", "declared");
    let Value::Object(m) = item else {
        return Err(Error::raised("AttributeError"));
    };
    let mut public: Map<String, Value> = m
        .iter()
        .filter(|(k, _)| !matches!(k.as_str(), "mark" | "copies" | "missed"))
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    if is(kind, "source") {
        let repo = py::at(item, "repo")?;
        let path = py::at(item, "path")?;
        let place = match (repo.as_str(), path.as_str()) {
            (Some(r), Some(p)) => Some((r.to_string(), p.to_string())),
            _ => None,
        };
        let mark = py::at(item, "mark")?;
        let matches: Vec<i64> = place
            .as_ref()
            .and_then(|pl| places.found.get(pl))
            .and_then(|marks| mark.as_str().and_then(|mk| marks.get(mk)))
            .cloned()
            .unwrap_or_default();
        if place
            .as_ref()
            .is_some_and(|pl| places.unreadable.contains(pl))
        {
            status = "unavailable";
        } else if py::lt(&json!(matches.len()), py::at(item, "copies")?)? {
            // Losing one of several identical lines could mean losing the one that was cited.
            status = "gone";
        } else {
            let cited = py::at(item, "line")?;
            let mut best: Option<(i64, Value)> = None;
            for no in &matches {
                let distance = py::abs(&py::sub(&json!(no), cited)?)?;
                if best
                    .as_ref()
                    .is_none_or(|(_, d)| py::lt(&distance, d).unwrap_or(false))
                {
                    best = Some((*no, distance));
                }
            }
            let (line, _) = best.ok_or_else(|| Error::raised("ValueError"))?;
            let revision = pins
                .get(repo.as_str().unwrap_or_default())
                .cloned()
                .ok_or_else(|| Error::raised("KeyError"))?;
            public.insert("line".into(), json!(line));
            public.insert("revision".into(), revision);
        }
    } else if is(kind, "check") {
        let id = py::at(item, "id")?;
        let id_text = id.as_str().unwrap_or_default();
        let mut rows: Vec<&Value> = Vec::new();
        if let Some(found) = id.as_str().and_then(|s| controls.get(s)) {
            rows.extend(found);
        }
        if let Some(found) = controls.get(&hash(id)?) {
            rows.extend(found);
        }
        if !member(registered, id) {
            status = "gone";
        } else if id.is_string() && missed.iter().any(|m| m == id_text) {
            let known = py::truthy(py::at(item, "missed")?);
            public.insert("missed".into(), json!(if known { "known" } else { "new" }));
        } else {
            let mut verified = false;
            for row in rows {
                if is(py::at(row, "control")?, "paired")
                    && is(py::at(row, "authority")?, "blocking")
                    && py::truthy(py::get(row, "repositories", &json!(true))?)
                {
                    verified = true;
                    break;
                }
            }
            if verified {
                grade = "verified";
            }
        }
    } else if is(kind, "host") {
        let (seen, shown) = host_settings::observe(settings, item)?;
        status = seen;
        let Value::Object(shown) = shown else {
            return Err(Error::raised("TypeError"));
        };
        public = shown;
    } else {
        grade = if is(kind, "statement") {
            "stated"
        } else if is(py::at(item, "caught")?, "nothing") {
            "declared"
        } else {
            "observed"
        };
        if py::le(py::at(item, "until")?, &json!(now()))? {
            status = "expired";
        }
    }
    public.insert("status".into(), json!(status));
    public.insert("grade".into(), json!(grade));
    Ok(Value::Object(public))
}

fn code_review_policy(settings: &Value) -> Result<Value, Error> {
    super::code_review::policy(settings)
}

fn code_review_binding(c: &Store, p: &Value) -> Result<Value, Error> {
    super::code_review::binding(c, p)
}

type Found = Vec<(String, Vec<Value>)>;

fn push(found: &mut Found, question: &str, row: Value) {
    match found.iter_mut().find(|(q, _)| q == question) {
        Some((_, rows)) => rows.push(row),
        None => found.push((question.to_string(), vec![row])),
    }
}

/// `_factory(c, p, verified)`: protections the factory applies by itself. They cover only changes
/// it delivers.
fn factory(c: &Store, p: &Value, verified: &[(String, Value)]) -> Result<Found, Error> {
    let mut found: Found = Vec::new();
    let add = |found: &mut Found,
               question: &str,
               ident: &str,
               grade: &str,
               scope: &str,
               data: Value| {
        let row = py::merge(
            &json!({"kind": "factory", "id": ident, "status": "holds", "grade": grade, "scope": scope}),
            data,
        );
        push(found, question, row);
    };
    let own = json!({"when": ["merge"], "stops": true, "skippable": false});
    // Exercise the real scan. Build the sample so this source never contains a key-shaped value.
    let mut sample = b"AK".to_vec();
    sample.extend_from_slice(b"IA");
    sample.extend_from_slice(&[b'A'; 16]);
    let mut scans = Vec::new();
    for raw in [sample, b"nothing here".to_vec()] {
        let files = [("sample.txt".to_string(), 0o644, raw)];
        let result = delivery_checks::scan(&files, &json!({}))?;
        scans.push(py::at(&result, "findings")?.clone());
    }
    let planted = py::iterate(&scans[0])?;
    let rules: Vec<Value> = planted
        .iter()
        .map(|row| py::at(row, "rule").cloned())
        .collect::<Result<_, _>>()?;
    if py::eq(&Value::Array(rules), &json!(["credentials"])) && !py::truthy(&scans[1]) {
        add(
            &mut found,
            "secrets.new",
            "credential_scan",
            "verified",
            "Common key formats and private file names on every change the factory delivers",
            json!({"runs": own}),
        );
    }
    let bound = match (|| -> Result<Value, Error> {
        let policy = code_review_policy(py::at(p, "policy")?)?;
        if !py::truthy(&policy) {
            return Ok(policy);
        }
        code_review_binding(c, p)
    })() {
        Ok(v) => v,
        Err(e) if py::is_error(&e) => Value::Null,
        Err(e) => return Err(e),
    };
    if py::truthy(&bound) {
        let environment = py::at(&bound, "environment")?;
        let caught: Option<i64> = match c.db().query_row(
            "SELECT 1 FROM records WHERE kind='code_review' AND json_extract(data,'$.project')=?
               AND json_extract(data,'$.data.verdict')='changes_requested' AND json_extract(data,'$.data.provider')=?
               AND json_extract(data,'$.updated')>? LIMIT 1",
            rusqlite::params![
                py::sql_param(py::at(p, "id")?)?,
                py::sql_param(environment)?,
                now() - YEAR
            ],
            |r| r.get(0),
        ) {
            Ok(v) => Some(v),
            Err(rusqlite::Error::QueryReturnedNoRows) => None,
            Err(e) => return Err(py::sql_error(e)),
        };
        add(
            &mut found,
            "review.independent",
            "signed_review",
            if caught.is_some() {
                "verified"
            } else {
                "declared"
            },
            "A separate signed review of every change the factory delivers",
            json!({"reviewer": environment, "runs": own}),
        );
    }
    let mut undone: Vec<Value> = Vec::new();
    for row in c.all("incident")? {
        if py::eq(py::at(&row, "project")?, py::at(p, "id")?)
            && py::truthy(py::get(&row, "restored", &Value::Null)?)
        {
            undone.push(py::at(&row, "updated")?.clone());
        }
    }
    if !undone.is_empty() {
        let latest = py::extreme(&undone, true)?.clone();
        if py::lt(&py::sub(&json!(now()), &latest)?, &json!(YEAR))? {
            add(
                &mut found,
                "shipping.undo",
                "restored_release",
                "verified",
                "A release the factory withdrew and replaced",
                json!({"at": latest}),
            );
        }
    }
    let tried = match super::intake::ready(c, p) {
        Ok(tried) => tried,
        Err(e) if unreadable(&e) => None,
        Err(e) => return Err(e),
    };
    if let Some(tried) = tried.filter(py::truthy) {
        add(
            &mut found,
            "context.newcomer",
            "fresh_sessions",
            "verified",
            "New sessions redid finished work without a wrong guess",
            json!({"round": py::at(&tried, "number")?, "at": py::at(&tried, "began")?}),
        );
    }
    let mut groups: BTreeMap<(String, String), Vec<Value>> = BTreeMap::new();
    for (prop, row) in verified {
        let rule = py::at(row, "rule")?;
        let question = rule
            .as_str()
            .and_then(questions::rule)
            .or_else(|| questions::control(prop));
        if let Some(question) = question
            && is(py::at(row, "control")?, "paired")
            && is(py::at(row, "authority")?, "blocking")
            && py::truthy(py::get(row, "repositories", &json!(true))?)
        {
            let tool = py::at(row, "tool")?
                .as_str()
                .ok_or_else(|| Error::new(FALLBACK, "tool is not text"))?
                .to_string();
            let rules = groups.entry((question.to_string(), tool)).or_default();
            py::hashable(rule)?;
            if !member(rules, rule) {
                rules.push(rule.clone());
            }
        }
    }
    for ((question, tool), rules) in groups {
        let scope = if tool == "registered_check" {
            "Registered checks that caught a planted fault"
        } else {
            "Built-in rules that block new findings"
        };
        add(
            &mut found,
            &question,
            &tool,
            "verified",
            scope,
            json!({"controls": rules.len()}),
        );
    }
    Ok(found)
}

type Tools = BTreeMap<String, BTreeSet<String>>;

/// `_leads(question, tools, hosted)`: point at what the scan noticed and what the host enforces.
/// An empty list never means the need is unmet.
fn leads(question: &str, tools: &Tools, hosted: &host_settings::Leads) -> Vec<Value> {
    let mut out: Vec<Value> = questions::leads(question)
        .iter()
        .filter_map(|prop| {
            tools
                .get(*prop)
                .filter(|names| !names.is_empty())
                .map(|names| json!({"property": prop, "tools": names}))
        })
        .collect();
    for (name, repos) in hosted.get(question).into_iter().flatten() {
        out.push(json!({"property": name, "repositories": repos}));
    }
    out
}

/// `_signals(leads)`.
fn signals(leads: &[Value]) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    for row in leads {
        let prop = row["property"].as_str().unwrap_or_default();
        let names = match row.get("tools") {
            Some(tools) if py::truthy(tools) => tools,
            _ => &row["repositories"],
        };
        for tool in names.as_array().into_iter().flatten() {
            out.push(format!("{prop}:{}", tool.as_str().unwrap_or_default()));
        }
    }
    out.sort();
    out
}

/// `_tools(records)`.
fn tools(records: &Value) -> Result<Tools, Error> {
    let mut tools: Tools = BTreeMap::new();
    let Value::Object(records) = records else {
        return Err(Error::raised("AttributeError"));
    };
    for row in records.values() {
        let Value::Object(by_prop) = py::at(row, "tools")? else {
            return Err(Error::raised("AttributeError"));
        };
        for (prop, names) in by_prop {
            let set = tools.entry(prop.clone()).or_default();
            for name in py::iterate(names)? {
                set.insert(
                    name.as_str()
                        .ok_or_else(|| Error::new(FALLBACK, "tool name is not text"))?
                        .to_string(),
                );
            }
        }
    }
    Ok(tools)
}

/// `_exposed(area, risks, since)`: whether the project took on a risk that bears on this area
/// after the given time.
pub(crate) fn exposed(
    area: &Value,
    risks: &BTreeSet<String>,
    since: &Value,
) -> Result<bool, Error> {
    let before = py::iterate(since)?;
    for risk in risks {
        if member(&before, &json!(risk)) {
            continue;
        }
        if questions::risk(risk)?.iter().any(|a| is(area, a)) {
            return Ok(true);
        }
    }
    Ok(false)
}

/// `_settle(record, items, factory, leads, risks, current)`: reduce the recorded answer to what
/// the evidence still supports.
fn settle(
    record: Option<&Value>,
    items: &[Value],
    factory: bool,
    leads: &[Value],
    risks: &BTreeSet<String>,
    current: bool,
    joined: &[String],
) -> Result<(Value, String, Option<String>), Error> {
    let mut state = match record {
        Some(r) => py::at(r, "state")?.clone(),
        None => json!("unknown"),
    };
    let mut reason = if record.is_some() {
        "recorded"
    } else {
        "not_examined"
    }
    .to_string();
    let mut recheck: Option<String> = None;
    let held: Vec<&Value> = items.iter().filter(|r| is(&r["status"], "holds")).collect();
    let lost = items
        .iter()
        .find(|r| !is(&r["status"], "holds"))
        .map(|r| r["status"].as_str().unwrap_or_default().to_string());
    let mut missed: Vec<Value> = Vec::new();
    for row in &held {
        let m = py::get(row, "missed", &Value::Null)?;
        if py::truthy(m) && !member(&missed, m) {
            missed.push(m.clone());
        }
    }
    if let Some(lost) = lost {
        recheck = Some(format!("evidence_{lost}"));
        if one_of(&state, &["covered", "partial", "not_needed"]) && held.is_empty() {
            state = json!("unknown");
        } else if is(&state, "covered") {
            state = json!("partial");
        }
    } else if !missed.is_empty() {
        recheck = member(&missed, &json!("new")).then(|| "missed_fault".to_string());
        if is(&state, "covered") {
            state = json!("partial");
            reason = "missed_fault".into();
        }
    }
    if let Some(record) = record
        && recheck.is_none()
    {
        let empty = json!({});
        let pins = py::get(record, "pins", &empty)?;
        if joined.iter().any(|name| pins.get(name).is_none()) {
            // Nobody has asked this about the repository that came later. What holds for the
            // others still does.
            recheck = Some("new_repository".into());
            if is(&state, "covered") {
                state = json!("partial");
            }
        }
    }
    if factory && one_of(&state, &["unknown", "missing"]) {
        state = json!("partial");
        reason = "factory_only".into();
    }
    if let Some(record) = record
        && recheck.is_none()
        && current
    {
        let recorded = py::iterate(py::at(record, "signals")?)?;
        if signals(leads).iter().any(|s| !member(&recorded, &json!(s))) {
            recheck = Some("new_signal".into());
        }
        let empty = json!({});
        let choice = py::get(record, "choice", &empty)?;
        let declined = is(py::get(choice, "option", &Value::Null)?, "none");
        if recheck.is_none()
            && (declined || is(&state, "not_needed") || is(py::at(record, "importance")?, "low"))
        {
            let since = if declined {
                py::at(choice, "risks")?
            } else {
                py::at(record, "risks")?
            };
            if exposed(py::at(record, "area")?, risks, since)? {
                recheck = Some("new_risk".into());
            }
        }
    }
    let shown = recheck.clone().unwrap_or(reason);
    Ok((state, shown, recheck))
}

/// `_step(record, state, recheck, ticket)`: the next step for one question. A quiet gap stays
/// visible without asking for work.
fn step(
    record: Option<&Value>,
    state: &Value,
    recheck: &Option<String>,
    ticket: Option<&Value>,
) -> Result<Option<&'static str>, Error> {
    if recheck.is_some() {
        return Ok(Some("recheck"));
    }
    let Some(record) = record else {
        return Ok(Some("look"));
    };
    let choice = py::get(record, "choice", &Value::Null)?;
    if let Some(t) = ticket
        && is(py::at(t, "state")?, "completed")
    {
        return Ok(Some("recheck"));
    }
    if is(state, "unknown") || (is(state, "partial") && is(py::at(record, "state")?, "unknown")) {
        let ask = py::truthy(py::get(record, "ask_client", &Value::Null)?);
        return Ok(Some(if ask { "ask" } else { "look" }));
    }
    if !one_of(state, &["missing", "partial"])
        || (py::truthy(choice) && is(py::at(choice, "option")?, "none"))
    {
        return Ok(None);
    }
    if let Some(t) = ticket
        && !one_of(py::at(t, "state")?, &CLOSED)
    {
        let authorized = py::truthy(py::get(t, "authorized", &Value::Null)?);
        return Ok(Some(if authorized { "wait" } else { "approve" }));
    }
    if is(py::at(record, "importance")?, "low") {
        return Ok(None);
    }
    let options = py::truthy(py::get(record, "options", &Value::Null)?);
    Ok(Some(if options { "choose" } else { "offer" }))
}

/// `c.get("ticket", choice["ticket"]) if choice and choice.get("ticket") else None`.
fn choice_ticket(c: &Store, choice: &Value) -> Result<Option<Value>, Error> {
    if !py::truthy(choice) || !py::truthy(py::get(choice, "ticket", &Value::Null)?) {
        return Ok(None);
    }
    c.get_value("ticket", py::at(choice, "ticket")?)
}

/// `view(c, p, index, records, verified, risks)`: every area's questions and the next steps.
pub fn view(
    c: &Store,
    p: &Value,
    index: &str,
    records: &Value,
    verified: &[(String, Value)],
    risks: &BTreeSet<String>,
) -> Result<(Value, Vec<Value>), Error> {
    let pins = pins(p)?;
    let project = py::at(p, "id")?;
    let mut everyone = Vec::new();
    for r in c.all(KIND)? {
        everyone.push(corrections::recall(c, Some(r))?.unwrap_or(Value::Null));
    }
    let mut rows: Vec<(String, Value)> = Vec::new();
    for r in everyone.iter().cloned() {
        if !py::eq(py::at(&r, "project")?, project) {
            continue;
        }
        let question = py::at(&r, "question")?
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "question is not text"))?
            .to_string();
        match rows.iter_mut().find(|(q, _)| *q == question) {
            Some(slot) => slot.1 = r,
            None => rows.push((question, r)),
        }
    }
    let mut replaced: Vec<Value> = Vec::new();
    for (_, r) in &rows {
        let v = py::get(r, "replaces", &Value::Null)?;
        if py::truthy(v) {
            py::hashable(v)?;
            replaced.push(v.clone());
        }
    }
    let known = corrections::terms(&everyone, project)?;
    let mut cited: BTreeSet<Cited> = BTreeSet::new();
    for (_, r) in &rows {
        for i in py::iterate(py::at(r, "evidence")?)? {
            if is(py::at(&i, "kind")?, "source") {
                let (repo, path) = (py::at(&i, "repo")?, py::at(&i, "path")?);
                match (repo.as_str(), path.as_str()) {
                    (Some(a), Some(b)) => {
                        cited.insert((a.to_string(), b.to_string()));
                    }
                    _ => return Err(Error::new(FALLBACK, "citation is not text")),
                }
            }
        }
    }
    let (found, unreadable) = lines(p, &pins, &cited)?;
    let places = places(found, unreadable);
    let all_rows: Vec<Option<&Value>> = rows.iter().map(|(_, r)| Some(r)).collect();
    let checks = corrections::cited(&all_rows)?;
    let registered = registered(p)?;
    let missed = survivors(c, p, &checks)?;
    let mut controls: HashMap<String, Vec<Value>> = HashMap::new();
    for (_, row) in verified {
        let rule = py::at(row, "rule")?
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "rule is not text"))?;
        controls
            .entry(rule.to_string())
            .or_default()
            .push(row.clone());
    }
    let factory = factory(c, p, verified)?;
    let tools = tools(records)?;
    let settings = host_settings::current(c, p)?;
    let hosted = host_settings::leads(&settings)?;
    let current = matches!(index, "current" | "partial");
    let empty_joined = json!({});
    let joined: Vec<String> = match py::get(p, "joined", &empty_joined)? {
        Value::Object(m) => m
            .keys()
            .filter(|k| pins.contains_key(*k))
            .cloned()
            .collect(),
        _ => return Err(Error::raised("AttributeError")),
    };
    let all = questions::questions();
    let mut areas = Map::new();
    let mut steps: Vec<Value> = Vec::new();
    for (area, ask, _) in AREAS {
        let mut names: Vec<String> = all
            .iter()
            .filter(|q| q.area == *area && !member(&replaced, &json!(q.name)))
            .map(|q| q.name.clone())
            .collect();
        let mut custom: Vec<String> = Vec::new();
        for (q, r) in &rows {
            if is(py::at(r, "area")?, area) && questions::question(q).is_none() {
                custom.push(q.clone());
            }
        }
        custom.sort();
        names.extend(custom);
        let mut list: Vec<Value> = Vec::new();
        for name in names {
            let record = rows.iter().find(|(q, _)| *q == name).map(|(_, r)| r);
            let fixed = questions::question(&name);
            let empty = json!({});
            let source = corrections::subject(&name, record)?;
            let mut items = Vec::new();
            let none = json!([]);
            for i in py::iterate(py::get(record.unwrap_or(&empty), "evidence", &none)?)? {
                items.push(observe(
                    &i,
                    &pins,
                    &places,
                    &registered,
                    &controls,
                    &missed,
                    &settings,
                )?);
            }
            let mut own: Vec<Value> = factory
                .iter()
                .find(|(q, _)| *q == source)
                .map(|(_, rows)| rows.clone())
                .unwrap_or_default();
            let measured = match record {
                Some(r) if source == outcome::QUESTION => outcome::rows(c, p, r)?,
                _ => Vec::new(),
            };
            let leads = leads(&source, &tools, &hosted);
            let (mut state, mut reason, recheck) = settle(
                record,
                &items,
                !own.is_empty(),
                &leads,
                risks,
                current,
                &joined,
            )?;
            if !measured.is_empty() && !is(&state, "not_needed") {
                let (s, r) = outcome::settle(&state, &measured)?;
                state = s;
                reason = py::str(&r);
            }
            own.extend(measured.iter().cloned());
            let found_state = state.clone();
            let mut weighed = corrections::Weighed {
                state: state.clone(),
                standing: None,
                said: Value::Null,
                checked: true,
            };
            if let Some(r) = record {
                let other = py::get(r, "replaces", &Value::Null)?;
                let replaced = match other {
                    Value::String(q) => rows.iter().find(|(n, _)| n == q).map(|(_, r)| r),
                    _ => {
                        py::hashable(other)?;
                        None
                    }
                };
                let area_value = json!(area);
                let exposed_since = |since: &Value| -> Result<bool, Error> {
                    Ok(current && exposed(&area_value, risks, since)?)
                };
                weighed = corrections::weigh(
                    r,
                    replaced,
                    &items,
                    &state,
                    !own.is_empty(),
                    &missed,
                    &exposed_since,
                )?;
                state = weighed.state.clone();
            }
            let choice = py::get(record.unwrap_or(&empty), "choice", &Value::Null)?.clone();
            let ticket = choice_ticket(c, &choice)?;
            // mission.status already says what an objective needs. Asking here as well would be the
            // same work twice.
            let next = if measured.is_empty() || ticket.is_some() {
                step(record, &state, &recheck, ticket.as_ref())?
            } else {
                None
            };
            if next == Some("recheck") && recheck.is_none() {
                reason = "work_finished".into();
            }
            let mut todo: Vec<&str> = next.into_iter().collect();
            let standing = weighed.standing;
            // An open ticket needs an answer from a person even after the gap changed.
            let choice_or_empty = if py::truthy(&choice) { &choice } else { &empty };
            if next != Some("approve") && open(c, choice_or_empty)? {
                let authorized = match &ticket {
                    Some(t) => py::truthy(py::get(t, "authorized", &Value::Null)?),
                    None => return Err(Error::raised("AttributeError")),
                };
                if !authorized {
                    todo.push("approve");
                }
            }
            if !matches!(standing, None | Some("agrees" | "limited" | "unsupported")) {
                let s = standing.unwrap_or_default();
                reason = if corrections::ASK.contains(&s) {
                    format!("person_{s}")
                } else {
                    "person_said".into()
                };
            }
            let todo = corrections::steps(standing, weighed.checked, todo);
            let mut evidence = items.clone();
            evidence.extend(own.iter().cloned());
            // The factory's own partial cover cannot prove a wider claim that somebody only stated.
            let proof = if is(&state, "covered") {
                &items
            } else {
                &evidence
            };
            // What a person said is not proof, whatever else the agent saw working.
            let seen_working = py::eq(&state, &found_state)
                && proof
                    .iter()
                    .chain(measured.iter())
                    .any(|r| is(&r["status"], "holds") && one_of(&r["grade"], &GRADES[..2]));
            // An answer stands under the words it was given to, also when a built-in question now
            // has its name.
            let recorded_ask = match record {
                Some(r) => py::get(r, "ask", &Value::Null)?.clone(),
                None => Value::Null,
            };
            let shown_ask = if py::truthy(&recorded_ask) {
                recorded_ask
            } else {
                match &fixed {
                    Some(q) => json!(q.ask),
                    None => return Err(Error::raised("KeyError")),
                }
            };
            let mut question = json!({
                "id": name, "ask": shown_ask, "state": state, "reason": reason,
                "next": todo.first().copied(), "evidence": evidence, "leads": leads,
                "when": when(&evidence)?, "seen_working": seen_working,
                "revision": match record { Some(r) => py::at(r, "rev")?.clone(), None => json!(0) },
            });
            if let Some(r) = record {
                for k in [
                    "why",
                    "importance",
                    "respondent_kind",
                    "options",
                    "ask_client",
                    "replaces",
                    "choice",
                ] {
                    let v = py::get(r, k, &Value::Null)?;
                    if !v.is_null() {
                        question[k] = v.clone();
                    }
                }
                question["recorded"] = py::at(r, "state")?.clone();
                question["at"] = py::at(r, "updated")?.clone();
                if py::truthy(&weighed.said) {
                    let mut said = weighed.said.clone();
                    said["standing"] = json!(standing);
                    question["said"] = said;
                }
            } else {
                let q = fixed.as_ref().ok_or_else(|| Error::raised("KeyError"))?;
                question["examples"] = json!(q.examples);
            }
            if let Some(names) = known.get(&source).filter(|n| !n.is_empty()) {
                question["look_for"] = json!(names);
            }
            list.push(question);
            for s in todo {
                let mut row = json!({
                    "do": s, "area": area, "question": name,
                    "why": if record.is_some() { reason.clone() } else { "not_examined".into() },
                    "importance": match record { Some(r) => py::at(r, "importance")?.clone(), None => json!("medium") },
                    "owner": owner(s), "examined": record.is_some(),
                });
                if matches!(s, "approve" | "wait") {
                    let t = ticket.as_ref().ok_or_else(|| Error::raised("TypeError"))?;
                    row["ticket"] = py::at(t, "id")?.clone();
                }
                steps.push(row);
            }
        }
        let states: Vec<Value> = list.iter().map(|q| q["state"].clone()).collect();
        let mut counts = Map::new();
        for s in &states {
            let k = s
                .as_str()
                .ok_or_else(|| Error::new(FALLBACK, "state is not text"))?;
            let n = counts.get(k).and_then(Value::as_i64).unwrap_or(0);
            counts.insert(k.to_string(), json!(n + 1));
        }
        areas.insert(
            (*area).to_string(),
            json!({"ask": ask, "state": roll(&states), "counts": counts, "questions": list}),
        );
    }
    Ok((Value::Object(areas), next_steps(index, steps, risks)?))
}

/// `_roll(states)`: one known gap says little while other questions are open.
fn roll(states: &[Value]) -> Value {
    let live: Vec<&Value> = states.iter().filter(|s| !is(s, "not_needed")).collect();
    if live.is_empty() {
        return json!("not_needed");
    }
    if live.iter().all(|s| py::eq(s, live[0])) {
        return live[0].clone();
    }
    if live.iter().any(|s| one_of(s, &["covered", "partial"])) {
        json!("partial")
    } else {
        json!("unknown")
    }
}

/// `_next(index, steps, risks)`: order the work. Group a first look by area so an unexamined
/// project stays readable.
fn next_steps(
    index: &str,
    steps: Vec<Value>,
    risks: &BTreeSet<String>,
) -> Result<Vec<Value>, Error> {
    let mut exposed: Vec<&str> = Vec::new();
    for risk in risks {
        exposed.extend(questions::risk(risk)?);
    }
    let mut looks: Vec<(Value, Value)> = Vec::new();
    let mut result: Vec<Value> = Vec::new();
    for row in steps {
        let Value::Object(mut m) = row else { continue };
        let examined = m.shift_remove("examined").is_some_and(|v| py::truthy(&v));
        let question = m.shift_remove("question").unwrap_or(Value::Null);
        if !examined {
            let area = m.get("area").cloned().unwrap_or(Value::Null);
            match looks.iter_mut().find(|(a, _)| py::eq(a, &area)) {
                Some((_, group)) => {
                    if let Some(Value::Array(qs)) = group.get_mut("questions") {
                        qs.push(question);
                    }
                }
                None => {
                    let mut group = m.clone();
                    group.insert("questions".into(), json!([question]));
                    looks.push((area, Value::Object(group)));
                }
            }
        } else {
            m.insert("questions".into(), json!([question]));
            result.push(Value::Object(m));
        }
    }
    result.extend(looks.into_iter().map(|(_, g)| g));
    if !matches!(index, "current" | "partial") {
        result.push(json!({
            "do": "refresh", "area": null, "questions": [], "why": format!("index_{index}"),
            "importance": "high", "owner": "agent",
        }));
    }
    let order: Vec<&str> = AREAS.iter().map(|(a, _, _)| *a).collect();
    let key = |r: &Value| -> (usize, usize, bool, i64) {
        let doing = r["do"].as_str().unwrap_or_default();
        let importance = r["importance"].as_str().unwrap_or_default();
        let area = r["area"].as_str();
        (
            STEPS.iter().position(|s| *s == doing).unwrap_or(usize::MAX),
            IMPORTANCE
                .iter()
                .position(|s| *s == importance)
                .unwrap_or(usize::MAX),
            !area.is_some_and(|a| exposed.contains(&a)),
            match area {
                Some(a) => order.iter().position(|o| *o == a).map_or(-1, |i| i as i64),
                None => -1,
            },
        )
    };
    for r in &result {
        let (d, i, _, _) = key(r);
        if d == usize::MAX || i == usize::MAX {
            return Err(Error::raised("ValueError"));
        }
    }
    result.sort_by_key(key);
    Ok(result)
}

/// `_options(items)`.
fn options(p: &Value, items: &Value, about: Option<&str>) -> Result<(), Error> {
    let Value::Array(items) = items else {
        return Err(Error::new("invalid_options", ""));
    };
    require((1..=5).contains(&items.len()), "invalid_options", "")?;
    let results = about.is_some_and(|a| questions::RESULTS.contains(&a));
    for item in items {
        let effects: Vec<&str> = questions::EFFECTS.iter().map(|(k, _)| *k).collect();
        require(
            !results
                || item
                    .get("effect")
                    .and_then(Value::as_str)
                    .is_some_and(|e| effects.contains(&e)),
            "invalid_options",
            &format!(
                "effect says what happens to the checks before a release: {}.",
                effects.join(", ")
            ),
        )?;
        let more: &[&str] = if results {
            &["effect"]
        } else if about == Some(outcome::QUESTION) && item.get("measure").is_some() {
            &["measure"]
        } else {
            &[]
        };
        let shape = match item {
            Value::Object(m) => {
                m.len() == 4 + more.len()
                    && ["id", "title", "tradeoffs", "spending"]
                        .iter()
                        .chain(more)
                        .all(|k| m.contains_key(*k))
                    && one_of(&m["spending"], &["none", "required", "unknown"])
            }
            _ => false,
        };
        let names: String = more.iter().map(|n| format!(", and {n}")).collect();
        require(
            shape && safe(&item["id"])? != "none",
            "invalid_options",
            &format!(
                "An option has id, title, tradeoffs and spending (none, required or unknown){names}. \
                 Its id is not none."
            ),
        )?;
        for (field, limit) in [("title", 120), ("tradeoffs", 600)] {
            text_named(&item[field], limit, "invalid_options", field)?;
        }
        if more.contains(&"measure") {
            outcome::check(p, item, text_check)?;
        }
    }
    let mut ids: Vec<&Value> = Vec::new();
    for item in items {
        if !ids.iter().any(|x| py::eq(x, &item["id"])) {
            ids.push(&item["id"]);
        }
    }
    require(ids.len() == items.len(), "invalid_options", "")
}

/// `_text` as `guardrail_outcome.check` calls it.
fn text_check(value: &Value, limit: usize, code: &str, name: &str) -> Result<(), Error> {
    text_named(value, limit, code, name).map(|_| ())
}

/// `_open(c, choice)`: the choice's ticket is still open.
fn open(c: &Store, choice: &Value) -> Result<bool, Error> {
    let ticket = if py::truthy(py::get(choice, "ticket", &Value::Null)?) {
        c.get_value("ticket", py::at(choice, "ticket")?)?
    } else {
        None
    };
    Ok(match ticket {
        Some(t) if py::truthy(&t) => {
            let state = py::at(&t, "state")?;
            !one_of(state, &CLOSED) && !is(state, "completed")
        }
        _ => false,
    })
}

/// `_replacing(c, p, name, besides)`.
pub(crate) fn replacing(
    c: &Store,
    p: &Value,
    name: &Value,
    besides: Option<&Value>,
) -> Result<bool, Error> {
    let none = Value::Null;
    let besides = besides.unwrap_or(&none);
    for r in c.all(KIND)? {
        if py::eq(py::at(&r, "project")?, py::at(p, "id")?)
            && py::eq(py::get(&r, "replaces", &Value::Null)?, name)
            && !py::eq(py::at(&r, "question")?, besides)
        {
            return Ok(true);
        }
    }
    Ok(false)
}

/// `_decision(c, area, state, risks, *records)`: keep what the client decided. Looking again must
/// not reopen it or start the same work twice.
fn decision(
    c: &Store,
    area: &str,
    state: &Value,
    risks: &BTreeSet<String>,
    records: &[Option<&Value>],
) -> Result<Option<Value>, Error> {
    let mut choices: Vec<Value> = Vec::new();
    for r in records.iter().flatten() {
        if py::truthy(r) {
            let choice = py::get(r, "choice", &Value::Null)?;
            if py::truthy(choice) {
                choices.push(choice.clone());
            }
        }
    }
    let mut live: Vec<(Value, Value)> = Vec::new();
    for choice in &choices {
        if open(c, choice)? {
            let ticket = py::at(choice, "ticket")?.clone();
            py::hashable(&ticket)?;
            match live.iter_mut().find(|(t, _)| py::eq(t, &ticket)) {
                Some(slot) => slot.1 = choice.clone(),
                None => live.push((ticket, choice.clone())),
            }
        }
    }
    require(live.len() < 2, "choice_in_progress", "")?;
    let mut declined: Vec<Value> = Vec::new();
    for choice in &choices {
        if is(py::at(choice, "option")?, "none")
            && !exposed(&json!(area), risks, py::at(choice, "risks")?)?
        {
            declined.push(choice.clone());
        }
    }
    // Once a need is covered, losing that cover later is a new gap. So is one that now carries a
    // new risk.
    if let Some((_, choice)) = live.into_iter().next()
        && py::truthy(&choice)
    {
        return Ok(Some(choice));
    }
    if !declined.is_empty() && !is(state, "covered") {
        let first = declined.remove(0);
        return Ok(py::truthy(&first).then_some(first));
    }
    Ok(None)
}

const ASSESS_KEYS: [&str; 13] = [
    "project",
    "question",
    "state",
    "why",
    "ask",
    "replaces",
    "importance",
    "evidence",
    "options",
    "ask_client",
    "respondent_kind",
    "expected",
    "objectives",
];

/// The guardrail context `assess` reads: the index state, its records and the project's risks.
pub struct Context<'a> {
    pub index: &'a str,
    pub records: &'a Value,
    pub risks: &'a BTreeSet<String>,
}

fn expected(a: &Value) -> Result<Option<i64>, Error> {
    match a.get("expected") {
        None => Ok(Some(0)),
        Some(v) => v
            .as_i64()
            .map(Some)
            .ok_or_else(|| Error::new(FALLBACK, "expected revision beyond 64 bits")),
    }
}

/// `assess(c, p, a, context)`: record one answer. Evidence must hold now. The result grants no
/// authority.
pub fn assess(c: &Store, p: &Value, a: &Value, context: Context) -> Result<Value, Error> {
    let Value::Object(args) = a else {
        return Err(Error::raised("TypeError"));
    };
    require(
        args.keys().all(|k| ASSESS_KEYS.contains(&k.as_str()))
            && ["question", "state", "why"]
                .iter()
                .all(|k| args.contains_key(*k)),
        "invalid_answer",
        "",
    )?;
    let name_value = &args["question"];
    let name = match name_value {
        Value::String(s) if QUESTION.fullmatch(s).is_some() => s.clone(),
        _ => return Err(Error::new("invalid_question", "")),
    };
    let area = name.split('.').next().unwrap_or_default().to_string();
    require(questions::is_area(&area), "unknown_area", &area)?;
    let mut state = &args["state"];
    let project = py::at(p, "id")?;
    let prior = corrections::stored_answer(c, project, name_value)?;
    let empty = json!({});
    let prior_or = prior.as_ref().unwrap_or(&empty);
    let medium = json!("medium");
    let importance = match args.get("importance") {
        Some(v) => v.clone(),
        None => py::get(prior_or, "importance", &medium)?.clone(),
    };
    let unknown = json!("unknown");
    let respondent = args.get("respondent_kind").unwrap_or(&unknown);
    require(
        one_of(state, &STATES)
            && one_of(&importance, &IMPORTANCE)
            && one_of(respondent, &PEOPLE)
            && args.get("expected").is_none_or(is_int),
        "invalid_answer",
        "",
    )?;
    let starting = corrections::starting(&name, prior.as_ref());
    let ask: Option<String>;
    let mut starter: Option<Value> = None;
    if starting {
        require(
            !args.contains_key("ask") && !args.contains_key("replaces"),
            "fixed_question",
            "",
        )?;
        require(!replacing(c, p, name_value, None)?, "question_replaced", "")?;
        // An older version that does not have this question needs its text to show the report at all.
        ask = questions::question(&name).map(|q| q.ask.to_string());
    } else {
        let text = match args.get("ask") {
            Some(v) => v.clone(),
            None => py::get(prior_or, "ask", &Value::Null)?.clone(),
        };
        let text = text_value(&text, 200, "question_text_required")?.to_string();
        require(text.ends_with('?'), "question_text_required", "")?;
        ask = Some(text);
        let value = match args.get("replaces") {
            Some(v) => v.clone(),
            None => py::get(prior_or, "replaces", &Value::Null)?.clone(),
        };
        let valid = match &value {
            Value::Null => true,
            Value::String(s) => {
                questions::question(s).is_some_and(|q| q.area == area)
                    && corrections::starting(
                        s,
                        corrections::stored_answer(c, project, &value)?.as_ref(),
                    )
            }
            _ => false,
        };
        require(
            valid,
            "invalid_replacement",
            "Only a starting question in the same area can be replaced.",
        )?;
        require(
            value.is_null() || !replacing(c, p, &value, Some(name_value))?,
            "question_replaced",
            "",
        )?;
        if prior.is_none() {
            let mut custom = 0usize;
            for r in c.all(KIND)? {
                if py::eq(py::at(&r, "project")?, project) {
                    let q = py::at(&r, "question")?;
                    if !q.as_str().is_some_and(|q| questions::question(q).is_some()) {
                        custom += 1;
                    }
                }
            }
            require(custom < CUSTOM, "question_limit", "")?;
        }
        starter = (!value.is_null()).then_some(value);
    }
    // Without a current scan, the next refresh would look like news and a new tool would go unnoticed.
    require(
        matches!(context.index, "current" | "partial"),
        "index_not_current",
        "Run ontology.index for this project, then record the answer. Use project.refresh to fetch newer source.",
    )?;
    let pins = pins(p)?;
    let none = json!([]);
    let evidence = evidence(c, p, &pins, args.get("evidence").unwrap_or(&none))?;
    require(
        !evidence.is_empty() || !one_of(state, &["covered", "partial"]),
        "evidence_required",
        "",
    )?;
    let asked: Option<String> = if starting {
        Some(name.clone())
    } else {
        starter.as_ref().and_then(Value::as_str).map(str::to_string)
    };
    let results = asked
        .as_deref()
        .is_some_and(|q| questions::RESULTS.contains(&q));
    let cites_history = evidence.iter().any(|i| {
        is(&i["kind"], "run")
            && i["ref"]
                .as_str()
                .is_some_and(|r| r.starts_with(questions::HISTORY))
    });
    require(
        results || !cites_history,
        "invalid_evidence",
        &format!(
            "The check history says how the project's checks ran and nothing else. Only these can \
             cite it: {}.",
            {
                let mut names = questions::RESULTS.to_vec();
                names.sort();
                names.join(", ")
            }
        ),
    )?;
    let unknown_state = json!("unknown");
    if starting
        && results
        && !is(state, "not_needed")
        && !evidence
            .iter()
            .any(|i| is(&i["kind"], "run") || is(&i["kind"], "statement"))
    {
        // Without a result nobody can tell. That is not the same as a gap.
        require(
            !args.contains_key("options") || !one_of(state, &["missing", "partial"]),
            "result_required",
            "Options need a gap, and only a result can show one here. Cite the ref in \
             check_history.json or a run you read. Without one, say unknown and leave the options \
             out.",
        )?;
        state = &unknown_state;
    }
    if let Some(offered) = args.get("options") {
        require(
            one_of(state, &["missing", "partial"]),
            "options_need_a_gap",
            "",
        )?;
        options(p, offered, asked.as_deref())?;
    }
    let source = match starter.as_ref().and_then(Value::as_str) {
        Some(s) => s.to_string(),
        None => corrections::subject(&name, prior.as_ref())?,
    };
    require(
        !args.contains_key("objectives") || source == outcome::QUESTION,
        "invalid_answer",
        &format!("objectives goes with {}.", outcome::QUESTION),
    )?;
    if let Some(note) = args.get("ask_client") {
        text_named(note, 300, "invalid_answer", "ask_client")?;
    }
    let why = text_named(&args["why"], 600, "invalid_answer", "why")?;
    let mut data = json!({
        "project": project, "area": area, "question": name, "state": state, "why": why,
        "importance": importance, "evidence": evidence, "respondent_kind": respondent,
        "pins": pins, "risks": context.risks,
        "signals": signals(&leads(
            &source,
            &tools(context.records)?,
            &host_settings::leads(&host_settings::current(c, p)?)?,
        )),
    });
    if starting {
        data["starting"] = json!(true);
    }
    if let Some(ask) = &ask {
        data["ask"] = json!(ask);
    }
    if let Some(starter) = &starter {
        data["replaces"] = starter.clone();
    }
    if let Some(note) = args.get("ask_client")
        && !note.is_null()
    {
        data["ask_client"] = note.clone();
    }
    if one_of(state, &["missing", "partial"]) {
        let offered = match args.get("options") {
            Some(v) => v.clone(),
            None => py::get(prior_or, "options", &Value::Null)?.clone(),
        };
        if py::truthy(&offered) {
            data["options"] = offered;
        }
    }
    let objectives = match args.get("objectives") {
        Some(names) => outcome::listed(c, p, names)?,
        None => py::get(prior_or, "objectives", &Value::Null)?.clone(),
    };
    // What the owner picked stays, whoever looks again.
    let picked = py::get(prior_or, "picked", &Value::Null)?.clone();
    for (field, value) in [("objectives", objectives), ("picked", picked)] {
        if py::truthy(&value) {
            data[field] = value;
        }
    }
    let before = py::get(prior_or, "replaces", &Value::Null)?.clone();
    let starter_value = starter.clone().unwrap_or(Value::Null);
    let fetch = |q: &Value| -> Result<Option<Value>, Error> {
        if py::truthy(q) && !py::eq(&starter_value, &before) {
            corrections::stored_answer(c, project, q)
        } else {
            Ok(None)
        }
    };
    let old = fetch(&before)?;
    let new = fetch(&starter_value)?;
    // A starting question that comes back takes its own decision with it.
    let own = match &old {
        Some(o)
            if py::truthy(o)
                && py::eq(
                    py::get(o, "choice", &Value::Null)?,
                    py::get(prior_or, "choice", &Value::Null)?,
                ) =>
        {
            None
        }
        _ => prior.as_ref(),
    };
    if let Some(choice) = decision(c, &area, state, context.risks, &[own, new.as_ref()])? {
        data["choice"] = choice;
    }
    // What a person said about a starting question also speaks to the one that takes its place.
    let replaced = match &starter {
        Some(q) if py::truthy(q) => corrections::stored_answer(c, project, q)?,
        _ => None,
    };
    let (data, spoken) = corrections::carry(prior.as_ref(), &data, replaced.as_ref())?;
    let Value::Object(data) = data else {
        return Err(Error::raised("TypeError"));
    };
    let saved = c.put(KIND, &key(project, name_value)?, &data, expected(a)?)?;
    if py::truthy(&spoken) {
        corrections::pass_on(c, replaced.as_ref(), &|record: &Value| {
            let mut out = record.clone();
            out["said"] = corrections::kept(Some(record), &spoken)?;
            Ok(out)
        })?;
    }
    Ok(saved)
}

const KEEPS: &str =
    "Show that no check which ran before a release was removed, runs later or runs less often";

/// `_pipeline(c, p, offer, checks)`: what the ticket says about the project's own pipeline.
/// `checks`: the question is about how its checks do.
///
/// The chosen level decides, not what the agent called its own offer. Without a choice every check
/// comes first.
fn pipeline(
    c: &Store,
    p: &Value,
    offer: &Value,
    checks: bool,
) -> Result<(String, Vec<String>), Error> {
    let chosen = match super::assurance::settings_of(c, p)? {
        Some(s) if py::truthy(&s) => py::get(&s, "tier", &Value::Null)?.clone(),
        _ => Value::Null,
    };
    let looser = is(&chosen, "prototype") || is(&chosen, "standard");
    let effect = py::get(offer, "effect", &Value::Null)?;
    let mut says = String::new();
    let mut shows: Vec<String> = Vec::new();
    if checks {
        // One that an older version recorded does not say what it does. Then it may let a check
        // wait.
        require(
            looser || is(effect, "same"),
            "level_keeps_every_check",
            if !py::truthy(&chosen) {
                "This lets a check wait or run less often, or does not say so. The owner first \
                 chooses a level that allows it with assurance.configure."
            } else {
                "The chosen level runs every check before a release. Pick an option that keeps them \
                 all."
            },
        )?;
        let said = questions::EFFECTS
            .iter()
            .find(|(k, _)| is(effect, k))
            .map_or("what it does to the checks is not said", |(_, v)| *v);
        says = format!(
            " This changes the project's own pipeline: {said}. Checks for security, payments and \
             sign-in stay before the release, and no other check changes. If the code host does not \
             let the factory change pipeline files, hand the finished change to a person. Do not ask \
             for wider access."
        );
        shows = vec![
            "Name every check that ran before a release earlier and say when each one runs now"
                .to_string(),
            "Compare several real runs from before and after the change: how long a change waits \
             and what failed"
                .to_string(),
            "Show that a change with a planted fault is still stopped, or is noticed after the \
             release if that check now runs later"
                .to_string(),
        ];
    }
    if !looser {
        says.push_str(
            " Every check that runs before a release keeps running there, as often as now. If this \
             cannot be done that way, stop and say so. Only the owner can choose a level that allows \
             less.",
        );
        shows.push(KEEPS.to_string());
    }
    Ok((says, shows))
}

/// `work.submit(c, a, keeps_checks=...)`.
fn work_submit(c: &mut Store, a: &Value, keeps_checks: Value) -> Result<Value, Error> {
    super::work::submit(
        c,
        a,
        &super::work::Submit {
            keeps_checks,
            ..Default::default()
        },
    )
}

/// `choose(c, p, a, risks)`: record the client's pick. It opens unapproved work and changes
/// nothing else.
pub fn choose(
    c: &mut Store,
    p: &Value,
    a: &Value,
    risks: &BTreeSet<String>,
    areas: &Value,
) -> Result<Value, Error> {
    let Value::Object(args) = a else {
        return Err(Error::raised("TypeError"));
    };
    let allowed = [
        "project",
        "question",
        "option",
        "expected",
        "why",
        "respondent_kind",
    ];
    let unknown = json!("unknown");
    let respondent = args.get("respondent_kind").unwrap_or(&unknown);
    require(
        ["question", "option", "expected"]
            .iter()
            .all(|k| args.contains_key(*k))
            && args.keys().all(|k| allowed.contains(&k.as_str()))
            && is_int(&args["expected"])
            && one_of(respondent, &PEOPLE),
        "invalid_choice",
        "",
    )?;
    require(args["question"].is_string(), "invalid_question", "")?;
    let project = py::at(p, "id")?;
    let record = c.need(KIND, &key(project, &args["question"])?)?;
    let record = corrections::recall(c, Some(record))?.unwrap_or(Value::Null);
    require(
        py::eq(py::at(&record, "rev")?, &args["expected"]),
        "stale_revision",
        "",
    )?;
    require(
        !replacing(c, p, &args["question"], None)?,
        "question_replaced",
        "",
    )?;
    // Go by what the report shows, which includes what a person said since.
    let mut shown = None;
    for q in py::iterate(py::at(
        py::value::getitem_value(areas, py::at(&record, "area")?)?,
        "questions",
    )?)? {
        if py::eq(py::at(&q, "id")?, py::at(&record, "question")?) {
            shown = Some(py::at(&q, "state")?.clone());
            break;
        }
    }
    // `next(...)` without a default.
    let shown = shown.ok_or_else(|| Error::raised("StopIteration"))?;
    require(
        one_of(py::at(&record, "state")?, &["missing", "partial"])
            && !one_of(&shown, &["covered", "not_needed"]),
        "no_open_gap",
        "",
    )?;
    let empty = json!({});
    let prior = py::get(&record, "choice", &empty)?;
    let ticket_text = match py::get(prior, "ticket", &json!(""))? {
        Value::String(s) => s.clone(),
        other => py::str(other),
    };
    require(!open(c, prior)?, "choice_in_progress", &ticket_text)?;
    let mut all_risks: BTreeSet<String> = risks.clone();
    for r in py::iterate(py::at(&record, "risks")?)? {
        all_risks.insert(
            r.as_str()
                .ok_or_else(|| Error::new(FALLBACK, "risk is not text"))?
                .to_string(),
        );
    }
    let mut choice = json!({
        "option": args["option"], "at": now(), "respondent_kind": respondent, "risks": all_risks,
    });
    if let Some(why) = args.get("why") {
        choice["why"] = json!(text_value(why, 600, "invalid_choice")?);
    }
    let mut offer: Option<Value> = None;
    for o in py::iterate(py::get(&record, "options", &json!([]))?)? {
        if py::eq(py::at(&o, "id")?, &args["option"]) {
            offer = Some(o);
            break;
        }
    }
    let offer = offer.filter(py::truthy);
    require(
        offer.is_some() || is(&args["option"], "none"),
        "unknown_option",
        "",
    )?;
    let mut record = record;
    let empty_measure = json!({});
    let measure = match &offer {
        Some(o) => py::get(o, "measure", &empty_measure)?.clone(),
        None => empty_measure.clone(),
    };
    if let Some(offer) = offer.as_ref().filter(|_| measure.get("baseline").is_some()) {
        let objective = outcome::accept(c, p, offer)?;
        choice["offer"] = offer.clone();
        choice["objective"] = objective.clone();
        let mut picked = py::iterate(py::get(&record, "picked", &json!([]))?)?;
        picked.push(objective);
        record["picked"] = json!(picked);
    } else if let Some(offer) = offer {
        let question = py::at(&record, "question")?;
        let checks = questions::RESULTS
            .contains(&corrections::subject(&py::str(question), Some(&record))?.as_str());
        let (mut extra, mut shows) = pipeline(c, p, &offer, checks)?;
        if !checks {
            shows.insert(
                0,
                "Show the result on this project, including a bad case that is stopped where one \
                 applies"
                    .to_string(),
            );
        }
        if offer.get("measure").is_some() {
            extra.push_str(&format!(
                " Find today's value first. Then offer this measure again with it as baseline: {}",
                canonical(&offer["measure"]).map_err(|_| Error::raised("ValueError"))?
            ));
        }
        let ask = match py::get(&record, "ask", &Value::Null)? {
            v if py::truthy(v) => py::str(v),
            _ => {
                let q = question
                    .as_str()
                    .and_then(questions::question)
                    .ok_or_else(|| Error::raised("KeyError"))?;
                q.ask.to_string()
            }
        };
        let spending = match py::at(&offer, "spending")?.as_str() {
            Some("required") => {
                " This option needs spending. Get that approved separately before any cost."
            }
            Some("unknown") => " Establish the cost first. Get any spending approved separately.",
            _ => "",
        };
        let concat = |a: &Value, b: &str| -> Result<String, Error> {
            match a {
                Value::String(s) => Ok(format!("{s}{b}")),
                _ => Err(Error::raised("TypeError")),
            }
        };
        let task = work_submit(
            c,
            &json!({
                "project": project, "kind": "guardrail", "source": "guardrail.choose",
                "dedup": hash(&json!(["guardrail", project, question, py::at(&record, "rev")?, offer]))?,
                "title": py::at(&offer, "title")?,
                "value": format!("{ask} {}", concat(py::at(&record, "why")?, "")?),
                "instructions": format!("Tradeoffs: {}{extra}", concat(py::at(&offer, "tradeoffs")?, spending)?),
                "acceptance": shows.iter().cloned().chain([
                    format!("Record the answer to {} again with evidence from the result", concat(question, "")?),
                ]).collect::<Vec<_>>(),
                "scope": [], "authorized": false,
            }),
            // The factory picks one by itself only in its tick (faster_checks, Python's), so this
            // is "chosen", never "picked". Another agent has to find that it checks as much.
            if checks && py::eq(py::get(&offer, "effect", &Value::Null)?, &json!("same")) {
                json!("chosen")
            } else {
                Value::Null
            },
        )?;
        choice["offer"] = offer;
        choice["ticket"] = py::at(&task, "id")?.clone();
    }
    let mut data = record.clone();
    data["choice"] = choice;
    let Value::Object(data) = data else {
        return Err(Error::raised("TypeError"));
    };
    let id = py::at(&record, "id")?
        .as_str()
        .ok_or_else(|| Error::new(FALLBACK, "record id is not text"))?
        .to_string();
    let rev = py::at(&record, "rev")?
        .as_i64()
        .ok_or_else(|| Error::new(FALLBACK, "revision beyond 64 bits"))?;
    c.put(KIND, &id, &data, Some(rev))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{check, vectors};

    /// `key` against `vectors/port_y.json` (recorded by `vectors/gen_port_y.py`).
    #[test]
    fn key_matches_python() {
        let mut seen = 0;
        for case in vectors("port_y") {
            if case["fn"] == "guardrail_answers.key" {
                check(
                    &case,
                    key(&case["args"][0], &case["args"][1]).map(Value::String),
                );
                seen += 1;
            }
        }
        assert_eq!(seen, 2);
    }
}
