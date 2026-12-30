//! `engine/intent_sources.py`: policy-selected observations. Read pinned Git objects only, never
//! check out source. Helpers only: `intent` calls `validate`, `valid` and `observations`.
//!
//! The source budget uses the monotonic clock, as Python's `time.monotonic()`.

use super::guidance_facts::{parse as parse_json, parts as pointer_parts};
use super::quality_git::PRIVATE;
use crate::py;
use crate::pylib::json::J;
use crate::pylib::printable::isprintable;
use crate::pylib::text;
use mw_core::sha256_hex;
use mw_store::{Error, require};
use serde_json::{Map, Value, json};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

pub const MAX_FILE: i64 = 256 * 1024;
pub const MAX_TOTAL: i64 = 2 * 1024 * 1024;
pub const MAX_SECONDS: u64 = 10;
pub const MAX_INTEGER: i64 = (1 << 53) - 1;
const INVALID: &str = "invalid_intent_source";

fn invalid() -> Error {
    Error::new(INVALID, "")
}

fn text_ok(value: Option<&Value>, limit: usize) -> bool {
    matches!(value, Some(Value::String(s)) if s.chars().count() <= limit && isprintable(s))
}

/// `valid(kind, value)`: validate answers and observed values using identical scalar constraints.
pub fn valid(kind: &Value, value: &Value) -> bool {
    match kind.as_str() {
        Some("integer") => value
            .as_i64()
            .is_some_and(|i| (-MAX_INTEGER..=MAX_INTEGER).contains(&i)),
        Some("boolean") => value.is_boolean(),
        Some("string") => {
            text_ok(Some(value), 512) && value.as_str().is_some_and(|s| !text::strip(s).is_empty())
        }
        _ => false,
    }
}

fn identifier(name: Option<&Value>) -> bool {
    let Some(Value::String(s)) = name else {
        return false;
    };
    let mut chars = s.chars();
    text_ok(name, 100)
        && !s.contains("..")
        && chars.next().is_some_and(|c| c.is_ascii_alphanumeric())
        && chars.all(|c| c.is_ascii_alphanumeric() || "_.-".contains(c))
}

fn path_ok(path: Option<&Value>) -> bool {
    let Some(Value::String(s)) = path else {
        return false;
    };
    text_ok(path, 320)
        && !s.contains('\\')
        && !s.contains(':')
        && s.split('/')
            .all(|p| !matches!(text::lower(p).as_str(), "" | "." | ".." | ".git"))
}

/// `set(d) == keys` for a dict.
fn keys_are(d: &Map<String, Value>, keys: &[&str]) -> bool {
    d.len() == keys.len() && keys.iter().all(|k| d.contains_key(*k))
}

fn pointer(s: &str) -> J {
    J::Str(s.as_bytes().to_vec())
}

/// `validate(field)`.
pub fn validate(field: &Value) -> Result<(), Error> {
    let ok = match field {
        Value::Object(m) => {
            m.keys()
                .all(|k| matches!(k.as_str(), "type" | "label" | "sources"))
                && matches!(
                    m.get("type").and_then(Value::as_str),
                    Some("integer" | "boolean" | "string")
                )
                && text_ok(m.get("label"), 512)
                && m.get("label")
                    .and_then(Value::as_str)
                    .is_some_and(|s| !text::strip(s).is_empty())
        }
        _ => false,
    };
    require(ok, INVALID, "")?;
    let empty = json!([]);
    let sources = field.get("sources").unwrap_or(&empty);
    let Value::Array(sources) = sources else {
        return Err(invalid());
    };
    require(sources.len() <= 16, INVALID, "")?;
    for source in sources {
        let Value::Object(s) = source else {
            return Err(invalid());
        };
        require(
            identifier(s.get("repo")) && path_ok(s.get("path")),
            INVALID,
            "",
        )?;
        if let Some(p) = s.get("pointer") {
            require(
                keys_are(s, &["repo", "path", "pointer"]) && text_ok(Some(p), 512),
                INVALID,
                "",
            )?;
            let p = p.as_str().unwrap_or_default();
            pointer_parts(&pointer(p)).map_err(|_| invalid())?;
        } else {
            let ok = keys_are(s, &["repo", "path", "before", "after"])
                && ["before", "after"].iter().all(|k| text_ok(s.get(*k), 256))
                && (py::truthy(&s["before"]) || py::truthy(&s["after"]));
            require(ok, INVALID, "")?;
        }
    }
    Ok(())
}

/// The exceptions `observations` tells apart: an engine error, a timeout, or an OS, value or type
/// error.
#[derive(Debug)]
enum Failure {
    Engine(Error),
    Timeout,
    Unavailable,
}

impl From<Error> for Failure {
    fn from(e: Error) -> Self {
        Failure::Engine(e)
    }
}

/// `_git(directory, deadline, *args, data=b"")`.
fn git(
    directory: &Path,
    deadline: Instant,
    args: &[&str],
    data: &[u8],
) -> Result<Vec<u8>, Failure> {
    let path = std::env::var_os("PATH").ok_or_else(|| Error::raised("KeyError"))?;
    let left = deadline.saturating_duration_since(Instant::now());
    require(!left.is_zero(), "source_budget", "")?;
    let mut git_dir = std::ffi::OsString::from("--git-dir=");
    git_dir.push(directory.as_os_str());
    let mut child = Command::new("git")
        .arg("--no-replace-objects")
        .arg(git_dir)
        .args([
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
        ])
        .args(args)
        .env_clear()
        .env("PATH", path)
        .env("GIT_OPTIONAL_LOCKS", "0")
        .env("GIT_NO_LAZY_FETCH", "1")
        .env("GIT_CONFIG_GLOBAL", "/dev/null")
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_ALLOW_PROTOCOL", "")
        .env("GIT_LITERAL_PATHSPECS", "1")
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("LC_ALL", "C")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| Failure::Unavailable)?;
    let mut pipe = child.stdin.take().expect("stdin");
    let input = data.to_vec();
    // A child may exit without reading its input; Python ignores the broken pipe too.
    let writer = std::thread::spawn(move || {
        let _ = pipe.write_all(&input);
    });
    let mut out = child.stdout.take().expect("stdout");
    let reader = std::thread::spawn(move || {
        let mut b = Vec::new();
        let _ = out.read_to_end(&mut b);
        b
    });
    let stop = Instant::now() + left;
    let status = loop {
        match child.try_wait() {
            Err(_) => return Err(Failure::Unavailable),
            Ok(Some(status)) => break status,
            Ok(None) if Instant::now() >= stop => {
                let _ = child.kill();
                let _ = child.wait();
                let _ = writer.join();
                let _ = reader.join();
                return Err(Failure::Timeout);
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(2)),
        }
    };
    let _ = writer.join();
    let stdout = reader.join().unwrap_or_default();
    require(status.code() == Some(0), "source_unavailable", "")?;
    Ok(stdout)
}

/// `str(Path(s))`: repeated and trailing slashes and `.` parts removed (`..` kept).
fn pure_path(s: &str) -> PathBuf {
    if s.is_empty() {
        return PathBuf::from(".");
    }
    let lead = if s.starts_with("//") && !s.starts_with("///") {
        "//"
    } else if s.starts_with('/') {
        "/"
    } else {
        ""
    };
    let parts: Vec<&str> = s
        .split('/')
        .filter(|p| !p.is_empty() && *p != ".")
        .collect();
    let joined = format!("{lead}{}", parts.join("/"));
    PathBuf::from(if joined.is_empty() {
        ".".into()
    } else {
        joined
    })
}

fn is_symlink(p: &Path) -> bool {
    std::fs::symlink_metadata(p).is_ok_and(|m| m.file_type().is_symlink())
}

/// `_pin(root, branch, deadline)`.
fn pin(
    root: &Value,
    branch: Option<&Value>,
    deadline: Instant,
) -> Result<(PathBuf, String), Failure> {
    let Value::String(root) = root else {
        // `Path(root)` of anything but a string raises TypeError.
        return Err(Failure::Unavailable);
    };
    let root = pure_path(root);
    let dot_git = root.join(".git");
    require(
        root.is_absolute()
            && !is_symlink(&root)
            && root.is_dir()
            && !is_symlink(&dot_git)
            && identifier(branch),
        "source_unavailable",
        "",
    )?;
    let directory = if dot_git.is_dir() { dot_git } else { root };
    let branch = branch.and_then(Value::as_str).unwrap_or_default();
    let reference = format!("refs/heads/{branch}^{{commit}}");
    let out = git(
        &directory,
        deadline,
        &["rev-parse", "--verify", "--end-of-options", &reference],
        b"",
    )?;
    let rev = strip(&out);
    let hex = |b: &[u8]| b.iter().all(|c| matches!(c, b'0'..=b'9' | b'a'..=b'f'));
    require(
        (rev.len() == 40 || rev.len() == 64) && hex(rev),
        "source_unavailable",
        "",
    )?;
    Ok((directory, String::from_utf8_lossy(rev).into_owned()))
}

/// `bytes.strip()`.
fn strip(b: &[u8]) -> &[u8] {
    let space = |c: &u8| matches!(c, b' ' | b'\t' | b'\n' | b'\r' | b'\x0b' | b'\x0c');
    let start = b.iter().position(|c| !space(c)).unwrap_or(b.len());
    let end = b.iter().rposition(|c| !space(c)).map_or(start, |i| i + 1);
    &b[start..end]
}

/// `bytes.split()`.
fn fields(b: &[u8]) -> Vec<&[u8]> {
    b.split(|c| matches!(c, b' ' | b'\t' | b'\n' | b'\r' | b'\x0b' | b'\x0c'))
        .filter(|p| !p.is_empty())
        .collect()
}

/// A file's text or why it has none.
type Entry = (Option<String>, Option<&'static str>);

/// `_read(directory, rev, paths, remaining, deadline)`: exact pathspecs for metadata, then only
/// approved raw blob IDs.
fn read(
    directory: &Path,
    rev: &str,
    paths: &[String],
    mut remaining: i64,
    deadline: Instant,
) -> Result<(HashMap<String, Entry>, i64), Failure> {
    let mut files: HashMap<String, Entry> = HashMap::new();
    let mut wanted: Vec<&str> = Vec::new();
    for path in paths {
        if PRIVATE.search(path).is_some() {
            files.insert(path.clone(), (None, Some("skipped")));
        } else {
            wanted.push(path);
        }
    }
    if wanted.is_empty() {
        return Ok((files, remaining));
    }
    let mut args = vec!["ls-tree", "-lz", "--full-tree", rev, "--"];
    args.extend(wanted.iter().copied());
    let meta = git(directory, deadline, &args, b"")?;
    let mut blobs: Vec<(String, Vec<u8>, i64)> = Vec::new();
    let mut rows: Vec<&[u8]> = meta.split(|b| *b == 0).collect();
    rows.pop();
    for row in rows {
        let tab = row
            .iter()
            .position(|b| *b == b'\t')
            .ok_or(Failure::Unavailable)?;
        let (attributes, raw_path) = (&row[..tab], &row[tab + 1..]);
        let path = std::str::from_utf8(raw_path)
            .map_err(|_| Failure::Unavailable)?
            .to_string();
        let parts = fields(attributes);
        let [mode, kind, oid, size] = parts[..] else {
            return Err(Failure::Unavailable);
        };
        require(
            wanted.contains(&path.as_str()) && !files.contains_key(&path),
            "source_unavailable",
            "",
        )?;
        if !matches!(mode, b"100644" | b"100755") || kind != b"blob" {
            files.insert(path, (None, Some("skipped")));
            continue;
        }
        let size: i64 = std::str::from_utf8(size)
            .ok()
            .and_then(|s| s.parse().ok())
            .ok_or(Failure::Unavailable)?;
        if size > MAX_FILE.min(remaining) {
            files.insert(path, (None, Some("source_budget")));
        } else {
            remaining -= size;
            blobs.push((path.clone(), oid.to_vec(), size));
            files.insert(path, (None, Some("source_unavailable")));
        }
    }
    if !blobs.is_empty() {
        let mut input = Vec::new();
        for (_, oid, _) in &blobs {
            input.extend_from_slice(oid);
            input.push(b'\n');
        }
        let buf = git(directory, deadline, &["cat-file", "--batch"], &input)?;
        let mut offset = 0usize;
        for (path, oid, size) in &blobs {
            let mut header = oid.clone();
            header.extend_from_slice(format!(" blob {size}\n").as_bytes());
            require(
                buf.get(offset..)
                    .is_some_and(|rest| rest.starts_with(&header)),
                "source_unavailable",
                "",
            )?;
            offset += header.len();
            let size = *size as usize;
            let end = (offset + size).min(buf.len());
            let data = &buf[offset.min(end)..end];
            offset += size + 1;
            let entry = if data.contains(&0) {
                (None, Some("skipped"))
            } else {
                match std::str::from_utf8(data) {
                    Ok(s) => (Some(s.to_string()), None),
                    Err(_) => (None, Some("skipped")),
                }
            };
            files.insert(path.clone(), entry);
        }
        require(offset == buf.len(), "source_unavailable", "")?;
    }
    Ok((files, remaining))
}

/// What a selector found: a decoded JSON node or a literal.
enum Found {
    Node(J),
    Value(Value),
}

/// `_literal(text, source, kind)`.
fn literal(
    text: &str,
    source: &Map<String, Value>,
    kind: &Value,
) -> (Option<Found>, Option<&'static str>) {
    let before = source["before"].as_str().unwrap_or_default();
    let after = source["after"].as_str().unwrap_or_default();
    let mut found: Option<String> = None;
    for line in py::splitlines(text) {
        let Some(pos) = line.find(before) else {
            continue;
        };
        if before.is_empty() && !line.contains(after) {
            continue;
        }
        if found.is_some() {
            return (None, Some("ambiguous"));
        }
        let start = pos + before.len();
        let stop = if after.is_empty() {
            line.len()
        } else {
            match line[start..].find(after) {
                Some(i) => start + i,
                None => return (None, Some("invalid")),
            }
        };
        // Distinguish delimiters repeated within one line from a single
        // quoted value whose opening and closing markers are identical.
        if !before.is_empty()
            && (line[start..stop].contains(before) || line[stop + after.len()..].contains(before))
        {
            return (None, Some("ambiguous"));
        }
        found = Some(text::strip(&line[start..stop]).to_string());
    }
    let Some(found) = found else {
        return (None, Some("absent"));
    };
    let integer = {
        let digits = found.strip_prefix(['+', '-']).unwrap_or(&found);
        !digits.is_empty() && digits.len() <= 16 && digits.bytes().all(|b| b.is_ascii_digit())
    };
    let lowered = text::lower(&found);
    let value = if kind.as_str() == Some("integer") && integer {
        match found.parse::<i64>() {
            Ok(i) => json!(i),
            Err(_) => json!(found),
        }
    } else if kind.as_str() == Some("boolean") && matches!(lowered.as_str(), "true" | "false") {
        json!(lowered == "true")
    } else {
        json!(found)
    };
    (Some(Found::Value(value)), None)
}

/// `_json(text, pointer)`.
fn json_pointer(text: &str, selector: &str) -> (Option<Found>, Option<&'static str>) {
    let Ok(mut node) = parse_json(text) else {
        return (None, Some("invalid"));
    };
    let Ok(keys) = pointer_parts(&pointer(selector)) else {
        return (None, Some("invalid"));
    };
    for key in keys {
        let next = match &node {
            J::Dict(pairs) => pairs
                .iter()
                .rev()
                .find(|(k, _)| *k == key)
                .map(|(_, v)| v.clone()),
            J::List(items) => {
                let index = key == b"0"
                    || (matches!(key.first(), Some(b'1'..=b'9'))
                        && key.len() <= 8
                        && key.iter().all(u8::is_ascii_digit));
                let at = if index {
                    std::str::from_utf8(&key)
                        .ok()
                        .and_then(|s| s.parse::<usize>().ok())
                } else {
                    None
                };
                at.and_then(|i| items.get(i).cloned())
            }
            _ => None,
        };
        match next {
            Some(n) => node = n,
            None => return (None, Some("absent")),
        }
    }
    (Some(Found::Node(node)), None)
}

/// The scalar Python value of a decoded node, when it can pass `valid`: an int within 64 bits, a
/// bool or a string without lone surrogates. Anything else never passes.
fn scalar(found: Found) -> Option<Value> {
    match &found {
        Found::Value(v) => Some(v.clone()),
        Found::Node(J::Bool(b)) => Some(json!(*b)),
        Found::Node(J::Int(n)) => n.as_i64().map(|i| json!(i)),
        Found::Node(J::Str(s)) => String::from_utf8(s.clone()).ok().map(Value::String),
        Found::Node(_) => None,
    }
}

/// `observations(project, fields)`: one projection per configured selector. A gap conveys no
/// authority.
pub fn observations(project: &Value, fields: &Value) -> Result<Vec<Value>, Error> {
    let Value::Object(fields) = fields else {
        return Err(invalid());
    };
    require(fields.len() <= 64, INVALID, "")?;
    let mut grouped: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    let mut requests: Vec<(String, Value, Map<String, Value>)> = Vec::new();
    for (name, field) in fields {
        validate(field)?;
        if let Some(Value::Array(sources)) = field.get("sources") {
            for source in sources {
                require(requests.len() < 128, INVALID, "")?;
                let s = source.as_object().cloned().unwrap_or_default();
                let repo = s["repo"].as_str().unwrap_or_default().to_string();
                let path = s["path"].as_str().unwrap_or_default().to_string();
                requests.push((name.clone(), field["type"].clone(), s));
                grouped.entry(repo).or_default().insert(path);
            }
        }
    }
    let deadline = Instant::now() + Duration::from_secs(MAX_SECONDS);
    let mut remaining = MAX_TOTAL;
    type Snapshot = (Option<String>, HashMap<String, Entry>, String);
    let mut snapshots: HashMap<String, Snapshot> = HashMap::new();
    let empty = json!({});
    for (repo, paths) in &grouped {
        let mirrors = py::get_default(project, "mirrors", &empty)?;
        let root = py::get_opt(mirrors, repo)?.cloned().unwrap_or(Value::Null);
        let mut rev: Option<String> = None;
        let attempt = (|| -> Result<(HashMap<String, Entry>, i64), Failure> {
            require(py::truthy(&root), "missing_repository", "")?;
            let (directory, pinned) = pin(&root, py::get_opt(project, "branch")?, deadline)?;
            rev = Some(pinned.clone());
            let paths: Vec<String> = paths.iter().cloned().collect();
            read(&directory, &pinned, &paths, remaining, deadline)
        })();
        let snapshot = match attempt {
            Ok((files, left)) => {
                remaining = left;
                (rev, files, "absent".to_string())
            }
            Err(Failure::Engine(e)) if py::is_error(&e) => (rev, HashMap::new(), e.code),
            Err(Failure::Engine(e)) if raised_os_value_or_type(&e) => {
                (rev, HashMap::new(), "source_unavailable".into())
            }
            Err(Failure::Engine(e)) if py::raised(&e, "TimeoutExpired") => {
                (rev, HashMap::new(), "source_budget".into())
            }
            Err(Failure::Engine(e)) => return Err(e),
            Err(Failure::Timeout) => (rev, HashMap::new(), "source_budget".into()),
            Err(Failure::Unavailable) => (rev, HashMap::new(), "source_unavailable".into()),
        };
        snapshots.insert(repo.clone(), snapshot);
    }
    let mut rows = Vec::new();
    for (name, kind, source) in requests {
        let repo = source["repo"].as_str().unwrap_or_default();
        let path = source["path"].as_str().unwrap_or_default();
        let (rev, files, default) = &snapshots[repo];
        let (text, mut gap): (Option<String>, Option<String>) = match files.get(path) {
            Some((t, g)) => (t.clone(), g.map(str::to_string)),
            None => (None, Some(default.clone())),
        };
        let mut row = Map::new();
        row.insert("field".into(), json!(name));
        row.insert("repo".into(), json!(repo));
        row.insert("path".into(), json!(path));
        row.insert("revision".into(), json!(rev));
        if gap.as_deref().is_none_or(str::is_empty) {
            let text = text.unwrap_or_default();
            row.insert("content".into(), json!(sha256_hex(text.as_bytes())));
            if Instant::now() >= deadline {
                gap = Some("source_budget".into());
            } else {
                let (value, found_gap) = match source.get("pointer") {
                    Some(p) => json_pointer(&text, p.as_str().unwrap_or_default()),
                    None => literal(&text, &source, &kind),
                };
                gap = found_gap.map(str::to_string);
                if gap.is_none() {
                    match value.and_then(scalar) {
                        Some(v) if valid(&kind, &v) => {
                            row.insert("value".into(), v);
                        }
                        _ => gap = Some("invalid".into()),
                    }
                }
            }
        }
        if let Some(g) = gap.filter(|g| !g.is_empty()) {
            row.insert("gap".into(), json!(g));
        }
        rows.push(Value::Object(row));
    }
    Ok(rows)
}

/// `except (OSError, ValueError, TypeError)`.
fn raised_os_value_or_type(e: &Error) -> bool {
    ["OSError", "ValueError", "TypeError"]
        .iter()
        .any(|c| py::raised(e, c))
}
