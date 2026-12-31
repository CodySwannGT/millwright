//! `engine/backup_snapshot.py`: freeze a controller export without holding its scheduler behind
//! bulk file I/O. Helper-only: `ops.backup` and `ops.restore` call it. Storage-critical: the same
//! anonymous part files, transfer accounting, generation inventory and draft expansion as Python.

use crate::py;
use mw_store::{Error, Store, require};
use serde_json::Value;
use std::collections::BTreeMap;
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Seek, SeekFrom, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};

fn os(e: std::io::Error) -> Error {
    py::os_error(&e)
}

/// The stream a backup's tar is written into before encryption: `FrozenTar` or a staged
/// `backup_storage.Snapshot` (Python passes either as the tar file object).
pub trait Frozen {
    fn tell(&self) -> u64;
    fn write(&mut self, data: &[u8]) -> Result<usize, Error>;
    fn drain(&mut self, target: &mut dyn Write) -> Result<(), Error>;
}

/// `stream.read(n)` on a buffered binary file: up to `n` bytes, fewer only at the end.
fn read_up_to(stream: &mut File, n: usize) -> Result<Vec<u8>, Error> {
    let mut buf = vec![0u8; n];
    let mut got = 0;
    while got < n {
        match stream.read(&mut buf[got..]) {
            Ok(0) => break,
            Ok(k) => got += k,
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(os(e)),
        }
    }
    buf.truncate(got);
    Ok(buf)
}

/// Count the actual transfer, including short reads and writes. `target` is a buffered Python
/// file object, whose `write` returns the whole length or raises.
pub fn drain_file(stream: &mut File, target: &mut dyn Write) -> Result<u64, Error> {
    let mut count = 0u64;
    stream.seek(SeekFrom::Start(0)).map_err(os)?;
    loop {
        let data = read_up_to(stream, 256 << 10)?;
        if data.is_empty() {
            break;
        }
        target.write_all(&data).map_err(os)?;
        count += data.len() as u64;
    }
    Ok(count)
}

/// `tempfile.TemporaryFile(dir=home)`: an unnamed owner-only file. Python uses `O_TMPFILE` where
/// Linux supports it, otherwise a `tmpXXXXXXXX` file that is unlinked at once.
pub fn temporary_file(home: &Path) -> Result<File, Error> {
    #[cfg(target_os = "linux")]
    {
        match OpenOptions::new()
            .read(true)
            .write(true)
            .mode(0o600)
            .custom_flags(libc::O_TMPFILE | libc::O_EXCL | libc::O_CLOEXEC)
            .open(home)
        {
            Ok(f) => return Ok(f),
            // Any OSError falls back to a named file, as tempfile does.
            Err(_) => {}
        }
    }
    let (file, name) = super::ops_writer::named_temporary(home, "tmp")?;
    fs::remove_file(&name).map_err(os)?;
    Ok(file)
}

/// Freeze before encryption. Release consumed space as output files grow.
#[derive(Debug)]
pub struct FrozenTar {
    pub home: PathBuf,
    pub parts: Vec<File>,
    pub size: u64,
    /// Python's class attributes, which an instance may override.
    pub part_size: u64,
    pub max_parts: usize,
    /// How many leading parts `drain` closed (Python keeps closed files in its list).
    closed: usize,
}

impl FrozenTar {
    pub const PART_SIZE: u64 = 256 << 20;
    pub const MAX_PARTS: usize = 16;

    pub fn new(home: &Path) -> Self {
        FrozenTar {
            home: home.to_path_buf(),
            parts: Vec::new(),
            size: 0,
            part_size: Self::PART_SIZE,
            max_parts: Self::MAX_PARTS,
            closed: 0,
        }
    }
}

impl Frozen for FrozenTar {
    fn tell(&self) -> u64 {
        self.size
    }

    fn write(&mut self, data: &[u8]) -> Result<usize, Error> {
        // Bound descriptor use. Only the final part can grow past part_size.
        let mut pending = data;
        while !pending.is_empty() {
            let offset = self.size % self.part_size;
            if offset == 0 && self.parts.len() < self.max_parts {
                self.parts.push(temporary_file(&self.home)?);
            }
            if self.parts.len() <= self.closed {
                // A write to a part `drain` closed: "write to closed file".
                return Err(Error::raised("ValueError"));
            }
            let chunk = if self.parts.len() == self.max_parts {
                pending
            } else {
                let room = (self.part_size - offset) as usize;
                &pending[..pending.len().min(room)]
            };
            let part = self.parts.last_mut().expect("a part exists");
            part.write_all(chunk).map_err(os)?;
            let written = chunk.len();
            self.size += written as u64;
            pending = &pending[written..];
        }
        Ok(data.len())
    }

    fn drain(&mut self, target: &mut dyn Write) -> Result<(), Error> {
        let mut sent = 0u64;
        for (i, part) in self.parts.iter_mut().enumerate() {
            if i < self.closed {
                // drain_file on a closed part: "seek of closed file".
                return Err(Error::raised("ValueError"));
            }
            sent += drain_file(part, target)?;
            self.closed = i + 1;
        }
        require(sent == self.size, "INCOMPLETE_SNAPSHOT", "")
    }
}

/// One file generation: (st_dev, st_ino, st_mode, st_size, st_mtime_ns, st_ctime_ns).
pub type Generation = (u64, u64, u32, u64, i128, i128);

/// Compare file generations across snapshot capture, including membership changes. Python
/// returns a dict; callers only compare two inventories for equality.
pub fn inventory(home: &Path, roots: &[&str]) -> Result<BTreeMap<PathBuf, Generation>, Error> {
    fn visit(path: &Path, entries: &mut BTreeMap<PathBuf, Generation>) -> Result<(), Error> {
        let info = fs::symlink_metadata(path).map_err(os)?;
        entries.insert(
            path.to_path_buf(),
            (
                info.dev(),
                info.ino(),
                info.mode(),
                info.size(),
                i128::from(info.mtime()) * 1_000_000_000 + i128::from(info.mtime_nsec()),
                i128::from(info.ctime()) * 1_000_000_000 + i128::from(info.ctime_nsec()),
            ),
        );
        if info.file_type().is_dir() {
            for child in fs::read_dir(path).map_err(os)? {
                visit(&child.map_err(os)?.path(), entries)?;
            }
        }
        Ok(())
    }
    let mut entries = BTreeMap::new();
    for name in roots {
        // `home / name` as pathlib spells it: `.` parts and repeated slashes dropped.
        let path = PathBuf::from(super::ops_writer::pathlib_str(
            &home.join(name).to_string_lossy(),
        ));
        if fs::metadata(&path).is_ok() {
            visit(&path, &mut entries)?;
        }
    }
    Ok(entries)
}

/// `Path.mkdir(mode, parents=True, exist_ok=True)`: missing parents get the default mode.
pub fn mkdir_parents(path: &Path, mode: u32) -> Result<(), Error> {
    match fs::DirBuilder::new().mode(mode).create(path) {
        Ok(()) => Ok(()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            let parent = super::backup_storage::parent_of(path);
            if parent == path {
                return Err(os(e));
            }
            mkdir_parents(&parent, 0o777)?;
            match fs::DirBuilder::new().mode(mode).create(path) {
                Ok(()) => Ok(()),
                Err(e) if path.is_dir() => {
                    let _ = e;
                    Ok(())
                }
                Err(e) => Err(os(e)),
            }
        }
        Err(e) if path.is_dir() => {
            let _ = e;
            Ok(())
        }
        Err(e) => Err(os(e)),
    }
}

/// Materialize independent workspace copies. Never extract links or accept a path outside the
/// drafts.
pub fn expand(directory: &Path, meta: &Value) -> Result<(), Error> {
    let schema = py::at(meta, "schema")?;
    // `type(meta["schema"]) is int`
    require(
        matches!(schema, Value::Number(n) if n.is_i64() || n.is_u64()),
        "INCOMPATIBLE",
        "",
    )?;
    if py::eq(schema, &serde_json::json!(1)) {
        require(
            !py::within(meta, &serde_json::json!("copies"))?,
            "INVALID_BACKUP",
            "",
        )?;
        return Ok(());
    }
    let known = [2, 3, 4, 5, 6]
        .iter()
        .any(|n| py::eq(schema, &serde_json::json!(n)));
    let copies = match py::get_opt(meta, "copies")? {
        Some(Value::Object(m)) if known => m.clone(),
        _ => return Err(Error::new("INCOMPATIBLE", "")),
    };
    let workspace = |name: &Value| -> Result<PathBuf, Error> {
        let Value::String(name) = name else {
            return Err(Error::raised("TypeError"));
        };
        let normalized = super::ops_writer::pathlib_str(name);
        let parts: Vec<&str> = if normalized.starts_with('/') {
            let root = if normalized.starts_with("//") {
                "//"
            } else {
                "/"
            };
            std::iter::once(root)
                .chain(normalized.split('/').filter(|p| !p.is_empty()))
                .collect()
        } else if normalized == "." {
            Vec::new()
        } else {
            normalized.split('/').collect()
        };
        let ok = parts.len() >= 4
            && parts[0] == "workspaces"
            && py::within(py::at(meta, "workspaces")?, &serde_json::json!(parts[1]))?
            && !parts.contains(&"..")
            && !parts.contains(&".git")
            && normalized == *name;
        require(ok, "INVALID_BACKUP", "")?;
        Ok(directory.join(&normalized))
    };
    for (dest, source) in &copies {
        let src = workspace(source)?;
        let dst = workspace(&Value::String(dest.clone()))?;
        let ok = !source.as_str().is_some_and(|s| copies.contains_key(s))
            && fs::metadata(&src).is_ok_and(|m| m.is_file())
            && fs::metadata(&dst).is_err();
        require(ok, "INVALID_BACKUP", "")?;
        mkdir_parents(&super::backup_storage::parent_of(&dst), 0o700)?;
        let mut data = File::open(&src).map_err(os)?;
        let mut out = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o666)
            .open(&dst)
            .map_err(os)?;
        std::io::copy(&mut data, &mut out).map_err(os)?;
        drop((data, out));
        let executable = fs::metadata(&src).map_err(os)?.mode() & 0o100 != 0;
        let mode = if executable { 0o700 } else { 0o600 };
        fs::set_permissions(&dst, fs::Permissions::from_mode(mode)).map_err(os)?;
    }
    Ok(())
}

// Calls into `knowledge`.

fn knowledge_git(root: &Path, args: &[&str], binary: bool) -> Result<Vec<u8>, Error> {
    if binary {
        super::knowledge::run_git(root, args)
    } else {
        Ok(super::knowledge::git(root, args)?.into_bytes())
    }
}

fn knowledge_page_text(kind: &str, row: &Value) -> Result<String, Error> {
    super::knowledge::page_text(kind, row)
}

fn knowledge_curate(c: &Store, kind: &str, row: &Value, root: &Path) -> Result<(), Error> {
    super::knowledge::curate(c, kind, row, Some(root)).map(|_| ())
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

fn keys(v: &Value) -> Result<Vec<String>, Error> {
    match v {
        Value::Object(m) => {
            let mut k: Vec<String> = m.keys().cloned().collect();
            k.sort();
            Ok(k)
        }
        _ => Err(Error::raised("AttributeError")),
    }
}

/// `pathlib` glob `directory/*/*.git`: every `*.git` entry one directory level down.
fn mirror_roots(repos: &Path) -> Vec<PathBuf> {
    let mut found = Vec::new();
    let Ok(projects) = fs::read_dir(repos) else {
        return found;
    };
    for project in projects.flatten() {
        if !project.path().is_dir() {
            continue;
        }
        let Ok(entries) = fs::read_dir(project.path()) else {
            continue;
        };
        for entry in entries.flatten() {
            if entry.file_name().as_encoded_bytes().ends_with(b".git") {
                found.push(entry.path());
            }
        }
    }
    found
}

/// Rebind only generated references and exact, unedited project pages in the staged backup.
pub fn relocate_projects(
    c: &Store,
    directory: &Path,
    old_home: &str,
    projects: &[Value],
) -> Result<Vec<String>, Error> {
    let old = PathBuf::from(super::ops_writer::pathlib_str(old_home));
    let intel = directory.join("intelligence");
    // A files-only snapshot loses an empty refs directory after Git packs all refs.
    // Restore that required directory without inventing heads or touching object data.
    let mut roots = vec![intel.join(".git")];
    roots.extend(mirror_roots(&directory.join("repos")));
    for root in roots {
        let file = |n: &str| fs::metadata(root.join(n)).is_ok_and(|m| m.is_file());
        if file("HEAD") && file("packed-refs") && root.join("objects").is_dir() {
            let refs = root.join("refs");
            match fs::DirBuilder::new().mode(0o700).create(&refs) {
                Ok(()) => {}
                // `exist_ok=True` forgives any error once the directory is there.
                Err(_) if refs.is_dir() => {}
                Err(e) => return Err(os(e)),
            }
        }
    }
    let mut conflicts = Vec::new();
    for before in projects {
        let key = safe(py::at(before, "id")?)?;
        let after = c.need("project", &key)?;
        if py::eq(before, &after) {
            continue;
        }
        let empty = serde_json::json!({});
        let dependencies = py::get_default(before, "dependencies", &empty)?;
        let sources = match dependencies {
            Value::Object(_) => py::get_default(dependencies, "sources", &Value::Null)?.clone(),
            _ => Value::Null,
        };
        let relocatable = old != c.home
            && matches!(&sources, Value::Object(m) if !m.is_empty())
            && keys(&sources)? == keys(py::at(before, "repos")?)?
            && keys(py::at(before, "repos")?)? == keys(py::at(before, "mirrors")?)?;
        if relocatable {
            for name in sources
                .as_object()
                .map(|m| m.keys().cloned().collect::<Vec<_>>())
                .unwrap_or_default()
            {
                let reference = old
                    .join("projects")
                    .join(&key)
                    .join(safe(&Value::String(name.clone()))?);
                let rel = Path::new("repos").join(&key).join(format!("{name}.git"));
                let repos = py::at(py::at(before, "repos")?, &name)?;
                let mirrors = py::at(py::at(before, "mirrors")?, &name)?;
                if !py::eq(repos, &serde_json::json!(reference.to_string_lossy()))
                    || !py::eq(
                        mirrors,
                        &serde_json::json!(old.join(&rel).to_string_lossy()),
                    )
                {
                    continue; // Ordinary externally maintained adoption.
                }
                let mirror = directory.join(&rel);
                let origins = knowledge_git(
                    &mirror,
                    &[
                        "config",
                        "--local",
                        "--null",
                        "--get-all",
                        "remote.origin.url",
                    ],
                    true,
                )?;
                let mut expected = reference.as_os_str().as_encoded_bytes().to_vec();
                expected.push(0);
                require(origins == expected, "REFERENCE_ORIGIN_CHANGED", "")?;
                let relocated = c
                    .home
                    .join(reference.strip_prefix(&old).unwrap_or(&reference));
                let target = py::at(py::at(&after, "repos")?, &name)?;
                require(
                    py::eq(target, &serde_json::json!(relocated.to_string_lossy())),
                    "REFERENCE_PATH_CHANGED",
                    "",
                )?;
                let Value::String(target) = target else {
                    return Err(Error::raised("TypeError"));
                };
                knowledge_git(
                    &mirror,
                    &["config", "--local", "remote.origin.url", target],
                    false,
                )?;
            }
        }
        let rel = format!("{key}/project/{key}.md");
        let page = intel.join(&rel);
        let expected = knowledge_page_text("project", before)?.into_bytes();
        let unchanged = intel.join(".git").is_dir()
            && fs::metadata(&page).is_ok_and(|m| m.is_file())
            && fs::read(&page).map_err(os)? == expected
            && knowledge_git(&intel, &["status", "--porcelain", "--", &rel], false)?.is_empty()
            && knowledge_git(&intel, &["show", &format!("HEAD:{rel}")], true)? == expected
            && knowledge_git(&intel, &["show", &format!(":{rel}")], true)? == expected;
        if !unchanged {
            conflicts.push(key);
            continue;
        }
        knowledge_curate(c, "project", &after, &intel)?;
    }
    Ok(conflicts)
}
