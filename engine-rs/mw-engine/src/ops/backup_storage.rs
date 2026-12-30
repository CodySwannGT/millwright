//! `engine/backup_storage.py`: a per-export, owner-pinned volume for the anonymous frozen tar.
//! Helper-only: `ops.backup` calls it. Storage-critical: the same statvfs budgets, descriptor walk
//! (`O_NOFOLLOW` from `/`), anonymous `O_TMPFILE` stream, `posix_fallocate` reservation and checks.

use super::backup_snapshot::{Frozen, drain_file};
use crate::py;
use mw_store::{Error, require};
use serde_json::{Map, Value};
use std::collections::HashSet;
use std::fs::File;
use std::io::{Seek, SeekFrom, Write};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};

fn os(e: std::io::Error) -> Error {
    py::os_error(&e)
}

/// `type(n) is int and 0 < n < 2**63`.
fn positive(v: &Value) -> Option<u64> {
    v.as_i64()
        .filter(|n| v.is_i64() && *n > 0)
        .map(|n| n as u64)
}

/// `os.statvfs(path)`: (f_frsize, f_bavail).
pub fn statvfs(path: &Path) -> Result<(u64, u64), Error> {
    let c = std::ffi::CString::new(path.as_os_str().as_encoded_bytes())
        .map_err(|_| Error::raised("ValueError"))?;
    let mut st = std::mem::MaybeUninit::<libc::statvfs>::zeroed();
    #[allow(unsafe_code)]
    // SAFETY: `c` is a valid NUL-terminated path and `st` points to writable statvfs storage.
    let rc = unsafe { libc::statvfs(c.as_ptr(), st.as_mut_ptr()) };
    if rc != 0 {
        return Err(os(std::io::Error::last_os_error()));
    }
    #[allow(unsafe_code)]
    // SAFETY: statvfs succeeded and filled the structure.
    let st = unsafe { st.assume_init() };
    #[allow(clippy::unnecessary_cast)] // c_ulong and fsblkcnt_t are narrower on some targets.
    Ok((st.f_frsize as u64, st.f_bavail as u64))
}

/// `os.fstatvfs(fd)`: (f_frsize, f_bavail).
pub fn fstatvfs(fd: RawFd) -> Result<(u64, u64), Error> {
    let mut st = std::mem::MaybeUninit::<libc::statvfs>::zeroed();
    #[allow(unsafe_code)]
    // SAFETY: `st` points to writable statvfs storage; an invalid descriptor only fails the call.
    let rc = unsafe { libc::fstatvfs(fd, st.as_mut_ptr()) };
    if rc != 0 {
        return Err(os(std::io::Error::last_os_error()));
    }
    #[allow(unsafe_code)]
    // SAFETY: fstatvfs succeeded and filled the structure.
    let st = unsafe { st.assume_init() };
    #[allow(clippy::unnecessary_cast)] // c_ulong and fsblkcnt_t are narrower on some targets.
    Ok((st.f_frsize as u64, st.f_bavail as u64))
}

/// Charge the copied database, unique drafts and metadata before writing them.
#[derive(Debug)]
pub struct Material {
    pub root: PathBuf,
    pub plan: Map<String, Value>,
    pub block: u64,
    pub used: u128,
    parents: HashSet<PathBuf>,
}

impl Material {
    pub fn new(root: &Path, plan: &Value) -> Result<Self, Error> {
        let ok = match plan {
            Value::Object(m) => {
                m.len() == 2
                    && m.contains_key("limit")
                    && m.contains_key("reserve")
                    && m.values().all(|n| positive(n).is_some())
            }
            _ => false,
        };
        require(ok, "INVALID_MATERIAL", "")?;
        let (block, _) = statvfs(root)?;
        require(block > 0, "MATERIAL_CAPACITY", "")?;
        let material = Material {
            root: root.to_path_buf(),
            plan: plan.as_object().cloned().unwrap_or_default(),
            block,
            used: u128::from(block),
            parents: HashSet::from([root.to_path_buf()]),
        };
        material.check(material.limit())?;
        Ok(material)
    }

    fn limit(&self) -> u64 {
        positive(&self.plan["limit"]).unwrap_or(0)
    }

    pub fn charge(&mut self, path: &Path, size: u64) -> Result<(), Error> {
        let mut parent = parent_of(path);
        require(parent.starts_with(&self.root), "INVALID_MATERIAL", "")?;
        while !self.parents.contains(&parent) {
            self.parents.insert(parent.clone());
            self.used += u128::from(self.block);
            parent = parent_of(&parent);
        }
        self.used += blocks(size, self.block);
        require(self.used <= u128::from(self.limit()), "MATERIAL_LIMIT", "")
    }

    pub fn check(&self, extra: u64) -> Result<(), Error> {
        let (frsize, bavail) = statvfs(&self.root)?;
        let reserve = positive(&self.plan["reserve"]).unwrap_or(0);
        require(
            u128::from(bavail) * u128::from(frsize) >= u128::from(reserve) + u128::from(extra),
            "MATERIAL_CAPACITY",
            "",
        )
    }
}

/// `((size + block - 1) // block) * block`.
fn blocks(size: u64, block: u64) -> u128 {
    let (size, block) = (u128::from(size), u128::from(block));
    size.div_ceil(block) * block
}

/// `Path.parent`: `/` and `.` are their own parents.
pub fn parent_of(path: &Path) -> PathBuf {
    match path.parent() {
        Some(p) if p.as_os_str().is_empty() => PathBuf::from("."),
        Some(p) => p.to_path_buf(),
        None if path.as_os_str().is_empty() => PathBuf::from("."),
        None => path.to_path_buf(),
    }
}

/// A member of the tar being written, as `expansion` reads it (`TarInfo.name`, `.size`,
/// `.isfile()`).
#[derive(Debug, Clone)]
pub struct Member {
    pub name: String,
    pub size: u64,
    pub isfile: bool,
}

/// Budget the restored files before publishing either encrypted stream. `copies` keeps Python's
/// dict order (destination, source).
pub fn expansion(
    members: &[Member],
    copies: &[(String, String)],
    block: u64,
    limit: &Value,
) -> Result<u128, Error> {
    let limit = positive(limit);
    require(limit.is_some() && block > 0, "INVALID_EXPANSION", "")?;
    let limit = u128::from(limit.unwrap_or(0));
    // `dict.fromkeys(copies.values())`: one slot per source, unset until its member is seen.
    let mut sizes: Vec<(String, Option<u64>)> = Vec::new();
    for (_, source) in copies {
        if !sizes.iter().any(|(s, _)| s == source) {
            sizes.push((source.clone(), None));
        }
    }
    let mut parents: HashSet<PathBuf> = HashSet::new();
    let mut used: u128 = 0;
    let mut charge = |name: &str, size: u64| -> Result<(), Error> {
        let mut parent = parent_of(Path::new(&super::ops_writer::pathlib_str(name)));
        while !parents.contains(&parent) {
            parents.insert(parent.clone());
            used += u128::from(block);
            parent = parent_of(&parent);
        }
        used += blocks(size, block);
        require(used <= limit, "EXPANSION_LIMIT", "")
    };
    for entry in members {
        require(
            entry.isfile && !copies.iter().any(|(dest, _)| *dest == entry.name),
            "INCOMPLETE_SNAPSHOT",
            "",
        )?;
        charge(&entry.name, entry.size)?;
        if let Some(slot) = sizes.iter_mut().find(|(s, _)| *s == entry.name) {
            require(slot.1.is_none(), "INCOMPLETE_SNAPSHOT", "")?;
            slot.1 = Some(entry.size);
        }
    }
    for (name, source) in copies {
        let size = sizes.iter().find(|(s, _)| s == source).and_then(|s| s.1);
        require(size.is_some(), "INCOMPLETE_SNAPSHOT", "")?;
        charge(name, size.unwrap_or(0))?;
    }
    drop(charge);
    require(used > 0, "INCOMPLETE_SNAPSHOT", "")?;
    Ok(used)
}

/// `check_plan(home, plan)`: the scratch directory, which must be a separate, normalized,
/// absolute path on another device than the home.
pub fn check_plan(home: &Path, plan: &Value) -> Result<PathBuf, Error> {
    let ok = match plan {
        Value::Object(m) => {
            let mut keys: Vec<&str> = m.keys().map(String::as_str).collect();
            keys.sort_unstable();
            keys == ["device", "directory", "inode", "limit", "reserve"]
                && m["directory"].as_str().is_some_and(|d| !d.contains('\0'))
                && ["device", "inode", "limit", "reserve"]
                    .iter()
                    .all(|k| positive(&m[*k]).is_some())
        }
        _ => false,
    };
    require(ok, "INVALID_SCRATCH", "")?;
    let directory = plan["directory"].as_str().unwrap_or_default();
    let normalized = super::ops_writer::pathlib_str(directory);
    let path = PathBuf::from(&normalized);
    let parts: Vec<&str> = normalized.split('/').filter(|p| !p.is_empty()).collect();
    let anchored = normalized.starts_with('/') && !normalized.starts_with("//");
    let ok = anchored
        && !parts.is_empty()
        && normalized == directory
        && !parts.contains(&"..")
        && !path.starts_with(home)
        && !home.starts_with(&path)
        && positive(&plan["device"]) != Some(std::fs::metadata(home).map_err(os)?.dev());
    require(ok, "INVALID_SCRATCH", "")?;
    Ok(path)
}

fn open_at(dir: RawFd, name: &str, flags: i32) -> Result<OwnedFd, Error> {
    let c = std::ffi::CString::new(name).map_err(|_| Error::raised("ValueError"))?;
    #[allow(unsafe_code)]
    // SAFETY: `c` is a valid NUL-terminated name; openat returns a new descriptor or -1.
    let fd = unsafe { libc::openat(dir, c.as_ptr(), flags, 0o600 as libc::c_uint) };
    if fd < 0 {
        return Err(os(std::io::Error::last_os_error()));
    }
    #[allow(unsafe_code)]
    // SAFETY: openat succeeded, so `fd` is a fresh descriptor this OwnedFd now owns.
    Ok(unsafe { OwnedFd::from_raw_fd(fd) })
}

fn geteuid() -> u32 {
    #[allow(unsafe_code)]
    // SAFETY: geteuid has no preconditions and cannot fail.
    unsafe {
        libc::geteuid()
    }
}

/// `directory(path, plan)`: walk from `/` without following links and check the pinned
/// directory's identity, owner and mode. The descriptor closes when dropped.
pub fn directory(path: &Path, plan: &Value) -> Result<OwnedFd, Error> {
    let flags = libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW;
    let mut fd = open_at(libc::AT_FDCWD, "/", flags)?;
    let text = path.to_string_lossy().to_string();
    for part in text.split('/').filter(|p| !p.is_empty()) {
        fd = open_at(fd.as_raw_fd(), part, flags)?;
    }
    let entry = File::from(fd.try_clone().map_err(os)?)
        .metadata()
        .map_err(os)?;
    require(
        positive(&plan["device"]) == Some(entry.dev())
            && positive(&plan["inode"]) == Some(entry.ino())
            && entry.uid() == geteuid()
            && entry.mode() & 0o7777 == 0o700,
        "SCRATCH_CHANGED",
        "",
    )?;
    Ok(fd)
}

pub fn space(fd: RawFd, minimum: u64) -> Result<(), Error> {
    let (frsize, bavail) = fstatvfs(fd)?;
    require(
        u128::from(bavail) * u128::from(frsize) >= u128::from(minimum),
        "SCRATCH_CAPACITY",
        "",
    )
}

/// `anonymous(directory_fd)`: an unnamed owner-only file in the scratch directory. Python needs
/// `os.O_TMPFILE` and `os.posix_fallocate`, which exist only on Linux.
pub fn anonymous(directory_fd: RawFd) -> Result<File, Error> {
    #[cfg(target_os = "linux")]
    {
        let fd = open_at(
            directory_fd,
            ".",
            libc::O_TMPFILE | libc::O_EXCL | libc::O_RDWR | libc::O_CLOEXEC,
        )?;
        Ok(File::from(fd))
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = directory_fd;
        Err(Error::new("SCRATCH_UNAVAILABLE", ""))
    }
}

/// The anonymous scratch stream of a staged export.
#[derive(Debug)]
pub struct Snapshot {
    pub stream: File,
    pub plan: Value,
    pub path: PathBuf,
    position: u64,
}

impl Snapshot {
    pub fn new(stream: File, plan: &Value, path: &Path) -> Result<Self, Error> {
        let f = stream.metadata().map_err(os)?;
        require(
            f.file_type().is_file()
                && positive(&plan["device"]) == Some(f.dev())
                && f.uid() == geteuid()
                && f.nlink() == 0
                && f.mode() & 0o077 == 0,
            "SCRATCH_CHANGED",
            "",
        )?;
        Ok(Snapshot {
            stream,
            plan: plan.clone(),
            path: path.to_path_buf(),
            position: 0,
        })
    }

    fn limit(&self) -> u64 {
        positive(&self.plan["limit"]).unwrap_or(0)
    }

    fn reserve_bytes(&self) -> u64 {
        positive(&self.plan["reserve"]).unwrap_or(0)
    }

    /// Reserve space only after the controller releases its SQLite write transaction.
    pub fn reserve(&mut self) -> Result<(), Error> {
        fallocate(&self.stream, self.limit())?;
        space(self.stream.as_raw_fd(), self.reserve_bytes())
    }

    pub fn finish(&mut self) -> Result<&mut File, Error> {
        let size = self.tell();
        require(size > 0, "SCRATCH_EMPTY", "")?;
        self.stream.flush().map_err(os)?;
        require(
            self.stream.metadata().map_err(os)?.len() >= size,
            "INCOMPLETE_SNAPSHOT",
            "",
        )?;
        self.stream.set_len(size).map_err(os)?;
        let checked = directory(&self.path, &self.plan)
            .and_then(|fd| space(fd.as_raw_fd(), self.reserve_bytes()));
        match checked {
            Ok(()) => {}
            Err(e) if e.exception.as_deref().is_some_and(is_oserror) => {
                return Err(Error::new("SCRATCH_CHANGED", ""));
            }
            Err(e) => return Err(e),
        }
        Ok(&mut self.stream)
    }
}

impl Frozen for Snapshot {
    fn tell(&self) -> u64 {
        self.position
    }

    fn write(&mut self, data: &[u8]) -> Result<usize, Error> {
        require(
            self.tell() + data.len() as u64 <= self.limit(),
            "SCRATCH_LIMIT",
            "",
        )?;
        self.stream.write_all(data).map_err(os)?;
        self.position += data.len() as u64;
        Ok(data.len())
    }

    fn drain(&mut self, target: &mut dyn Write) -> Result<(), Error> {
        let size = self.tell();
        let stream = self.finish()?;
        require(
            drain_file(stream, target)? == size,
            "INCOMPLETE_SNAPSHOT",
            "",
        )
    }
}

#[cfg(target_os = "linux")]
fn fallocate(stream: &File, limit: u64) -> Result<(), Error> {
    #[allow(unsafe_code)]
    // SAFETY: posix_fallocate on a descriptor this File owns; it has no memory effects.
    let rc = unsafe { libc::posix_fallocate(stream.as_raw_fd(), 0, limit as libc::off_t) };
    require(rc == 0, "SCRATCH_CAPACITY", "")
}

#[cfg(not(target_os = "linux"))]
fn fallocate(_stream: &File, _limit: u64) -> Result<(), Error> {
    // Python has no os.posix_fallocate here; `anonymous` refuses first, so this is unreachable.
    Err(Error::raised("AttributeError"))
}

/// The Python exception names that are `OSError` or its subclasses.
pub fn is_oserror(name: &str) -> bool {
    matches!(
        name,
        "OSError"
            | "FileExistsError"
            | "FileNotFoundError"
            | "PermissionError"
            | "IsADirectoryError"
            | "NotADirectoryError"
            | "BlockingIOError"
            | "InterruptedError"
            | "ChildProcessError"
            | "BrokenPipeError"
            | "ConnectionAbortedError"
            | "ConnectionRefusedError"
            | "ConnectionResetError"
            | "ProcessLookupError"
            | "TimeoutError"
    )
}

/// `stage(home, plan)`: the pinned scratch directory stays open while `body` writes the stream.
pub fn stage<T>(
    home: &Path,
    plan: &Value,
    body: impl FnOnce(&mut Snapshot) -> Result<T, Error>,
) -> Result<T, Error> {
    let path = check_plan(home, plan)?;
    let opened = (|| -> Result<(OwnedFd, File), Error> {
        let fd = directory(&path, plan)?;
        let reserve = positive(&plan["reserve"]).unwrap_or(0);
        let limit = positive(&plan["limit"]).unwrap_or(0);
        space(fd.as_raw_fd(), reserve.saturating_add(limit))?;
        let stream = anonymous(fd.as_raw_fd())?;
        Ok((fd, stream))
    })();
    let (_directory, stream) = match opened {
        Ok(v) => v,
        Err(e) if e.exception.as_deref().is_some_and(is_oserror) => {
            return Err(Error::new("SCRATCH_UNAVAILABLE", ""));
        }
        Err(e) => return Err(e),
    };
    let mut snapshot = Snapshot::new(stream, plan, &path)?;
    snapshot.stream.seek(SeekFrom::Start(0)).map_err(os)?;
    body(&mut snapshot)
}
