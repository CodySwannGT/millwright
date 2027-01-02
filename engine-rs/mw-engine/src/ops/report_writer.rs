//! Port of `engine/report_writer.py`: opt-in incident receipts beside the controller fence, outside
//! restorable snapshots. One append-only, hash-chained journal per repository, owned by this
//! factory's writer authority.
//!
//! `os.fsync` is `libc::fsync` here, as in Python (`File::sync_all` would use F_FULLFSYNC on macOS).

use crate::py::{self, json as pyjson, value};
use mw_store::{Error, FALLBACK, Store, require};
use serde_json::{Map, Value, json};
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::os::unix::io::AsRawFd;
use std::path::{Path, PathBuf};

fn digest(v: &Value) -> Result<String, Error> {
    mw_core::digest(v).map_err(|_| Error::raised("ValueError"))
}

fn uid() -> u32 {
    // SAFETY: getuid has no preconditions and cannot fail.
    #[allow(unsafe_code)]
    unsafe {
        libc::getuid()
    }
}

/// `os.fsync(fd)`.
fn fsync(file: &File) -> Result<(), Error> {
    // SAFETY: the descriptor is open for the lifetime of `file`.
    #[allow(unsafe_code)]
    let rc = unsafe { libc::fsync(file.as_raw_fd()) };
    if rc == 0 {
        Ok(())
    } else {
        Err(value::os_error(&std::io::Error::last_os_error()))
    }
}

fn is_os_error(e: &Error) -> bool {
    e.code != FALLBACK
        && e.exception.as_deref().is_some_and(|n| {
            matches!(
                n,
                "OSError"
                    | "FileNotFoundError"
                    | "PermissionError"
                    | "FileExistsError"
                    | "NotADirectoryError"
                    | "IsADirectoryError"
                    | "BlockingIOError"
                    | "InterruptedError"
                    | "TimeoutError"
            )
        })
}

fn offline() -> Error {
    Error::new("report_writer_offline", "")
}

/// `location(c, app)`: the journal path beside the stable authority, and its owner digest.
pub fn location(c: &Store, app: &Value) -> Result<(PathBuf, String), Error> {
    // Use the stable authority, not the replaceable home or its generation token.
    let authority = c
        .writer_lock_name()
        .ok_or_else(|| Error::raised("AttributeError"))?
        .to_path_buf();
    let root = authority.parent().unwrap_or(Path::new("")).to_path_buf();
    let st = fs::symlink_metadata(&root).map_err(|e| value::os_error(&e))?;
    let resolved = fs::canonicalize(&root).is_ok_and(|r| r == root);
    require(
        root.file_name().is_some_and(|n| n == ".mw-fences")
            && resolved
            && st.file_type().is_dir()
            && st.uid() == uid()
            && st.mode() & 0o077 == 0,
        "UNSAFE_AUTHORITY",
        "",
    )?;
    let account = value::getitem(app, "github")?;
    let name = authority
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_default();
    let owner = digest(&json!([
        c.instance,
        name,
        value::getitem(app, "id")?,
        value::getitem(app, "project")?,
        value::getitem(app, "repository_id")?,
        value::getitem(account, "app_id")?,
        value::getitem(account, "installation_id")?
    ]))?;
    let repository = py::str(value::getitem(app, "repository_id")?);
    Ok((root.join(format!("reports-{repository}")), owner))
}

/// An open journal: the reports by key, and `append` for new entries.
pub struct Journal {
    file: File,
    last: String,
    owner: String,
    repository: String,
    /// Every report by key, the latest entry for each, in Python's dict order.
    pub state: Map<String, Value>,
}

impl Journal {
    /// `append(entry)`: chain, write and sync one entry, then record the new tip.
    pub fn append(&mut self, c: &Store, entry: &Value) -> Result<(), Error> {
        self.last = digest(&json!([self.last, entry]))?;
        let row = mw_core::canonical(&json!([entry, self.last]))
            .map_err(|_| Error::raised("ValueError"))?
            + "\n";
        let n = self
            .file
            .write(row.as_bytes())
            .map_err(|e| value::os_error(&e))?;
        require(n == row.len(), "report_history", "")?;
        fsync(&self.file)?;
        c.put(
            "report_writer",
            &self.repository,
            json!({"owner": self.owner, "tip": self.last})
                .as_object()
                .expect("dict"),
            None,
        )?;
        Ok(())
    }
}

/// Python's `entry, pin = value`.
fn unpack(v: Value) -> Option<(Value, Value)> {
    match v {
        Value::Array(mut a) if a.len() == 2 => {
            let pin = a.pop()?;
            Some((a.pop()?, pin))
        }
        Value::Object(m) if m.len() == 2 => {
            let mut keys = m.keys().map(|k| json!(k));
            Some((keys.next()?, keys.next()?))
        }
        Value::String(s) if s.chars().count() == 2 => {
            let mut chars = s.chars().map(|ch| json!(ch.to_string()));
            Some((chars.next()?, chars.next()?))
        }
        _ => None,
    }
}

/// `journal(c, app)`: keep the shared append-only receipts outside snapshots. A torn entry stops
/// writes. `body` runs with the journal locked, as the `with` block does.
pub fn journal<R>(
    c: &mut Store,
    app: &Value,
    body: impl FnOnce(&mut Store, &mut Journal) -> Result<R, Error>,
) -> Result<R, Error> {
    let (path, owner) = location(c, app)?;
    let repository = py::str(value::getitem(app, "repository_id")?);
    let record = c.get("report_writer", &repository)?;
    let anchor = match &record {
        Some(r) if py::truthy(r) => py::str(value::getitem(r, "tip")?),
        _ => owner.clone(),
    };
    let result = (|| -> Result<R, Error> {
        let st = fs::symlink_metadata(&path).map_err(|e| value::os_error(&e))?;
        require(st.file_type().is_file(), "report_writer_offline", "")?;
        let mut file = OpenOptions::new()
            .read(true)
            .append(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(&path)
            .map_err(|e| value::os_error(&e))?;
        let st = file.metadata().map_err(|e| value::os_error(&e))?;
        let now_st = fs::symlink_metadata(&path).map_err(|e| value::os_error(&e))?;
        require(
            st.uid() == uid()
                && st.nlink() == 1
                && st.mode() & 0o077 == 0
                && st.dev() == now_st.dev()
                && st.ino() == now_st.ino(),
            "UNSAFE_AUTHORITY",
            "",
        )?;
        file.try_lock().map_err(|e| match e {
            fs::TryLockError::WouldBlock => Error::raised("BlockingIOError"),
            fs::TryLockError::Error(e) => value::os_error(&e),
        })?;
        let mut data = Vec::new();
        file.read_to_end(&mut data)
            .map_err(|e| value::os_error(&e))?;
        let mut lines = data.split_inclusive(|b| *b == b'\n');
        let first = lines.next().unwrap_or_default();
        require(
            first == format!("{owner}\n").as_bytes(),
            "report_writer_conflict",
            "",
        )?;
        let mut state = Map::new();
        let mut last = owner.clone();
        let mut seen = anchor == owner;
        for line in lines {
            let history = || Error::new("report_history", "");
            let parsed = match pyjson::loads(line) {
                Ok(v) => v,
                Err(pyjson::Loads::Unrepresentable) => {
                    return Err(Error::new(
                        FALLBACK,
                        "journal line outside Rust's exact range",
                    ));
                }
                Err(pyjson::Loads::Invalid(_)) => return Err(history()),
            };
            let (entry, pin) = unpack(parsed).ok_or_else(history)?;
            // Python's `digest` raises ValueError here (a non-finite number), caught as history.
            let chained = digest(&json!([last, entry])).map_err(|_| history())?;
            require(
                line.ends_with(b"\n") && pin == chained,
                "report_history",
                "",
            )?;
            // A withheld report can finish after a newer key for the same title.
            let key = match entry.get("key") {
                Some(Value::String(k)) => k.clone(),
                Some(Value::Array(_) | Value::Object(_)) | None => return Err(history()),
                Some(_) => return Err(Error::new(FALLBACK, "non-text report key")),
            };
            if !entry.is_object() {
                return Err(history());
            }
            state.shift_remove(&key);
            state.insert(key, entry);
            last = chained;
            seen |= last == anchor;
        }
        // An older snapshot may point into the log. A log rolled back behind the snapshot cannot
        // safely stand in for the newer history.
        require(seen, "report_history", "")?;
        let mut j = Journal {
            file,
            last,
            owner: owner.clone(),
            repository: repository.clone(),
            state,
        };
        body(c, &mut j)
    })();
    result.map_err(|e| if is_os_error(&e) { offline() } else { e })
}

/// `registration(c, app)`: whether the journal must be created, for the setup plan.
pub fn registration(c: &mut Store, app: &Value) -> Result<Value, Error> {
    let (path, owner) = location(c, app)?;
    let known = c.get(
        "report_writer",
        &py::str(value::getitem(app, "repository_id")?),
    )?;
    let known = known.filter(py::truthy);
    if let Some(k) = &known {
        require(
            py::eq(value::getitem(k, "owner")?, &json!(owner)),
            "report_writer_conflict",
            "",
        )?;
    }
    let create = fs::symlink_metadata(&path).is_err();
    if create {
        require(known.is_none(), "report_writer_offline", "")?;
    } else {
        journal(c, app, |_, _| Ok(()))?;
    }
    Ok(json!({"owner": owner, "create": create}))
}

/// `register(c, app, plan)`: create the journal if planned and record its owner and tip.
pub fn register(c: &mut Store, app: &Value, plan: &Value) -> Result<(), Error> {
    let (path, owner) = location(c, app)?;
    let current = registration(c, app)?;
    require(py::eq(plan, &current), "github_plan_changed", "")?;
    if py::truthy(value::getitem(plan, "create")?) {
        mw_store::write_private(&path, format!("{owner}\n").as_bytes(), true)
            .map_err(|_| offline())?;
    }
    journal(c, app, |c, _| {
        // Also cover a retry after the file was linked but before the directory was synced.
        let dir =
            File::open(path.parent().unwrap_or(Path::new(""))).map_err(|e| value::os_error(&e))?;
        fsync(&dir)?;
        drop(dir);
        let repository = py::str(value::getitem(app, "repository_id")?);
        if !c
            .get("report_writer", &repository)?
            .is_some_and(|r| py::truthy(&r))
        {
            c.put(
                "report_writer",
                &repository,
                json!({"owner": owner, "tip": owner})
                    .as_object()
                    .expect("dict"),
                None,
            )?;
        }
        Ok(())
    })
}
