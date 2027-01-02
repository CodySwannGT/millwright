//! `engine/faults.py`: one broken ticket or project must not keep the others waiting.
//!
//! The service goes through all projects in one pass. An error that nobody expected, in one of
//! them, would end that pass, and each later one at the same place. So the piece that failed is
//! undone, its place is written down, and the rest goes on.
//!
//! Two differences from Python, both about information Rust does not have:
//! - `note` keeps where the error was made as the Rust file and line (`work.rs:812`), the place
//!   `Error::new` or `Error::raised` was called from. Python keeps the last engine frame of the
//!   traceback (`work.py:1904`). Both name the engine source; neither holds private content.
//! - A Rust error for a failed system call keeps its errno only in a Python-style message
//!   (`[Errno 28] ...`). Where it has none, a full or read-only disk under the home counts as
//!   the trouble of everybody, as `ENOSPC` and `EROFS` do in Python.
//!
//! `FALLBACK` is never caught: the whole request goes back to Python.

use super::work;
use crate::py::{self, truthy};
use mw_store::{Error, FALLBACK, Store, now};
use serde_json::{Map, Value, json};
use std::ffi::CString;
use std::os::unix::ffi::OsStrExt;
use std::path::Path;

/// errno values that concern the whole machine, not one piece of work.
const WHOLE: [i32; 7] = [
    libc::ENOSPC,
    libc::EDQUOT,
    libc::EROFS,
    libc::EIO,
    libc::EMFILE,
    libc::ENFILE,
    libc::ENOMEM,
];
/// Seconds after which the same fault is written down again.
pub const AGAIN: i64 = 3600;
/// As long as health reports it.
pub const FRESH: i64 = 2 * AGAIN;
/// A slow disk or a busy moment passes. After the last try a ticket waits for a person.
pub const PAUSES: [i64; 3] = [60, 300, 1800];
const FOLDERS: [&str; 3] = ["repos", "workspaces", "artifacts"];
/// Python's `sqlite3.Error` and its subclasses, and `MemoryError`.
const STORE: [&str; 8] = [
    "Error",
    "DatabaseError",
    "OperationalError",
    "IntegrityError",
    "ProgrammingError",
    "InterfaceError",
    "NotSupportedError",
    "MemoryError",
];

/// `alone(c, e)`: whether only this piece of work is in trouble. A full disk or a store that
/// cannot be used concerns everybody.
pub fn alone(c: &Store, e: &Error) -> bool {
    if e.code == FALLBACK {
        return false;
    }
    if e.exception.is_none() && e.code.starts_with("WRITER_") {
        return false; // Another controller has taken over, so this one may not write.
    }
    // The store's own failures are sqlite3 errors in Python.
    if e.exception.is_none() && e.code == "storage" {
        return false;
    }
    if let Some(name) = e.exception.as_deref()
        && (STORE.contains(&name) || (py::raised(e, "OSError") && whole(c, e)))
    {
        return false;
    }
    // Without its own folder nothing works, whatever the error says.
    let mut own = vec![c.home.clone()];
    for name in FOLDERS {
        let path = c.home.join(name);
        if path.symlink_metadata().is_ok() {
            own.push(path);
        }
    }
    own.iter().all(|path| accessible(path))
}

/// `os.access(path, R_OK | W_OK | X_OK)`.
fn accessible(path: &Path) -> bool {
    let Ok(text) = CString::new(path.as_os_str().as_bytes()) else {
        return false;
    };
    // SAFETY: a NUL-terminated path; access only reads it.
    #[allow(unsafe_code)]
    let rc = unsafe { libc::access(text.as_ptr(), libc::R_OK | libc::W_OK | libc::X_OK) };
    rc == 0
}

/// `getattr(e, "errno", None) in WHOLE`, for an error that may not carry its errno.
fn whole(c: &Store, e: &Error) -> bool {
    if let Some(rest) = e.message.strip_prefix("[Errno ")
        && let Some(n) = rest.split(']').next().and_then(|n| n.parse::<i32>().ok())
    {
        return WHOLE.contains(&n);
    }
    // Unknown: a disk that is full or read-only under the home is what ENOSPC and EROFS say.
    let Ok(text) = CString::new(c.home.as_os_str().as_bytes()) else {
        return false;
    };
    // SAFETY: statvfs fills the zeroed struct for a NUL-terminated path.
    #[allow(unsafe_code)]
    unsafe {
        let mut fs: libc::statvfs = std::mem::zeroed();
        if libc::statvfs(text.as_ptr(), &mut fs) != 0 {
            return false;
        }
        fs.f_bavail == 0 || fs.f_flag & libc::ST_RDONLY != 0
    }
}

/// `pause(x, state)`: count a failed try of this attempt, and say when the next one is. A ticket
/// that got further starts anew.
pub fn pause(x: &Value, state: &Value) -> Result<Value, Error> {
    let empty = json!({});
    let last = py::get(x, "faults", &empty)?;
    let times = if py::eq(py::get(last, "state", &Value::Null)?, state) {
        py::add(py::item(last, "times")?, &json!(1))?
    } else {
        json!(1)
    };
    let n = times.as_i64().ok_or_else(|| Error::raised("TypeError"))?;
    let pause = PAUSES[(n.min(PAUSES.len() as i64) - 1).max(0) as usize];
    Ok(json!({"state": state, "times": times, "again": now() + pause}))
}

/// `until(x)`: when the pause of this attempt ends. None when it has none, or when it is over.
pub fn until(x: &Value) -> Result<Option<Value>, Error> {
    if !rests(x)? {
        return Ok(None);
    }
    let again = py::item(py::item(x, "faults")?, "again")?;
    Ok(if py::lt(&json!(now()), again)? {
        Some(again.clone())
    } else {
        None
    })
}

/// `rests(x)`: whether this attempt gave its place to others after an error. That lasts until it
/// takes one again. One that a process works on has a place, whoever started it. An older version
/// goes on with it and leaves the mark.
pub fn rests(x: &Value) -> Result<bool, Error> {
    let empty = json!({});
    if !py::eq(py::get(x, "state", &Value::Null)?, &json!("active")) {
        return Ok(false);
    }
    if !truthy(py::get(
        py::get(x, "faults", &empty)?,
        "again",
        &Value::Null,
    )?) {
        return Ok(false);
    }
    Ok(!work::alive(py::item(x, "driver")?)?)
}

/// `reason(e)`.
pub fn reason(e: &Error) -> String {
    e.exception.clone().unwrap_or_else(|| e.code.clone())
}

/// Where the error was made, as `file:line`, when that is engine code other than this file.
fn place(e: &Error) -> Value {
    let Some(at) = e.at else {
        return Value::Null;
    };
    let file = Path::new(at.file());
    let engine = at.file().contains("mw-engine/src") || at.file().contains("mw-store/src");
    match file.file_name().and_then(|n| n.to_str()) {
        Some(name) if engine && name != "faults.rs" => json!(format!("{name}:{}", at.line())),
        _ => Value::Null,
    }
}

/// `note(c, kind, id, e)`: its text can hold private content, so only the kind and the place are
/// kept. The same fault is no news for an hour.
pub fn note(c: &mut Store, kind: &str, id: &str, e: &Error) -> Result<(), Error> {
    let found = [("reason", json!(reason(e))), ("at", place(e))];
    let key = format!("{kind}:{id}");
    let row = c.get("fault", &key)?.unwrap_or_else(|| json!({}));
    let same = found
        .iter()
        .all(|(k, v)| py::eq(row.get(*k).unwrap_or(&Value::Null), v));
    if !same
        || py::le(
            &py::add(py::item(&row, "last")?, &json!(AGAIN))?,
            &json!(now()),
        )?
    {
        let mut record = Map::new();
        for (k, v) in found {
            record.insert(k.into(), v);
        }
        record.insert("kind".into(), json!(kind));
        record.insert("of".into(), json!(id));
        record.insert("last".into(), json!(now()));
        c.put("fault", &key, &record, None)?;
    }
    Ok(())
}

/// `with apart(c, kind, id) as failed:`, do one piece of a pass. What fails in it is undone and
/// noted: `Ok(Err(reason))`. An error that concerns everybody goes on up.
pub fn apart<T>(
    c: &mut Store,
    kind: &str,
    id: &str,
    piece: impl FnOnce(&mut Store) -> Result<T, Error>,
) -> Result<Result<T, String>, Error> {
    c.db()
        .execute_batch("SAVEPOINT apart")
        .map_err(py::sql_error)?;
    let outcome: Result<Result<T, String>, Error> = match piece(c) {
        Ok(value) => Ok(Ok(value)),
        Err(e) if e.code == FALLBACK => return Err(e),
        Err(e) => {
            let mine = alone(c, &e);
            if c.db().execute_batch("ROLLBACK TO apart").is_err() {
                // A step in between has saved its work and began anew. What came after that is
                // undone.
                if c.in_transaction() {
                    let undone = c.db().execute_batch("ROLLBACK").map_err(py::sql_error);
                    if mine {
                        undone?;
                    }
                }
                if mine {
                    c.lock()?;
                }
            }
            if mine {
                let failed = reason(&e);
                note(c, kind, id, &e).map(|()| Err(failed))
            } else {
                Err(e)
            }
        }
    };
    // As above, or the store itself is in trouble, which is on its way up.
    let _ = c.db().execute_batch("RELEASE apart");
    outcome
}

/// `apart` when nothing reads the outcome: a failure of its own is noted already.
pub fn aside<T>(
    c: &mut Store,
    kind: &str,
    id: &str,
    piece: impl FnOnce(&mut Store) -> Result<T, Error>,
) -> Result<(), Error> {
    apart(c, kind, id, piece).map(|_| ())
}

/// `step(c, work)`: one step of a pass that looks after all projects by itself. `None` when it
/// failed.
pub fn step<T>(
    c: &mut Store,
    name: &str,
    work: impl FnOnce(&mut Store) -> Result<T, Error>,
) -> Result<Option<T>, Error> {
    Ok(apart(c, "step", name, work)?.ok())
}

/// `fresh(c, stamp)`.
pub fn fresh(c: &Store, stamp: i64) -> Result<Vec<Value>, Error> {
    let mut rows = Vec::new();
    for row in c.all("fault")? {
        if py::lt(
            &json!(stamp),
            &py::add(py::item(&row, "last")?, &json!(FRESH))?,
        )? {
            rows.push(row);
        }
    }
    Ok(rows)
}
