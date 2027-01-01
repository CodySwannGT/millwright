//! Port of `engine/ops_retirement.py`: the offline retirement verifier for a stopped installation.
//! No service, shell or provider authority. Helper-only: `ops` calls `plan`, `sha`, `seal` (backup)
//! and `custody` (restore); `main` is the module's `__main__`, the operator's command that disposes
//! of a retired home once its custody is proven.
//!
//! Names are read as bytes and handled as Python's `os.fsdecode` sees them (`surrogateescape`), so
//! inventory keys, sort order and digests match Python for any file name. Known limits against
//! Python:
//! - `seal` returns FALLBACK for a backed-up file whose name is not UTF-8: `exported` cannot hold
//!   Python's key for it.
//! - `main` returns FALLBACK (run the Python command instead) before any effect when a manifest,
//!   custody receipt or proof holds JSON Rust cannot hold exactly. Its argument parsing follows
//!   argparse for the forms operators use (`--name value`, `--name=value`, unique prefixes, `-h`),
//!   with argparse's exit status 2 but not its usage message on standard error.

use super::ops_health::{
    DIRECTORY, fstat, is_dir_mode, is_reg_mode, last_os, open_at, python_home, read_fd, scan,
    stat_at,
};
use super::ops_writer::{pathlib_str, private, write};
use crate::py;
use crate::pylib::path::realpath;
use mw_core::{canonical, digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, current_uid, now, require, uid};
use serde_json::{Map, Value, json};
use std::ffi::{CString, OsStr};
use std::fs;
use std::os::fd::{AsRawFd, RawFd};
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};

/// A directory entry's name: Python's decoded code points and the bytes on disk.
type Name = (Vec<u32>, Vec<u8>);
/// What `rglob` calls for each path: the path and its parts relative to the root.
pub(crate) type Visit<'a> = &'a mut dyn FnMut(&Path, &[Vec<u8>]) -> Result<(), Error>;

const FILE: libc::c_int = libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_NONBLOCK;

/// `ops.BACKUP_DIRS`.
pub const BACKUP_DIRS: [&str; 8] = [
    "artifacts",
    "archive",
    "intelligence",
    "repos",
    "release.pub",
    "migrations",
    "checkpoints",
    "workspaces",
];

const RETAINED_NAMES: [&str; 8] = [
    "state.db",
    "state.db-wal",
    "state.db-shm",
    "writer.json",
    "controller.lock",
    "logs/scheduler.jsonl",
    "keys/release.pem",
    "keys/migration.age",
];

// ---- Python strings for file names: `os.fsdecode` with `surrogateescape`.

/// The code points Python decodes from a file name.
fn decode(name: &[u8]) -> Vec<u32> {
    let mut out = Vec::new();
    let mut rest = name;
    while !rest.is_empty() {
        match std::str::from_utf8(rest) {
            Ok(s) => {
                out.extend(s.chars().map(u32::from));
                break;
            }
            Err(e) => {
                let good = e.valid_up_to();
                let text = std::str::from_utf8(&rest[..good]).unwrap_or_default();
                out.extend(text.chars().map(u32::from));
                let bad = e.error_len().unwrap_or(rest.len() - good);
                out.extend(
                    rest[good..good + bad]
                        .iter()
                        .map(|b| 0xDC00 + u32::from(*b)),
                );
                rest = &rest[good + bad..];
            }
        }
    }
    out
}

/// `json.dumps(s)` with `ensure_ascii`, for a Python string given as code points.
fn json_str(s: &[u32]) -> String {
    let mut out = String::from("\"");
    for &c in s {
        match c {
            0x22 => out.push_str("\\\""),
            0x5C => out.push_str("\\\\"),
            0x0A => out.push_str("\\n"),
            0x0D => out.push_str("\\r"),
            0x09 => out.push_str("\\t"),
            0x08 => out.push_str("\\b"),
            0x0C => out.push_str("\\f"),
            0x20..=0x7E => out.push(char::from_u32(c).unwrap_or('?')),
            0x10000.. => {
                let v = c - 0x10000;
                out.push_str(&format!(
                    "\\u{:04x}\\u{:04x}",
                    0xD800 + (v >> 10),
                    0xDC00 + (v & 0x3FF)
                ));
            }
            _ => out.push_str(&format!("\\u{c:04x}")),
        }
    }
    out.push('"');
    out
}

/// `digest(path)` for a path given as code points.
fn digest_str(s: &[u32]) -> String {
    sha256_hex(json_str(s).as_bytes())
}

fn text(s: &str) -> Vec<u32> {
    s.chars().map(u32::from).collect()
}

// ---- Files.

fn os(e: std::io::Error) -> Error {
    py::os_error(&e)
}

fn cpath(p: &Path) -> Result<CString, Error> {
    CString::new(p.as_os_str().as_bytes()).map_err(|_| Error::raised("ValueError"))
}

/// `os.lstat(path)`.
fn lstat(p: &Path) -> Result<libc::stat, Error> {
    let c = cpath(p)?;
    // SAFETY: `st` is filled by lstat on success.
    #[allow(unsafe_code)]
    unsafe {
        let mut st: libc::stat = std::mem::zeroed();
        if libc::lstat(c.as_ptr(), &mut st) != 0 {
            return Err(last_os());
        }
        Ok(st)
    }
}

/// `os.stat(path)`, following symlinks.
fn stat(p: &Path) -> Result<libc::stat, Error> {
    let c = cpath(p)?;
    // SAFETY: `st` is filled by stat on success.
    #[allow(unsafe_code)]
    unsafe {
        let mut st: libc::stat = std::mem::zeroed();
        if libc::stat(c.as_ptr(), &mut st) != 0 {
            return Err(last_os());
        }
        Ok(st)
    }
}

/// `Path.exists()`.
fn exists(p: &Path) -> bool {
    stat(p).is_ok()
}

/// `Path.is_symlink()`.
fn is_symlink(p: &Path) -> bool {
    lstat(p).is_ok_and(|s| s.st_mode & libc::S_IFMT == libc::S_IFLNK)
}

/// `Path.is_dir()`.
fn is_dir(p: &Path) -> bool {
    stat(p).is_ok_and(|s| is_dir_mode(s.st_mode))
}

/// `Path.is_file()`.
fn is_file(p: &Path) -> bool {
    stat(p).is_ok_and(|s| is_reg_mode(s.st_mode))
}

/// `[st_dev, st_ino]`, as Python's `os.stat_result` reports them.
fn identity(s: &libc::stat) -> Value {
    #[allow(clippy::unnecessary_cast)]
    let (dev, ino) = (s.st_dev as i64, s.st_ino as u64);
    json!([dev, ino])
}

fn same(a: &libc::stat, b: &libc::stat) -> bool {
    a.st_dev == b.st_dev && a.st_ino == b.st_ino
}

/// `sha(path)`: the SHA-256 of a regular, singly linked file.
pub fn sha(path: &Path) -> Result<String, Error> {
    let s = lstat(path)?;
    require(is_reg_mode(s.st_mode) && s.st_nlink == 1, "UNSAFE_FILE", "")?;
    Ok(sha256_hex(&fs::read(path).map_err(os)?))
}

// ---- pathlib on strings.

/// The root and the components of `str(Path(s))`.
fn split(s: &str) -> (String, Vec<String>) {
    let norm = pathlib_str(s);
    let root = if norm.starts_with("//") && !norm.starts_with("///") {
        "//"
    } else if norm.starts_with('/') {
        "/"
    } else {
        ""
    };
    let tail = norm[root.len()..]
        .split('/')
        .filter(|p| !p.is_empty() && *p != ".")
        .map(str::to_string)
        .collect();
    (root.to_string(), tail)
}

fn join_parts(root: &str, tail: &[String]) -> String {
    let joined = format!("{root}{}", tail.join("/"));
    if joined.is_empty() {
        ".".into()
    } else {
        joined
    }
}

/// `Path(a).is_relative_to(b)`: `b == a or b in a.parents`.
fn is_relative_to(a: &str, b: &str) -> bool {
    let (ra, ta) = split(a);
    let (rb, tb) = split(b);
    ra == rb && tb.len() <= ta.len() && ta[..tb.len()] == tb[..]
}

/// `len(Path(s).parts)`.
fn parts(s: &str) -> usize {
    let (root, tail) = split(s);
    tail.len() + usize::from(!root.is_empty())
}

/// `str(Path(s).parent)`.
fn parent(s: &str) -> String {
    let (root, mut tail) = split(s);
    tail.pop();
    join_parts(&root, &tail)
}

/// `Path(s).name`.
fn name(s: &str) -> String {
    split(s).1.pop().unwrap_or_default()
}

/// `str(Path(s).with_name(n))`.
fn with_name(s: &str, n: &str) -> Result<String, Error> {
    if n.is_empty() || n.contains('/') || n == "." {
        return Err(Error::raised("ValueError"));
    }
    let (root, mut tail) = split(s);
    if tail.pop().is_none() {
        return Err(Error::raised("ValueError"));
    }
    tail.push(n.to_string());
    Ok(join_parts(&root, &tail))
}

/// `Path(s).resolve() == Path(s)`.
fn resolved(s: &str) -> Result<bool, Error> {
    if s.contains('\0') {
        return Err(Error::raised("ValueError"));
    }
    Ok(realpath(&pathlib_str(s)) == pathlib_str(s))
}

/// `str(Path(s).resolve())`.
fn resolve(s: &str) -> Result<String, Error> {
    if s.contains('\0') {
        return Err(Error::raised("ValueError"));
    }
    Ok(realpath(&pathlib_str(s)))
}

/// `os.path.expanduser("~")`.
fn user_home() -> Result<String, Error> {
    let home = match std::env::var_os("HOME") {
        Some(h) => h.to_string_lossy().into_owned(),
        None => {
            // SAFETY: getpwuid returns a pointer into static storage or null.
            #[allow(unsafe_code)]
            unsafe {
                let pw = libc::getpwuid(libc::getuid());
                if pw.is_null() {
                    return Err(Error::raised("RuntimeError"));
                }
                std::ffi::CStr::from_ptr((*pw).pw_dir)
                    .to_string_lossy()
                    .into_owned()
            }
        }
    };
    let trimmed = home.trim_end_matches('/');
    Ok(if trimmed.is_empty() {
        "/".into()
    } else {
        trimmed.into()
    })
}

/// `os.path.ismount(path)`.
fn is_mount(p: &str) -> bool {
    let Ok(s1) = lstat(Path::new(p)) else {
        return false;
    };
    if s1.st_mode & libc::S_IFMT == libc::S_IFLNK {
        return false;
    }
    let up = crate::pylib::path::join(p, "..");
    let s2 = match lstat(Path::new(&up)) {
        Ok(s) => s,
        Err(_) => match lstat(Path::new(&realpath(&up))) {
            Ok(s) => s,
            Err(_) => return false,
        },
    };
    s1.st_dev != s2.st_dev || s1.st_ino == s2.st_ino
}

fn utf8(p: &Path) -> Result<&str, Error> {
    p.to_str()
        .ok_or_else(|| Error::new(FALLBACK, "path is not UTF-8"))
}

/// `boundary(home)`: a private, unmounted home that holds neither the user's home nor this engine.
pub fn boundary(home: &str, package: &Path) -> Result<(), Error> {
    let absolute = home.starts_with('/');
    let ok = absolute
        && resolved(home)?
        && parts(home) >= 4
        && !is_relative_to(&resolve(&user_home()?)?, home)
        && !is_relative_to(
            &resolve(utf8(&package.join("engine/ops_retirement.py"))?)?,
            home,
        )
        && !is_mount(&pathlib_str(home));
    require(ok, "UNSAFE_HOME", "")?;
    let up = stat(Path::new(&parent(home)))?;
    require(
        up.st_uid == current_uid() && up.st_mode & 0o022 == 0,
        "UNSAFE_PARENT",
        "",
    )
}

// ---- Inventory.

/// `inventory(root, checkpoint=..., delete=...)`: traverse the actual directory descriptors.
/// Never delete a name taken from a document.
pub fn inventory(
    root: RawFd,
    checkpoint: bool,
    delete: Option<&Value>,
) -> Result<Map<String, Value>, Error> {
    let dev = fstat(root)?.st_dev;
    let mut result = Map::new();
    visit(root, &[], dev, checkpoint, delete, &mut result)?;
    Ok(result)
}

/// `os.listdir(fd)` as (code points, bytes), sorted as Python sorts the decoded names.
fn listdir(fd: RawFd) -> Result<Vec<Name>, Error> {
    let mut names: Vec<Name> = scan(fd)?
        .into_iter()
        .map(|(n, _)| (decode(&n), n))
        .collect();
    names.sort();
    Ok(names)
}

fn visit(
    fd: RawFd,
    prefix: &[u32],
    dev: libc::dev_t,
    checkpoint: bool,
    delete: Option<&Value>,
    result: &mut Map<String, Value>,
) -> Result<(), Error> {
    for (decoded, raw) in listdir(fd)? {
        let mut path = prefix.to_vec();
        path.extend(&decoded);
        let key = digest_str(&path);
        let s = stat_at(fd, &raw)?;
        require(
            s.st_dev == dev && s.st_uid == current_uid(),
            "UNSAFE_OWNER",
            "",
        )?;
        let directory = is_dir_mode(s.st_mode);
        require(
            directory || (is_reg_mode(s.st_mode) && s.st_nlink == 1),
            "UNSAFE_ENTRY",
            "",
        )?;
        if checkpoint && (path == text("state.db-shm") || path == text("state.db-wal")) {
            require(
                path == text("state.db-shm") || s.st_size == 0,
                "UNCHECKPOINTED",
                "",
            )?;
            continue;
        }
        let child = open_at(Some(fd), &raw, if directory { DIRECTORY } else { FILE })?;
        require(same(&fstat(child.0)?, &s), "TREE_CHANGED", "")?;
        let last = if directory {
            json!("directory")
        } else {
            json!(sha256_hex(&read_fd(child.0)?))
        };
        let row = json!([identity(&s)[0], identity(&s)[1], last]);
        result.insert(key.clone(), row.clone());
        if let Some(tree) = delete {
            let known = py::get(tree, &key, &Value::Null)?;
            require(py::eq(known, &row), "TREE_CHANGED", "")?;
        }
        if directory {
            let mut inner = path.clone();
            inner.push(u32::from('/'));
            visit(child.0, &inner, dev, checkpoint, delete, result)?;
        }
        drop(child);
        if delete.is_some() {
            require(same(&stat_at(fd, &raw)?, &s), "TREE_CHANGED", "")?;
            let name = CString::new(raw.clone()).map_err(|_| Error::raised("ValueError"))?;
            let flags = if directory { libc::AT_REMOVEDIR } else { 0 };
            // SAFETY: a NUL-terminated name relative to a directory descriptor we own.
            #[allow(unsafe_code)]
            let rc = unsafe { libc::unlinkat(fd, name.as_ptr(), flags) };
            if rc != 0 {
                return Err(last_os());
            }
        }
    }
    Ok(())
}

// ---- `Path.rglob("*")`, in Python 3.14's order.

/// One `os.scandir(path)`, materialized: (name, is_dir without following links). An error skips
/// the directory, as the globber does.
fn entries(dir: &Path) -> Vec<(Vec<u8>, bool)> {
    let Ok(read) = fs::read_dir(dir) else {
        return Vec::new();
    };
    let mut out = Vec::new();
    for entry in read {
        let Ok(entry) = entry else {
            return Vec::new();
        };
        let directory = entry.file_type().is_ok_and(|t| t.is_dir());
        out.push((entry.file_name().as_bytes().to_vec(), directory));
    }
    out
}

/// Call `f(path, relative parts)` for each path `root.rglob("*")` yields, in order, stopping at
/// the first error.
pub(crate) fn rglob(root: &Path, f: Visit) -> Result<(), Error> {
    fn children(dir: &Path, rel: &[Vec<u8>], f: Visit) -> Result<(), Error> {
        for (name, _) in entries(dir) {
            let mut parts = rel.to_vec();
            parts.push(name.clone());
            f(&dir.join(OsStr::from_bytes(&name)), &parts)?;
        }
        Ok(())
    }
    children(root, &[], f)?;
    let mut stack: Vec<(PathBuf, Vec<Vec<u8>>)> = vec![(root.to_path_buf(), Vec::new())];
    while let Some((dir, rel)) = stack.pop() {
        for (name, directory) in entries(&dir) {
            if directory {
                let path = dir.join(OsStr::from_bytes(&name));
                let mut parts = rel.clone();
                parts.push(name);
                children(&path, &parts, f)?;
                stack.push((path, parts));
            }
        }
    }
    Ok(())
}

fn joined(parts: &[Vec<u8>]) -> Vec<u8> {
    parts.join(&b'/')
}

/// `check_scope(c)`: decline enrollment in automatic disposal when the owner must first resolve
/// other assets.
pub fn check_scope(c: &Store) -> Result<(), Error> {
    let home_path = python_home(c);
    let home = utf8(&home_path)?.to_string();
    boundary(&home, &c.root)?;
    require(
        !exists(&home_path.join("mw.sock")),
        "STOP_CONTROLLER_FIRST",
        "",
    )?;
    let mut ready = false;
    for e in c.all("environment")? {
        if py::eq(py::get(&e, "state", &Value::Null)?, &json!("ready")) {
            ready = true;
            break;
        }
    }
    require(!ready, "DRAIN_FIRST", "")?;
    let mut live = false;
    for r in c.all("release")? {
        let state = py::get(&r, "state", &Value::Null)?;
        // `state in ("canary", "active", "installing") or r.get("restoring")`.
        if ["canary", "active", "installing"]
            .iter()
            .any(|s| py::eq(state, &json!(s)))
            || py::truthy(py::get(&r, "restoring", &Value::Null)?)
        {
            live = true;
            break;
        }
    }
    require(!live, "DRAIN_FIRST", "")?;
    let telemetry = c
        .get("telemetry", "scheduler")?
        .unwrap_or_else(|| json!({}));
    let grants = c.all("grant")?;
    rglob(&home_path, &mut |path, rel| {
        require(!is_symlink(path), "UNSAFE_ENTRY", "")?;
        if is_dir(path) {
            return Ok(());
        }
        let top = rel[0].as_slice();
        let name = rel[rel.len() - 1].as_slice();
        if top == b"artifacts" || top == b"archive" {
            require(
                rel.len() == 2 && sha(path)?.as_bytes() == name,
                "UNOWNED_MATERIAL",
                "",
            )?;
        }
        let whole = joined(rel);
        if whole == b"logs/scheduler.jsonl" {
            let expected = py::get(&telemetry, "sha256", &Value::Null)?;
            require(py::eq(&json!(sha(path)?), expected), "UNOWNED_MATERIAL", "")?;
        }
        if BACKUP_DIRS.iter().any(|d| d.as_bytes() == top)
            || RETAINED_NAMES
                .iter()
                .any(|n| n.as_bytes() == whole.as_slice())
        {
            return Ok(());
        }
        if top == b"keys" {
            for g in &grants {
                let file = py::get(g, "file", &Value::Null)?;
                if file.as_str().is_some_and(|f| f.as_bytes() == name) {
                    return Ok(());
                }
            }
        }
        Err(Error::new(
            "UNOWNED_MATERIAL",
            "Move operator files to separate custody before retirement",
        ))
    })?;
    let fd = open_at(None, home_path.as_os_str().as_bytes(), DIRECTORY)?;
    inventory(fd.0, false, None)?;
    Ok(())
}

/// `plan(c, a)`: a retirement policy, checking the scope when a retention deadline is set.
pub fn plan(c: &Store, a: &Value) -> Result<Value, Error> {
    let deadline = py::get(a, "retain_until", &Value::Null)?.clone();
    let valid = match &deadline {
        Value::Null => true,
        // `type(deadline) is int and 0 <= deadline < 2**63`.
        Value::Number(n) => n.as_i64().is_some_and(|d| d >= 0),
        _ => false,
    };
    require(valid, "INVALID_RETENTION", "")?;
    if !deadline.is_null() {
        check_scope(c)?;
    }
    Ok(json!({"id": uid(), "retain_until": deadline, "issued": now()}))
}

/// `seal(c, rec, auth, policy, exported)`: the registry and SQLite are already retired. Persist a
/// private, externally pinned manifest.
pub fn seal(
    c: &Store,
    rec: &Value,
    auth: &Value,
    policy: &Value,
    exported: &Value,
) -> Result<Value, Error> {
    let home_path = python_home(c);
    let home = utf8(&home_path)?.to_string();
    let sha256 = py::item(rec, "sha256")?.clone();
    let home_digest =
        digest(&json!(pathlib_str(&home))).map_err(|_| Error::raised("ValueError"))?;
    let authority = py::item(auth, "path")?.clone();
    let prior = digest(py::item(auth, "token")?).map_err(|_| Error::raised("ValueError"))?;
    let root = lstat(&home_path)?;
    let mut receipt = py::merge(
        policy,
        json!({
            "instance": c.instance, "sha256": sha256, "home": home_digest,
            "authority": authority, "prior": prior, "root": identity(&root),
        }),
    );
    if !py::item(policy, "retain_until")?.is_null() {
        let busy: i64 = c
            .db()
            .query_row("pragma wal_checkpoint(truncate)", [], |r| r.get(0))
            .map_err(py::sql_error)?;
        require(busy == 0, "UNCHECKPOINTED", "")?;
        let fd = open_at(None, home_path.as_os_str().as_bytes(), DIRECTORY)?;
        let tree = inventory(fd.0, true, None)?;
        drop(fd);
        rglob(&home_path, &mut |path, rel| {
            let top = rel[0].as_slice();
            if BACKUP_DIRS.iter().any(|d| d.as_bytes() == top) && is_file(path) {
                let whole = joined(rel);
                let Ok(key) = String::from_utf8(whole.clone()) else {
                    return Err(Error::new(FALLBACK, "a backed-up file name is not UTF-8"));
                };
                let found = py::get(exported, &key, &Value::Null)?;
                let row = tree
                    .get(&digest_str(&decode(&whole)))
                    .ok_or_else(|| Error::raised("KeyError"))?;
                let last = row
                    .as_array()
                    .and_then(|r| r.last())
                    .cloned()
                    .unwrap_or(Value::Null);
                require(py::eq(found, &last), "EXPORT_INCOMPLETE", "")?;
            }
            Ok(())
        })?;
        if let Value::Object(m) = &mut receipt {
            m.insert("tree".into(), Value::Object(tree));
        }
    }
    let output = match py::item(rec, "output")? {
        Value::String(s) => s.clone(),
        _ => return Err(Error::raised("TypeError")),
    };
    let sidecar = pathlib_str(&format!("{output}.retirement.json"));
    py::path_arg(&sidecar)?;
    let text = canonical(&receipt).map_err(|_| Error::raised("ValueError"))?;
    write(Path::new(&sidecar), text.as_bytes(), true)?;
    let sealed = sha(Path::new(&sidecar))?;
    let path = match py::item(auth, "path")? {
        Value::String(s) => s.clone(),
        _ => return Err(Error::raised("TypeError")),
    };
    let id = match py::item(policy, "id")? {
        Value::String(s) => s.clone(),
        _ => return Err(Error::raised("TypeError")),
    };
    let pin = with_name(&path, &format!("{id}.policy"))?;
    py::path_arg(&pin)?;
    write(Path::new(&pin), sealed.as_bytes(), true)?;
    let retirement = py::merge(policy, json!({"manifest": sidecar, "digest": sealed}));
    Ok(py::merge(rec, json!({"retirement": retirement})))
}

/// `re.fullmatch("[0-9a-f]{32}", key)` for a value that must be a string.
fn retirement_key(key: &Value) -> Result<bool, Error> {
    match key {
        Value::String(k) => Ok(k.chars().count() == 32
            && k.chars()
                .all(|c| c.is_ascii_digit() || ('a'..='f').contains(&c))),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `custody(auth, meta, archive, new)`: only the successful restore path calls this after taking
/// ownership and verifying the journal.
pub fn custody(auth: &Path, meta: &Value, archive: &Value, new: &Value) -> Result<(), Error> {
    let policy = py::get(meta, "retirement", &Value::Null)?;
    if !py::truthy(policy) {
        return Ok(());
    }
    let key = py::item(policy, "id")?;
    require(retirement_key(key)?, "INVALID_RETIREMENT", "")?;
    let key = key.as_str().unwrap_or_default();
    let receipt = json!({
        "id": key, "instance": py::item(meta, "instance")?, "sha256": archive,
        "prior": py::item(meta, "fence")?,
        "owner": digest(py::item(new, "token")?).map_err(|_| Error::raised("ValueError"))?,
        "received": now(),
    });
    let target = with_name(utf8(auth)?, &format!("{key}.custody"))?;
    let text = canonical(&receipt).map_err(|_| Error::raised("ValueError"))?;
    write(Path::new(&target), text.as_bytes(), true)
}

// ---- The command.

/// The command's arguments (`--home`, `--instance`, `--export`, `--manifest-sha256`, and the
/// optional `--confirm` and `--escrow`).
#[derive(Debug, Default, Clone)]
pub struct Args {
    pub home: String,
    pub instance: String,
    pub export: String,
    pub manifest_sha256: String,
    pub confirm: Option<String>,
    pub escrow: Option<String>,
}

fn loads(data: &[u8]) -> Result<Value, Error> {
    py::json::loads(data).map_err(|e| match e {
        py::json::Loads::Invalid(name) => Error::raised(name),
        py::json::Loads::Unrepresentable => Error::new(FALLBACK, "JSON Rust cannot hold exactly"),
    })
}

/// `run(args)`: verify the manifest, its pinned policy and the new owner's custody, then dispose of
/// the home under the old writer fence.
pub fn run(args: &Args, package: &Path) -> Result<Value, Error> {
    let home = pathlib_str(&args.home);
    boundary(&home, package)?;
    let export = pathlib_str(&args.export);
    require(
        resolved(&export)? && !is_relative_to(&export, &home),
        "UNSAFE_EXPORT",
        "",
    )?;
    let manifest = PathBuf::from(format!("{export}.retirement.json"));
    let manifest_data = fs::read(&manifest).map_err(os)?;
    require(
        sha256_hex(&manifest_data) == args.manifest_sha256
            && sha(&manifest)? == args.manifest_sha256,
        "MANIFEST_DRIFT",
        "",
    )?;
    let m = loads(&manifest_data)?;
    require(
        py::eq(py::item(&m, "instance")?, &json!(args.instance))
            && py::eq(
                py::item(&m, "home")?,
                &json!(digest(&json!(home)).map_err(|_| Error::raised("ValueError"))?),
            ),
        "INSTANCE_MISMATCH",
        "",
    )?;
    require(
        py::eq(&json!(sha(Path::new(&export))?), py::item(&m, "sha256")?),
        "BACKUP_MISMATCH",
        "",
    )?;
    let key = py::item(&m, "id")?;
    require(retirement_key(key)?, "INVALID_RETIREMENT", "")?;
    let key = key.as_str().unwrap_or_default().to_string();
    let auth = match py::item(&m, "authority")? {
        Value::String(s) => pathlib_str(s),
        _ => return Err(Error::raised("TypeError")),
    };
    let ok = resolved(&auth)?
        && name(&parent(&auth)) == ".mw-fences"
        && !is_relative_to(&auth, &home)
        && private(Path::new(&with_name(&auth, &format!("{key}.policy"))?))?
            == args.manifest_sha256;
    require(ok, "POLICY_MISMATCH", "")?;
    let retain = py::item(&m, "retain_until")?;
    let ok = !retain.is_null() && {
        let both = [py::item(&m, "issued")?.clone(), retain.clone()];
        let latest = py::extreme(both.iter(), true)?;
        py::le(latest, &json!(now()))?
    };
    require(ok, "RETAINED", "")?;
    let accepted = with_name(&auth, &format!("{key}.custody"))?;
    require(exists(Path::new(&accepted)), "CUSTODY_REQUIRED", "")?;
    let ack = loads(private(Path::new(&accepted))?.as_bytes())?;
    let mut ok = true;
    for k in ["id", "sha256", "prior", "instance"] {
        if !py::eq(py::item(&ack, k)?, py::item(&m, k)?) {
            ok = false;
            break;
        }
    }
    let ok = ok && !py::eq(py::item(&ack, "owner")?, py::item(&m, "prior")?);
    require(ok, "CUSTODY_REQUIRED", "")?;
    let output = PathBuf::from(format!("{export}.removed.json"));
    let lock = fs::File::open(&auth).map_err(os)?;
    // SAFETY: flock on a descriptor this File owns.
    #[allow(unsafe_code)]
    if unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
        return Err(last_os());
    }
    let held = read_fd(lock.as_raw_fd())?;
    let held = String::from_utf8(held).map_err(|_| Error::raised("UnicodeDecodeError"))?;
    require(
        py::eq(&json!(held), py::item(&ack, "owner")?),
        "WRITER_DRIFT",
        "",
    )?;
    let result = dispose(&home, &m, args, &output, &ack);
    drop(lock);
    result
}

/// `retained[-1]`.
fn last(v: &Value) -> Result<Value, Error> {
    match v {
        Value::Array(a) => a.last().cloned().ok_or_else(|| Error::raised("IndexError")),
        Value::String(s) => s
            .chars()
            .last()
            .map(|c| json!(c.to_string()))
            .ok_or_else(|| Error::raised("IndexError")),
        Value::Object(_) => Err(Error::raised("KeyError")),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `dispose(home, m, args, output, ack)`.
fn dispose(home: &str, m: &Value, args: &Args, output: &Path, ack: &Value) -> Result<Value, Error> {
    let key = py::item(m, "id")?.as_str().unwrap_or_default().to_string();
    let holding = crate::pylib::path::join(&parent(home), &format!(".mw-retiring-{key}"));
    let instance = match py::item(m, "instance")? {
        Value::String(s) => s.clone(),
        _ => return Err(Error::raised("TypeError")),
    };
    let confirm = format!("remove:{instance}:{key}");
    let home_path = Path::new(home);
    let holding_path = Path::new(&holding);
    if exists(output) {
        let proof = loads(private(output)?.as_bytes())?;
        let ok = py::eq(
            py::get(&proof, "manifest", &Value::Null)?,
            &json!(args.manifest_sha256),
        ) && !exists(home_path)
            && !exists(holding_path);
        require(ok, "REUSE_DETECTED", "")?;
        return Ok(proof);
    }
    let confirming = args.confirm.as_deref().filter(|c| !c.is_empty());
    if let Some(given) = confirming {
        require(given == confirm, "CONFIRMATION_MISMATCH", "")?;
    }
    let tree = py::item(m, "tree")?;
    for file in ["migration.age", "release.pem"] {
        let retained = py::get(
            tree,
            &digest_str(&text(&format!("keys/{file}"))),
            &Value::Null,
        )?;
        if py::truthy(retained) {
            let escrow = args.escrow.as_deref().filter(|e| !e.is_empty());
            require(escrow.is_some(), "KEY_CUSTODY_REQUIRED", "")?;
            let target = crate::pylib::path::join(&pathlib_str(escrow.unwrap_or_default()), file);
            let real = resolve(&target)?;
            let ok = !is_relative_to(&real, home)
                && !is_relative_to(&real, &holding)
                && !private(Path::new(&target))?.is_empty()
                && py::eq(&json!(sha(Path::new(&target))?), &last(retained)?);
            require(ok, "KEY_CUSTODY_REQUIRED", "")?;
        }
    }
    let interrupted = exists(holding_path);
    let selected = if interrupted { holding_path } else { home_path };
    require(!interrupted || !exists(home_path), "REUSE_DETECTED", "")?;
    let ok = !is_symlink(selected)
        && py::eq(&identity(&lstat(selected)?), py::item(m, "root")?)
        && lstat(selected)?.st_mode & 0o077 == 0;
    require(ok, "HOME_REPLACED", "")?;
    let root_id = py::item(m, "root")?;
    let parent_fd = open_at(None, parent(home).as_bytes(), DIRECTORY)?;
    let selected_name = name(utf8(selected)?);
    let root = open_at(Some(parent_fd.0), selected_name.as_bytes(), DIRECTORY)?;
    require(
        py::eq(&identity(&fstat(root.0)?), root_id),
        "HOME_REPLACED",
        "",
    )?;
    let observed = inventory(root.0, false, None)?;
    let same_tree = py::eq(&Value::Object(observed.clone()), tree);
    let ok = same_tree
        || (interrupted && {
            let Value::Object(known) = tree else {
                return Err(Error::raised("AttributeError"));
            };
            observed
                .iter()
                .all(|(k, v)| known.get(k).is_some_and(|w| py::eq(v, w)))
        });
    require(ok, "TREE_CHANGED", "")?;
    if confirming.is_none() {
        return Ok(json!({
            "status": "eligible", "instance": instance, "entries": observed.len(),
            "confirmation": confirm, "custody": py::item(ack, "received")?,
            "retain_until": py::item(m, "retain_until")?,
        }));
    }
    let home_name = CString::new(name(home)).map_err(|_| Error::raised("ValueError"))?;
    let holding_name = CString::new(name(&holding)).map_err(|_| Error::raised("ValueError"))?;
    if !interrupted {
        require(
            !is_symlink(holding_path) && !exists(holding_path),
            "REUSE_DETECTED",
            "",
        )?;
        // SAFETY: NUL-terminated names relative to a directory descriptor we own.
        #[allow(unsafe_code)]
        let rc = unsafe {
            libc::renameat(
                parent_fd.0,
                home_name.as_ptr(),
                parent_fd.0,
                holding_name.as_ptr(),
            )
        };
        if rc != 0 {
            return Err(last_os());
        }
    }
    require(
        py::eq(
            &identity(&stat_at(parent_fd.0, name(&holding).as_bytes())?),
            root_id,
        ),
        "HOME_REPLACED",
        "",
    )?;
    inventory(root.0, false, Some(tree))?;
    require(scan(root.0)?.is_empty(), "REMOVAL_INCOMPLETE", "")?;
    // SAFETY: as above.
    #[allow(unsafe_code)]
    let rc = unsafe { libc::unlinkat(parent_fd.0, holding_name.as_ptr(), libc::AT_REMOVEDIR) };
    if rc != 0 {
        return Err(last_os());
    }
    // SAFETY: fsync on a descriptor we own.
    #[allow(unsafe_code)]
    if unsafe { libc::fsync(parent_fd.0) } != 0 {
        return Err(last_os());
    }
    require(
        !exists(home_path) && !exists(holding_path),
        "REMOVAL_INCOMPLETE",
        "",
    )?;
    let size = match tree {
        Value::Object(t) => t.len(),
        _ => 0,
    };
    let proof = json!({
        "status": "removed", "scope": "installation files only", "removed_at": now(),
        "manifest": args.manifest_sha256, "instance": instance,
        "sha256": py::item(m, "sha256")?,
        "custody": digest(ack).map_err(|_| Error::raised("ValueError"))?, "entries": size,
    });
    let text = canonical(&proof).map_err(|_| Error::raised("ValueError"))?;
    write(output, text.as_bytes(), true)?;
    let back = loads(private(output)?.as_bytes())?;
    require(py::eq(&back, &proof), "READBACK_FAILED", "")?;
    drop(root);
    drop(parent_fd);
    Ok(proof)
}

const OPTIONS: [&str; 7] = [
    "help",
    "home",
    "instance",
    "export",
    "manifest-sha256",
    "confirm",
    "escrow",
];

/// argparse's help for `python3 engine/ops_retirement.py -h` at 80 columns.
const HELP: &str = "usage: ops_retirement.py [-h] --home HOME --instance INSTANCE --export EXPORT
                         --manifest-sha256 MANIFEST_SHA256 [--confirm CONFIRM]
                         [--escrow ESCROW]

Offline retirement verifier for a stopped installation. No service, shell or
provider authority.

options:
  -h, --help            show this help message and exit
  --home HOME
  --instance INSTANCE
  --export EXPORT
  --manifest-sha256 MANIFEST_SHA256
  --confirm CONFIRM
  --escrow ESCROW
";

/// argparse's `_negative_number_matcher`: `^-\d+$|^-\d*\.\d+$`.
fn negative_number(s: &str) -> bool {
    let Some(rest) = s.strip_prefix('-') else {
        return false;
    };
    let digits = |t: &str| !t.is_empty() && t.bytes().all(|b| b.is_ascii_digit());
    digits(rest)
        || rest
            .split_once('.')
            .is_some_and(|(a, b)| a.bytes().all(|x| x.is_ascii_digit()) && digits(b))
}

enum Parsed {
    Args(Args),
    Help,
    Usage,
}

/// The option an argument names: exact, or a unique prefix.
fn option(flag: &str) -> Option<Result<&'static str, ()>> {
    if flag == "-h" {
        return Some(Ok("help"));
    }
    let body = flag.strip_prefix("--")?;
    if let Some(exact) = OPTIONS.iter().find(|o| **o == body) {
        return Some(Ok(exact));
    }
    let matches: Vec<&&str> = OPTIONS.iter().filter(|o| o.starts_with(body)).collect();
    match matches.as_slice() {
        [one] => Some(Ok(one)),
        [] => None,
        _ => Some(Err(())),
    }
}

fn parse(argv: &[String]) -> Parsed {
    let mut values: Map<String, Value> = Map::new();
    let mut i = 0;
    while i < argv.len() {
        let arg = &argv[i];
        i += 1;
        if arg == "--" {
            if i < argv.len() {
                return Parsed::Usage;
            }
            break;
        }
        let looks_optional = arg.starts_with('-') && arg != "-" && !negative_number(arg);
        if !looks_optional {
            return Parsed::Usage;
        }
        let (flag, inline) = match arg.split_once('=') {
            Some((f, v)) if f.starts_with("--") => (f.to_string(), Some(v.to_string())),
            _ => (arg.clone(), None),
        };
        let name = match option(&flag) {
            Some(Ok(n)) => n,
            _ => return Parsed::Usage,
        };
        if name == "help" {
            if inline.is_some() {
                return Parsed::Usage;
            }
            return Parsed::Help;
        }
        let value = match inline {
            Some(v) => v,
            None => {
                let Some(next) = argv.get(i) else {
                    return Parsed::Usage;
                };
                let optional = next.starts_with('-')
                    && next != "-"
                    && !negative_number(next)
                    && !(next.contains(' ')
                        && option(next.split('=').next().unwrap_or("")).is_none());
                if optional {
                    return Parsed::Usage;
                }
                i += 1;
                next.clone()
            }
        };
        values.insert(name.to_string(), json!(value));
    }
    let get = |k: &str| values.get(k).and_then(Value::as_str).map(str::to_string);
    match (
        get("home"),
        get("instance"),
        get("export"),
        get("manifest-sha256"),
    ) {
        (Some(home), Some(instance), Some(export), Some(manifest_sha256)) => Parsed::Args(Args {
            home,
            instance,
            export,
            manifest_sha256,
            confirm: get("confirm"),
            escrow: get("escrow"),
        }),
        _ => Parsed::Usage,
    }
}

/// The module's `__main__`: standard output and exit status for `argv` (without the program
/// name). FALLBACK means run the Python command instead; nothing has changed yet.
pub fn main(argv: &[String], package: &Path) -> Result<(String, i32), Error> {
    // SAFETY: umask only changes this process's file creation mask.
    #[allow(unsafe_code)]
    unsafe {
        libc::umask(0o077);
    }
    let args = match parse(argv) {
        Parsed::Args(a) => a,
        Parsed::Help => return Ok((HELP.to_string(), 0)),
        Parsed::Usage => return Ok((String::new(), 2)),
    };
    match run(&args, package) {
        Ok(v) => Ok((
            format!(
                "{}\n",
                canonical(&v).map_err(|_| Error::raised("ValueError"))?
            ),
            0,
        )),
        Err(e) if e.code == FALLBACK => Err(e),
        Err(e) => {
            let reason = match &e.exception {
                None => e.code.clone(),
                Some(name) => {
                    let caught = ["OSError", "ValueError", "KeyError", "TypeError"]
                        .iter()
                        .any(|c| py::raised(&e, c));
                    if !caught {
                        // An uncaught exception: a traceback on standard error, nothing printed.
                        return Ok((String::new(), 1));
                    }
                    name.clone()
                }
            };
            let held = json!({"status": "held", "reason": reason});
            Ok((
                format!(
                    "{}\n",
                    canonical(&held).map_err(|_| Error::raised("ValueError"))?
                ),
                1,
            ))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn names_decode_and_quote_as_python() {
        // Python 3.14: json.dumps(os.fsdecode(name)) for each name.
        let cases: [(&[u8], &str); 6] = [
            (b"plain.txt", "\"plain.txt\""),
            (b"caf\xc3\xa9", "\"caf\\u00e9\""),
            (b"bad\xff\xfe", "\"bad\\udcff\\udcfe\""),
            (b"cut\xe2\x82", "\"cut\\udce2\\udc82\""),
            (b"tab\tq\"\\\x7f", "\"tab\\tq\\\"\\\\\\u007f\""),
            (b"\xf0\x9f\x98\x80", "\"\\ud83d\\ude00\""),
        ];
        for (raw, want) in cases {
            assert_eq!(json_str(&decode(raw)), want, "{raw:?}");
        }
    }

    #[test]
    fn pathlib_helpers_match_python() {
        assert!(is_relative_to("/a/b/c", "/a/b"));
        assert!(is_relative_to("/a/b", "/a/b/"));
        assert!(!is_relative_to("/a/bc", "/a/b"));
        assert!(is_relative_to("/a", "/"));
        assert_eq!(parts("/a/b/c"), 4);
        assert_eq!(parts("//a/b"), 3);
        assert_eq!(parent("/a/b/c/"), "/a/b");
        assert_eq!(parent("/"), "/");
        assert_eq!(name("/a/.mw-fences/x"), "x");
        assert_eq!(
            with_name("/a/b/old", "new.policy").unwrap(),
            "/a/b/new.policy"
        );
        assert!(with_name("/", "x").is_err());
        assert!(negative_number("-5") && negative_number("-.5") && !negative_number("-x"));
    }
}
