//! Port of `engine/agents.py`: bounded child clients. Project code and untrusted agents never get a
//! mount of controller state.
//!
//! Owner of `profile.*`, `workspace.*`, `logs`, `shell.clone` and `preview`. `handle` also serves
//! `worker.heartbeat`, `worker.pull` and `worker.return` for `worker_transfer`, which owns them and
//! calls this module's `handle` (Python's `agents.handle`). `launch`, `restore`, `snapshot`,
//! `commission` and `qualified` are helpers for `work` and `worker_capacity`.
//!
//! Processes run as Python runs them: the trusted offline tool (`engine/offline.py`), the preview
//! server (`engine/preview.py`) and the commissioning readback (`engine/controller.py`) are started
//! with the controller's interpreter (`sys.executable`, the `python3` found on PATH), with the same
//! arguments, environment and timeouts. `fingerprint` digests `engine/agents.py` and
//! `engine/delivery_checks.py` under the installed root, as Python digests its own module files.
//!
//! Python reads `time.monotonic()` for the durations in `checkpoint_restored` and `worker_span`
//! events and `time.time()` in `launch_budget`; so does this port, so comparison fixtures avoid them.
//!
//! Not reproduced exactly: a client answer that Python's `json.loads` parses but Rust cannot hold
//! (NaN, integers beyond 64 bits, lone surrogates) reads as unparsable in `reported_error` (no
//! reported error) and `parse` (`invalid_output`); file names that are not UTF-8 send the request
//! to Python (`tree`).

use super::Owner;
use super::delivery_checks as checks;
use super::github_app::{pure_path, realpath};
use super::replay_bundle::b64encode;
use super::{delivery_inputs, economy, knowledge, response_edits, scopes, worker_io};
use crate::py::{self, Dumps};
use mw_core::{canonical, digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, now, require, uid};
use serde_json::{Map, Value, json};
use std::collections::VecDeque;
use std::fs;
use std::io::{BufRead, BufReader, Write as _};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

pub const OWNER: Owner = Owner {
    module: "agents",
    ops: &[
        "profile.probe",
        "profile.inspect",
        "profile.put",
        "workspace.storage",
        "workspace.recover",
        "workspace.list",
        "logs",
        "shell.clone",
        "preview",
    ],
    calls: &[],
    handle,
};

/// `96 << 20`, the default `source_limit`.
const SOURCE_LIMIT: i64 = 96 << 20;

// ---- Python value helpers -------------------------------------------------------------------

fn at<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::at(d, key)
}

fn get<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    Ok(py::get_opt(d, key)?.unwrap_or(&Value::Null))
}

fn get_or<'a>(d: &'a Value, key: &str, default: &'a Value) -> Result<&'a Value, Error> {
    py::get_default(d, key, default)
}

fn text(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

fn truthy(v: &Value) -> bool {
    py::truthy(v)
}

fn eq(a: &Value, b: &Value) -> bool {
    py::eq(a, b)
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn dumps_canonical(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

/// `dict.items()` of a value Python iterates with `.items()`.
fn items(d: &Value) -> Result<&Map<String, Value>, Error> {
    d.as_object().ok_or_else(|| Error::raised("AttributeError"))
}

/// `Value` as a dict for `dict(x, **changes)`.
fn object(v: &Value) -> Result<Map<String, Value>, Error> {
    match v {
        Value::Object(m) => Ok(m.clone()),
        _ => Err(Error::raised("TypeError")),
    }
}

fn with(v: &Value, changes: Value) -> Result<Map<String, Value>, Error> {
    let mut m = object(v)?;
    if let Value::Object(c) = changes {
        for (k, x) in c {
            m.insert(k, x);
        }
    }
    Ok(m)
}

/// `str(x)` of a record ID, as `Context.event` does.
fn ident(v: &Value) -> String {
    py::str(v)
}

/// `c.put(kind, id, data, expected)` with Python's `expected is None or rev == expected`.
fn put_expected(
    c: &Store,
    kind: &str,
    id: &str,
    data: &Map<String, Value>,
    expected: &Value,
) -> Result<Value, Error> {
    match expected {
        Value::Null => c.put(kind, id, data, None),
        Value::Number(n) if n.as_i64().is_some() => c.put(kind, id, data, n.as_i64()),
        other => {
            require(c.in_transaction(), "unlocked", "")?;
            let rev = match c.get(kind, id)? {
                Some(r) => r.get("rev").cloned().unwrap_or(json!(0)),
                None => json!(0),
            };
            require(
                eq(&rev, other),
                "stale_revision",
                &format!("{kind} {id} at {}", py::str(&rev)),
            )?;
            c.put(kind, id, data, None)
        }
    }
}

/// `except core.Error`: an engine error, never a built-in exception or a fallback to Python.
fn is_error(e: &Error) -> bool {
    py::is_error(e)
}

fn os(e: std::io::Error) -> Error {
    py::os_error(&e)
}

/// `sys.executable`: the interpreter that runs the controller, the `python3` found on PATH.
pub fn executable() -> String {
    super::ops::which("python3").unwrap_or_default()
}

/// `int(limit)` for a storage or source limit carried as a JSON number. Anything else is left to
/// Python before any effect.
fn whole(v: &Value) -> Result<i128, Error> {
    match v {
        Value::Bool(b) => Ok(i128::from(*b)),
        Value::Number(n) => match (n.as_i64(), n.as_f64()) {
            (Some(i), _) => Ok(i128::from(i)),
            (None, Some(f)) if f.is_finite() && n.is_f64() => Ok(f.trunc() as i128),
            _ => Err(Error::new(FALLBACK, "limit outside Rust's exact range")),
        },
        _ => Err(Error::new(FALLBACK, "limit that is not a number")),
    }
}

/// A limit compared as Python compares it, but as an integer for the worker I/O helpers.
fn exact_limit(v: &Value) -> Result<i128, Error> {
    match v {
        Value::Number(n) if n.as_i64().is_some() => Ok(i128::from(n.as_i64().unwrap_or(0))),
        Value::Bool(b) => Ok(i128::from(*b)),
        _ => Err(Error::new(FALLBACK, "limit that is not an integer")),
    }
}

// ---- Files ----------------------------------------------------------------------------------

/// One path `Path(root).rglob("*")` yields, with its POSIX path relative to the root.
/// `utf8` is false when this name, or a folder above it, is not UTF-8 (`rel` is then lossy).
struct Entry {
    path: PathBuf,
    rel: String,
    utf8: bool,
}

/// `os.scandir(path)`, materialized as Python's globber does; an unreadable folder has no entries.
fn scandir(dir: &Path, rel: &str, utf8: bool) -> Result<Vec<(Entry, bool)>, Error> {
    let Ok(reader) = fs::read_dir(dir) else {
        return Ok(Vec::new());
    };
    let mut out = Vec::new();
    for entry in reader {
        let Ok(entry) = entry else { continue };
        let os_name = entry.file_name();
        let name = os_name.to_string_lossy();
        let utf8 = utf8 && os_name.to_str().is_some();
        let is_dir = entry.file_type().is_ok_and(|t| t.is_dir());
        let rel = if rel.is_empty() {
            name.to_string()
        } else {
            format!("{rel}/{name}")
        };
        out.push((
            Entry {
                path: entry.path(),
                rel,
                utf8,
            },
            is_dir,
        ));
    }
    Ok(out)
}

/// `Path(root).rglob("*")` in Python 3.14's order: the root's entries, then a stack of folders;
/// each folder taken from the stack lists the entries of each subfolder in turn and pushes it.
struct Walk {
    queue: VecDeque<Entry>,
    stack: Vec<(PathBuf, String, bool)>,
}

impl Walk {
    fn new(root: &Path) -> Result<Walk, Error> {
        let queue = scandir(root, "", true)?
            .into_iter()
            .map(|(e, _)| e)
            .collect();
        Ok(Walk {
            queue,
            stack: vec![(root.to_path_buf(), String::new(), true)],
        })
    }

    fn next(&mut self) -> Result<Option<Entry>, Error> {
        loop {
            if let Some(e) = self.queue.pop_front() {
                return Ok(Some(e));
            }
            let Some((dir, rel, utf8)) = self.stack.pop() else {
                return Ok(None);
            };
            for (entry, is_dir) in scandir(&dir, &rel, utf8)? {
                if is_dir {
                    let children = scandir(&entry.path, &entry.rel, entry.utf8)?;
                    self.queue.extend(children.into_iter().map(|(e, _)| e));
                    self.stack.push((entry.path, entry.rel, entry.utf8));
                }
            }
        }
    }
}

/// `Path(folder)`: an empty string is the current folder.
fn folder(v: &Value) -> Result<PathBuf, Error> {
    let s = text(v)?;
    Ok(PathBuf::from(if s.is_empty() { "." } else { s }))
}

/// `workspace_tree(workspace, c=c)`.
pub fn workspace_tree(workspace: &Value, c: Option<&Store>) -> Result<Value, Error> {
    let default = json!(SOURCE_LIMIT);
    tree(
        at(workspace, "paths")?,
        c,
        get_or(workspace, "source_limit", &default)?,
    )
}

/// `tree(paths, blobs, c, limit)`: `c` is given exactly when Python passes `blobs=True`.
pub fn tree(paths: &Value, c: Option<&Store>, limit: &Value) -> Result<Value, Error> {
    let mut out = Map::new();
    let mut total: u64 = 0;
    for (name, dir) in items(paths)? {
        let root = folder(dir)?;
        let mut walk = Walk::new(&root)?;
        while let Some(e) = walk.next()? {
            // `delivery_inputs.path_text(os.fsencode(...))`: no lossy name stands in for a real one.
            if !e.utf8 {
                delivery_inputs::path_text(e.path.as_os_str().as_bytes())?;
            }
            let rel = &e.rel;
            if rel == ".git" {
                continue;
            }
            let link = fs::symlink_metadata(&e.path).is_ok_and(|m| m.file_type().is_symlink());
            require(!link && !checks::PRIVATE.is_match(rel), "private_file", rel)?;
            if fs::metadata(&e.path).is_ok_and(|m| m.is_dir()) {
                continue;
            }
            let st = match fs::metadata(&e.path) {
                Ok(m) if m.is_file() && m.nlink() == 1 => m,
                _ => return Err(Error::new("unsafe_file", rel.as_str())),
            };
            total += st.len();
            require(
                py::le(&json!(total), limit)? && out.len() < 20000,
                "workspace_limit",
                "",
            )?;
            let data = fs::read(&e.path).map_err(os)?;
            require(!checks::SECRET.is_match(&data), "private_file", rel)?;
            let h = match c {
                Some(c) => c.blob(&data)?,
                None => sha256_hex(&data),
            };
            let executable = fs::metadata(&e.path).map_err(os)?.mode() & 0o111 != 0;
            out.insert(format!("{name}/{rel}"), json!([h, executable]));
        }
    }
    Ok(Value::Object(out))
}

/// `delivery.validate(w)`.
fn delivery_validate(w: &Value) -> Result<(), Error> {
    super::delivery::validate(w, None)
}

/// `delivery.source(project, pins)`: `{name: (mode, data)}`.
fn delivery_source(project: &Value, pins: &Value) -> Result<Vec<(String, i64, Vec<u8>)>, Error> {
    super::delivery::source(project, pins)
}

pub fn snapshot(c: &mut Store, t: &Value, x: &Value) -> Result<String, Error> {
    let w = c.need_value("workspace", at(x, "id")?)?;
    let wid = at(&w, "id")?;
    for (repo, path) in items(at(&w, "paths")?)? {
        let resolved = realpath(text(path)?)?;
        let expected = pure_path(&format!(
            "{}/workspaces/{}/{repo}",
            c.home.to_string_lossy(),
            text(wid)?
        ));
        if pure_path(&resolved) != expected {
            return Err(Error::new("workspace_changed", ""));
        }
    }
    delivery_validate(&w)?;
    let files = workspace_tree(&w, Some(c))?;
    require(
        eq(&files, &workspace_tree(&w, None)?),
        "changing_workspace",
        "",
    )?;
    delivery_validate(&w)?;
    let id = uid();
    let mut data = Map::new();
    data.insert("attempt".into(), at(x, "id")?.clone());
    data.insert("ticket".into(), at(t, "id")?.clone());
    data.insert("digest".into(), json!(hash(&files)?));
    data.insert("files".into(), files);
    data.insert("bases".into(), at(&w, "bases")?.clone());
    data.insert("intent".into(), at(x, "intent")?.clone());
    let project = c.need_value("project", at(t, "project")?)?;
    data.insert("recipe".into(), at(&project, "policy")?.clone());
    data.insert("context".into(), at(x, "context")?.clone());
    data.insert("budget".into(), at(at(x, "route")?, "limits")?.clone());
    data.insert("candidate".into(), get(&w, "candidate")?.clone());
    let none = json!([]);
    data.insert("evidence".into(), get_or(t, "evidence", &none)?.clone());
    data.insert("next".into(), json!("revalidate before publishing"));
    let cp = c.put("checkpoint", &id, &data, None)?;
    Ok(text(at(&cp, "id")?)?.to_string())
}

/// `name.split("/", 1)` unpacked into two names: ValueError without a slash.
fn split_name(name: &str) -> Result<(&str, &str), Error> {
    name.split_once('/')
        .ok_or_else(|| Error::raised("ValueError"))
}

/// `PurePosixPath(rel)`: `.is_absolute()` and `".." in .parts`.
fn unsafe_rel(rel: &str) -> bool {
    rel.starts_with('/') || pure_path(rel).split('/').any(|p| p == "..")
}

/// `os.walk(target, topdown=False)` removing each folder: only empty trees go.
fn remove_empty(target: &Path) -> Result<(), std::io::Error> {
    if let Ok(reader) = fs::read_dir(target) {
        for entry in reader.flatten() {
            let is_dir = fs::metadata(entry.path()).is_ok_and(|m| m.is_dir());
            let link = entry.file_type().is_ok_and(|t| t.is_symlink());
            if is_dir && !link {
                remove_empty(&entry.path())?;
            }
        }
    }
    fs::remove_dir(target)
}

/// Reads one file of a snapshot by name and stored entry.
pub type Reader<'a> = dyn FnMut(&str, &Value) -> Result<Vec<u8>, Error> + 'a;

/// `sync_files(dst, files, reader, prior, limit)`.
pub fn sync_files(
    dst: &Value,
    files: &Value,
    reader: &mut Reader,
    prior: &Value,
    limit: &Value,
) -> Result<(), Error> {
    let files_map = items(files)?;
    for name in items(prior)?.keys() {
        if files_map.contains_key(name) {
            continue;
        }
        let (repo, rel) = split_name(name)?;
        let base = folder(at(dst, repo)?)?;
        fs::remove_file(base.join(rel)).map_err(os)?;
    }
    let prior_map = items(prior)?;
    for (name, value) in files_map {
        let pair = match value {
            Value::Array(a) if a.len() == 2 => a,
            Value::Array(_) => return Err(Error::raised("ValueError")),
            _ => return Err(Error::raised("TypeError")),
        };
        let (h, executable) = (&pair[0], &pair[1]);
        if prior_map
            .get(name)
            .is_some_and(|p| eq(p, &json!([h, executable])))
        {
            continue;
        }
        let (repo, rel) = split_name(name)?;
        let target = folder(at(dst, repo)?)?.join(rel);
        require(
            !unsafe_rel(rel) && !checks::PRIVATE.is_match(rel),
            "unsafe_file",
            "",
        )?;
        let data = reader(name, h)?;
        require(eq(&json!(sha256_hex(&data)), h), "changed", "")?;
        if let Some(parent) = target.parent() {
            fs::create_dir_all(parent).map_err(os)?;
        }
        let link = fs::symlink_metadata(&target).is_ok_and(|m| m.file_type().is_symlink());
        require(!link, "changing_workspace", rel)?;
        if fs::metadata(&target).is_ok_and(|m| m.is_dir()) {
            // A tracked directory can become a file. Remove only empty directories left
            // after the file deletions above. Never discard a concurrent addition.
            remove_empty(&target).map_err(|_| Error::new("changing_workspace", rel))?;
        }
        fs::write(&target, &data).map_err(os)?;
        let mode = if truthy(executable) { 0o755 } else { 0o644 };
        fs::set_permissions(&target, fs::Permissions::from_mode(mode)).map_err(os)?;
    }
    require(eq(files, &tree(dst, None, limit)?), "restore_failed", "")
}

/// `Path(name).parents` as POSIX strings.
fn parents(name: &str) -> Vec<String> {
    let p = pure_path(name);
    let (root, rel) = if let Some(r) = p.strip_prefix("//") {
        ("//", r)
    } else if let Some(r) = p.strip_prefix('/') {
        ("/", r)
    } else if p == "." {
        ("", "")
    } else {
        ("", p.as_str())
    };
    let parts: Vec<&str> = rel.split('/').filter(|s| !s.is_empty()).collect();
    let mut out = Vec::new();
    for n in (0..parts.len()).rev() {
        let joined = format!("{root}{}", parts[..n].join("/"));
        out.push(if joined.is_empty() {
            ".".into()
        } else {
            joined
        });
    }
    out
}

pub fn restore(c: &mut Store, t: &Value, w: &Value) -> Result<(), Error> {
    let started = Instant::now();
    let cp = c.need_value("checkpoint", at(t, "checkpoint")?)?;
    require(
        eq(at(&cp, "ticket")?, at(t, "id")?)
            && eq(at(&cp, "digest")?, &json!(hash(at(&cp, "files")?)?)),
        "invalid_checkpoint",
        "",
    )?;
    let current = workspace_tree(w, None)?;
    let mut target = at(&cp, "files")?.clone();
    if !eq(at(&cp, "bases")?, at(w, "bases")?) {
        let project = c.need_value("project", at(t, "project")?)?;
        let mut prior = Map::new();
        for (k, mode, data) in delivery_source(&project, at(&cp, "bases")?)? {
            prior.insert(k, json!([sha256_hex(&data), mode & 0o111 != 0]));
        }
        let cp_files = items(at(&cp, "files")?)?;
        let current_map = items(&current)?;
        let mut next = current_map.clone();
        let mut keys: Vec<&String> = prior.keys().collect();
        keys.extend(cp_files.keys().filter(|k| !prior.contains_key(*k)));
        for k in keys {
            let value = cp_files.get(k);
            let before = prior.get(k);
            let same = match (value, before) {
                (None, None) => true,
                (Some(a), Some(b)) => eq(a, b),
                _ => false,
            };
            if same {
                continue;
            }
            let now_at = current_map.get(k);
            let fits = |x: Option<&Value>| match (now_at, x) {
                (None, None) => true,
                (Some(a), Some(b)) => eq(a, b),
                _ => false,
            };
            require(fits(before) || fits(value), "rebase_required", k)?;
            match value {
                None => {
                    next.shift_remove(k);
                }
                Some(v) => {
                    next.insert(k.clone(), v.clone());
                }
            }
        }
        // Independent changes can agree at every individual path yet require a file
        // and a directory at the same location. Stop before touching the new checkout.
        for name in next.keys() {
            for parent in parents(name) {
                require(!next.contains_key(&parent), "rebase_required", name)?;
            }
        }
        target = Value::Object(next);
    }
    let default = json!(SOURCE_LIMIT);
    let limit = get_or(w, "source_limit", &default)?.clone();
    let mut reader = |_: &str, h: &Value| c.read_artifact(text(h)?);
    sync_files(at(w, "paths")?, &target, &mut reader, &current, &limit)?;
    c.event(
        "checkpoint_restored",
        &ident(at(w, "id")?),
        &json!({"project": at(t, "project")?, "seconds": started.elapsed().as_secs_f64()}),
    )
}

/// `Path.read_text()`: UTF-8 with universal newlines.
fn read_text(path: &Path) -> Result<String, Error> {
    let data = fs::read(path).map_err(os)?;
    let s = py::decode(&data)?;
    Ok(s.replace("\r\n", "\n").replace('\r', "\n"))
}

pub fn patches(c: &mut Store, t: &Value, w: &Value) -> Result<Value, Error> {
    if truthy(get(t, "checkpoint")?) && truthy(get(t, "wait")?) {
        let cp = c.need_value("checkpoint", at(t, "checkpoint")?)?;
        let prior = c.need_value("attempt", at(&cp, "attempt")?)?;
        let zero = json!(0);
        if eq(at(&cp, "ticket")?, at(t, "id")?)
            && truthy(get(&cp, "candidate")?)
            && eq(at(&prior, "state")?, &json!("waiting"))
            && eq(at(&prior, "version")?, get_or(t, "version", &zero)?)
            && eq(at(&prior, "intent")?, &knowledge::pins(c, t, None)?)
        {
            // The saved tree already includes this edit and any newer uncommitted draft.
            return Ok(json!({}));
        }
    }
    let none = json!([]);
    let choices = get_or(t, "edits", &none)?;
    let mut choice = if truthy(choices) {
        let list = match choices {
            Value::Array(a) => a,
            _ => return Err(Error::new(FALLBACK, "edits that are not a list")),
        };
        let tries = at(t, "tries")?
            .as_i64()
            .ok_or_else(|| Error::new(FALLBACK, "tries that is not an integer"))?;
        let n = list.len() as i64;
        let mut i = n.min(tries) - 1;
        if i < 0 {
            i += n;
        }
        if i < 0 || i >= n {
            return Err(Error::raised("IndexError"));
        }
        list[i as usize].clone()
    } else {
        json!({})
    };
    let paths = at(w, "paths")?;
    if let Value::String(s) = &choice {
        let first = match paths {
            Value::Object(m) => m.keys().next().cloned(),
            _ => return Err(Error::raised("TypeError")),
        };
        let first = first.ok_or_else(|| Error::raised("StopIteration"))?;
        choice = json!({first: s});
    }
    let mut out = Map::new();
    for (name, patch) in items(&choice)? {
        require(py::within(paths, &json!(name))?, "repo", "")?;
        let mut patch = patch.clone();
        if truthy(&patch) && !py::within(&patch, &json!("\n"))? {
            let file = knowledge::safe(&patch)?;
            patch = json!(read_text(&c.root.join("examples/edits").join(file))?);
        }
        out.insert(name.clone(), patch);
    }
    Ok(Value::Object(out))
}

/// `subprocess.check_output(argv, timeout=15).decode()`.
fn check_output(argv: &[String], quiet: bool) -> Result<String, Error> {
    let mut cmd = Command::new(&argv[0]);
    cmd.args(&argv[1..]).stdin(Stdio::inherit());
    if quiet {
        cmd.stderr(Stdio::null());
    }
    let out = run_with_timeout(cmd, 15.0)?;
    if !out.status.success() {
        return Err(Error::raised("CalledProcessError"));
    }
    Ok(py::decode(&out.stdout)?.to_string())
}

/// Run a command, capturing stdout, killing it after `timeout` seconds as `subprocess.run` does.
fn run_with_timeout(mut cmd: Command, timeout: f64) -> Result<std::process::Output, Error> {
    cmd.stdout(Stdio::piped());
    let mut child = cmd.spawn().map_err(os)?;
    let mut stdout = child.stdout.take();
    let reader = std::thread::spawn(move || {
        let mut buf = Vec::new();
        if let Some(s) = stdout.as_mut() {
            let _ = std::io::Read::read_to_end(s, &mut buf);
        }
        buf
    });
    let end = Instant::now() + std::time::Duration::from_secs_f64(timeout);
    let status = loop {
        if let Some(status) = child.try_wait().map_err(os)? {
            break status;
        }
        if Instant::now() >= end {
            let _ = child.kill();
            let _ = child.wait();
            let _ = reader.join();
            return Err(Error::raised("TimeoutExpired"));
        }
        std::thread::sleep(std::time::Duration::from_millis(5));
    };
    let stdout = reader.join().unwrap_or_default();
    Ok(std::process::Output {
        status,
        stdout,
        stderr: Vec::new(),
    })
}

/// `strip()` of `str`.
fn strip(s: &str) -> String {
    py::strip(s).to_string()
}

/// `platform.python_version()` of the controller's interpreter.
fn python_version() -> Result<String, Error> {
    let argv = vec![
        executable(),
        "-I".into(),
        "-c".into(),
        "import platform; print(platform.python_version())".into(),
    ];
    if argv[0].is_empty() {
        return Err(Error::raised("FileNotFoundError"));
    }
    Ok(strip(&check_output(&argv, false)?))
}

pub fn inspect(provider: &Value) -> Result<Value, Error> {
    if provider == "offline" {
        return Ok(json!({
            "available": true, "version": python_version()?, "usage": true, "resume": false,
            "model": "patch",
        }));
    }
    let name = match provider.as_str() {
        Some(p @ ("codex" | "claude" | "external")) => p,
        _ => return Err(Error::new("provider", "")),
    };
    let exe = if name != "external" {
        super::ops::which(name)
    } else {
        None
    };
    let Some(exe) = exe else {
        return Ok(json!({"available": false, "resume": false, "identity": "not checked"}));
    };
    let mut argv = vec![exe.clone()];
    if name == "codex" {
        argv.push("exec".into());
    }
    argv.push("--help".into());
    let help = check_output(&argv, false)?;
    let version = strip(&check_output(&[exe, "--version".into()], false)?);
    Ok(json!({
        "available": true,
        "version": version,
        "resume": help.contains("resume"),
        "model": help.contains("--model"),
        "effort": help.contains("effort"),
        "json": help.contains("json"),
        "tools": help.contains("tools"),
        "cancel": "process group",
        "identity": "not checked",
        "entitlement": "operator grant required",
        "usage": "where reported",
    }))
}

fn getgid() -> u32 {
    #[allow(unsafe_code)]
    // SAFETY: getgid has no preconditions and cannot fail.
    unsafe {
        libc::getgid()
    }
}

/// `native(c, p, spec, tmp, limit)`: the container command and its name. Arguments stay values,
/// as Python's list does, until the process starts (see `argv`).
pub fn native(p: &Value, tmp: &Path, limit: Option<&Value>) -> Result<(Vec<Value>, String), Error> {
    let provider = at(p, "provider")?;
    let mut args: Vec<Value> = if provider == "codex" {
        let mut a: Vec<Value> = [
            "codex",
            "exec",
            "--json",
            "--skip-git-repo-check",
            "--sandbox",
            "workspace-write",
        ]
        .iter()
        .map(|s| json!(s))
        .collect();
        if truthy(get(p, "response_edits")?) {
            *a.last_mut().unwrap_or_else(|| unreachable!()) = json!("read-only");
        }
        if truthy(get(p, "effort")?) {
            a.push(json!("-c"));
            let effort = py::dumps(at(p, "effort")?, &Dumps::default());
            a.push(json!(format!("model_reasoning_effort={effort}")));
        }
        a
    } else if provider == "claude" {
        let tools = if truthy(get(p, "response_edits")?) {
            ""
        } else {
            "Read,Write,Edit,Glob,Grep"
        };
        let mut a: Vec<Value> = [
            "claude",
            "-p",
            "--output-format",
            "json",
            "--permission-mode",
            "acceptEdits",
            "--tools",
            tools,
            "--setting-sources",
            "user",
        ]
        .iter()
        .map(|s| json!(s))
        .collect();
        if truthy(get(p, "effort")?) {
            a.push(json!("--effort"));
            a.push(at(p, "effort")?.clone());
        }
        if truthy(get(p, "metered")?) {
            a.push(json!("--max-budget-usd"));
            a.push(json!(py::str(at(p, "enforced_cash")?)));
        }
        a
    } else {
        py::iterate(at(p, "argv")?)?
    };
    if provider != "external" && truthy(get(p, "model")?) {
        args.push(json!("--model"));
        args.push(at(p, "model")?.clone());
    }
    if truthy(get(p, "resume")?) {
        let resume = knowledge::safe(at(p, "resume")?)?;
        if provider == "codex" {
            args.push(json!("resume"));
            args.push(json!(resume));
        } else if provider == "claude" {
            args.push(json!("--resume"));
            args.push(json!(resume));
        } else {
            return Err(Error::new("unsupported_resume", ""));
        }
    }
    let none = json!("none");
    let network = knowledge::safe(get_or(p, "network", &none)?)?;
    require(
        !matches!(network.as_str(), "host" | "bridge" | "default"),
        "network",
        "",
    )?;
    let name = format!("mw-{}", uid());
    let size: i128 = match limit {
        None => 256 << 20,
        Some(l) => whole(l)?.div_euclid(4096) * 4096,
    };
    require(size > 0, "storage_budget", "")?;
    let mut cmd: Vec<Value> = [
        "docker",
        "run",
        "--rm",
        "-i",
        "--pull=never",
        "--name",
        &name,
        "--network",
        &network,
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--memory=1g",
        "--pids-limit=120",
        "--cpus=1",
        "--user",
        &format!("{}:{}", mw_store::current_uid(), getgid()),
        "--ipc=none",
        "--log-driver=none",
        &format!("--tmpfs=/tmp:size={size},mode=1777,nr_inodes=60000"),
        "-e",
        "HOME=/tmp/home",
        "--mount",
        &format!("type=bind,src={},dst=/seed,readonly", tmp.to_string_lossy()),
        "-w",
        "/tmp",
    ]
    .iter()
    .map(|s| json!(s))
    .collect();
    if truthy(get(p, "volume")?) {
        cmd.push(json!("--mount"));
        cmd.push(json!(format!(
            "type=volume,src={},dst=/tmp/home",
            knowledge::safe(at(p, "volume")?)?
        )));
    }
    if truthy(get(p, "metered")?) {
        let ok = (provider == "codex" || provider == "claude")
            && truthy(get(p, "hard_cap_reference")?)
            && py::lt(&json!(0), at(p, "enforced_cash")?)?;
        require(ok, "unbounded_meter", "")?;
        cmd.push(json!("-e"));
        cmd.push(json!(if provider == "claude" {
            "ANTHROPIC_API_KEY"
        } else {
            "CODEX_API_KEY"
        }));
    }
    if limit.is_some() {
        cmd.push(json!("--entrypoint"));
        cmd.push(json!("/bin/sh"));
        let mut wrapped = vec![json!("-c"), json!(worker_io::WRAPPER), json!("millwright")];
        wrapped.extend(args);
        args = wrapped;
    }
    cmd.push(json!(checks::image(p)?));
    cmd.extend(args);
    Ok((cmd, name))
}

/// The argument vector of a process: every item must be text, or Popen raises TypeError.
fn argv(cmd: &[Value]) -> Result<Vec<String>, Error> {
    cmd.iter().map(|v| text(v).map(str::to_string)).collect()
}

/// `bytes.splitlines()`.
fn byte_lines(b: &[u8]) -> Vec<&[u8]> {
    let mut out = Vec::new();
    let mut start = 0;
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'\n' || b[i] == b'\r' {
            out.push(&b[start..i]);
            if b[i] == b'\r' && b.get(i + 1) == Some(&b'\n') {
                i += 1;
            }
            start = i + 1;
        }
        i += 1;
    }
    if start < b.len() {
        out.push(&b[start..]);
    }
    out
}

/// `bytes.strip()` is empty.
fn blank(b: &[u8]) -> bool {
    b.iter()
        .all(|c| matches!(c, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c))
}

/// `json.loads(bytes)`: `Err(name)` with the exception Python raises; a value Rust cannot hold
/// reads as a ValueError (see the module notes).
fn loads(b: &[u8]) -> Result<Value, Error> {
    py::json::loads(b).map_err(|e| match e {
        py::json::Loads::Invalid(name) => Error::raised(name),
        py::json::Loads::Unrepresentable => Error::raised("ValueError"),
    })
}

fn caught(e: &Error, classes: &[&str]) -> bool {
    classes.iter().any(|cls| py::raised(e, cls))
}

/// Some clients put the final failure in their structured stream instead of stderr.
pub fn reported_error(provider: &str, raw: &[u8]) -> Result<Option<&'static str>, Error> {
    if provider != "codex" && provider != "claude" {
        return Ok(None);
    }
    let found = (|| -> Result<Option<&'static str>, Error> {
        let outcome = if provider == "codex" {
            let mut lines = Vec::new();
            for s in byte_lines(raw) {
                if !blank(s) {
                    lines.push(loads(s)?);
                }
            }
            let mut found = None;
            for x in lines.into_iter().rev() {
                let kind = get(&x, "type")?;
                if matches!(
                    kind.as_str(),
                    Some("turn.completed" | "turn.failed" | "error")
                ) {
                    found = Some(x);
                    break;
                }
            }
            let outcome = found.ok_or_else(|| Error::raised("StopIteration"))?;
            if get(&outcome, "type")? == "turn.completed" {
                return Ok(None);
            }
            outcome
        } else {
            let outcome = loads(raw)?;
            if get(&outcome, "type")? != "result" || !truthy(get(&outcome, "is_error")?) {
                return Ok(None);
            }
            outcome
        };
        let diagnostic = py::dumps(&outcome, &Dumps::default()).to_ascii_lowercase();
        if ["quota", "rate limit", "usage limit", "rate_limit"]
            .iter()
            .any(|k| diagnostic.contains(k))
        {
            return Ok(Some("quota"));
        }
        if ["authentication", "unauthorized", "login", "not logged in"]
            .iter()
            .any(|k| diagnostic.contains(k))
        {
            return Ok(Some("reauthenticate"));
        }
        Ok(Some("agent_error"))
    })();
    match found {
        Err(e)
            if caught(
                &e,
                &[
                    "ValueError",
                    "TypeError",
                    "AttributeError",
                    "StopIteration",
                    "RecursionError",
                ],
            ) =>
        {
            Ok(None)
        }
        other => other,
    }
}

fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

pub fn parse(provider: &str, stdout: &[u8]) -> Result<Value, Error> {
    let parsed = (|| -> Result<Value, Error> {
        let mut result = if provider == "codex" {
            let mut lines = Vec::new();
            for s in byte_lines(stdout) {
                if !blank(s) {
                    lines.push(loads(s)?);
                }
            }
            let mut done = None;
            for x in lines.iter().rev() {
                if matches!(
                    at(x, "type")?.as_str(),
                    Some("turn.completed" | "turn.failed")
                ) {
                    done = Some(x.clone());
                    break;
                }
            }
            let done = done.ok_or_else(|| Error::raised("StopIteration"))?;
            require(at(&done, "type")? == "turn.completed", "agent_error", "")?;
            let mut session = Value::Null;
            for x in &lines {
                if at(x, "type")? == "thread.started" {
                    session = get(x, "thread_id")?.clone();
                    break;
                }
            }
            let empty = json!({});
            json!({
                "outcome": "edited", "session": session,
                "usage": get_or(&done, "usage", &empty)?, "model": get(&done, "model")?,
            })
        } else {
            let mut result = loads(stdout)?;
            if provider == "claude" {
                require(
                    at(&result, "type")? == "result" && !truthy(at(&result, "is_error")?),
                    "agent_error",
                    "",
                )?;
                let empty = json!({});
                let model = py::iterate(get_or(&result, "modelUsage", &empty)?)?
                    .into_iter()
                    .next()
                    .unwrap_or(Value::Null);
                result = json!({
                    "outcome": "edited", "session": get(&result, "session_id")?, "model": model,
                    "usage": get_or(&result, "usage", &empty)?,
                });
            }
            result
        };
        let empty = json!({});
        require(
            at(&result, "outcome")? == "edited" && get_or(&result, "usage", &empty)?.is_object(),
            "invalid_output",
            "",
        )?;
        for k in ["session", "model", "effort"] {
            let v = get(&result, k)?;
            let ok = v.is_null() || v.as_str().is_some_and(|s| py::len(s) <= 300);
            require(ok, "invalid_output", "")?;
        }
        if py::within(&result, &json!("guidance_used"))? {
            let ok = match &result["guidance_used"] {
                Value::Array(a) => a
                    .iter()
                    .all(|x| x.as_str().is_some_and(|s| py::len(s) == 64)),
                _ => false,
            };
            require(ok, "invalid_output", "")?;
        }
        let u = get_or(&result, "usage", &empty)?.clone();
        let mut usage = Map::new();
        for k in ["input", "output", "read", "write"] {
            if let Some(v) = u.get(k) {
                usage.insert(k.into(), v.clone());
            }
        }
        for (raw, k) in [
            ("input_tokens", "input"),
            ("output_tokens", "output"),
            ("cache_creation_input_tokens", "write"),
            ("cached_input_tokens", "read"),
            ("cache_read_input_tokens", "read"),
        ] {
            if let Some(v) = u.get(raw) {
                usage.insert(k.into(), v.clone());
            }
        }
        let ok = usage
            .values()
            .all(|x| is_int(x) && py::le(&json!(0), x).unwrap_or(false));
        require(ok, "invalid_usage", "")?;
        if provider == "codex" {
            let zero = json!(0);
            let read = usage.get("read").unwrap_or(&zero);
            let input = usage.get("input").unwrap_or(&zero);
            require(py::le(read, input)?, "invalid_usage", "")?;
            usage.insert("includes_read".into(), json!(true));
        }
        if provider == "offline" {
            usage.insert("cash".into(), json!(0));
        }
        let none = json!([]);
        let guidance = get_or(&result, "guidance_used", &none)?.clone();
        result = json!({
            "session": get(&result, "session")?, "usage": usage, "model": get(&result, "model")?,
            "effort": get(&result, "effort")?, "guidance_used": guidance,
        });
        Ok(result)
    })();
    match parsed {
        Err(e)
            if caught(
                &e,
                &[
                    "TypeError",
                    "KeyError",
                    "ValueError",
                    "StopIteration",
                    "AttributeError",
                    "RecursionError",
                ],
            ) =>
        {
            Err(Error::new("invalid_output", ""))
        }
        other => other,
    }
}

/// `time.time()`.
fn wall_clock() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn float(f: f64) -> Result<Value, Error> {
    py::Num::Float(f).value()
}

/// Expose the actual admitted reservation, without leaking route or credential details.
pub fn launch_budget(c: &Store, x: &Value, spec: &Value) -> Result<Value, Error> {
    let route = at(x, "route")?;
    let booked = c.need_value("reservation", at(x, "id")?)?;
    require(
        at(&booked, "status")? == "reserved" && eq(at(&booked, "limits")?, at(route, "limits")?),
        "stale_reservation",
        "",
    )?;
    let profile = c.need_value("profile", at(route, "profile")?)?;
    require(
        eq(at(&profile, "rev")?, at(route, "profile_revision")?),
        "profile_changed",
        "",
    )?;
    // Include attempts persisted by earlier versions, whose leases did not account for profile expiry.
    let first = at(x, "expires")?;
    let second = get_or(&profile, "expires", first)?;
    let expires = if py::lt(second, first)? {
        second.clone()
    } else {
        first.clone()
    };
    let stamp = float(wall_clock())?;
    require(py::le(at(x, "started")?, &stamp)?, "clock_regressed", "")?;
    require(py::lt(&stamp, &expires)?, "agent_timeout", "")?;
    Ok(json!({
        "requested": at(at(spec, "work")?, "budget")?,
        "limits": at(&booked, "limits")?,
        "started_at": at(x, "started")?,
        "as_of": stamp,
        "expires": expires,
        "remaining_seconds": py::sub(&expires, &stamp)?,
        "profile_expires": get(&profile, "expires")?,
        "attempt": at(x, "id")?,
        "policy": at(route, "policy")?,
    }))
}

/// A private folder in the temporary directory, removed when dropped (`TemporaryDirectory`).
struct Scratch(PathBuf);

/// Eight random name characters, as `tempfile` draws them (never from the engine's seeded IDs).
fn random_name() -> String {
    use std::hash::{BuildHasher, Hasher};
    const CHARS: &[u8] = b"abcdefghijklmnopqrstuvwxyz0123456789_";
    let mut h = std::collections::hash_map::RandomState::new().build_hasher();
    h.write_u128(Instant::now().elapsed().as_nanos());
    let mut n = h.finish();
    (0..8)
        .map(|_| {
            let ch = CHARS[(n % CHARS.len() as u64) as usize] as char;
            n /= CHARS.len() as u64;
            ch
        })
        .collect()
}

impl Scratch {
    fn new() -> Result<Scratch, Error> {
        use std::os::unix::fs::DirBuilderExt;
        let base = checks::gettempdir()?;
        for _ in 0..100 {
            let path = base.join(format!("tmp{}", random_name()));
            match fs::DirBuilder::new().mode(0o700).create(&path) {
                Ok(()) => return Ok(Scratch(path)),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(e) => return Err(os(e)),
            }
        }
        Err(Error::raised("FileExistsError"))
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// `shutil.copy2(src, dst)`: contents, permission bits and times.
fn copy2(src: &Path, dst: &Path) -> Result<(), std::io::Error> {
    fs::copy(src, dst)?;
    let meta = fs::metadata(src)?;
    let times = fs::FileTimes::new()
        .set_accessed(meta.accessed()?)
        .set_modified(meta.modified()?);
    fs::OpenOptions::new()
        .write(true)
        .open(dst)?
        .set_times(times)?;
    fs::set_permissions(dst, meta.permissions())
}

/// `shutil.copytree(src, dst, ignore=shutil.ignore_patterns(".git"))`: symlinks are followed,
/// failures are collected and raised together as `shutil.Error` after the folder's stat is copied.
pub fn copytree(src: &Path, dst: &Path) -> Result<(), Error> {
    let entries: Vec<fs::DirEntry> = fs::read_dir(src)
        .map_err(os)?
        .collect::<Result<_, _>>()
        .map_err(os)?;
    if fs::symlink_metadata(dst).is_ok() {
        return Err(Error::raised("FileExistsError"));
    }
    fs::create_dir_all(dst).map_err(os)?;
    let mut failed = false;
    for entry in entries {
        let name = entry.file_name();
        if name.as_bytes() == b".git" {
            continue;
        }
        let (from, to) = (entry.path(), dst.join(&name));
        let ok = match fs::metadata(&from) {
            Ok(m) if m.is_dir() => copytree(&from, &to).is_ok(),
            Ok(_) => copy2(&from, &to).is_ok(),
            Err(_) => false,
        };
        failed |= !ok;
    }
    if let Ok(meta) = fs::metadata(src) {
        let _ = fs::set_permissions(dst, meta.permissions());
        if let (Ok(a), Ok(m)) = (meta.accessed(), meta.modified())
            && let Ok(dir) = fs::File::open(dst)
        {
            let _ = dir.set_times(fs::FileTimes::new().set_accessed(a).set_modified(m));
        }
    }
    if failed {
        return Err(Error::raised("Error"));
    }
    Ok(())
}

/// `guidance_delivery.select(c, ticket, work)`: `(sent, proposed, selection)`.
fn guidance_select(c: &mut Store, t: &Value, work: &Value) -> Result<(Value, Value, Value), Error> {
    let (sent, proposed, selection) = super::guidance_delivery::select(c, t, work)?;
    Ok((Value::Array(sent), Value::Object(proposed), selection))
}

/// `guidance_delivery.confirm(c, ticket, sent, selected, used)`.
fn guidance_confirm(
    c: &mut Store,
    t: &Value,
    sent: &Value,
    proposed: &Value,
    used: &Value,
) -> Result<(), Error> {
    let (Value::Array(sent), Value::Object(proposed)) = (sent, proposed) else {
        return Err(Error::raised("TypeError"));
    };
    super::guidance_delivery::confirm(c, t, sent, proposed, used)
}

/// `work.current(c, ticket)`.
pub fn work_current(c: &mut Store, ticket: &Value) -> Result<Value, Error> {
    super::work::current(c, ticket)
}

/// `work.claim(c, a)`.
fn work_claim(c: &mut Store, a: &Value) -> Result<Value, Error> {
    super::work::claim(c, a, false, false)
}

/// `work.transition(c, t, state, why, **fields)`.
fn work_transition(
    c: &mut Store,
    t: &Value,
    state: &str,
    why: &str,
    fields: Value,
) -> Result<Value, Error> {
    super::work::transition(c, t, state, &Value::from(why), fields)
}

/// `work.finish(c, slot, state, why, **fields)`.
fn work_finish(
    c: &mut Store,
    slot: &Value,
    state: &str,
    why: &str,
    fields: Value,
) -> Result<Value, Error> {
    super::work::finish(c, slot, state, &Value::from(why), fields)
}

/// `{name: str(Path(tmp) / name) for name in w["paths"]}`.
fn under(tmp: &Path, w_paths: &Value) -> Result<Vec<(String, PathBuf)>, Error> {
    Ok(items(w_paths)?
        .keys()
        .map(|n| (n.clone(), tmp.join(n)))
        .collect())
}

fn as_dict(paths: &[(String, PathBuf)]) -> Value {
    Value::Object(
        paths
            .iter()
            .map(|(n, p)| (n.clone(), json!(p.to_string_lossy())))
            .collect(),
    )
}

/// `launch(c, t, w, x, returned=..., expected_tree=...)`.
pub fn launch(
    c: &mut Store,
    t: &Value,
    w: &Value,
    x: &Value,
    returned: Option<&Value>,
    expected_tree: Option<&Value>,
) -> Result<(), Error> {
    #[cfg(test)]
    if let Some(done) = fake::launch(t, w) {
        return done;
    }
    let route = at(x, "route")?.clone();
    let p = c.need_value("profile", at(&route, "profile")?)?;
    require(
        eq(at(&p, "rev")?, at(&route, "profile_revision")?),
        "profile_changed",
        "",
    )?;
    let provider = at(&p, "provider")?.clone();
    let provider_name = provider.as_str().unwrap_or_default().to_string();
    let mut spec = loads(&c.read_artifact(text(at(x, "context")?)?)?)?;
    let (sent, proposed, selection) = guidance_select(c, t, at(&spec, "work")?)?;
    let mut guidance = Vec::new();
    for lesson in py::iterate(&sent)? {
        guidance.push(at(&lesson, "instruction")?.clone());
    }
    let none = json!("");
    let update = json!({
        "guidance": guidance, "bases": at(w, "bases")?, "instructions": get_or(t, "instructions", &none)?,
        "request": at(x, "id")?,
    });
    spec = Value::Object(with(&spec, update)?);
    let mut env: Vec<(String, String)> = vec![(
        "PATH".into(),
        std::env::var("PATH").map_err(|_| Error::raised("KeyError"))?,
    )];
    env.push(("HOME".into(), "/nonexistent".into()));
    env.push(("GIT_CONFIG_GLOBAL".into(), "/dev/null".into()));
    env.push(("GIT_CONFIG_NOSYSTEM".into(), "1".into()));
    let xid = text(at(x, "id")?)?.to_string();
    economy::check_storage(c, &xid, at(w, "paths")?)?;
    let default = json!(SOURCE_LIMIT);
    let source_limit = get_or(w, "source_limit", &default)?.clone();
    let source_n = exact_limit(&source_limit)?;
    let prior = workspace_tree(w, None)?;
    let tmp_dir = Scratch::new()?;
    let output_dir = Scratch::new()?;
    let mut tmp = tmp_dir.0.clone();
    let mut paths = under(&tmp, at(w, "paths")?)?;
    for (n, path) in items(at(w, "paths")?)? {
        let target = &paths
            .iter()
            .find(|(m, _)| m == n)
            .unwrap_or_else(|| unreachable!())
            .1;
        copytree(&folder(path)?, target)?;
    }
    // The command and storage limit of a session that runs on another machine.
    let mut remote: Option<(Vec<Value>, Value)> = None;
    let (cmd, name, limit) = if provider == "offline" {
        // The enrolled worker computed a delta from the restored checkout. Only
        // scheduled transformations are eligible for checkpoint deduplication.
        let patched = match returned {
            Some(r) => {
                let names = items(at(w, "paths")?)?;
                let ok = truthy(r)
                    && py::iterate(r)?
                        .iter()
                        .all(|k| py::within(&json!(names), k).unwrap_or(false));
                require(ok, "invalid_patch", "")?;
                r.clone()
            }
            None => patches(c, t, w)?,
        };
        spec["patches"] = patched;
        let cmd = vec![
            json!(executable()),
            json!("-IB"),
            json!(c.root.join("engine/offline.py").to_string_lossy()),
        ];
        (cmd, None, None)
    } else {
        require(
            truthy(at(&p, "authorized")?) && py::lt(&json!(now()), at(&p, "expires")?)?,
            "reauthenticate",
            "",
        )?;
        let limit = at(at(&route, "limits")?, "storage")?.clone();
        let limit_n = exact_limit(&limit)?;
        if truthy(get(&p, "response_edits")?) {
            spec["response"] = response_edits::offer(at(t, "scope")?, &as_dict(&paths), &prior)?;
        } else if let Some(beside) = super::known::put(c, at(t, "project")?, &tmp)? {
            spec["known"] = beside;
        }
        let edits = truthy(get(&p, "response_edits")?);
        for (k, v) in super::ticket_notice::offer(c, t, edits)? {
            spec[k.as_str()] = v;
        }
        let (cmd, name) = native(&p, &tmp, Some(&limit))?;
        let place = get(x, "place")?;
        let cmd = if truthy(place) {
            // A session on another machine (reach.launch): the same command, over its connection.
            let image = json!(checks::image(&p)?);
            let at_image = cmd
                .iter()
                .position(|a| eq(a, &image))
                .ok_or_else(|| Error::raised("ValueError"))?;
            remote = Some((cmd[at_image + 1..].to_vec(), limit.clone()));
            let (there, reached) = super::reach::connection(c, place)?;
            env = reached;
            there
        } else {
            env.push(("DOCKER_HOST".into(), checks::private_docker()?));
            cmd
        };
        if truthy(get(&p, "metered")?) {
            let key = if provider == "claude" {
                "ANTHROPIC_API_KEY"
            } else {
                "CODEX_API_KEY"
            };
            let value = super::ops::secret(
                c,
                at(&p, "credential")?,
                &json!("inference"),
                at(t, "project")?,
                &Value::Null,
                false,
            )?;
            env.push((key.into(), value));
        }
        (cmd, Some(name), Some(limit_n))
    };
    require(
        !truthy(get(x, "launching")?) && !truthy(get(x, "launched")?),
        "launch_reconcile",
        "",
    )?;
    let budget = launch_budget(c, x, &spec)?;
    spec["budget"] = budget.clone();
    let payload = dumps_canonical(&spec)?.into_bytes();
    let x = c.put(
        "attempt",
        &xid,
        &with(
            x,
            json!({"launching": true,
                   "container": if truthy(get(x, "place")?) { None } else { name.clone() },
                   "guidance_selection": selection,
                   "launch_budget": budget, "assignment": sha256_hex(&payload)}),
        )?,
        None,
    )?;
    c.unlock()?;
    let started = Instant::now();
    let outcome = (|| -> Result<(Vec<u8>, Value, bool), Error> {
        let sent_over = match &remote {
            Some((command, storage)) => {
                super::reach::job(&provider, command, &budget, storage, &tmp, &payload)?
            }
            None => payload.clone(),
        };
        let args = argv(&cmd)?;
        let (mut raw, failure) = worker_io::exchange(
            &args,
            name.as_deref(),
            &env,
            &tmp,
            &sent_over,
            &budget,
            source_n,
            remote.is_some(),
        )?;
        if name.is_some() {
            tmp = output_dir.0.clone();
            paths = under(&tmp, at(w, "paths")?)?;
            for (_, path) in &paths {
                fs::create_dir(path).map_err(os)?;
            }
            raw = worker_io::receive(&raw, &paths, limit.unwrap_or_default(), source_n)?;
        }
        let reason = reported_error(&provider_name, &raw)?.or(failure);
        let exhausted = reason == Some("quota");
        if let Some(reason) = reason
            && !exhausted
        {
            return Err(Error::new(
                if reason == "failed" {
                    "agent_failed"
                } else {
                    reason
                },
                "",
            ));
        }
        let r = if exhausted {
            json!({"outcome": "quota", "usage": {}})
        } else {
            parse(&provider_name, &raw)?
        };
        Ok((raw, r, exhausted))
    })();
    let elapsed = started.elapsed().as_secs_f64();
    c.lock()?;
    // Includes failed and rejected launches. Never capture the payload or the response.
    c.event(
        "worker_span",
        &xid,
        &json!({"project": at(t, "project")?, "ticket": at(t, "id")?, "seconds": elapsed,
                "assignment_bytes": payload.len(), "replay": returned.is_some()}),
    )?;
    let (raw, r, exhausted) = outcome?;
    let active = work_current(c, at(t, "id")?)?;
    require(
        eq(at(&active, "id")?, at(&x, "id")?) && eq(at(&active, "fence")?, at(&x, "fence")?),
        "stale_attempt",
        "",
    )?;
    let fresh = c.need_value("profile", at(&p, "id")?)?;
    require(
        eq(at(&fresh, "rev")?, at(&p, "rev")?),
        "profile_changed",
        "",
    )?;
    if !exhausted && !truthy(get(&x, "place")?) {
        // Another machine has a login of its own.
        super::agent_limit::worked(c, &x)?;
    }
    // A rejected edit still consumed resources. Preserve observations before validation.
    let usage = with(
        at(&r, "usage")?,
        json!({"model": get(&r, "model")?, "effort": get(&r, "effort")?}),
    )?;
    let x = c.put(
        "attempt",
        &xid,
        &with(
            &active,
            json!({"launching": false, "session": get(&r, "session")?, "observed": r, "usage": usage}),
        )?,
        None,
    )?;
    if !exhausted && truthy(get(t, "mandatory")?) {
        let mut ok = true;
        for k in ["model", "effort"] {
            if truthy(get(t, k)?) && !eq(at(t, k)?, get(&r, k)?) {
                ok = false;
                break;
            }
        }
        require(ok, "unconfirmed_settings", "")?;
    }
    let path_dict = as_dict(&paths);
    if !exhausted && truthy(get(&p, "response_edits")?) {
        require(
            eq(&tree(&path_dict, None, &source_limit)?, &prior),
            "unexpected_workspace_edits",
            "",
        )?;
        let reply =
            std::str::from_utf8(&raw).map_err(|_| Error::new("invalid_response_edits", ""))?;
        response_edits::apply(&provider_name, reply, at(&spec, "response")?, &path_dict)?;
    }
    let files = tree(&path_dict, None, &source_limit)?;
    if returned.is_some() {
        let digest = json!(hash(&files)?);
        require(
            expected_tree.is_some_and(|e| eq(&digest, e)),
            "returned_tree_mismatch",
            "",
        )?;
    }
    let (prior_map, files_map) = (items(&prior)?, items(&files)?);
    let mut changed: Vec<&String> = Vec::new();
    for k in prior_map.keys().chain(files_map.keys()) {
        let differs = match (prior_map.get(k), files_map.get(k)) {
            (Some(a), Some(b)) => !eq(a, b),
            _ => true,
        };
        if differs && !changed.contains(&k) {
            changed.push(k);
        }
    }
    for k in changed {
        require(scopes::matches(k, at(t, "scope")?)?, "scope", "")?;
    }
    economy::check_storage(c, &xid, &path_dict)?;
    let root = tmp.clone();
    let mut reader = |n: &str, _: &Value| fs::read(root.join(n)).map_err(os);
    sync_files(at(w, "paths")?, &files, &mut reader, &prior, &source_limit)?;
    require(!exhausted, "quota", "")?;
    if provider != "offline" {
        let none = json!([]);
        guidance_confirm(c, t, &sent, &proposed, get_or(&r, "guidance_used", &none)?)?;
        super::ticket_notice::take(c, t, &provider_name, &raw)?;
    }
    c.put("attempt", &xid, &with(&x, json!({"launched": true}))?, None)?;
    drop(output_dir);
    drop(tmp_dir);
    Ok(())
}

/// `subprocess.check_output(argv, stderr=DEVNULL, timeout=15).decode().strip()`, as the
/// commissioning prerequisite it checks.
fn tool(argv: &[String]) -> Result<String, Error> {
    match check_output(argv, true) {
        Ok(s) => Ok(strip(&s)),
        Err(e) if caught(&e, &["OSError", "SubprocessError"]) => Err(Error::new(
            "commission_prerequisite",
            format!("Check {}", argv.join(" ")),
        )),
        Err(e) => Err(e),
    }
}

pub fn fingerprint(c: &Store, w: &Value) -> Result<String, Error> {
    let python = executable();
    let mut tools = Map::new();
    for (name, argv) in [
        ("git", vec!["git", "--version"]),
        (
            "docker",
            vec!["docker", "version", "--format", "{{.Server.Version}}"],
        ),
        (
            "image",
            vec![
                "docker",
                "image",
                "inspect",
                "--format",
                "{{.Id}}",
                checks::PYTHON,
            ],
        ),
        ("python", vec![python.as_str(), "--version"]),
    ] {
        let argv: Vec<String> = argv.iter().map(|s| s.to_string()).collect();
        tools.insert(name.into(), json!(tool(&argv)?));
    }
    let read = |rel: &str| fs::read(c.root.join(rel)).map_err(os);
    let system = c.need("system", "instance")?;
    hash(&json!({
        "host": super::execution_firecracker::uname().1,
        "identity": mw_store::current_uid(),
        "instance": c.instance,
        "tools": tools,
        "worker": at(w, "id")?,
        "remote": get(w, "remote")?,
        "generation": at(w, "generation")?,
        "slots": at(w, "slots")?,
        "roles": get(w, "roles")?,
        "capacity": at(&system, "slots")?,
        "verification": sha256_hex(&read("engine/delivery.py")?),
        "runtime": sha256_hex(&read("engine/agents.py")?),
        "checks": sha256_hex(&read("engine/delivery_checks.py")?),
    }))
}

pub fn qualified(c: &Store, worker: &Value) -> Result<(), Error> {
    let w = c.need_value("worker", worker)?;
    let ok = truthy(get(&w, "enabled")?)
        && truthy(get(&w, "qualified")?)
        && eq(at(&w, "fingerprint")?, &json!(fingerprint(c, &w)?));
    require(ok, "commission_required", "")
}

fn call(c: &mut Store, op: &str, a: Value) -> Result<Value, Error> {
    crate::call(c, op, &a)
}

pub fn commission(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let local = json!("local");
    let worker = get_or(a, "worker", &local)?.clone();
    let w = c.need_value("worker", &worker)?;
    require(truthy(at(&w, "enabled")?), "revoked", "")?;
    require(
        worker == "local" || truthy(get(&w, "remote")?),
        "worker_heartbeat_required",
        "",
    )?;
    let fp = fingerprint(c, &w)?;
    if truthy(get(&w, "qualified")?)
        && eq(&json!(fp), at(&w, "fingerprint")?)
        && !truthy(get(a, "fresh")?)
    {
        return Ok(w);
    }
    // Qualification follows the same production claim, Git and CI routes under a synthetic namespace.
    let p = format!("probe-{}", &uid()[..10]);
    call(c, "project.create", json!({"id": p}))?;
    let names = [
        "reject invalid syntax",
        "detect failing assertion",
        "pass repaired suite",
    ];
    let verification: Map<String, Value> = names
        .iter()
        .map(|k| (k.to_string(), json!(["product"])))
        .collect();
    let ticket = call(
        c,
        "ticket.submit",
        json!({"project": p, "title": "Commission disposable worker", "scope": ["app/**"],
               "acceptance": names, "verification": verification, "authorized": true}),
    )?;
    let ticket_id = at(&ticket, "id")?.clone();
    let q = call(
        c,
        "decision.ask",
        json!({"project": p, "rule": p, "scope": "disposable", "audience": ["owner"],
               "question": "Permit isolated test?", "fields": ["isolated"], "options": [true, false],
               "recommendation": "isolated only", "tickets": [ticket_id], "evidence": ["commission"]}),
    )?;
    let blockers = at(
        &call(c, "explain", json!({"ticket": ticket_id}))?,
        "reasons",
    )?
    .clone();
    let question = format!("question:{}", py::str(at(&q, "id")?));
    require(py::within(&blockers, &json!(question))?, "unsafe_probe", "")?;
    call(
        c,
        "decision.answer",
        json!({"question": at(&q, "id")?, "expected": at(&q, "rev")?, "answer": {"isolated": true}}),
    )?;
    c.attrs
        .insert("qualifying_ticket".into(), ticket_id.clone());
    let slot = call(c, "claim", json!({"ticket": ticket_id, "worker": worker}))?;
    let params = json!({"ticket": ticket_id, "attempt": at(&slot, "id")?});
    let ws = call(c, "git.prepare", params.clone())?;
    let path = folder(at(at(&ws, "paths")?, "app")?)?.join("test_readiness.py");
    let mut results = Vec::new();
    let denial = match call(
        c,
        "git.commit",
        Value::Object(with(&params, json!({"attempt": uid()}))?),
    ) {
        // Python raises Error("unfenced") inside its own `try`, which reports it as "fence".
        Ok(_) => return Err(Error::new("fence", "")),
        Err(e) if is_error(&e) => {
            require(
                e.code == "missing" || e.code == "stale_attempt",
                "fence",
                "",
            )?;
            e.code
        }
        Err(e) => return Err(e),
    };
    let mut result = Value::Null;
    let mut cand = Value::Null;
    for content in [
        "def invalid(:",
        "import unittest\nclass Probe(unittest.TestCase):\n    def test_failure(self): self.fail(\"seeded\")",
        "import unittest\nclass Probe(unittest.TestCase):\n    def test_isolation(self): self.assertFalse(__import__(\"os\").environ.get(\"MW_HOME\"))",
    ] {
        fs::write(&path, format!("{content}\n")).map_err(os)?;
        cand = call(c, "git.commit", params.clone())?;
        result = call(c, "check.run", json!({"candidate": at(&cand, "id")?}))?;
        results.push(json!({
            "candidate": at(&cand, "id")?, "state": at(&result, "state")?,
            "reason": get(&result, "reason")?, "evidence": at(&result, "evidence")?,
        }));
    }
    // Reopen the durable verification from an independent, clean interpreter.
    // Scope this read to the synthetic proof and never export client state.
    c.unlock()?;
    let readback = (|| -> Result<Value, Error> {
        let input = dumps_canonical(&json!({"schema": 1, "op": "record", "target": c.instance,
                                            "args": {"kind": "proof", "id": at(&cand, "id")?}}))?;
        let mut cmd = Command::new(executable());
        cmd.arg("-IB")
            .arg(c.root.join("engine/controller.py"))
            .env_clear()
            .env(
                "PATH",
                std::env::var("PATH").map_err(|_| Error::raised("KeyError"))?,
            )
            .env("MW_HOME", &c.home)
            .stdin(Stdio::piped())
            .stderr(Stdio::piped());
        let out = run_with_input(cmd, input.as_bytes(), 45.0)?;
        if !out.status.success() {
            return Err(Error::raised("CalledProcessError"));
        }
        let parsed = py::json::loads_str(py::decode(&out.stdout)?).map_err(|e| match e {
            py::json::Loads::Invalid(name) => Error::raised(name),
            py::json::Loads::Unrepresentable => {
                Error::new(FALLBACK, "readback outside Rust's range")
            }
        })?;
        Ok(get(&parsed, "result")?.clone())
    })();
    c.lock()?;
    let readback = readback?;
    work_current(c, &ticket_id)?;
    let empty = json!({});
    let review = get_or(&result, "review", &empty)?.clone();
    let good = eq(&readback, &result)
        && truthy(get(&review, "accepted")?)
        && !truthy(at(&review, "unverified")?)
        && !truthy(at(&review, "excluded")?)
        && at(&results[0], "reason")? == "static_failure"
        && at(&results[1], "state")? == "failed"
        && at(&results[2], "state")? == "passed";
    work_finish(
        c,
        &slot,
        if good { "completed" } else { "suspended" },
        "qualification",
        json!({"proofs": results}),
    )?;
    let qualification = json!({
        "question": at(&q, "id")?, "blocked": blockers, "denied": denial,
        "readback": hash(&readback)?, "review": review, "generation": at(&w, "generation")?,
    });
    let rev = at(&w, "rev")?.clone();
    let w = put_expected(
        c,
        "worker",
        &py::str(&worker),
        &with(
            &w,
            json!({"qualified": good, "fingerprint": fp, "proofs": results,
                   "probe": ticket_id, "qualification": qualification}),
        )?,
        &rev,
    )?;
    c.checkpoint()?;
    require(
        good,
        "qualification_failed",
        &dumps_canonical(&json!(results))?,
    )?;
    Ok(w)
}

/// `subprocess.run(cmd, input=..., capture_output=True, timeout=...)`.
fn run_with_input(
    mut cmd: Command,
    input: &[u8],
    timeout: f64,
) -> Result<std::process::Output, Error> {
    cmd.stdout(Stdio::piped());
    let mut child = cmd.spawn().map_err(os)?;
    let mut stdin = child.stdin.take();
    let data = input.to_vec();
    let writer = std::thread::spawn(move || {
        if let Some(s) = stdin.as_mut() {
            let _ = s.write_all(&data);
        }
    });
    let mut stdout = child.stdout.take();
    let mut stderr = child.stderr.take();
    let reader = std::thread::spawn(move || {
        let mut buf = Vec::new();
        if let Some(s) = stdout.as_mut() {
            let _ = std::io::Read::read_to_end(s, &mut buf);
        }
        buf
    });
    let drain = std::thread::spawn(move || {
        let mut buf = Vec::new();
        if let Some(s) = stderr.as_mut() {
            let _ = std::io::Read::read_to_end(s, &mut buf);
        }
        buf
    });
    let end = Instant::now() + std::time::Duration::from_secs_f64(timeout);
    let status = loop {
        if let Some(status) = child.try_wait().map_err(os)? {
            break status;
        }
        if Instant::now() >= end {
            let _ = child.kill();
            let _ = child.wait();
            return Err(Error::raised("TimeoutExpired"));
        }
        std::thread::sleep(std::time::Duration::from_millis(5));
    };
    let _ = writer.join();
    let stdout = reader.join().unwrap_or_default();
    let stderr = drain.join().unwrap_or_default();
    Ok(std::process::Output {
        status,
        stdout,
        stderr,
    })
}

/// Every file under a workspace folder, as the transfer's `rglob` comprehension reads them.
fn transfer_files(ws: &Value) -> Result<Map<String, Value>, Error> {
    let mut files = Map::new();
    for (n, path) in items(at(ws, "paths")?)? {
        let mut walk = Walk::new(&folder(path)?)?;
        while let Some(e) = walk.next()? {
            if !e.utf8 {
                return Err(Error::new(FALLBACK, "file name that is not UTF-8"));
            }
            let name = e.path.file_name().map(|s| s.as_bytes() == b".git");
            if fs::metadata(&e.path).is_ok_and(|m| m.is_file()) && name != Some(true) {
                let data = fs::read(&e.path).map_err(os)?;
                files.insert(format!("{n}/{}", e.rel), json!(b64encode(&data)));
            }
        }
    }
    Ok(files)
}

pub fn remote(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    require(c.role == "worker", "worker_token_required", "")?;
    let actor = json!(c.actor);
    let w = c.need("worker", &c.actor.clone())?;
    if op == "worker.heartbeat" {
        let fp = knowledge::safe(at(a, "fingerprint")?)?;
        if get(&w, "remote")? != &json!(fp) {
            c.put(
                "worker",
                &ident(at(&w, "id")?),
                &with(&w, json!({"remote": fp, "qualified": false}))?,
                None,
            )?;
        }
        return Ok(json!({"generation": at(&w, "generation")?, "now": now()}));
    }
    qualified(c, &actor)?;
    if op == "worker.pull" {
        let t = c.need_value("ticket", at(a, "ticket")?)?;
        let project = c.need_value("project", at(&t, "project")?)?;
        let none = json!([]);
        let ok = py::within(get_or(at(&project, "policy")?, "workers", &none)?, &actor)?
            && py::within(at(&w, "roles")?, at(&t, "role")?)?
            && super::ticket_start::portable(c, &project, &t)?;
        require(ok, "denied", "")?;
        let x = work_claim(
            c,
            &json!({"ticket": at(&t, "id")?, "expected": at(a, "expected")?, "worker": actor}),
        )?;
        let ws = call(
            c,
            "git.prepare",
            json!({"ticket": at(&t, "id")?, "attempt": at(&x, "id")?}),
        )?;
        if truthy(get(&t, "checkpoint")?) {
            super::work::goes_on(c, &t, &ws)?;
        }
        workspace_tree(&ws, None)?;
        let files = transfer_files(&ws)?;
        let size = dumps_canonical(&Value::Object(files.clone()))?
            .chars()
            .count();
        require(size < 12 << 20, "transfer_limit", "")?;
        let fresh = c.need_value("ticket", at(&t, "id")?)?;
        work_transition(
            c,
            &fresh,
            "implementing",
            "remote worker acquired",
            json!({}),
        )?;
        let mut modes = Map::new();
        for (name, v) in items(&workspace_tree(&ws, None)?)? {
            modes.insert(name.clone(), v[1].clone());
        }
        let xid = text(at(&x, "id")?)?.to_string();
        economy::check_storage(c, &xid, at(&ws, "paths")?)?;
        let mut brief = loads(&c.read_artifact(text(at(&x, "context")?)?)?)?;
        let budget = launch_budget(c, &x, &brief)?;
        brief["budget"] = budget.clone();
        c.put(
            "attempt",
            &xid,
            &with(&x, json!({"transfer_budget": budget}))?,
            None,
        )?;
        return Ok(json!({
            "attempt": at(&x, "id")?, "fence": at(&x, "fence")?, "expires": at(&budget, "expires")?,
            "context": brief, "files": files, "modes": modes, "bases": at(&ws, "bases")?,
        }));
    }
    let x = c.need_value("attempt", at(a, "attempt")?)?;
    let ok = eq(at(&x, "worker")?, &actor) && eq(at(&x, "fence")?, at(a, "fence")?) && {
        let active = work_current(c, at(&x, "ticket")?)?;
        eq(at(&active, "id")?, at(&x, "id")?)
    };
    require(ok, "stale_attempt", "")?;
    let t = c.need_value("ticket", at(&x, "ticket")?)?;
    require(
        at(&t, "state")? == "implementing" && !truthy(get(&x, "launched")?),
        "stale_attempt",
        "",
    )?;
    let ws = c.need_value("workspace", at(&x, "id")?)?;
    let patches = at(a, "patches")?;
    let ok = items(patches)?
        .values()
        .all(|v| v.as_str().is_some_and(|s| s.contains('\n')));
    require(ok, "invalid_patch", "")?;
    let profile = c.need_value("profile", at(at(&x, "route")?, "profile")?)?;
    require(at(&profile, "provider")? == "offline", "denied", "")?;
    let tree_digest = get(a, "tree")?;
    require(
        tree_digest.as_str().is_some_and(|s| py::len(s) == 64),
        "missing_returned_tree",
        "",
    )?;
    launch(c, &t, &ws, &x, Some(patches), Some(tree_digest))?;
    let cand = call(
        c,
        "git.commit",
        json!({"ticket": at(&t, "id")?, "attempt": at(&x, "id")?}),
    )?;
    work_transition(
        c,
        &t,
        "verifying",
        "remote patch awaiting independent verification",
        json!({"candidate": at(&cand, "id")?}),
    )?;
    Ok(json!({"candidate": at(&cand, "id")?, "state": "submitted"}))
}

/// `checks.cmd(*args, timeout=..., check=False)`.
fn cmd(args: Vec<String>, timeout: f64) -> Result<(i64, String), Error> {
    checks::cmd(&args, b"", timeout, None, false, None)
}

fn profile_probe(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let p = c.need_value("profile", at(a, "id")?)?;
    require(
        truthy(get(&p, "authorized")?) && py::lt(&json!(now()), at(&p, "expires")?)?,
        "reauthenticate",
        "",
    )?;
    let provider = at(&p, "provider")?.clone();
    let ok = (provider == "codex" || provider == "claude")
        && truthy(get(&p, "volume")?)
        && !truthy(get(&p, "metered")?);
    require(ok, "native_volume_required", "")?;
    let tmp = Scratch::new()?;
    let (cmd_line, _name) = native(&p, &tmp.0, None)?;
    let image = json!(checks::image(&p)?);
    let end = cmd_line
        .iter()
        .position(|v| eq(v, &image))
        .ok_or_else(|| Error::raised("ValueError"))?;
    let base = argv(&cmd_line[..=end])?;
    let provider = text(&provider)?.to_string();
    let login: Vec<&str> = if provider == "codex" {
        vec!["codex", "login", "status"]
    } else {
        vec!["claude", "auth", "status", "--json"]
    };
    let mut version_args = base.clone();
    version_args.push(provider.clone());
    version_args.push("--version".into());
    let (rc, version) = cmd(version_args, 15.0)?;
    require(rc == 0, "missing_client", "")?;
    let mut login_args = base;
    login_args.extend(login.iter().map(|s| s.to_string()));
    let (status, raw) = cmd(login_args, 30.0)?;
    let signed = status == 0
        && if provider == "codex" {
            crate::pylib::text::lower(&raw).contains("logged in")
        } else {
            let parsed = py::json::loads_str(&raw).map_err(|e| match e {
                py::json::Loads::Invalid(name) => Error::raised(name),
                py::json::Loads::Unrepresentable => Error::new(FALLBACK, "unrepresentable status"),
            })?;
            get(&parsed, "loggedIn")? == &json!(true)
        };
    let id = ident(at(&p, "id")?);
    let shown = strip(&py::slice(&version, None, Some(100)));
    let data = json!({"revision": at(&p, "rev")?, "version": shown, "available": signed, "checked": now()});
    drop(tmp);
    c.put("login", &id, data.as_object().unwrap_or(&Map::new()), None)
}

fn numeric_ok(value: &Value) -> bool {
    match value {
        Value::Number(n) => n.as_f64().is_some_and(|f| f.is_finite() && f >= 0.0),
        _ => false,
    }
}

const META: &[&str] = &[
    "provider",
    "expires",
    "authorized",
    "model",
    "roles",
    "effort",
    "metered",
    "enforced_cash",
    "image",
    "volume",
    "network",
    "credential",
    "projects",
    "quota_start",
    "acceptance",
    "expected_cost",
    "expected_seconds",
    "hard_cap_reference",
    "argv",
    "resume",
    "resume_attempt",
    "concurrency",
    "response_edits",
    "timeout",
    "quota",
    "quality",
    "price",
    "identity",
    "tools",
    "enabled",
];

fn profile_put(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let provider = at(a, "provider")?.clone();
    let ok = matches!(provider.as_str(), Some("codex" | "claude" | "external"))
        && at(a, "authorized")? == &json!(true)
        && py::lt(&json!(now()), at(a, "expires")?)?;
    require(ok, "unauthorized", "")?;
    let ok = at(a, "id")? != "offline" && truthy(get(a, "image")?);
    require(ok, "protected", "")?;
    checks::image(a)?;
    let native_provider = provider == "codex" || provider == "claude";
    if truthy(get(a, "metered")?) {
        let zero = json!(0);
        let ok = native_provider
            && py::lt(&zero, get_or(a, "enforced_cash", &zero)?)?
            && !truthy(get(a, "volume")?)
            && truthy(get(a, "hard_cap_reference")?)
            && truthy(get(a, "credential")?);
        require(ok, "unbounded_meter", "")?;
    }
    if provider == "external" {
        let ok = match get(a, "argv")? {
            Value::Array(list) if !list.is_empty() => {
                list.iter()
                    .all(|arg| arg.as_str().is_some_and(|s| !s.contains('\0')))
                    && truthy(&list[0])
            }
            _ => false,
        };
        require(ok, "argv", "")?;
    }
    if let Some(v) = py::get_opt(a, "response_edits")? {
        require(v.is_boolean() && native_provider, "invalid_profile", "")?;
    }
    if let Some(v) = py::get_opt(a, "concurrency")? {
        let ok = v.as_i64().is_some_and(|n| 0 < n && n <= 128) && is_int(v);
        require(ok, "invalid_profile", "")?;
    }
    if truthy(get(a, "resume")?) {
        let empty = json!({});
        let prior = if truthy(get(a, "resume_attempt")?) {
            let id = knowledge::safe(at(a, "resume_attempt")?)?;
            c.need("attempt", &id)?
        } else {
            json!({})
        };
        let old = py::context_get(c, "profile", at(a, "id")?)?.unwrap_or(empty);
        let ok = (provider == "claude" || provider == "codex")
            && eq(
                get(&prior, "session")?,
                &json!(knowledge::safe(at(a, "resume")?)?),
            )
            && eq(at(at(&prior, "route")?, "profile")?, at(a, "id")?)
            && at(&prior, "state")? != "active"
            && eq(
                at(at(&prior, "route")?, "profile_revision")?,
                get(&old, "rev")?,
            )
            && ["provider", "identity", "volume", "credential"]
                .iter()
                .all(|k| {
                    eq(
                        get(&old, k).unwrap_or(&Value::Null),
                        get(a, k).unwrap_or(&Value::Null),
                    )
                });
        require(ok, "unsupported_resume", "")?;
    }
    for key in [
        "acceptance",
        "expected_seconds",
        "expected_cost",
        "quality",
        "quota",
        "timeout",
    ] {
        if let Some(value) = py::get_opt(a, key)? {
            require(numeric_ok(value), "invalid_profile", "")?;
            if key == "acceptance" {
                let ok = py::lt(&json!(0), value)? && py::le(value, &json!(1))?;
                require(ok, "invalid_profile", "")?;
            }
        }
    }
    let mut meta = Map::new();
    for (k, v) in items(a)? {
        if META.contains(&k.as_str()) {
            meta.insert(k.clone(), v.clone());
        }
    }
    if !meta.contains_key("enabled") {
        meta.insert("enabled".into(), json!(true));
    }
    let id = knowledge::safe(at(a, "id")?)?;
    let zero = json!(0);
    let profile = put_expected(c, "profile", &id, &meta, get_or(a, "expected", &zero)?)?;
    // A comparison for a previous model cannot suppress advice on its successor.
    if py::lt(&json!(1), at(&profile, "rev")?)? {
        for lesson in c.all("lesson")? {
            if eq(at(&lesson, "profile")?, at(&profile, "id")?) {
                let changed = with(
                    &lesson,
                    json!({"due": now(), "active": true, "decision": "profile_changed", "assessment": {}}),
                )?;
                put_expected(
                    c,
                    "lesson",
                    &ident(at(&lesson, "id")?),
                    &changed,
                    at(&lesson, "rev")?,
                )?;
            }
        }
    }
    Ok(profile)
}

/// `workspace_storage.change(c, a)`.
fn workspace_storage_change(c: &mut Store, a: &Value) -> Result<Value, Error> {
    super::workspace_storage::change(c, a)
}

/// `workspace_recovery.rebuild(c, a)`.
fn workspace_recovery_rebuild(c: &mut Store, a: &Value) -> Result<Value, Error> {
    super::workspace_recovery::rebuild(c, a)
}

/// `setsid()` in the child, as `start_new_session=True`.
fn new_session(cmd: &mut Command) {
    use std::os::unix::process::CommandExt;
    #[allow(unsafe_code)]
    // SAFETY: setsid is async-signal-safe and touches no memory of the parent.
    unsafe {
        cmd.pre_exec(|| {
            if libc::setsid() == -1 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
}

fn preview(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let web = json!("web");
    require(get_or(a, "service", &web)? == "web", "unsupported", "")?;
    let mut envs = Vec::new();
    for e in c.all("environment")? {
        if at(&e, "state")? != "ready"
            || !eq(get_or(a, "environment", at(&e, "id")?)?, at(&e, "id")?)
        {
            continue;
        }
        let candidate = c.need_value("candidate", at(&e, "candidate")?)?;
        let x = c.need_value("attempt", at(&candidate, "attempt")?)?;
        if eq(get_or(a, "ticket", at(&x, "ticket")?)?, at(&x, "ticket")?)
            && eq(get_or(a, "attempt", at(&x, "id")?)?, at(&x, "id")?)
        {
            envs.push(e);
        }
    }
    require(envs.len() == 1, "ambiguous_environment", "")?;
    let e = envs.remove(0);
    require(
        eq(at(&e, "generation")?, at(a, "generation")?),
        "wrong_generation",
        "",
    )?;
    let default = json!(120);
    let ttl = get_or(a, "ttl", &default)?;
    require(
        py::le(&json!(1), ttl)? && py::le(ttl, &json!(900))?,
        "ttl",
        "",
    )?;
    let token = uid();
    let expiry = py::add(&json!(now()), ttl)?;
    let mut cmd = Command::new(executable());
    cmd.arg("-IB")
        .arg(c.root.join("engine/preview.py"))
        .arg(py::str(at(&e, "id")?))
        .arg(py::str(at(&e, "generation")?))
        .arg(py::str(&expiry))
        .arg("")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    new_session(&mut cmd);
    let mut child = cmd.spawn().map_err(os)?;
    {
        let mut stdin = child
            .stdin
            .take()
            .ok_or_else(|| Error::raised("AttributeError"))?;
        stdin
            .write_all(format!("{token}\n").as_bytes())
            .map_err(os)?;
    }
    let mut line = String::new();
    if let Some(out) = child.stdout.take() {
        BufReader::new(out).read_line(&mut line).map_err(os)?;
    }
    let port: i64 = py::strip(&line)
        .parse()
        .map_err(|_| Error::raised("ValueError"))?;
    c.event(
        "preview",
        &ident(at(&e, "id")?),
        &json!({"pid": child.id(), "generation": at(&e, "generation")?, "expires": expiry}),
    )?;
    Ok(json!({"url": format!("http://127.0.0.1:{port}/{token}"), "expires": expiry}))
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    if op == "profile.inspect" {
        return inspect(at(a, "provider")?);
    }
    if op == "profile.probe" {
        return profile_probe(c, a);
    }
    if op == "profile.put" {
        return profile_put(c, a);
    }
    if op.starts_with("worker.") {
        return remote(c, op, a);
    }
    if op == "workspace.storage" {
        return workspace_storage_change(c, a);
    }
    if op == "workspace.recover" {
        return workspace_recovery_rebuild(c, a);
    }
    if op == "workspace.list" {
        let mut out = Vec::new();
        for w in c.all("workspace")? {
            if !truthy(get(a, "ticket")?) || eq(at(a, "ticket")?, at(&w, "ticket")?) {
                out.push(w);
            }
        }
        return Ok(Value::Array(out));
    }
    if op == "preview" {
        return preview(c, a);
    }
    let w = c.need_value("workspace", at(a, "attempt")?)?;
    if op == "logs" {
        let attempt = c.need_value("attempt", at(&w, "id")?)?;
        let proof = py::context_get(c, "proof", get(&w, "candidate")?)?;
        return Ok(json!({"attempt": attempt, "proof": proof}));
    }
    require(!truthy(get(&w, "removed")?), "removed", "")?;
    let root = c.home.join("diagnostics").join(uid());
    workspace_tree(&w, None)?;
    for (name, path) in items(at(&w, "paths")?)? {
        copytree(&folder(path)?, &root.join(name))?;
    }
    let shown = root.to_string_lossy().into_owned();
    c.event("diagnostic", &ident(at(&w, "id")?), &json!({"path": shown}))?;
    Ok(json!({"path": shown, "mode": "disposable"}))
}

/// Tests that compare with Python stand in for every agent, as Python's tests patch
/// `agents.launch`: `LAUNCH` gets the ticket and the workspace.
#[cfg(test)]
pub mod fake {
    use super::*;
    use std::cell::RefCell;

    pub type Launch = Box<dyn FnMut(&Value, &Value) -> Result<(), Error>>;

    thread_local! {
        pub static LAUNCH: RefCell<Option<Launch>> = const { RefCell::new(None) };
    }

    pub fn launch(t: &Value, w: &Value) -> Option<Result<(), Error>> {
        LAUNCH.with(|l| l.borrow_mut().as_mut().map(|f| f(t, w)))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rglob_order_matches_python() {
        let dir = std::env::temp_dir().join(format!("mw-agents-rglob-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        for d in ["a/b/c", "d/e", "f"] {
            fs::create_dir_all(dir.join(d)).unwrap();
        }
        for f in ["z", "a/1", "a/b/2", "a/b/c/3", "d/4", "d/e/5", "f/6", ".h"] {
            fs::write(dir.join(f), b"").unwrap();
        }
        let mut walk = Walk::new(&dir).unwrap();
        let mut got = Vec::new();
        while let Some(e) = walk.next().unwrap() {
            got.push(e.rel);
        }
        let script = format!(
            "from pathlib import Path\nimport json\nprint(json.dumps([p.relative_to({0:?}).as_posix() for p in Path({0:?}).rglob('*')]))",
            dir.to_string_lossy()
        );
        let out = Command::new("python3")
            .args(["-I", "-c", &script])
            .output()
            .unwrap();
        let want: Vec<String> = serde_json::from_slice(&out.stdout).unwrap();
        let _ = fs::remove_dir_all(&dir);
        assert_eq!(got, want);
    }

    #[test]
    fn byte_lines_match_bytes_splitlines() {
        assert_eq!(
            byte_lines(b"a\r\nb\rc\n\nd\x0be"),
            vec![&b"a"[..], b"b", b"c", b"", b"d\x0be"]
        );
        assert_eq!(byte_lines(b""), Vec::<&[u8]>::new());
        assert_eq!(byte_lines(b"x\n"), vec![&b"x"[..]]);
    }

    #[test]
    fn parents_match_pathlib() {
        assert_eq!(parents("a/b/c"), vec!["a/b", "a", "."]);
        assert_eq!(parents("/a/b"), vec!["/a", "/"]);
        assert_eq!(parents("a"), vec!["."]);
    }

    /// `vectors/gen_agents.py`: client output parsed as Python parses it.
    #[test]
    fn output_matches_python() {
        for case in crate::ops::testkit::vectors("agents") {
            let raw: Vec<u8> = (0..case["raw"].as_str().unwrap().len())
                .step_by(2)
                .map(|i| u8::from_str_radix(&case["raw"].as_str().unwrap()[i..i + 2], 16).unwrap())
                .collect();
            let provider = case["provider"].as_str().unwrap();
            let got = match case["fn"].as_str().unwrap() {
                "parse" => parse(provider, &raw),
                _ => reported_error(provider, &raw).map(|r| json!(r)),
            };
            if case["unrepresentable"] == json!(true) {
                // Documented: a number serde_json cannot hold makes the output invalid here.
                let got = got.unwrap_err();
                assert_eq!(got.code, "invalid_output", "{case}");
                continue;
            }
            crate::ops::testkit::check(&case, got);
        }
    }

    /// `tree` against Python's on the same synthetic workspaces.
    #[test]
    fn tree_matches_python() {
        let base = std::env::temp_dir().join(format!("mw-agents-tree-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        type Files<'a> = Vec<(&'a str, &'a [u8])>;
        let layouts: Vec<(&str, Files)> = vec![
            (
                "plain",
                vec![
                    ("a.txt", b"one"),
                    ("sub/b.sh", b"#!/bin/sh"),
                    (".git/HEAD", b"ref"),
                    ("empty", b""),
                ],
            ),
            (
                "secret",
                vec![
                    ("ok.txt", b"x"),
                    // Split so this source holds no key marker a delivery check would refuse.
                    (
                        "key.txt",
                        concat!("-----BEGIN ", "RSA PRIVATE KEY-----").as_bytes(),
                    ),
                ],
            ),
            ("private", vec![("ok.txt", b"x"), (".env", b"A=1")]),
            ("large", vec![("a", &[b'x'; 64]), ("b", &[b'y'; 64])]),
        ];
        let mut paths = Map::new();
        for (name, files) in &layouts {
            for (rel, data) in files {
                let p = base.join(name).join(rel);
                fs::create_dir_all(p.parent().unwrap()).unwrap();
                fs::write(&p, data).unwrap();
            }
            paths.insert((*name).into(), json!(base.join(name).to_string_lossy()));
        }
        fs::set_permissions(
            base.join("plain/sub/b.sh"),
            fs::Permissions::from_mode(0o755),
        )
        .unwrap();
        fs::create_dir_all(base.join("link")).unwrap();
        std::os::unix::fs::symlink("/nonexistent-mw-fixture", base.join("link/l")).unwrap();
        fs::create_dir_all(base.join("hard")).unwrap();
        fs::write(base.join("hard/a"), b"x").unwrap();
        fs::hard_link(base.join("hard/a"), base.join("hard/b")).unwrap();
        let mut cases = Vec::new();
        for name in [
            "plain", "secret", "private", "large", "link", "hard", "missing",
        ] {
            let one = json!({name: base.join(name).to_string_lossy()});
            cases.push((one.clone(), json!(1 << 20)));
            cases.push((one, json!(100)));
        }
        cases.push((Value::Object(paths), json!(96 << 20)));
        let engine = crate::ops::testkit::root().join("engine");
        for (paths, limit) in cases {
            let script = format!(
                "import json, sys\nsys.path.insert(0, {engine:?})\nimport agents\nfrom core import Error\n\
                 try:\n    r = {{'ok': agents.tree(json.loads(sys.argv[1]), limit=json.loads(sys.argv[2]))}}\n\
                 except Error as e:\n    r = {{'error': e.code, 'message': str(e)}}\n\
                 except Exception as e:\n    r = {{'raised': type(e).__name__}}\nprint(json.dumps(r))",
                engine = engine.to_string_lossy()
            );
            let out = Command::new("python3")
                .args([
                    "-I",
                    "-B",
                    "-c",
                    &script,
                    &paths.to_string(),
                    &limit.to_string(),
                ])
                .output()
                .unwrap();
            let expect: Value = serde_json::from_slice(&out.stdout).unwrap();
            crate::ops::testkit::check(
                &json!({"paths": paths, "expect": expect}),
                tree(&paths, None, &limit),
            );
        }
        let _ = fs::remove_dir_all(&base);
    }
}
