//! Port of `engine/workspace_recovery.py`: rebuild only missing controller checkouts from the
//! saved files and their Git link. Helper-only: `agents` (`workspace.recover`) calls `rebuild`,
//! `workspace_storage` calls `link`.
//!
//! Paths follow `pathlib` on POSIX: `Path(text)` drops empty and `.` components and a trailing
//! slash (`pure`), `/` joins (`join`), `resolve()` is `os.path.realpath(strict=False)` as Python
//! 3.14 resolves it (`embedded::realpath_with`), and comparisons are of the normalized text.

use crate::py;
use mw_core::{digest, sha256_hex};
use mw_store::{Error, Store, require, safe};
use serde_json::{Map, Value, json};
use std::path::Path;

/// `delivery.source(project, pins)`: `{name: (mode, content)}`, in Python's order.
pub type Source = Vec<(String, i64, Vec<u8>)>;

// ---- Calls into other modules -------------------------------------------------------------------

/// `delivery.git(repo, *args)`: the command's standard output, stripped.
pub(crate) fn delivery_git(repo: &str, args: &[String]) -> Result<String, Error> {
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    super::delivery::git(repo, &args)
}

fn delivery_validate(w: &Value) -> Result<(), Error> {
    super::delivery::validate(w, None)
}

pub(crate) fn delivery_source(project: &Value, pins: &Value) -> Result<Source, Error> {
    super::delivery::source(project, pins)
}

/// `agents.workspace_tree(w)`: `{name: [sha, executable]}`.
pub(crate) fn agents_workspace_tree(w: &Value) -> Result<Value, Error> {
    super::agents::workspace_tree(w, None)
}

fn agents_sync_files(
    c: &Store,
    dst: &Value,
    files: &Value,
    reader: &Reader,
    prior: &Value,
    limit: &Value,
) -> Result<(), Error> {
    let mut read = |name: &str, reference: &Value| reader.read(c, name, reference);
    super::agents::sync_files(dst, files, &mut read, prior, limit)
}

// ---- pathlib on POSIX --------------------------------------------------------------------------

/// `str(PurePosixPath(text))`.
pub fn pure(text: &str) -> String {
    let (root, rest) = if !text.starts_with('/') {
        ("", text)
    } else if text[1..].starts_with('/') && !text[2..].starts_with('/') {
        ("//", &text[2..])
    } else {
        ("/", &text[1..])
    };
    let parts: Vec<&str> = rest
        .split('/')
        .filter(|x| !x.is_empty() && *x != ".")
        .collect();
    if root.is_empty() && parts.is_empty() {
        return ".".into();
    }
    format!("{root}{}", parts.join("/"))
}

/// `str(Path(base) / name)`.
pub fn join(base: &str, name: &str) -> String {
    if name.starts_with('/') || base.is_empty() {
        return pure(name);
    }
    pure(&format!("{base}/{name}"))
}

/// `Path(value)`: TypeError unless a string; NUL is refused by every later system call.
pub fn path_of(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(x) => Ok(pure(x)),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `str(path.resolve())`.
pub fn resolve(path: &str) -> Result<String, Error> {
    py::path_arg(path)?;
    let resolved = super::embedded::realpath_with(path, false)?;
    let text = resolved
        .to_str()
        .ok_or_else(|| Error::raised("UnicodeEncodeError"))?;
    Ok(pure(text))
}

/// `path.is_relative_to(base)` for normalized paths.
pub fn is_relative_to(path: &str, base: &str) -> bool {
    path == base
        || (base == "/" && path.starts_with('/'))
        || path
            .strip_prefix(base)
            .is_some_and(|rest| rest.starts_with('/'))
}

/// `str(path.relative_to(base))`: ValueError unless `path` is under `base`.
pub fn relative_to(path: &str, base: &str) -> Result<String, Error> {
    if path == base {
        return Ok(".".into());
    }
    if !is_relative_to(path, base) {
        return Err(Error::raised("ValueError"));
    }
    let rest = if base == "/" {
        &path[1..]
    } else {
        &path[base.len() + 1..]
    };
    Ok(pure(rest))
}

/// `os.path.lexists(path)`.
pub fn lexists(path: &str) -> bool {
    !path.contains('\0') && std::fs::symlink_metadata(path).is_ok()
}

/// `path.is_dir()`: follows links; False on any error.
pub fn is_dir(path: &str) -> bool {
    !path.contains('\0') && std::fs::metadata(path).is_ok_and(|m| m.is_dir())
}

/// `path.is_file()`.
pub fn is_file(path: &str) -> bool {
    !path.contains('\0') && std::fs::metadata(path).is_ok_and(|m| m.is_file())
}

/// `path.is_symlink()`.
pub fn is_symlink(path: &str) -> bool {
    !path.contains('\0') && std::fs::symlink_metadata(path).is_ok_and(|m| m.is_symlink())
}

/// `path.read_bytes()`.
pub fn read_bytes(path: &str) -> Result<Vec<u8>, Error> {
    std::fs::read(py::path_arg(path)?).map_err(|e| py::os_error(&e))
}

/// `path.read_text()`: strict UTF-8 with universal newlines.
pub fn read_text(path: &str) -> Result<String, Error> {
    let bytes = read_bytes(path)?;
    let text = py::decode(&bytes)?;
    Ok(text.replace("\r\n", "\n").replace('\r', "\n"))
}

/// The names in `path.iterdir()`, in directory order.
pub fn iterdir(path: &str) -> Result<Vec<String>, Error> {
    let mut names = Vec::new();
    for entry in std::fs::read_dir(py::path_arg(path)?).map_err(|e| py::os_error(&e))? {
        let entry = entry.map_err(|e| py::os_error(&e))?;
        let name = entry
            .file_name()
            .into_string()
            .map_err(|_| Error::raised("UnicodeEncodeError"))?;
        names.push(name);
    }
    Ok(names)
}

// ---- Python values ------------------------------------------------------------------------------

fn at<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::at(v, key)
}

fn get(v: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get_opt(v, key)?.cloned().unwrap_or(Value::Null))
}

fn get_or(v: &Value, key: &str, default: Value) -> Result<Value, Error> {
    Ok(py::get_opt(v, key)?.cloned().unwrap_or(default))
}

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn text(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

/// `set(x)`: distinct hashable members, first seen first.
pub fn set_of(v: &Value) -> Result<Vec<Value>, Error> {
    let mut out: Vec<Value> = Vec::new();
    for x in py::iterate(v)? {
        if !py::value::member(&out, &x)? {
            out.push(x);
        }
    }
    Ok(out)
}

/// `set(a) == set(b)` for two built sets.
pub fn same_set(a: &[Value], b: &[Value]) -> Result<bool, Error> {
    if a.len() != b.len() {
        return Ok(false);
    }
    for x in a {
        if !py::value::member(b, x)? {
            return Ok(false);
        }
    }
    Ok(true)
}

fn items(v: &Value) -> Result<&Map<String, Value>, Error> {
    v.as_object().ok_or_else(|| Error::raised("AttributeError"))
}

/// `c.home / "workspaces" / id`.
pub fn workspace_dir(c: &Store, id: &Value) -> Result<String, Error> {
    let home = c
        .home
        .to_str()
        .ok_or_else(|| Error::raised("UnicodeEncodeError"))?;
    Ok(join(&join(home, "workspaces"), text(id)?))
}

fn home(c: &Store) -> Result<String, Error> {
    Ok(pure(
        c.home
            .to_str()
            .ok_or_else(|| Error::raised("UnicodeEncodeError"))?,
    ))
}

// ---- The module ---------------------------------------------------------------------------------

/// Find the existing registration behind the original .git digest. Never create a branch.
pub fn link(
    c: &Store,
    project: &Value,
    w: &Value,
    repo: &str,
    pin: &Value,
) -> Result<Vec<u8>, Error> {
    let mirror = path_of(py::value::getitem(at(project, "mirrors")?, repo)?)?;
    require(
        resolve(&mirror)? == mirror && is_relative_to(&mirror, &join(&home(c)?, "repos")),
        "workspace_changed",
        "",
    )?;
    let group = join(&mirror, "worktrees");
    require(
        is_dir(&group) && !is_symlink(&group),
        "workspace_changed",
        "",
    )?;
    for name in iterdir(&group)? {
        let entry = join(&group, &name);
        let raw = format!("gitdir: {entry}\n").into_bytes();
        let recorded = py::value::getitem(at(w, "metadata")?, repo)?;
        if !py::eq(&json!(sha256_hex(&raw)), recorded) {
            continue;
        }
        let gitdir = join(
            &path_of(py::value::getitem(at(w, "paths")?, repo)?)?,
            ".git",
        );
        let head = format!("ref: refs/heads/{}", text(at(w, "branch")?)?);
        for (name, expected) in [("commondir", "../.."), ("gitdir", &gitdir), ("HEAD", &head)] {
            let item = join(&entry, name);
            let ok = resolve(&item)? == item
                && is_file(&item)
                && read_text(&item)?.trim_end_matches('\n') == expected;
            require(ok, "workspace_changed", "")?;
        }
        let index = join(&entry, "index");
        let ok = resolve(&index)? == index
            && is_file(&index)
            && std::fs::metadata(&index)
                .map_err(|e| py::os_error(&e))?
                .len()
                > 0;
        require(ok, "workspace_changed", "")?;
        let branch = format!("refs/heads/{}", text(at(w, "branch")?)?);
        let head = delivery_git(&mirror, &["rev-parse".into(), branch])?;
        require(py::eq(&json!(head), pin), "branch_changed", "")?;
        return Ok(raw);
    }
    Err(Error::new("workspace_changed", ""))
}

/// The missing checkouts of `w` and their `.git` file, after checking every present one.
pub fn inspect(
    c: &Store,
    project: &Value,
    w: &Value,
    pins: &Value,
    saved: &Value,
) -> Result<Vec<(String, Vec<u8>)>, Error> {
    let paths = at(w, "paths")?;
    let (a, b) = (set_of(pins)?, set_of(paths)?);
    let ok = same_set(&a, &b)?
        && same_set(
            &b,
            &set_of(&Value::Object(super::delivery_inputs::spoken(
                project, pins,
            )?))?,
        )?;
    require(ok, "workspace_changed", "")?;
    let mut missing = Vec::new();
    for (repo, path) in items(paths)? {
        let dst = join(&workspace_dir(c, at(w, "id")?)?, repo);
        safe(repo)?;
        require(
            path.as_str() == Some(dst.as_str()) && resolve(&dst)? == dst,
            "workspace_changed",
            "",
        )?;
        let raw = link(c, project, w, repo, py::value::getitem(pins, repo)?)?;
        if !lexists(&dst) {
            missing.push((repo.clone(), raw));
        } else {
            // Never overwrite a partial or edited checkout, even when a sibling is missing.
            let single = py::merge(w, json!({"paths": {repo.as_str(): path}}));
            delivery_validate(&single)?;
            let prefix = format!("{repo}/");
            let mut files = Map::new();
            for (n, b) in items(saved)? {
                if n.starts_with(&prefix) {
                    files.insert(n.clone(), b.clone());
                }
            }
            require(
                py::eq(&agents_workspace_tree(&single)?, &Value::Object(files)),
                "workspace_changed",
                "",
            )?;
        }
    }
    Ok(missing)
}

/// The reader `source` returns: the pinned commit's bytes, or checkpoint artifacts.
pub enum Reader {
    Commit(Source),
    Checkpoint,
}

impl Reader {
    /// `reader(name, ref)`.
    pub fn read(&self, c: &Store, name: &str, reference: &Value) -> Result<Vec<u8>, Error> {
        match self {
            Reader::Commit(data) => data
                .iter()
                .find(|(n, _, _)| n == name)
                .map(|(_, _, b)| b.clone())
                .ok_or_else(|| Error::raised("KeyError")),
            Reader::Checkpoint => c.read_artifact(text(reference)?),
        }
    }
}

/// `{name: [digest(content), bool(mode & 0o111)]}` for `delivery.source` data.
pub fn file_digests(data: &Source) -> Value {
    let mut files = Map::new();
    for (name, mode, content) in data {
        files.insert(
            name.clone(),
            json!([sha256_hex(content), mode & 0o111 != 0]),
        );
    }
    Value::Object(files)
}

pub fn source(
    c: &Store,
    project: &Value,
    w: &Value,
    pins: &Value,
    key: &Value,
) -> Result<(Value, Reader), Error> {
    if key.is_null() {
        let mut found = false;
        for x in c.all("checkpoint")? {
            if py::eq(at(&x, "attempt")?, at(w, "id")?) {
                found = true;
                break;
            }
        }
        require(!found, "checkpoint_required", "")?;
        let data = delivery_source(project, pins)?;
        return Ok((file_digests(&data), Reader::Commit(data)));
    }
    let key = match key {
        Value::String(k) => {
            safe(k)?;
            k.clone()
        }
        _ => return Err(Error::new("invalid_id", "")),
    };
    let cp = c.need("checkpoint", &key)?;
    let ok = py::eq(at(&cp, "attempt")?, at(w, "id")?)
        && py::eq(at(&cp, "ticket")?, at(w, "ticket")?)
        && py::eq(at(&cp, "bases")?, at(w, "bases")?)
        && py::eq(&get(&cp, "candidate")?, &get(w, "candidate")?)
        && py::eq(at(&cp, "digest")?, &json!(dig(at(&cp, "files")?)?));
    require(ok, "invalid_checkpoint", "")?;
    Ok((at(&cp, "files")?.clone(), Reader::Checkpoint))
}

/// `tempfile.TemporaryDirectory(dir=...)`: a private directory removed when dropped. Python
/// draws its own random names, never `core.uid`.
pub struct TempDir(pub String);

impl TempDir {
    pub fn new(dir: &str) -> Result<Self, Error> {
        use std::os::unix::fs::DirBuilderExt;
        const CHARS: &[u8] = b"abcdefghijklmnopqrstuvwxyz0123456789_";
        for _ in 0..100 {
            let mut bytes = [0u8; 8];
            if let Ok(mut f) = std::fs::File::open("/dev/urandom") {
                use std::io::Read;
                let _ = f.read_exact(&mut bytes);
            }
            let name: String = bytes
                .iter()
                .map(|b| CHARS[*b as usize % CHARS.len()] as char)
                .collect();
            let path = join(dir, &format!("tmp{name}"));
            match std::fs::DirBuilder::new().mode(0o700).create(&path) {
                Ok(()) => return Ok(TempDir(path)),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(e) => return Err(py::os_error(&e)),
            }
        }
        Err(Error::raised("FileExistsError"))
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn sorted_names(missing: &[(String, Vec<u8>)]) -> Value {
    let mut names: Vec<&String> = missing.iter().map(|(r, _)| r).collect();
    names.sort();
    json!(names)
}

pub fn rebuild(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let keys = set_of(a)?;
    let ok = c.role == c.actor
        && c.actor == "owner"
        && keys
            .iter()
            .all(|k| matches!(k.as_str(), Some("attempt" | "checkpoint" | "approve")));
    require(ok, "denied", "")?;
    let attempt = match at(a, "attempt")? {
        Value::String(x) => {
            safe(x)?;
            x.clone()
        }
        _ => return Err(Error::new("invalid_id", "")),
    };
    let key = get(a, "checkpoint")?;
    let w = c.need("workspace", &attempt)?;
    require(!py::truthy(&get(&w, "storage")?), "workspace_compact", "")?;
    let job = c.need("attempt", &attempt)?;
    let ticket = c.need_value("ticket", at(&w, "ticket")?)?;
    let ok = !py::eq(at(&job, "state")?, &json!("active"))
        && !py::truthy(&get(&ticket, "attempt")?)
        && !py::truthy(&get(&w, "removed")?);
    require(ok, "workspace_busy", "")?;
    let project = c.need_value("project", at(&w, "project")?)?;
    let pins = if py::truthy(&get(&w, "candidate")?) {
        at(&c.need_value("candidate", at(&w, "candidate")?)?, "pins")?.clone()
    } else {
        at(&w, "bases")?.clone()
    };
    let (saved, reader) = source(c, &project, &w, &pins, &key)?;
    let missing = inspect(c, &project, &w, &pins, &saved)?;
    let summary = json!({
        "attempt": attempt, "checkpoint": key, "ticket": at(&ticket, "id")?,
        "digest": dig(&saved)?,
        "source": if py::truthy(&key) { "checkpoint" } else { "commit" },
        "pins": pins, "unsaved_changes_unknown": true, "missing": sorted_names(&missing),
        "revision": at(&w, "rev")?,
    });
    let plan = dig(&json!([
        c.instance,
        summary,
        at(&w, "metadata")?,
        at(&ticket, "rev")?,
        at(&project, "rev")?
    ]))?;
    if !py::within(a, &json!("approve"))? {
        return Ok(py::merge(&summary, json!({"plan": plan})));
    }
    if missing.is_empty() {
        let prior = c.get("workspace_recovery", &attempt)?;
        let ok = match &prior {
            Some(p) if py::truthy(p) => {
                py::eq(at(p, "plan")?, at(a, "approve")?) && py::eq(at(p, "checkpoint")?, &key)
            }
            _ => false,
        };
        require(ok, "stale_recovery", "")?;
        return Ok(prior.unwrap_or_default());
    }
    require(
        py::eq(&json!(plan), at(a, "approve")?),
        "stale_recovery",
        "",
    )?;

    // Keep each tree private until the entire snapshot has been checked. A retry after a
    // partial publication can preview just the remaining roots. No checkout is removed.
    {
        let tmp = TempDir::new(&home(c)?)?;
        let mut staged = Map::new();
        for (repo, raw) in &missing {
            let folder = join(&tmp.0, repo);
            std::fs::create_dir(py::path_arg(&folder)?).map_err(|e| py::os_error(&e))?;
            std::fs::write(join(&folder, ".git"), raw).map_err(|e| py::os_error(&e))?;
            staged.insert(repo.clone(), json!(folder));
        }
        let mut files = Map::new();
        for (n, b) in items(&saved)? {
            let head = n.split('/').next().unwrap_or_default();
            if missing.iter().any(|(r, _)| r == head) {
                files.insert(n.clone(), b.clone());
            }
        }
        let limit = get_or(&w, "source_limit", json!(96 << 20))?;
        agents_sync_files(
            c,
            &Value::Object(staged.clone()),
            &Value::Object(files),
            &reader,
            &json!({}),
            &limit,
        )?;
        let again = inspect(c, &project, &w, &pins, &saved)?;
        require(same_missing(&again, &missing), "workspace_changed", "")?;
        for (repo, src) in &staged {
            let dst = path_of(py::value::getitem(at(&w, "paths")?, repo)?)?;
            let parent = Path::new(&dst)
                .parent()
                .map(|p| pure(&p.to_string_lossy()))
                .unwrap_or_else(|| dst.clone());
            // `Path.mkdir(exist_ok=True)`: any failure stands unless the directory is there.
            if let Err(e) = std::fs::create_dir(&parent)
                && (e.kind() == std::io::ErrorKind::NotFound || !is_dir(&parent))
            {
                return Err(py::os_error(&e));
            }
            require(
                resolve(&dst)? == dst && !lexists(&dst),
                "workspace_changed",
                "",
            )?;
            std::fs::rename(text(src)?, &dst).map_err(|e| py::os_error(&e))?;
        }
        let ok = inspect(c, &project, &w, &pins, &saved)?.is_empty()
            && py::eq(&agents_workspace_tree(&w)?, &saved);
        require(ok, "workspace_changed", "")?;
    }
    let rev = at(&w, "rev")?
        .as_i64()
        .ok_or_else(|| Error::new(mw_store::FALLBACK, "non-integer revision"))?;
    let data = w.as_object().cloned().unwrap_or_default();
    c.put("workspace", &attempt, &data, Some(rev))?;
    let receipt = py::merge(
        &summary,
        json!({"plan": plan, "restored": sorted_names(&missing)}),
    );
    c.put(
        "workspace_recovery",
        &attempt,
        receipt.as_object().unwrap_or(&Map::new()),
        None,
    )
}

/// `inspect(...) == missing`: dict equality, order aside.
fn same_missing(a: &[(String, Vec<u8>)], b: &[(String, Vec<u8>)]) -> bool {
    a.len() == b.len() && a.iter().all(|x| b.contains(x))
}
