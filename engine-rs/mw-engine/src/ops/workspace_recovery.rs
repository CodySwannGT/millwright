//! Port of `engine/workspace_recovery.py`: rebuild only missing controller checkouts from the
//! saved files and their Git link. Helper-only: `agents` (`workspace.recover`) calls `rebuild`,
//! `workspace_storage` calls `link`.
//!
//! Calls into modules that are not in Rust yet are `pending`: `delivery.git`, `delivery.validate`,
//! `delivery.source`, `agents.workspace_tree` and `agents.sync_files`. Every path of `rebuild`
//! reaches `link` (and so `delivery.git`) before any file is written.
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

// ---- Calls into modules that are not ported yet ---------------------------------------------------

/// `delivery.git(repo, *args)`: the command's standard output, stripped.
pub(crate) fn delivery_git(_repo: &str, _args: &[String]) -> Result<String, Error> {
    Err(crate::pending("delivery.git"))
}

fn delivery_validate(_w: &Value) -> Result<Value, Error> {
    Err(crate::pending("delivery.validate"))
}

pub(crate) fn delivery_source(_project: &Value, _pins: &Value) -> Result<Source, Error> {
    Err(crate::pending("delivery.source"))
}

/// `agents.workspace_tree(w)`: `{name: [sha, executable]}`.
pub(crate) fn agents_workspace_tree(_w: &Value) -> Result<Value, Error> {
    Err(crate::pending("agents.workspace_tree"))
}

fn agents_sync_files(
    _dst: &Value,
    _files: &Value,
    _reader: &Reader,
    _prior: &Value,
    _limit: &Value,
) -> Result<Value, Error> {
    Err(crate::pending("agents.sync_files"))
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
    let ok = same_set(&a, &b)? && same_set(&b, &set_of(at(project, "mirrors")?)?)?;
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

#[cfg(test)]
mod tests {
    use super::*;

    /// `str(Path(x))`, `str(Path(a) / b)`, `is_relative_to` and `relative_to`, recorded from Python 3.14.
    #[test]
    fn paths_match_pathlib() {
        let cases = [
            "",
            ".",
            "/",
            "//",
            "///",
            "a",
            "a/",
            "a//b",
            "./a/./b/",
            "/a/../b",
            "//a/b",
            "///a//b/",
            "a/b/.",
            ".hidden/x",
        ];
        let script = format!(
            "import json\nfrom pathlib import Path\nprint(json.dumps([str(Path(x)) for x in {cases:?}]))\nprint(json.dumps([str(Path(a) / b) for a, b in [('/h', 'repos'), ('/h/', 'x'), ('a', '/abs'), ('.', 'y'), ('/h/w', 'r/.git')]]))\nprint(json.dumps([[Path(a).is_relative_to(b), str(Path(a).relative_to(b)) if Path(a).is_relative_to(b) else None] for a, b in [('/h/repos/x', '/h/repos'), ('/h/reposx', '/h/repos'), ('/h', '/h'), ('/x', '/'), ('a/b', 'a')]]))"
        );
        let out = crate::ops::twin::run_python(&["-c", &script], b"", Path::new("/"));
        let lines: Vec<Value> = String::from_utf8(out)
            .unwrap()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        let pures: Vec<String> = cases.iter().map(|x| pure(x)).collect();
        assert_eq!(json!(pures), lines[0]);
        let joins: Vec<String> = [
            ("/h", "repos"),
            ("/h/", "x"),
            ("a", "/abs"),
            (".", "y"),
            ("/h/w", "r/.git"),
        ]
        .iter()
        .map(|(a, b)| join(a, b))
        .collect();
        assert_eq!(json!(joins), lines[1]);
        let rel: Vec<Value> = [
            ("/h/repos/x", "/h/repos"),
            ("/h/reposx", "/h/repos"),
            ("/h", "/h"),
            ("/x", "/"),
            ("a/b", "a"),
        ]
        .iter()
        .map(|(a, b)| {
            let (a, b) = (pure(a), pure(b));
            json!([is_relative_to(&a, &b), relative_to(&a, &b).ok()])
        })
        .collect();
        assert_eq!(json!(rel), lines[2]);
    }

    /// `link` and `inspect` on a twin home up to their first pending call, and `source` and
    /// `rebuild` refusals, compared with Python.
    #[test]
    fn checks_before_git_match_python() {
        use crate::ops::twin::{Twin, show};
        let twin = Twin::new();
        let home = twin.home.to_str().unwrap().to_string();
        let mirror = format!("{home}/repos/app");
        std::fs::create_dir_all(format!("{mirror}/worktrees/wt1")).unwrap();
        let wpath = format!("{home}/workspaces/A1/app");
        std::fs::create_dir_all(&wpath).unwrap();
        let entry = format!("{mirror}/worktrees/wt1");
        std::fs::write(format!("{entry}/commondir"), "../..\n").unwrap();
        std::fs::write(format!("{entry}/gitdir"), format!("{wpath}/.git\r\n")).unwrap();
        std::fs::write(format!("{entry}/HEAD"), "ref: refs/heads/mw/A1\n").unwrap();
        std::fs::write(format!("{entry}/index"), "x").unwrap();
        let meta = sha256_hex(format!("gitdir: {entry}\n").as_bytes());
        let project = json!({"id": "p", "rev": 1, "mirrors": {"app": mirror}});
        let w = json!({"id": "A1", "project": "p", "ticket": "t1", "branch": "mw/A1",
                       "paths": {"app": wpath}, "metadata": {"app": meta}, "bases": {"app": "b"}});
        let variants = vec![
            w.clone(),
            py::merge(&w, json!({"metadata": {"app": "0"}})),
            py::merge(&w, json!({"branch": "other"})),
            py::merge(
                &w,
                json!({"paths": {"app": format!("{home}/workspaces/A1/zzz")}}),
            ),
            py::merge(&w, json!({"paths": {"app": 5}})),
            py::merge(&w, json!({"metadata": {}})),
        ];
        let projects = vec![
            project.clone(),
            json!({"id": "p", "rev": 1, "mirrors": {"app": format!("{home}/elsewhere")}}),
            json!({"id": "p", "rev": 1, "mirrors": {"app": format!("{home}/repos/./app/")}}),
            json!({"id": "p", "rev": 1, "mirrors": {}}),
        ];
        let mut cases = Vec::new();
        for p in &projects {
            for w in &variants {
                cases.push(json!([p, w]));
            }
        }
        let code = format!(
            "import json, delivery, workspace_recovery as r\ndef git(*a, **k):\n    raise Error('pending_git')\ndelivery.git = git\nfor p, w in json.loads({:?}):\n    show(r.link, Context(home, 'r'), p, w, 'app', 'pin')\n    show(r.inspect, Context(home, 'r'), p, w, {{'app': 'pin'}}, {{}})",
            serde_json::to_string(&cases).unwrap()
        );
        let python = twin.python(&code);
        assert_eq!(python.len(), cases.len() * 2);
        let c = twin.store();
        let norm = |v: Value| {
            // Python's stub raises `pending_git` where Rust's pending call falls back to Python.
            match v.get("error").and_then(Value::as_str) {
                Some("pending_git") => json!("pending"),
                _ => v,
            }
        };
        for (i, case) in cases.iter().enumerate() {
            let (p, w) = (&case[0], &case[1]);
            let got = link(&c, p, w, "app", &json!("pin"))
                .map(|raw| json!(String::from_utf8(raw).unwrap()));
            let got = match &got {
                Err(e) if e.code == mw_store::FALLBACK => json!("pending"),
                _ => show(got),
            };
            assert_eq!(got, norm(python[2 * i].clone()), "link {case}");
            let got = inspect(&c, p, w, &json!({"app": "pin"}), &json!({}))
                .map(|m| json!(m.into_iter().map(|(r, _)| r).collect::<Vec<_>>()));
            let got = match &got {
                Err(e) if e.code == mw_store::FALLBACK => json!("pending"),
                _ => show(got),
            };
            assert_eq!(got, norm(python[2 * i + 1].clone()), "inspect {case}");
        }
    }

    /// `rebuild` refusals before any pending call, and `source` from a checkpoint.
    #[test]
    fn rebuild_refusals_match_python() {
        use crate::ops::twin::{Twin, show};
        let twin = Twin::new();
        let files = json!({"app/a.txt": ["00", false]});
        let rows = json!([
            ["workspace", "A1", {"id": "A1", "project": "p", "ticket": "t1", "paths": {}, "bases": {"app": "b"}, "metadata": {}}],
            ["workspace", "A2", {"id": "A2", "project": "p", "ticket": "t1", "storage": {"state": "compact"}}],
            ["workspace", "A3", {"id": "A3", "project": "p", "ticket": "t2", "paths": {}, "bases": {"app": "b"}}],
            ["attempt", "A1", {"state": "suspended"}],
            ["attempt", "A2", {"state": "suspended"}],
            ["attempt", "A3", {"state": "active"}],
            ["ticket", "t1", {"id": "t1", "rev": 3}],
            ["ticket", "t2", {"id": "t2", "rev": 3, "attempt": "A3"}],
            ["project", "p", {"id": "p", "rev": 2, "mirrors": {}}],
            ["checkpoint", "cp1", {"attempt": "A1", "ticket": "t1", "bases": {"app": "b"}, "files": files, "digest": digest(&files).unwrap()}],
            ["checkpoint", "cp2", {"attempt": "A1", "ticket": "t1", "bases": {"app": "x"}, "files": files, "digest": digest(&files).unwrap()}],
        ]);
        {
            let c = twin.store();
            for row in rows.as_array().unwrap() {
                c.put(
                    row[0].as_str().unwrap(),
                    row[1].as_str().unwrap(),
                    row[2].as_object().unwrap(),
                    None,
                )
                .unwrap();
            }
            c.commit().unwrap();
        }
        let args = vec![
            json!({"attempt": "A1", "extra": 1}),
            json!({"attempt": "../x"}),
            json!({"attempt": 7}),
            json!({"attempt": "A9"}),
            json!({"attempt": "A2"}),
            json!({"attempt": "A3"}),
            json!({"attempt": "A1"}),
            json!({"attempt": "A1", "checkpoint": "cp1"}),
            json!({"attempt": "A1", "checkpoint": "cp2"}),
            json!({"attempt": "A1", "checkpoint": "cp9"}),
            json!({"attempt": "A1", "checkpoint": false}),
        ];
        let code = format!(
            "import json, delivery, workspace_recovery as r\ndef pend(*a, **k):\n    raise Error('pending_call')\ndelivery.source = pend\nfor a in json.loads({:?}):\n    show(r.rebuild, Context(home, 'r'), a)",
            serde_json::to_string(&args).unwrap()
        );
        let python = twin.python(&code);
        for (a, want) in args.iter().zip(&python) {
            let mut c = twin.store();
            let got = rebuild(&mut c, a);
            let got = match &got {
                Err(e) if e.code == mw_store::FALLBACK => json!("pending"),
                _ => show(got),
            };
            let want = match want.get("error").and_then(Value::as_str) {
                Some("pending_call") => json!("pending"),
                _ => want.clone(),
            };
            assert_eq!(got, want, "{a}");
        }
    }
}
