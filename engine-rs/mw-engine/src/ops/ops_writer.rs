//! `engine/ops_writer.py`: the local writer fence shared by the controller and operator commands.
//! Helper-only: `core`, `ops` and `report_writer` call it. Storage-critical: the same staging
//! names, modes (0600 files, 0700 directories), fsync, atomic renames, links and flock as Python.

use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, Store, require, uid};
use serde_json::{Map, Value, json};
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{DirBuilderExt, FileExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

fn os(e: std::io::Error) -> Error {
    py::os_error(&e)
}

/// The characters `tempfile` draws its eight-character names from.
const NAME_CHARS: &[u8] = b"abcdefghijklmnopqrstuvwxyz0123456789_";

/// `tempfile.NamedTemporaryFile(dir=directory, prefix=prefix, delete=False)`: a new owner-only file
/// (`O_RDWR|O_CREAT|O_EXCL|O_NOFOLLOW|O_CLOEXEC`, mode 0600) named prefix + eight random characters,
/// retrying names that exist. Names come from OS randomness, as Python's `random.Random()` seed.
pub fn named_temporary(directory: &Path, prefix: &str) -> Result<(File, PathBuf), Error> {
    let mut random = File::open("/dev/urandom").map_err(os)?;
    for _ in 0..10000 {
        let mut bytes = [0u8; 8];
        random.read_exact(&mut bytes).map_err(os)?;
        let name: String = bytes
            .iter()
            .map(|b| NAME_CHARS[usize::from(*b) % NAME_CHARS.len()] as char)
            .collect();
        let path = directory.join(format!("{prefix}{name}"));
        match OpenOptions::new()
            .read(true)
            .write(true)
            .create_new(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC)
            .open(&path)
        {
            Ok(f) => return Ok((f, path)),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(os(e)),
        }
    }
    Err(Error::raised("FileExistsError"))
}

/// `write(path, data, exclusive=False)`: stage beside the target, fsync, then replace it, or link
/// it into place when the target must not exist yet (FileExistsError otherwise).
pub fn write(path: &Path, data: &[u8], exclusive: bool) -> Result<(), Error> {
    let directory = path.parent().unwrap_or_else(|| Path::new(""));
    let directory = if directory.as_os_str().is_empty() {
        Path::new(".")
    } else {
        directory
    };
    let (mut staged, name) = named_temporary(directory, "tmp")?;
    let mut moved = false;
    let result = (|| -> Result<(), Error> {
        staged.write_all(data).map_err(os)?;
        staged.flush().map_err(os)?;
        staged.sync_all().map_err(os)?;
        drop(staged);
        if exclusive {
            fs::hard_link(&name, path).map_err(os)?;
        } else {
            fs::rename(&name, path).map_err(os)?;
            moved = true;
        }
        Ok(())
    })();
    if !moved {
        let _ = fs::remove_file(&name);
    }
    result
}

fn current_uid() -> u32 {
    #[allow(unsafe_code)]
    // SAFETY: getuid has no preconditions and cannot fail.
    unsafe {
        libc::getuid()
    }
}

/// `path.read_text()`: UTF-8 with universal newlines.
fn read_text(path: &Path) -> Result<String, Error> {
    let bytes = fs::read(path).map_err(os)?;
    let text = String::from_utf8(bytes).map_err(|_| Error::raised("UnicodeDecodeError"))?;
    Ok(text.replace("\r\n", "\n").replace('\r', "\n"))
}

/// `private(path)`: a small owner-only regular file with one link, stripped.
pub fn private(path: &Path) -> Result<String, Error> {
    let st = fs::symlink_metadata(path).map_err(os)?;
    require(
        st.file_type().is_file()
            && st.uid() == current_uid()
            && st.nlink() == 1
            && st.mode() & 0o077 == 0
            && st.len() <= 65536,
        "UNSAFE_CREDENTIAL",
        "",
    )?;
    Ok(py::strip(&read_text(path)?).to_string())
}

/// `exclusive(owner)`: take the fence exclusively without waiting.
pub fn exclusive(owner: &File) -> Result<(), Error> {
    #[allow(unsafe_code)]
    // SAFETY: flock on a descriptor this File owns; it has no memory effects.
    let rc = unsafe { libc::flock(owner.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) };
    if rc != 0 {
        let e = std::io::Error::last_os_error();
        if e.raw_os_error() == Some(libc::EWOULDBLOCK) {
            return Err(Error::new(
                "WRITER_BUSY",
                "Wait for the active controller to drain and verify its state.",
            ));
        }
        return Err(os(e));
    }
    Ok(())
}

fn flock_shared(owner: &File) -> Result<(), Error> {
    #[allow(unsafe_code)]
    // SAFETY: flock on a descriptor this File owns; it has no memory effects.
    let rc = unsafe { libc::flock(owner.as_raw_fd(), libc::LOCK_SH) };
    if rc != 0 {
        return Err(os(std::io::Error::last_os_error()));
    }
    Ok(())
}

/// `current(owner)`: the first 256 bytes of the fence, only while `path` still names its inode.
/// `path` is Python's `owner.name`.
pub fn current(owner: &File, path: &Path) -> Result<Vec<u8>, Error> {
    let st = fs::symlink_metadata(path).map_err(os)?;
    let open = owner.metadata().map_err(os)?;
    require(
        st.file_type().is_file()
            && st.nlink() == 1
            && st.dev() == open.dev()
            && st.ino() == open.ino(),
        "WRITER_FENCED",
        "",
    )?;
    let mut buf = vec![0u8; 256];
    let mut n = 0;
    // os.pread returns what one read gives; a regular file gives it all at once.
    loop {
        match owner.read_at(&mut buf[n..], n as u64) {
            Ok(0) => break,
            Ok(k) => {
                n += k;
                break;
            }
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(os(e)),
        }
    }
    buf.truncate(n);
    Ok(buf)
}

pub fn suffix(archive: &str) -> Vec<u8> {
    let mut out = b":transfer:".to_vec();
    out.extend_from_slice(archive.as_bytes());
    out
}

/// An interrupted offboard or transfer allows only the same checked ciphertext.
pub fn verify_transfer(
    owner: &File,
    path: &Path,
    meta: &Value,
    archive: &str,
) -> Result<Vec<u8>, Error> {
    let prior = match py::at(meta, "fence")? {
        Value::String(s) => s.as_bytes().to_vec(),
        _ => return Err(Error::raised("AttributeError")),
    };
    require(prior.len() == 64, "INVALID_BACKUP", "")?;
    let retirement = py::truthy(py::get_default(meta, "retirement", &Value::Null)?);
    let mut expected = if retirement {
        b"retired:".to_vec()
    } else {
        Vec::new()
    };
    expected.extend_from_slice(&prior);
    let mut permitted = vec![expected.clone(), [expected, suffix(archive)].concat()];
    if retirement {
        permitted.push([prior, suffix(archive)].concat());
    }
    let observed = current(owner, path)?;
    require(permitted.contains(&observed), "STALE_BACKUP", "")?;
    Ok(observed)
}

fn fsync_fd(file: &File) -> Result<(), Error> {
    file.sync_all().map_err(os)
}

/// Publish a complete successor while keeping readers of the old inode fenced. `path` is the
/// fence's name (`owner.name`); `body` runs once the successor is in place (Python's `yield`).
pub fn transfer<T>(
    owner: &File,
    path: &Path,
    observed: &[u8],
    target: &str,
    archive: &str,
    commit_retirement: Option<&mut dyn FnMut() -> Result<(), Error>>,
    body: impl FnOnce() -> Result<T, Error>,
) -> Result<T, Error> {
    let directory = path.parent().unwrap_or_else(|| Path::new("."));
    let (mut staged, name) = named_temporary(directory, ".transfer-")?;
    let mut published = false;
    let result = (|| -> Result<T, Error> {
        exclusive(&staged)?;
        staged.write_all(target.as_bytes()).map_err(os)?;
        staged.flush().map_err(os)?;
        fsync_fd(&staged)?;
        require(current(owner, path)? == observed, "WRITER_FENCED", "")?;
        // A reader may already have opened the old inode and be queued on its lock.
        // Replacing the path alone would let that reader acquire obsolete authority.
        let marker = suffix(archive);
        let mut pending = observed.to_vec();
        if !observed.ends_with(&marker) {
            pending.extend_from_slice(&marker);
            let size = owner.write_at(&marker, observed.len() as u64).map_err(os)?;
            if size != marker.len() {
                // The prior bytes have never been overwritten. Undo only our short append.
                let partial = [observed, &marker[..size]].concat();
                require(current(owner, path)? == partial, "TRANSFER_INCOMPLETE", "")?;
                owner.set_len(observed.len() as u64).map_err(os)?;
                fsync_fd(owner)?;
                return Err(Error::new("TRANSFER_INCOMPLETE", ""));
            }
        }
        fsync_fd(owner)?;
        if let Some(commit) = commit_retirement {
            commit()?;
        }
        require(
            current(owner, path)? == pending && current(&staged, &name)? == target.as_bytes(),
            "WRITER_FENCED",
            "",
        )?;
        fs::rename(&name, path).map_err(os)?;
        published = true;
        let dir = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_DIRECTORY)
            .open(directory)
            .map_err(os)?;
        fsync_fd(&dir)?;
        drop(dir);
        body()
    })();
    if !published {
        let _ = fs::remove_file(&name);
    }
    drop(staged);
    result
}

/// `str(Path(s))` on POSIX: repeated and trailing slashes and `.` parts dropped, `//` kept.
pub fn pathlib_str(s: &str) -> String {
    let root = if s.starts_with("//") && !s.starts_with("///") {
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
    let joined = format!("{root}{}", parts.join("/"));
    if joined.is_empty() {
        ".".into()
    } else {
        joined
    }
}

/// `secrets.token_hex(32)`: Python reads the OS random source directly here, not `core.uid`, so
/// a fence token is never reproducible (MW_SHADOW_SEED does not apply).
fn token_hex32() -> Result<String, Error> {
    let mut bytes = [0u8; 32];
    File::open("/dev/urandom")
        .and_then(|mut f| f.read_exact(&mut bytes))
        .map_err(os)?;
    Ok(bytes.iter().map(|b| format!("{b:02x}")).collect())
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// Guard the lifetime of even unlocked effects, sharing only a tiny lock file across hosts.
pub fn fence(c: &mut Store) -> Result<(), Error> {
    if c.writer_lock().is_some() {
        return Ok(());
    }
    // A durable retirement remains effective across a crash between the SQLite
    // commit and replacing the shared writer fence.
    require(c.all("retirement")?.is_empty(), "WRITER_FENCED", "")?;
    let meta = c.home.join("writer.json");
    if fs::metadata(&meta).is_err() {
        require(
            !c.get("writer", "primary")?.is_some_and(|v| py::truthy(&v)),
            "WRITER_AUTHORITY_OFFLINE",
            "",
        )?;
        let parent = c.home.parent().unwrap_or_else(|| Path::new("/"));
        let root = parent.join(".mw-fences");
        match fs::DirBuilder::new().mode(0o700).create(&root) {
            Ok(()) => {}
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists && root.is_dir() => {}
            Err(e) => return Err(os(e)),
        }
        let st = fs::metadata(&root).map_err(os)?;
        let linked = fs::symlink_metadata(&root).is_ok_and(|m| m.file_type().is_symlink());
        let st2 = fs::metadata(&root).map_err(os)?;
        require(
            st.uid() == current_uid() && !linked && st2.mode() & 0o077 == 0,
            "UNSAFE_AUTHORITY",
            "",
        )?;
        let auth = PathBuf::from(pathlib_str(&root.join(uid()).to_string_lossy()));
        let token = token_hex32()?;
        write(&auth, hash(&json!(token))?.as_bytes(), true)?;
        let record = json!({"path": auth.to_string_lossy(), "token": token});
        let text = canonical(&record).map_err(|_| Error::raised("ValueError"))?;
        match write(&meta, text.as_bytes(), true) {
            Ok(()) => {}
            Err(e) if e.exception.as_deref() == Some("FileExistsError") => {
                fs::remove_file(&auth).map_err(os)?;
            }
            Err(e) => return Err(e),
        }
    }
    let record: Value = loads(&private(&meta)?)?;
    let p = match py::at(&record, "path")? {
        Value::String(s) => pathlib_str(s),
        _ => return Err(Error::raised("TypeError")),
    };
    let path = Path::new(&p);
    require(
        !p.contains('\0') && fs::metadata(path).is_ok(),
        "WRITER_AUTHORITY_OFFLINE",
        "",
    )?;
    let lock = File::open(path).map_err(os)?;
    if lock.metadata().map_err(os)?.is_dir() {
        return Err(Error::raised("IsADirectoryError"));
    }
    c.hold_writer_lock(lock, path.to_path_buf());
    let lock = c.writer_lock().expect("held above");
    flock_shared(lock)?;
    let mut held = Vec::new();
    (&mut &*lock).read_to_end(&mut held).map_err(os)?;
    let held = String::from_utf8(held).map_err(|_| Error::raised("UnicodeDecodeError"))?;
    let want = hash(py::at(&record, "token")?)?;
    require(held == want, "WRITER_FENCED", "")?;
    if !c.get("writer", "primary")?.is_some_and(|v| py::truthy(&v)) {
        let mut data = Map::new();
        data.insert("authority".into(), json!(hash(&json!(p))?));
        c.put("writer", "primary", &data, None)?;
    }
    Ok(())
}

/// `json.loads` of the writer metadata. Anything outside what serde reads exactly (such as an
/// integer beyond 64 bits in an unexpected field) stays with Python.
fn loads(text: &str) -> Result<Value, Error> {
    let v: Value = serde_json::from_str(text).map_err(|_| Error::raised("JSONDecodeError"))?;
    Ok(v)
}
