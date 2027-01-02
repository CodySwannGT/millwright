//! Port of `engine/workspace_storage.py`: reversible local storage for settled controller
//! checkouts. No branch or index updates. Helper-only: `agents` (`workspace.storage`) calls
//! `change`, `ops` calls `archive`, `inspect` and `relocated`, and `delivery` calls `settled`.
//!
//! File checks follow Python's: `os.stat_result ==` compares the ten tuple fields (whole-second
//! times), `os.path.samestat` the device and inode, `shutil.disk_usage(...).free` is
//! `f_bavail * f_frsize` of `statvfs`, and `os.walk(root, onerror=raise_io)` visits top-down in
//! the order of Python 3.14's iterative walk, classifying entries as `DirEntry.is_dir()` does
//! (following links, never descending into one).

use super::workspace_recovery::{
    self as recovery, Source, agents_workspace_tree, delivery_git, delivery_source, file_digests,
    is_dir, is_file, is_symlink, join, lexists, path_of, pure, read_bytes, relative_to, resolve,
    workspace_dir,
};
use crate::py;
use mw_core::{digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, require, safe};
use serde_json::{Map, Value, json};
use std::cmp::Ordering;
use std::fs::Metadata;
use std::io::{Read, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};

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

fn items(v: &Value) -> Result<&Map<String, Value>, Error> {
    v.as_object().ok_or_else(|| Error::raised("AttributeError"))
}

/// `seq[i]` for a list, as `expected[0]` and `expected[1]`.
fn index(v: &Value, i: usize) -> Result<&Value, Error> {
    match v {
        Value::Array(a) => a.get(i).ok_or_else(|| Error::raised("IndexError")),
        Value::Object(_) => Err(Error::raised("KeyError")),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `data[name]` of `delivery.source` data: mode and content.
fn entry<'a>(data: &'a Source, name: &str) -> Result<(i64, &'a [u8]), Error> {
    data.iter()
        .find(|(n, _, _)| n == name)
        .map(|(_, mode, raw)| (*mode, raw.as_slice()))
        .ok_or_else(|| Error::raised("KeyError"))
}

fn state_of(w: &Value) -> Result<Value, Error> {
    let storage = get(w, "storage")?;
    let storage = if py::truthy(&storage) {
        storage
    } else {
        json!({})
    };
    get_or(&storage, "state", json!("expanded"))
}

fn is(v: &Value, x: &str) -> bool {
    v.as_str() == Some(x)
}

fn home(c: &Store) -> Result<String, Error> {
    Ok(pure(
        c.home
            .to_str()
            .ok_or_else(|| Error::raised("UnicodeEncodeError"))?,
    ))
}

/// `str(Path(p).parent)`.
fn parent_of(p: &str) -> String {
    let p = pure(p);
    match p.rfind('/') {
        None => ".".into(),
        Some(i) => {
            let head = &p[..i];
            if head.is_empty() || head.chars().all(|ch| ch == '/') {
                p[..=i].to_string()
            } else {
                head.to_string()
            }
        }
    }
}

/// `[str(d) for d in Path(p).parents if d.parts]`.
fn parents(p: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut here = pure(p);
    loop {
        let up = parent_of(&here);
        if up == here || up == "." {
            break;
        }
        out.push(up.clone());
        here = up;
    }
    out
}

/// `len(Path(p).parts)`.
fn part_count(p: &str) -> i64 {
    let p = pure(p);
    if p == "." {
        return 0;
    }
    let anchored = p.starts_with('/');
    let rest = p.trim_start_matches('/');
    let n = if rest.is_empty() {
        0
    } else {
        rest.split('/').count()
    };
    (n + usize::from(anchored)) as i64
}

// ---- os.stat_result ------------------------------------------------------------------------------

/// The fields of `os.stat_result` these checks read.
#[derive(Debug, Clone)]
pub struct Stat {
    pub mode: u32,
    pub ino: u64,
    pub dev: u64,
    pub nlink: u64,
    pub uid: u32,
    pub gid: u32,
    pub size: u64,
    pub atime: i64,
    pub mtime: i64,
    pub ctime: i64,
    pub ctime_nsec: i64,
    pub blocks: u64,
}

impl Stat {
    fn of(m: &Metadata) -> Stat {
        Stat {
            mode: m.mode(),
            ino: m.ino(),
            dev: m.dev(),
            nlink: m.nlink(),
            uid: m.uid(),
            gid: m.gid(),
            size: m.size(),
            atime: m.atime(),
            mtime: m.mtime(),
            ctime: m.ctime(),
            ctime_nsec: m.ctime_nsec(),
            blocks: m.blocks(),
        }
    }

    /// `os.stat_result.__eq__`: the ten tuple fields.
    fn same_tuple(&self, o: &Stat) -> bool {
        (
            self.mode, self.ino, self.dev, self.nlink, self.uid, self.gid, self.size, self.atime,
            self.mtime, self.ctime,
        ) == (
            o.mode, o.ino, o.dev, o.nlink, o.uid, o.gid, o.size, o.atime, o.mtime, o.ctime,
        )
    }

    /// `os.path.samestat`.
    pub fn samestat(&self, o: &Stat) -> bool {
        self.ino == o.ino && self.dev == o.dev
    }

    fn is_reg(&self) -> bool {
        self.mode & crate::pylib::modes::S_IFMT == crate::pylib::modes::S_IFREG
    }

    fn executable(&self) -> bool {
        self.mode & 0o111 != 0
    }
}

fn lstat(path: &str) -> Result<Stat, Error> {
    std::fs::symlink_metadata(py::path_arg(path)?)
        .map(|m| Stat::of(&m))
        .map_err(|e| py::os_error(&e))
}

fn stat(path: &str) -> Result<Stat, Error> {
    std::fs::metadata(py::path_arg(path)?)
        .map(|m| Stat::of(&m))
        .map_err(|e| py::os_error(&e))
}

/// `os.open(path, flags)` for reading.
fn open_read(path: &str, flags: i32) -> Result<std::fs::File, Error> {
    std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(flags)
        .open(py::path_arg(path)?)
        .map_err(|e| py::os_error(&e))
}

/// `shutil.disk_usage(path).free` and `os.statvfs(path)`: (`f_frsize`, `f_bavail`).
fn statvfs(path: &str) -> Result<(u64, u64), Error> {
    let name = std::ffi::CString::new(path).map_err(|_| Error::raised("ValueError"))?;
    // SAFETY: an all-zero statvfs is a valid value for the call to fill.
    #[allow(unsafe_code)]
    let mut s: libc::statvfs = unsafe { std::mem::zeroed() };
    // SAFETY: `name` is NUL-terminated and `s` is a valid statvfs to write.
    #[allow(unsafe_code)]
    let rc = unsafe { libc::statvfs(name.as_ptr(), &mut s) };
    if rc != 0 {
        return Err(py::os_error(&std::io::Error::last_os_error()));
    }
    #[allow(clippy::unnecessary_cast)]
    Ok((s.f_frsize as u64, s.f_bavail as u64))
}

/// `os.fsync(fd)`: plain `fsync(2)`, as Python calls it (Rust's `sync_all` is `F_FULLFSYNC` on macOS).
fn fsync(f: &std::fs::File) -> Result<(), Error> {
    let fd = std::os::fd::AsRawFd::as_raw_fd(f);
    // SAFETY: `fd` is an open descriptor owned by `f` for the duration of the call.
    #[allow(unsafe_code)]
    let rc = unsafe { libc::fsync(fd) };
    if rc != 0 {
        return Err(py::os_error(&std::io::Error::last_os_error()));
    }
    Ok(())
}

fn free(path: &str) -> Result<u64, Error> {
    let (block, avail) = statvfs(path)?;
    Ok(block * avail)
}

/// `free >= amount` with a Python `amount`.
fn at_least(have: u64, amount: &Value) -> Result<bool, Error> {
    Ok(py::ordering(&json!(have), amount)? != Ordering::Less)
}

fn getuid() -> u32 {
    mw_store::current_uid()
}

/// `visit(here, dirs, files)` for each directory `walk` yields.
type Visit<'a> = dyn FnMut(&str, &[String], &[String]) -> Result<(), Error> + 'a;

/// `os.walk(root, onerror=raise_io)`: `visit(here, dirs, files)` top-down, as Python 3.14 walks.
fn walk(root: &str, visit: &mut Visit) -> Result<(), Error> {
    let mut stack = vec![root.to_string()];
    while let Some(top) = stack.pop() {
        let listing = std::fs::read_dir(py::path_arg(&top)?).map_err(|e| py::os_error(&e))?;
        let (mut dirs, mut files) = (Vec::new(), Vec::new());
        for item in listing {
            let item = item.map_err(|e| py::os_error(&e))?;
            let name = item
                .file_name()
                .into_string()
                .map_err(|_| Error::raised("UnicodeEncodeError"))?;
            let dir = match item.file_type() {
                Ok(t) if t.is_symlink() => std::fs::metadata(item.path()).is_ok_and(|m| m.is_dir()),
                Ok(t) => t.is_dir(),
                Err(_) => false,
            };
            if dir {
                dirs.push(name);
            } else {
                files.push(name);
            }
        }
        visit(&top, &dirs, &files)?;
        for name in dirs.iter().rev() {
            let path = if top.ends_with('/') || top.is_empty() {
                format!("{top}{name}")
            } else {
                format!("{top}/{name}")
            };
            if !is_symlink(&path) {
                stack.push(path);
            }
        }
    }
    Ok(())
}

/// `Path(path).mkdir(mode, parents, exist_ok)`.
fn mkdir(path: &str, mode: u32, parents: bool, exist_ok: bool) -> Result<(), Error> {
    use std::os::unix::fs::DirBuilderExt;
    match std::fs::DirBuilder::new()
        .mode(mode)
        .create(py::path_arg(path)?)
    {
        Ok(()) => Ok(()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            let up = parent_of(path);
            if !parents || up == pure(path) {
                return Err(py::os_error(&e));
            }
            mkdir(&up, 0o777, true, true)?;
            mkdir(path, mode, false, exist_ok)
        }
        Err(e) => {
            if !exist_ok || !is_dir(path) {
                return Err(py::os_error(&e));
            }
            Ok(())
        }
    }
}

// ---- The module ---------------------------------------------------------------------------------

/// Compare with the candidate, independently of the worktree and its index flags.
pub fn committed(c: &Store, w: &Value) -> Result<(Value, Value, Source), Error> {
    let project = c.need_value("project", at(w, "project")?)?;
    require(
        py::truthy(&get(w, "candidate")?) && !py::truthy(&get(w, "removed")?),
        "missing_candidate",
        "",
    )?;
    let candidate = c.need_value("candidate", at(w, "candidate")?)?;
    let pins = at(&candidate, "pins")?.clone();
    let mut ok = py::eq(at(&candidate, "attempt")?, at(w, "id")?)
        && py::eq(at(&candidate, "ticket")?, at(w, "ticket")?)
        && py::eq(at(&candidate, "project")?, at(w, "project")?)
        && py::eq(at(&candidate, "bases")?, at(w, "bases")?);
    if ok {
        let (a, b) = (recovery::set_of(&pins)?, recovery::set_of(at(w, "paths")?)?);
        ok = recovery::same_set(&a, &b)?
            && recovery::same_set(&b, &recovery::set_of(at(&project, "mirrors")?)?)?;
    }
    require(ok, "workspace_changed", "")?;
    let home_dev = stat(&home(c)?)?.dev;
    for (repo, path) in items(at(w, "paths")?)? {
        let id = at(w, "id")?;
        safe(text(id).map_err(|_| Error::new("invalid_id", ""))?)?;
        safe(repo)?;
        let root = join(&workspace_dir(c, id)?, repo);
        let ok = path.as_str() == Some(root.as_str())
            && resolve(&root)? == root
            && is_dir(&root)
            && stat(&root)?.dev == home_dev;
        require(ok, "workspace_changed", "")?;
        let raw = recovery::link(c, &project, w, repo, py::value::getitem(&pins, repo)?)?;
        let gitfile = join(&root, ".git");
        let ok = !is_symlink(&gitfile)
            && is_file(&gitfile)
            && stat(&gitfile)?.nlink == 1
            && read_bytes(&gitfile)? == raw;
        require(ok, "workspace_changed", "")?;
        let mirror = path_of(py::value::getitem(at(&project, "mirrors")?, repo)?)?;
        require(
            !lexists(&join(&mirror, "objects/info/alternates"))
                && !lexists(&join(&mirror, "shallow")),
            "external_objects",
            "",
        )?;
        let pin = text(py::value::getitem(&pins, repo)?)?.to_string();
        let args: Vec<String> = ["diff-index", "--cached", "--raw", &pin, "--"]
            .iter()
            .map(|x| x.to_string())
            .collect();
        let ok = delivery_git(&root, &args)?.is_empty()
            && delivery_git(&root, &["stash".into(), "list".into()])?.is_empty();
        require(ok, "workspace_changed", "")?;
    }
    let data = delivery_source(&project, &pins)?;
    let files = file_digests(&data);
    let total: u64 = data.iter().map(|(_, _, b)| b.len() as u64).sum();
    let limit = get_or(w, "source_limit", json!(96 << 20))?;
    require(
        !data.is_empty() && py::le(&json!(total), &limit)?,
        "workspace_limit",
        "",
    )?;
    for (key, _, _) in &data {
        let rel = key.split_once('/').map_or("", |(_, r)| r);
        let ok = !rel.is_empty()
            && !rel
                .split('/')
                .any(|x| matches!(x, "" | "." | ".." | ".git"));
        require(ok, "unsafe_file", "")?;
    }
    let identity = json!({"pins": pins, "digest": dig(&files)?});
    if py::truthy(&get(w, "storage")?) {
        require(
            py::eq(at(at(w, "storage")?, "source")?, &identity),
            "workspace_changed",
            "",
        )?;
    }
    Ok((identity, files, data))
}

/// Emit a complete, ordinary worktree even when storage conversion was interrupted.
pub fn archive(c: &Store, w: &Value) -> Result<(Value, Source), Error> {
    let (_, files, data) = committed(c, w)?;
    inspect(c, w, &files, &data)?;
    Ok((files, data))
}

/// A full checkout from the archive is independently verified before clearing the marker.
pub fn relocated(c: &Store, w: &Value, recorded: &Value) -> Result<Value, Error> {
    let (_, files, _) = committed(c, w)?;
    let visible = agents_workspace_tree(w)?;
    require(
        py::eq(&json!(dig(&visible)?), recorded),
        "WORKSPACE_DRIFT",
        "",
    )?;
    if py::eq(&visible, &files) {
        let mut w = w.clone();
        let removed = w.as_object_mut().and_then(|m| m.shift_remove("storage"));
        if removed.is_none() {
            return Err(Error::raised("KeyError"));
        }
        return Ok(w);
    }
    // An older reader might copy a deliberately compact workspace as-is.
    require(
        !py::truthy(&visible) && is(at(at(w, "storage")?, "state")?, "compact"),
        "WORKSPACE_DRIFT",
        "",
    )?;
    Ok(w.clone())
}

/// The revisions that must stay unchanged while a settled checkout changes storage.
pub fn settled(c: &Store, w: &Value) -> Result<Value, Error> {
    let job = c.need_value("attempt", at(w, "id")?)?;
    let t = c.need_value("ticket", at(w, "ticket")?)?;
    let r = c.need_value("reservation", at(w, "id")?)?;
    let state = at(&t, "state")?;
    let ok = ["completed", "cancelled", "rejected"]
        .iter()
        .any(|s| is(state, s))
        && !py::truthy(&get(&t, "attempt")?)
        && !py::truthy(&get(&t, "hold")?)
        && py::eq(at(&job, "ticket")?, at(&t, "id")?)
        && !is(at(&job, "state")?, "active")
        && !py::truthy(&get(&job, "launching")?)
        && is(at(&r, "status")?, "settled");
    require(ok, "workspace_busy", "")?;
    let mut revs = vec![
        at(&job, "rev")?.clone(),
        at(&t, "rev")?.clone(),
        at(&r, "rev")?.clone(),
    ];
    let project = c.need_value("project", at(w, "project")?)?;
    revs.push(at(&project, "rev")?.clone());
    let factory = c.get("allowance", "factory")?.unwrap_or(json!({}));
    revs.push(get(&factory, "rev")?);
    let name = format!("project-{}", text(at(w, "project")?)?);
    let own = c.get("allowance", &name)?.unwrap_or(json!({}));
    revs.push(get(&own, "rev")?);
    Ok(Value::Array(revs))
}

/// `matches(item, expected, size)`: the exact private regular file a manifest names.
pub fn matches(item: &str, expected: &Value, size: u64) -> Result<Stat, Error> {
    let meta = lstat(item)?;
    let ok = meta.is_reg()
        && meta.nlink == 1
        && meta.uid == getuid()
        && meta.size == size
        && meta.mode
            & (crate::pylib::modes::S_ISUID
                | crate::pylib::modes::S_ISGID
                | crate::pylib::modes::S_ISVTX)
            == 0
        && py::eq(&json!(meta.executable()), index(expected, 1)?);
    require(ok, "workspace_changed", "")?;
    let mut f = open_read(item, libc::O_NONBLOCK | libc::O_NOFOLLOW)?;
    let now = Stat::of(&f.metadata().map_err(|e| py::os_error(&e))?);
    let same = now.same_tuple(&meta);
    let ok = same && {
        let mut data = Vec::new();
        (&mut f)
            .take(size + 1)
            .read_to_end(&mut data)
            .map_err(|e| py::os_error(&e))?;
        py::eq(&json!(sha256_hex(&data)), index(expected, 0)?)
    };
    require(ok, "workspace_changed", "")?;
    let last = lstat(item)?;
    require(
        meta.samestat(&last) && (last.ctime, last.ctime_nsec) == (meta.ctime, meta.ctime_nsec),
        "workspace_changed",
        "",
    )?;
    drop(f);
    Ok(meta)
}

/// `target(w, name)`: the checkout path of a manifest name.
pub fn target(w: &Value, name: &str) -> Result<String, Error> {
    let (repo, rel) = name.split_once('/').unwrap_or((name, ""));
    let path = join(&path_of(py::value::getitem(at(w, "paths")?, repo)?)?, rel);
    require(resolve(&path)? == path, "workspace_changed", "")?;
    Ok(path)
}

/// What `inspect` finds: the present files with their status, and an interrupted temporary file.
pub type Present = Vec<(String, Stat)>;

/// A killed expansion may leave its private temporary file, possibly linked into place.
pub fn inspect(
    c: &Store,
    w: &Value,
    files: &Value,
    data: &Source,
) -> Result<(Present, Option<String>), Error> {
    let mut present: Present = Vec::new();
    let mut staged: Vec<(String, String)> = Vec::new();
    let parent = workspace_dir(c, at(w, "id")?)?;
    let state = state_of(w)?;
    let paths = at(w, "paths")?;
    for name in recovery::iterdir(&parent)? {
        if py::within(paths, &json!(name))? {
            continue;
        }
        require(
            is(&state, "changing") && name.starts_with(".restore-"),
            "workspace_changed",
            "",
        )?;
        let item = join(&parent, &name);
        staged.push((name, item));
    }
    require(staged.len() <= 1, "workspace_changed", "")?;
    let mut scratch = None;
    let files_map = items(files)?;
    for (name, expected) in files_map {
        let path = target(w, name)?;
        let (_, raw) = entry(data, name)?;
        let rel = name.split_once('/').map_or("", |(_, r)| r);
        require(
            !super::delivery_checks::PRIVATE.is_match(rel)
                && !super::delivery_checks::SECRET.is_match(raw),
            "private_file",
            "",
        )?;
        let tmp = if staged.is_empty() {
            None
        } else {
            let key = format!(".restore-{}", sha256_hex(name.as_bytes()));
            staged
                .iter()
                .position(|(n, _)| *n == key)
                .map(|i| staged.remove(i).1)
        };
        if let Some(tmp) = tmp {
            let st = lstat(&tmp)?;
            let paired = lexists(&path) && st.samestat(&lstat(&path)?);
            let ok = st.is_reg()
                && st.uid == getuid()
                && st.nlink == if paired { 2 } else { 1 }
                && st.size <= raw.len() as u64
                && raw.starts_with(&read_bytes(&tmp)?);
            require(ok, "workspace_changed", "")?;
            let wants = index(expected, 1)?;
            if is(at(at(w, "storage")?, "mode")?, "compact") {
                let ok = !paired
                    && st.size == raw.len() as u64
                    && py::eq(&json!(st.executable()), wants);
                require(ok, "workspace_changed", "")?;
            }
            scratch = Some(tmp);
            if paired {
                let ok = st.size == raw.len() as u64 && py::eq(&json!(st.executable()), wants);
                require(ok, "workspace_changed", "")?;
                present.push((name.clone(), st));
                continue;
            }
        }
        if lexists(&path) {
            let st = matches(&path, expected, raw.len() as u64)?;
            present.push((name.clone(), st));
        }
    }
    require(staged.is_empty(), "workspace_changed", "")?;
    // Reject ignored, untracked or linked inputs, including unexpected empty directories.
    let mut allowed: Vec<String> = Vec::new();
    for name in files_map.keys() {
        for d in parents(name) {
            if !allowed.contains(&d) {
                allowed.push(d);
            }
        }
    }
    let known = |n: &str| present.iter().any(|(k, _)| k == n);
    let mut visible: Vec<String> = Vec::new();
    for (_, root) in items(paths)? {
        let root = text(root)?.to_string();
        let gitfile = join(&pure(&root), ".git");
        walk(&root, &mut |here, dirs, names| {
            for n in dirs {
                let p = join(&pure(here), n);
                let ok = !is_symlink(&p) && allowed.contains(&relative_to(&p, &parent)?);
                require(ok, "workspace_changed", "")?;
            }
            for n in names {
                let p = join(&pure(here), n);
                if p != gitfile {
                    let relative = relative_to(&p, &parent)?;
                    require(known(&relative), "workspace_changed", "")?;
                    if !visible.contains(&relative) {
                        visible.push(relative);
                    }
                }
            }
            Ok(())
        })?;
    }
    let same = visible.len() == present.len() && visible.iter().all(|v| known(v));
    require(same, "workspace_changed", "")?;
    let complete = present.len() == files_map.len() && files_map.keys().all(|k| known(k));
    require(
        is(&state, "changing") || complete || (is(&state, "compact") && present.is_empty()),
        "workspace_changed",
        "",
    )?;
    Ok((present, scratch))
}

/// `files[name][1]`: whether the manifest marks a file executable.
fn executable(files: &Value, name: &str) -> Result<bool, Error> {
    Ok(py::truthy(index(py::value::getitem(files, name)?, 1)?))
}

#[allow(clippy::too_many_arguments)]
pub fn apply(
    c: &mut Store,
    w: &Value,
    files: &Value,
    data: &Source,
    mode: &str,
    present: &Present,
    reserve: &Value,
    guard: &dyn Fn(&mut Store) -> Result<(), Error>,
) -> Result<(), Error> {
    let parent = workspace_dir(c, at(w, "id")?)?;
    let home = home(c)?;
    let mut touched: Vec<String> = Vec::new();
    let restore = |name: &str| {
        join(
            &parent,
            &format!(".restore-{}", sha256_hex(name.as_bytes())),
        )
    };
    if mode == "compact" {
        for (name, _) in present {
            guard(c)?;
            let path = target(w, name)?;
            // Move into the owner directory and recheck the exact inode before releasing it.
            let expected = py::value::getitem(files, name)?;
            let size = entry(data, name)?.1.len() as u64;
            let before = matches(&path, expected, size)?;
            let tmp = restore(name);
            require(!lexists(&tmp), "workspace_changed", "")?;
            std::fs::rename(&path, &tmp).map_err(|e| py::os_error(&e))?;
            require(
                before.samestat(&matches(&tmp, expected, size)?),
                "workspace_changed",
                "",
            )?;
            std::fs::remove_file(&tmp).map_err(|e| py::os_error(&e))?;
            touched.push(parent_of(&path));
        }
    } else {
        let mut names: Vec<&String> = items(files)?
            .keys()
            .filter(|k| !present.iter().any(|(n, _)| n == *k))
            .collect();
        names.sort();
        for name in names {
            guard(c)?;
            let path = target(w, name)?;
            let raw = entry(data, name)?.1;
            require(
                at_least(free(&home)?, &py::add(reserve, &json!(raw.len()))?)?,
                "storage_pressure",
                "",
            )?;
            mkdir(&parent_of(&path), 0o700, true, true)?;
            let tmp = restore(name);
            {
                let mut f = std::fs::OpenOptions::new()
                    .write(true)
                    .create_new(true)
                    .mode(0o666)
                    .open(py::path_arg(&tmp)?)
                    .map_err(|e| py::os_error(&e))?;
                let perm = if executable(files, name)? {
                    0o700
                } else {
                    0o600
                };
                f.set_permissions(std::fs::Permissions::from_mode(perm))
                    .map_err(|e| py::os_error(&e))?;
                f.write_all(raw).map_err(|e| py::os_error(&e))?;
                f.flush().map_err(|e| py::os_error(&e))?;
                fsync(&f)?;
            }
            matches(&tmp, py::value::getitem(files, name)?, raw.len() as u64)?;
            std::fs::hard_link(&tmp, &path).map_err(|e| py::os_error(&e))?;
            std::fs::remove_file(&tmp).map_err(|e| py::os_error(&e))?;
            touched.push(parent_of(&path));
        }
        require(at_least(free(&home)?, reserve)?, "storage_pressure", "")?;
    }
    touched.push(parent);
    let mut done: Vec<String> = Vec::new();
    for folder in touched {
        if done.contains(&folder) {
            continue;
        }
        let f = open_read(&folder, libc::O_DIRECTORY | libc::O_NOFOLLOW)?;
        fsync(&f)?;
        done.push(folder);
    }
    Ok(())
}

pub fn change(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let keys = recovery::set_of(a)?;
    let ok = c.role == c.actor
        && c.actor == "owner"
        && keys
            .iter()
            .all(|k| matches!(k.as_str(), Some("attempt" | "mode" | "approve" | "reserve")));
    require(ok, "denied", "")?;
    let key = match at(a, "attempt")? {
        Value::String(x) => {
            safe(x)?;
            x.clone()
        }
        _ => return Err(Error::new("invalid_id", "")),
    };
    let mode = at(a, "mode")?;
    require(
        is(mode, "compact") || is(mode, "expanded"),
        "invalid_mode",
        "",
    )?;
    let mode = text(mode)?.to_string();
    let w = c.need("workspace", &key)?;
    let project = c.need_value("project", at(&w, "project")?)?;
    let Value::Object(mirrors) = at(&project, "mirrors")? else {
        return Err(Error::raised("AttributeError"));
    };
    let Value::Object(paths) = at(&w, "paths")? else {
        return Err(Error::raised("AttributeError"));
    };
    let mut later: Vec<&String> = mirrors.keys().filter(|k| !paths.contains_key(*k)).collect();
    later.sort();
    let names: Vec<&str> = later.iter().map(|k| k.as_str()).collect();
    require(
        mode != "compact" || later.is_empty(),
        "older_than_project",
        &format!(
            "{} joined the project after this folder was made. Compacted, it would keep an older \
             version from backing up the factory. Remove it with git.prune instead.",
            names.join(", ")
        ),
    )?;
    let revisions = settled(c, &w)?;
    let parent = join(&join(&home(c)?, "workspaces"), &key);
    require(
        resolve(&parent)? == parent && is_dir(&parent),
        "workspace_changed",
        "",
    )?;
    let dir = open_read(&parent, libc::O_DIRECTORY | libc::O_NOFOLLOW)?;
    let fd = std::os::fd::AsRawFd::as_raw_fd(&dir);
    // SAFETY: `fd` is an open descriptor owned by `dir` for the duration of the call.
    #[allow(unsafe_code)]
    let rc = unsafe { libc::flock(fd, libc::LOCK_EX | libc::LOCK_NB) };
    if rc != 0 {
        let e = std::io::Error::last_os_error();
        if e.raw_os_error() == Some(libc::EWOULDBLOCK) {
            require(false, "workspace_busy", "")?;
        }
        return Err(py::os_error(&e));
    }
    let result = locked(c, a, &w, &revisions, &mode);
    drop(dir);
    result
}

/// `guard(record)`: the workspace and its settlement are unchanged.
fn guard(c: &Store, key: &str, revisions: &Value, record: &Value) -> Result<(), Error> {
    let ok = py::eq(&c.need("workspace", key)?, record) && py::eq(revisions, &settled(c, record)?);
    require(ok, "stale_storage", "")
}

fn sorted_names(present: &Present) -> Vec<String> {
    let mut names: Vec<String> = present.iter().map(|(n, _)| n.clone()).collect();
    names.sort();
    names
}

fn allocated(present: &Present) -> u64 {
    present.iter().map(|(_, m)| m.blocks * 512).sum()
}

fn put(c: &Store, kind: &str, id: &str, data: &Value, expected: &Value) -> Result<Value, Error> {
    let map = data.as_object().ok_or_else(|| Error::raised("TypeError"))?;
    if expected.is_null() {
        return c.put(kind, id, map, None);
    }
    let rev = expected
        .as_i64()
        .ok_or_else(|| Error::new(FALLBACK, "non-integer revision"))?;
    c.put(kind, id, map, Some(rev))
}

pub fn locked(
    c: &mut Store,
    a: &Value,
    w: &Value,
    revisions: &Value,
    mode: &str,
) -> Result<Value, Error> {
    let key = text(at(w, "id")?)?.to_string();
    // The shared authority and checkout locks survive the SQLite commit. Keep the
    // scheduler and status available throughout the large object and file reads.
    if !c.snapshot {
        c.unlock()?;
    }
    let reserve = get_or(a, "reserve", json!(0))?;
    let ok = matches!(&reserve, Value::Number(n) if n.as_i64().is_some_and(|r| r >= 0));
    require(ok, "invalid_reserve", "")?;
    let policy = super::economy::policy(c, at(w, "project")?)?;
    let floor = get_or(&policy, "reserve_disk", json!(256 << 20))?;
    let reserve = if py::lt(&reserve, &floor)? {
        floor
    } else {
        reserve
    };
    let (source, files, data) = committed(c, w)?;
    let (present, scratch) = inspect(c, w, &files, &data)?;
    let mut state = state_of(w)?;
    // After a full archive restore by an older release the marker may still be present.
    if is(&state, "compact") && !present.is_empty() {
        state = json!("restored");
    }
    let home = home(c)?;
    let (block, avail) = statvfs(&home)?;
    let amount: u64 = data.iter().map(|(_, _, raw)| raw.len() as u64).sum();
    require(block > 0, "unknown_volume", "")?;
    // Overestimate parent metadata by charging a block for each path component per file.
    let mut sizes: Vec<(String, u64)> = Vec::new();
    for (k, _, raw) in &data {
        let n = (raw.len() as u64).div_ceil(block) + part_count(k) as u64;
        sizes.push((k.clone(), n * block));
    }
    let size_of = |k: &str| sizes.iter().find(|(n, _)| n == k).map_or(0, |(_, s)| *s);
    let mut need = 0u64;
    for k in items(&files)?.keys() {
        if !present.iter().any(|(n, _)| n == k) {
            need += size_of(k);
        }
    }
    let available = avail * block;
    let change_needed = !is(&state, mode);
    let wanted = py::add(&reserve, &json!(if mode == "expanded" { need } else { 0 }))?;
    let ready = !change_needed || at_least(available, &wanted)?;
    let summary = json!({
        "attempt": key, "ticket": at(w, "ticket")?, "candidate": at(w, "candidate")?,
        "source": source, "state": state, "mode": mode, "files": items(&files)?.len(),
        "bytes": amount, "present": present.len(), "allocated": allocated(&present),
        "reserve": reserve, "expansion_bytes": need,
        "full_expansion_bytes": sizes.iter().map(|(_, s)| s).sum::<u64>(),
        "revision": at(w, "rev")?, "change": change_needed, "ready": ready,
    });
    let plan = dig(&json!([
        c.instance,
        summary,
        at(w, "metadata")?,
        revisions,
        sorted_names(&present),
        scratch.is_some()
    ]))?;
    if !c.snapshot {
        c.lock()?;
    }
    guard(c, &key, revisions, w)?;
    if !py::within(a, &json!("approve"))? {
        return Ok(py::merge(
            &summary,
            json!({"plan": plan, "available": available}),
        ));
    }
    if !change_needed {
        let receipt = c.need("workspace_storage", &key)?;
        let ok = py::eq(at(&receipt, "plan")?, at(a, "approve")?)
            && py::eq(at(&receipt, "state")?, &json!(mode))
            && py::eq(at(&receipt, "reserve")?, &reserve)
            && py::eq(at(&receipt, "revision")?, at(w, "rev")?)
            && py::eq(at(&receipt, "source")?, &source);
        require(ok, "stale_storage", "")?;
        return Ok(receipt);
    }
    require(py::eq(at(a, "approve")?, &json!(plan)), "stale_storage", "")?;
    require(
        ready && at_least(free(&home)?, &reserve)?,
        "storage_pressure",
        "",
    )?;
    // Only the already durable direction identifies an interrupted temporary file.
    // Reconcile it under that intent before a later approval can reverse direction.
    if let Some(tmp) = &scratch {
        std::fs::remove_file(tmp).map_err(|e| py::os_error(&e))?;
    }
    // A controller failure leaves the intent and can never turn a partial checkout into a new draft.
    let transition = json!({"state": "changing", "mode": mode, "plan": plan, "source": source});
    let pending = put(
        c,
        "workspace",
        &key,
        &py::merge(w, json!({"storage": transition})),
        at(w, "rev")?,
    )?;
    c.unlock()?;
    require(
        py::eq(&source, &committed(c, &pending)?.0),
        "stale_storage",
        "",
    )?;
    let (observed, temp) = inspect(c, &pending, &files, &data)?;
    let same = observed.len() == present.len()
        && observed
            .iter()
            .all(|(n, _)| present.iter().any(|(m, _)| m == n));
    require(same && temp.is_none(), "workspace_changed", "")?;
    let current = |c: &mut Store| guard(c, &key, revisions, &pending);
    current(c)?;
    apply(
        c, &pending, &files, &data, mode, &present, &reserve, &current,
    )?;
    require(
        py::eq(&source, &committed(c, &pending)?.0),
        "workspace_changed",
        "",
    )?;
    let mut last = pending.clone();
    if mode == "compact" {
        last["storage"] = json!({"state": mode, "source": source});
    } else if last
        .as_object_mut()
        .and_then(|m| m.shift_remove("storage"))
        .is_none()
    {
        return Err(Error::raised("KeyError"));
    }
    let (checked, temp) = inspect(c, &last, &files, &data)?;
    let tree = if mode == "expanded" {
        files.clone()
    } else {
        json!({})
    };
    require(
        temp.is_none() && py::eq(&agents_workspace_tree(&last)?, &tree),
        "workspace_changed",
        "",
    )?;
    c.lock()?;
    current(c)?;
    let written = put(c, "workspace", &key, &last, at(&pending, "rev")?)?;
    let receipt = py::merge(
        &summary,
        json!({"plan": plan, "state": mode, "revision": at(&written, "rev")?,
               "present": checked.len(), "allocated_after": allocated(&checked)}),
    );
    put(c, "workspace_storage", &key, &receipt, &Value::Null)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::twin::{Twin, show};

    fn shown(r: Result<Value, Error>) -> Value {
        match &r {
            Err(e) if e.code == FALLBACK => json!("pending"),
            _ => show(r),
        }
    }

    /// The modules each comparison script reads. Both sides make the same Git calls.
    const PRELUDE: &str = "import json, os, stat, delivery, agents, workspace_storage as ws\n";

    fn norm(v: &Value) -> Value {
        match v.get("error").and_then(Value::as_str) {
            Some("pending_call") => json!("pending"),
            _ => v.clone(),
        }
    }

    #[test]
    fn path_helpers_match_pathlib() {
        let names = [
            "app/a.txt",
            "app/src/x/y.rs",
            "a",
            "/abs/x",
            "./a//b/",
            "app",
        ];
        let script = format!(
            "import json\nfrom pathlib import Path\nprint(json.dumps([[str(Path(n).parent), [str(d) for d in Path(n).parents if d.parts], len(Path(n).parts)] for n in {names:?}]))"
        );
        let out = crate::ops::twin::run_python(&["-c", &script], b"", std::path::Path::new("/"));
        let want: Value = serde_json::from_slice(&out).unwrap();
        let got: Vec<Value> = names
            .iter()
            .map(|n| json!([parent_of(n), parents(n), part_count(n)]))
            .collect();
        assert_eq!(json!(got), want);
    }

    fn seed(twin: &Twin, rows: &Value) {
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

    /// `settled` and `change`'s checks through `committed`'s Git reads, against Python.
    #[test]
    fn settled_and_change_refusals_match_python() {
        let twin = Twin::new();
        let home = twin.home.to_str().unwrap().to_string();
        std::fs::create_dir_all(format!("{home}/workspaces/A1/app")).unwrap();
        std::fs::create_dir_all(format!("{home}/repos/app")).unwrap();
        let w = |id: &str, ticket: &str| {
            json!({"id": id, "project": "p", "ticket": ticket, "candidate": "cand",
                   "bases": {"app": "b"}, "metadata": {"app": "m"},
                   "paths": {"app": format!("{home}/workspaces/{id}/app")}})
        };
        seed(
            &twin,
            &json!([
                ["project", "p", {"id": "p", "mirrors": {"app": format!("{home}/repos/app")}, "policy": {}}],
                ["allowance", "factory", {"mode": "x"}],
                ["workspace", "A1", w("A1", "t1")],
                ["workspace", "A2", w("A2", "t2")],
                ["workspace", "A3", w("A3", "t1")],
                ["attempt", "A1", {"ticket": "t1", "state": "completed"}],
                ["attempt", "A2", {"ticket": "t2", "state": "active"}],
                ["attempt", "A3", {"ticket": "t1", "state": "completed"}],
                ["reservation", "A1", {"status": "settled"}],
                ["reservation", "A2", {"status": "settled"}],
                ["reservation", "A3", {"status": "open"}],
                ["ticket", "t1", {"id": "t1", "state": "completed"}],
                ["ticket", "t2", {"id": "t2", "state": "cancelled", "attempt": "A2"}],
                ["candidate", "cand", {"attempt": "A1", "ticket": "t1", "project": "p",
                                        "bases": {"app": "b"}, "pins": {"app": "pin"}}],
            ]),
        );
        let ws = vec![
            w("A1", "t1"),
            w("A2", "t2"),
            w("A3", "t1"),
            w("A9", "t1"),
            py::merge(&w("A1", "t1"), json!({"project": 5})),
        ];
        let args = vec![
            json!({"attempt": "A1", "mode": "compact", "extra": 1}),
            json!({"attempt": "A1", "mode": "other"}),
            json!({"attempt": "A1"}),
            json!({"attempt": 3, "mode": "compact"}),
            json!({"attempt": "A9", "mode": "compact"}),
            json!({"attempt": "A2", "mode": "compact"}),
            json!({"attempt": "A3", "mode": "expanded"}),
            json!({"attempt": "A1", "mode": "compact", "reserve": -1}),
            json!({"attempt": "A1", "mode": "compact", "reserve": 1.5}),
            json!({"attempt": "A1", "mode": "compact", "reserve": 10}),
            json!({"attempt": "A1", "mode": "expanded", "approve": "x"}),
        ];
        let code = format!(
            "{PRELUDE}for w in json.loads({:?}):\n    show(ws.settled, Context(home, 'r'), w)\nfor a in json.loads({:?}):\n    show(ws.change, Context(home, 'r'), a)",
            serde_json::to_string(&ws).unwrap(),
            serde_json::to_string(&args).unwrap()
        );
        let python = twin.python(&code);
        assert_eq!(python.len(), ws.len() + args.len());
        for (i, w) in ws.iter().enumerate() {
            let c = twin.store();
            assert_eq!(shown(settled(&c, w)), norm(&python[i]), "settled {w}");
        }
        for (i, a) in args.iter().enumerate() {
            let mut c = twin.store();
            assert_eq!(
                shown(change(&mut c, a)),
                norm(&python[ws.len() + i]),
                "change {a}"
            );
        }
    }

    /// The checkout of `A1` for the filesystem tests: two files, one executable.
    fn layout(home: &str) -> (Value, Value, Value) {
        let root = format!("{home}/workspaces/A1");
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(format!("{root}/app/bin")).unwrap();
        std::fs::write(format!("{root}/app/.git"), "gitdir: x\n").unwrap();
        let files = [
            ("app/a.txt", b"hello\n".to_vec(), 0o600),
            ("app/bin/run", b"#!/bin/sh\n".to_vec(), 0o700),
        ];
        let mut digests = Map::new();
        let mut data = Map::new();
        for (name, raw, mode) in &files {
            let path = format!("{root}/{name}");
            std::fs::write(&path, raw).unwrap();
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(*mode)).unwrap();
            digests.insert(
                name.to_string(),
                json!([sha256_hex(raw), mode & 0o111 != 0]),
            );
            let hex: String = raw.iter().map(|b| format!("{b:02x}")).collect();
            data.insert(name.to_string(), json!([0o100000 | mode, hex]));
        }
        let w = json!({"id": "A1", "paths": {"app": format!("{root}/app")}});
        (w, Value::Object(digests), Value::Object(data))
    }

    fn source(data: &Value) -> Source {
        data.as_object()
            .unwrap()
            .iter()
            .map(|(k, v)| {
                let hex = v[1].as_str().unwrap();
                let raw = (0..hex.len())
                    .step_by(2)
                    .map(|i| u8::from_str_radix(&hex[i..i + 2], 16).unwrap())
                    .collect();
                (k.clone(), v[0].as_i64().unwrap(), raw)
            })
            .collect()
    }

    const DATA: &str = "def data(d):\n    return {k: (m, bytes.fromhex(h)) for k, (m, h) in d.items()}\ndef seen(r):\n    p, s = r\n    return [sorted(p), os.path.basename(s) if s else None]\n";

    fn seen(r: Result<(Present, Option<String>), Error>) -> Value {
        shown(r.map(|(p, s)| {
            json!([
                sorted_names(&p),
                s.map(|s| s.rsplit('/').next().unwrap().to_string())
            ])
        }))
    }

    /// The tree under `workspaces/A1`: relative name, mode bits and content.
    fn tree(home: &str) -> Vec<(String, u32, Vec<u8>)> {
        let mut out = Vec::new();
        let base = format!("{home}/workspaces/A1");
        walk(&base, &mut |here, _, names| {
            for n in names {
                let p = format!("{here}/{n}");
                let m = std::fs::symlink_metadata(&p).unwrap();
                out.push((
                    p[base.len()..].to_string(),
                    m.mode(),
                    std::fs::read(&p).unwrap(),
                ));
            }
            Ok(())
        })
        .unwrap();
        out.sort();
        out
    }

    /// `inspect` and `matches` on checkout states, then `apply` in both directions, each run by
    /// Python and by Rust on the same starting tree.
    #[test]
    fn inspect_and_apply_match_python() {
        let twin = Twin::new();
        let home = twin.home.to_str().unwrap().to_string();
        let root = format!("{home}/workspaces/A1");
        type Change = Box<dyn Fn(&str)>;
        let changes: Vec<(&str, Value, Change)> = vec![
            ("full", json!(null), Box::new(|_: &str| {})),
            (
                "compact empty",
                json!({"state": "compact", "mode": "compact"}),
                Box::new(|r: &str| {
                    std::fs::remove_file(format!("{r}/app/a.txt")).unwrap();
                    std::fs::remove_file(format!("{r}/app/bin/run")).unwrap();
                }),
            ),
            (
                "expanded partial",
                json!(null),
                Box::new(|r: &str| {
                    std::fs::remove_file(format!("{r}/app/a.txt")).unwrap();
                }),
            ),
            (
                "untracked",
                json!(null),
                Box::new(|r: &str| {
                    std::fs::write(format!("{r}/app/extra"), "x").unwrap();
                }),
            ),
            (
                "empty dir",
                json!(null),
                Box::new(|r: &str| {
                    std::fs::create_dir(format!("{r}/app/new")).unwrap();
                }),
            ),
            (
                "edited",
                json!(null),
                Box::new(|r: &str| {
                    std::fs::write(format!("{r}/app/a.txt"), "HELLO\n").unwrap();
                }),
            ),
            (
                "mode",
                json!(null),
                Box::new(|r: &str| {
                    std::fs::set_permissions(
                        format!("{r}/app/a.txt"),
                        std::fs::Permissions::from_mode(0o700),
                    )
                    .unwrap();
                }),
            ),
            (
                "linked",
                json!(null),
                Box::new(|r: &str| {
                    std::fs::hard_link(format!("{r}/app/a.txt"), format!("{r}/hold")).unwrap();
                }),
            ),
            (
                "stray",
                json!(null),
                Box::new(|r: &str| {
                    std::fs::write(format!("{r}/.restore-x"), "x").unwrap();
                }),
            ),
            (
                "changing staged",
                json!({"state": "changing", "mode": "expanded"}),
                Box::new(|r: &str| {
                    std::fs::remove_file(format!("{r}/app/a.txt")).unwrap();
                    std::fs::write(format!("{r}/.restore-{}", sha256_hex(b"app/a.txt")), "hel")
                        .unwrap();
                }),
            ),
            (
                "changing paired",
                json!({"state": "changing", "mode": "expanded"}),
                Box::new(|r: &str| {
                    std::fs::hard_link(
                        format!("{r}/app/a.txt"),
                        format!("{r}/.restore-{}", sha256_hex(b"app/a.txt")),
                    )
                    .unwrap();
                }),
            ),
            (
                "compact paired",
                json!({"state": "changing", "mode": "compact"}),
                Box::new(|r: &str| {
                    std::fs::hard_link(
                        format!("{r}/app/a.txt"),
                        format!("{r}/.restore-{}", sha256_hex(b"app/a.txt")),
                    )
                    .unwrap();
                }),
            ),
            (
                "symlinked dir",
                json!(null),
                Box::new(|r: &str| {
                    std::os::unix::fs::symlink(format!("{r}/app/bin"), format!("{r}/app/link"))
                        .unwrap();
                }),
            ),
        ];
        for (label, storage, change) in &changes {
            let (mut w, files, data) = layout(&home);
            if !storage.is_null() {
                w["storage"] = storage.clone();
            }
            change(&root);
            let code = format!(
                "{PRELUDE}{DATA}w, files, d = json.loads({:?})\nshow(lambda: seen(ws.inspect(Context(home, 'r'), w, files, data(d))))\nfor name in files:\n    show(lambda: (lambda st: [st.st_size, stat.S_IMODE(st.st_mode)])(ws.matches(ws.target(w, name), files[name], len(data(d)[name][1]))))",
                serde_json::to_string(&json!([w, files, data])).unwrap()
            );
            let python = twin.python(&code);
            let c = twin.store();
            let src = source(&data);
            assert_eq!(
                seen(inspect(&c, &w, &files, &src)),
                python[0],
                "inspect {label}"
            );
            for (i, (name, expected)) in files.as_object().unwrap().iter().enumerate() {
                let size = entry(&src, name).unwrap().1.len() as u64;
                let got = target(&w, name)
                    .and_then(|p| matches(&p, expected, size))
                    .map(|st| json!([st.size, st.mode & 0o7777]));
                assert_eq!(shown(got), python[1 + i], "matches {label} {name}");
            }
        }

        // apply: compact a full checkout, then expand an empty one, in each engine.
        for (mode, empty) in [("compact", false), ("expanded", true)] {
            let mut trees = Vec::new();
            let mut results = Vec::new();
            for engine in ["python", "rust"] {
                let (mut w, files, data) = layout(&home);
                w["storage"] = json!({"state": "changing", "mode": mode});
                if empty {
                    std::fs::remove_dir_all(format!("{root}/app/bin")).unwrap();
                    std::fs::remove_file(format!("{root}/app/a.txt")).unwrap();
                }
                let result = if engine == "python" {
                    let code = format!(
                        "{PRELUDE}{DATA}w, files, d = json.loads({:?})\nc = Context(home, 'r')\np, s = ws.inspect(c, w, files, data(d))\nshow(ws.apply, c, w, files, data(d), {mode:?}, p, 0, lambda: None)",
                        serde_json::to_string(&json!([w, files, data])).unwrap()
                    );
                    twin.python(&code).remove(0)
                } else {
                    let mut c = twin.store();
                    let src = source(&data);
                    let (p, _) = inspect(&c, &w, &files, &src).unwrap();
                    shown(
                        apply(&mut c, &w, &files, &src, mode, &p, &json!(0), &|_| Ok(()))
                            .map(|()| Value::Null),
                    )
                };
                results.push(result);
                trees.push(tree(&home));
            }
            assert_eq!(results[0], results[1], "apply {mode}");
            assert_eq!(trees[0], trees[1], "tree after {mode}");
        }
    }
}
