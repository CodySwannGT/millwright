//! Port of `engine/ops_health.py`: health probes and disposable telemetry. The immutable journal
//! remains authoritative. Helper-only: `controller` calls `emergency`, `ops` calls `monitor`
//! (`health`, `health.configure`, `health.refresh`, `schedule.record`), `work` calls
//! `admission_held`, `unchanged` and `limits`, and `worker_chunks` and `worker_capacity` call
//! `pressure`.
//!
//! `investigate` reads unresolved effects through `ops::pending_publications`. `sample` takes the
//! host sample before writing the telemetry file, where Python takes it just after, so a sample
//! that falls back to Python leaves no file behind; the fixed comparison clock cannot tell them
//! apart. Directory walks use descriptors (`openat`, `fdopendir`, `fstatat`) as Python's `dir_fd`
//! calls.

// libc's stat and statvfs field types differ between macOS and Linux.
#![allow(clippy::unnecessary_cast)]

use super::commission_history;
use super::ops_writer::write;
use crate::py;
use crate::pylib::path::realpath;
use mw_core::{canonical, digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, now, require, safe};
use serde_json::{Map, Value, json};
use std::ffi::{CStr, CString};
use std::fs;
use std::os::fd::RawFd;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};

pub const HOST_INTERVAL: i64 = 300;
pub const MAX_POLL_WAIT: i64 = 15;

/// `DEFAULTS`, in Python's order: the name and whether the value is a bool (else an int).
const DEFAULTS: [(&str, i64, bool); 7] = [
    ("max_bytes", 0, false),
    ("log_bytes", 256 * 1024, false),
    ("disk_floor", 256 << 20, false),
    ("controller", 0, true),
    ("max_idle", 60, false),
    ("max_cache_age", 604_800, false),
    ("max_backup_age", 86_400, false),
];
pub const TERMINAL: [&str; 3] = ["success", "failed", "empty"];

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn s(x: &str) -> Value {
    Value::String(x.into())
}

fn os(e: std::io::Error) -> Error {
    py::os_error(&e)
}

pub(crate) fn last_os() -> Error {
    os(std::io::Error::last_os_error())
}

/// The calling thread's `errno`.
#[allow(unsafe_code)]
unsafe fn errno_ptr() -> *mut libc::c_int {
    // SAFETY: libc returns the calling thread's errno location.
    #[cfg(any(target_os = "macos", target_os = "ios"))]
    unsafe {
        libc::__error()
    }
    #[cfg(not(any(target_os = "macos", target_os = "ios")))]
    unsafe {
        libc::__errno_location()
    }
}

/// An `OSError` (any subclass) as Python's `except OSError` sees it.
fn is_os(e: &Error) -> bool {
    py::raised(e, "OSError")
}

fn cstr(p: &[u8]) -> Result<CString, Error> {
    CString::new(p).map_err(|_| Error::raised("ValueError"))
}

fn path_c(p: &Path) -> Result<CString, Error> {
    cstr(p.as_os_str().as_bytes())
}

/// `shutil.disk_usage(path).free`: `f_bavail * f_frsize` of `statvfs`.
pub fn disk_free(path: &Path) -> Result<u64, Error> {
    let p = path_c(path)?;
    // SAFETY: `st` is a plain C struct that statvfs fills; `p` is a valid NUL-terminated path.
    #[allow(unsafe_code)]
    unsafe {
        let mut st: libc::statvfs = std::mem::zeroed();
        if libc::statvfs(p.as_ptr(), &mut st) != 0 {
            return Err(last_os());
        }
        // fsblkcnt_t is u32 on macOS and u64 on Linux.
        #[allow(clippy::unnecessary_cast)]
        Ok(st.f_bavail as u64 * st.f_frsize as u64)
    }
}

/// `os.getloadavg()`.
pub fn loadavg() -> Result<Value, Error> {
    let mut load = [0f64; 3];
    // SAFETY: the buffer holds the three samples requested.
    #[allow(unsafe_code)]
    let n = unsafe { libc::getloadavg(load.as_mut_ptr(), 3) };
    if n != 3 {
        return Err(Error::raised("OSError"));
    }
    let mut out = Vec::new();
    for x in load {
        out.push(py::Num::Float(x).value()?);
    }
    Ok(Value::Array(out))
}

/// `os.access(path, os.F_OK | os.X_OK)`.
fn executable(path: &str) -> bool {
    let Ok(p) = CString::new(path) else {
        return false;
    };
    // SAFETY: a valid NUL-terminated path.
    #[allow(unsafe_code)]
    unsafe {
        libc::access(p.as_ptr(), libc::F_OK | libc::X_OK) == 0
    }
}

/// `shutil.which(cmd)` for a bare command name on POSIX.
pub fn which(cmd: &str) -> Option<String> {
    let path = match std::env::var_os("PATH") {
        Some(p) => p.to_string_lossy().into_owned(),
        // `os.confstr("CS_PATH")`.
        None => "/usr/bin:/bin:/usr/sbin:/sbin".into(),
    };
    if path.is_empty() {
        return None;
    }
    let mut seen: Vec<&str> = Vec::new();
    for dir in path.split(':') {
        if seen.contains(&dir) {
            continue;
        }
        seen.push(dir);
        let name = crate::pylib::path::join(dir, cmd);
        let exists = fs::metadata(&name).is_ok();
        let directory = fs::metadata(&name).is_ok_and(|m| m.is_dir());
        if exists && executable(&name) && !directory {
            return Some(name);
        }
    }
    None
}

/// Fail closed when even opening SQLite may require more space than available.
pub fn emergency(home: &Path, op: &str) -> Result<Option<Value>, Error> {
    let db = fs::metadata(home.join("state.db")).is_ok_and(|m| m.is_file());
    if !db {
        return Ok(None);
    }
    let meta = fs::metadata(home).map_err(os)?;
    if meta.uid() != mw_store::current_uid() {
        return Ok(None);
    }
    let meta = fs::metadata(home).map_err(os)?;
    if meta.mode() & 0o077 != 0 {
        return Ok(None);
    }
    Ok(emergency_report(op, disk_free(home)?))
}

/// The rest of `emergency` once the free space is known.
pub fn emergency_report(op: &str, free: u64) -> Option<Value> {
    if free >= 256 * 1024 {
        return None;
    }
    if op == "tick" {
        return Some(
            json!({"state": "held", "reason": "storage_pressure", "journal_available": false}),
        );
    }
    Some(json!({
        "alerts": [["low_disk"], ["journal_unavailable"]], "time": now(), "free": free,
        "storage": {"paused": true, "automatic": true, "free": free}, "journal_available": false,
    }))
}

/// `type(v) is type(default)` and `v >= 0` for one setting.
fn valid_setting(v: &Value, boolean: bool) -> Result<bool, Error> {
    if boolean {
        return Ok(v.is_boolean());
    }
    match v {
        Value::Number(n) if n.is_i64() => Ok(n.as_i64().is_some_and(|i| i >= 0)),
        Value::Number(n) if n.is_u64() => Err(Error::new(FALLBACK, "setting beyond 64 bits")),
        _ => Ok(false),
    }
}

/// `limits(c, a)`: the configured health policy with `a`'s overrides, in `DEFAULTS` order.
pub fn limits(c: &Store, a: &Value) -> Result<Map<String, Value>, Error> {
    let prior = c
        .get("health_policy", "limits")?
        .unwrap_or_else(|| json!({}));
    let mut policy = Map::new();
    for (k, v, boolean) in DEFAULTS {
        let default = if boolean { json!(false) } else { json!(v) };
        let fallback = py::get(&prior, k, &default)?.clone();
        policy.insert(k.into(), py::get(a, k, &fallback)?.clone());
    }
    let mut ok = true;
    for (k, _, boolean) in DEFAULTS {
        if !valid_setting(&policy[k], boolean)? {
            ok = false;
            break;
        }
    }
    let ok = ok
        && policy["log_bytes"]
            .as_i64()
            .is_some_and(|n| (256..=4 << 20).contains(&n))
        && policy["max_idle"].as_i64().is_some_and(|n| n > 0);
    require(ok, "INVALID_HEALTH_POLICY", "")?;
    Ok(policy)
}

fn int(policy: &Map<String, Value>, k: &str) -> i64 {
    policy.get(k).and_then(Value::as_i64).unwrap_or(0)
}

// ---- Descriptor-relative directory access, as Python's `dir_fd` calls.

pub(crate) struct Fd(pub(crate) RawFd);

impl Drop for Fd {
    fn drop(&mut self) {
        // SAFETY: this wrapper owns the descriptor.
        #[allow(unsafe_code)]
        unsafe {
            libc::close(self.0);
        }
    }
}

pub(crate) const DIRECTORY: libc::c_int = libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW;

pub(crate) fn open_at(dir: Option<RawFd>, name: &[u8], flags: libc::c_int) -> Result<Fd, Error> {
    let n = cstr(name)?;
    // SAFETY: a valid NUL-terminated name and a descriptor this function's caller owns.
    #[allow(unsafe_code)]
    let fd = unsafe {
        match dir {
            Some(d) => libc::openat(d, n.as_ptr(), flags | libc::O_CLOEXEC),
            None => libc::open(n.as_ptr(), flags | libc::O_CLOEXEC),
        }
    };
    if fd < 0 { Err(last_os()) } else { Ok(Fd(fd)) }
}

/// `os.stat(name, dir_fd=dir, follow_symlinks=False)`.
pub(crate) fn stat_at(dir: RawFd, name: &[u8]) -> Result<libc::stat, Error> {
    let n = cstr(name)?;
    // SAFETY: `st` is filled by fstatat on success.
    #[allow(unsafe_code)]
    unsafe {
        let mut st: libc::stat = std::mem::zeroed();
        if libc::fstatat(dir, n.as_ptr(), &mut st, libc::AT_SYMLINK_NOFOLLOW) != 0 {
            return Err(last_os());
        }
        Ok(st)
    }
}

/// `os.fstat(fd)`.
pub(crate) fn fstat(fd: RawFd) -> Result<libc::stat, Error> {
    // SAFETY: `st` is filled by fstat on success.
    #[allow(unsafe_code)]
    unsafe {
        let mut st: libc::stat = std::mem::zeroed();
        if libc::fstat(fd, &mut st) != 0 {
            return Err(last_os());
        }
        Ok(st)
    }
}

pub(crate) fn is_dir_mode(mode: libc::mode_t) -> bool {
    mode & libc::S_IFMT == libc::S_IFDIR
}

pub(crate) fn is_reg_mode(mode: libc::mode_t) -> bool {
    mode & libc::S_IFMT == libc::S_IFREG
}

/// `os.scandir(fd)`: each entry's name and `is_dir(follow_symlinks=False)`, in directory order.
pub(crate) fn scan(fd: RawFd) -> Result<Vec<(Vec<u8>, bool)>, Error> {
    let mut out = Vec::new();
    // SAFETY: the duplicate descriptor is owned by the directory stream and closed with it;
    // readdir's entries are copied before the next call.
    #[allow(unsafe_code)]
    unsafe {
        let dup = libc::dup(fd);
        if dup < 0 {
            return Err(last_os());
        }
        let dir = libc::fdopendir(dup);
        if dir.is_null() {
            let e = last_os();
            libc::close(dup);
            return Err(e);
        }
        libc::rewinddir(dir);
        loop {
            *errno_ptr() = 0;
            let entry = libc::readdir(dir);
            if entry.is_null() {
                let errno = *errno_ptr();
                libc::closedir(dir);
                if errno != 0 {
                    return Err(os(std::io::Error::from_raw_os_error(errno)));
                }
                break;
            }
            let name = CStr::from_ptr((*entry).d_name.as_ptr()).to_bytes().to_vec();
            if name == b"." || name == b".." {
                continue;
            }
            let kind = (*entry).d_type;
            let directory = if kind == libc::DT_UNKNOWN {
                match stat_at(fd, &name) {
                    Ok(st) => is_dir_mode(st.st_mode),
                    Err(e) if py::raised(&e, "FileNotFoundError") => false,
                    Err(e) => {
                        libc::closedir(dir);
                        return Err(e);
                    }
                }
            } else {
                kind == libc::DT_DIR
            };
            out.push((name, directory));
        }
    }
    Ok(out)
}

/// Count private logical bytes without crossing symlinks or charging hard links twice.
pub fn footprint(c: &Store) -> Result<Map<String, Value>, Error> {
    let mut usage: Vec<(String, u64)> = Vec::new();
    let mut seen: Vec<(u64, u64)> = Vec::new();
    // Count files before descending so a hard link at the root retains its prior attribution.
    // Open directories relative to the parent.
    fn visit(
        fd: &Fd,
        area: Option<&str>,
        usage: &mut Vec<(String, u64)>,
        seen: &mut Vec<(u64, u64)>,
    ) -> Result<(), Error> {
        let mut children = Vec::new();
        for (name, directory) in scan(fd.0)? {
            if directory {
                children.push(name);
                continue;
            }
            let st = match stat_at(fd.0, &name) {
                Ok(st) => st,
                Err(e) if py::raised(&e, "FileNotFoundError") => continue,
                Err(e) => return Err(e),
            };
            if is_reg_mode(st.st_mode) {
                let key = (st.st_dev as u64, st.st_ino as u64);
                if !seen.contains(&key) {
                    seen.push(key);
                    let group = area.unwrap_or("authority");
                    match usage.iter_mut().find(|(g, _)| g == group) {
                        Some(slot) => slot.1 += st.st_size as u64,
                        None => usage.push((group.to_string(), st.st_size as u64)),
                    }
                }
            }
        }
        for name in children {
            // A vanished file can be log rotation. A missing subtree leaves the total unknown,
            // just like a denied directory.
            let child = open_at(Some(fd.0), &name, DIRECTORY)?;
            let area = match area {
                Some(a) => a.to_string(),
                None => String::from_utf8(name)
                    .map_err(|_| Error::new(FALLBACK, "storage area name is not UTF-8"))?,
            };
            visit(&child, Some(&area), usage, seen)?;
        }
        Ok(())
    }
    let root = open_at(None, c.home.as_os_str().as_bytes(), DIRECTORY)?;
    visit(&root, None, &mut usage, &mut seen)?;
    let mut out = Map::new();
    for (k, v) in usage {
        out.insert(k, json!(v));
    }
    Ok(out)
}

/// `measure(c)`: the footprint and its alerts.
pub fn measure(c: &Store) -> Result<(Map<String, Value>, Vec<Value>), Error> {
    match footprint(c) {
        Ok(usage) => Ok((usage, Vec::new())),
        Err(e) if is_os(&e) => Ok((Map::new(), vec![json!(["storage_measurement_unavailable"])])),
        Err(e) => Err(e),
    }
}

/// `pressure(c, policy, apply=..., detailed=..., measured=...)`.
pub fn pressure(
    c: &mut Store,
    policy: &Map<String, Value>,
    apply: bool,
    detailed: bool,
    measured: Option<(Map<String, Value>, Vec<Value>)>,
) -> Result<Map<String, Value>, Error> {
    let measured = match measured {
        Some(m) => m,
        None if int(policy, "max_bytes") != 0 || detailed => measure(c)?,
        None => (Map::new(), Vec::new()),
    };
    let (usage, mut alerts) = measured;
    let free = disk_free(&c.home)?;
    let floor = int(policy, "disk_floor");
    if (free as i128) < i128::from(floor) {
        alerts.push(json!(["low_disk"]));
    }
    let used: u64 = usage.values().filter_map(Value::as_u64).sum();
    let ceiling = int(policy, "max_bytes");
    if ceiling != 0 && used as i128 >= i128::from(ceiling) {
        alerts.push(json!(["storage_ceiling"]));
    }
    let mut state = c.need("system", "instance")?;
    let mut hold = c
        .get("health_hold", "storage")?
        .unwrap_or_else(|| json!({}));
    if apply {
        if !alerts.is_empty() && !py::truthy(py::item(&state, "paused")?) {
            state = crate::call(
                c,
                "pause",
                &json!({"expected": py::item(&state, "rev")?, "reason": "storage"}),
            )?;
            let data = json!({"pause_rev": py::item(&state, "rev")?, "causes": alerts});
            hold = c.put(
                "health_hold",
                "storage",
                data.as_object().unwrap_or(&Map::new()),
                None,
            )?;
        } else if alerts.is_empty() && py::truthy(py::get(&hold, "pause_rev", &Value::Null)?) {
            // Never clear an operator hold placed during pressure, even if already paused.
            if py::truthy(py::item(&state, "paused")?)
                && py::eq(py::item(&state, "rev")?, py::item(&hold, "pause_rev")?)
            {
                state = crate::call(c, "resume", &json!({"expected": py::item(&state, "rev")?}))?;
            }
            let data = json!({"pause_rev": null, "causes": []});
            hold = c.put(
                "health_hold",
                "storage",
                data.as_object().unwrap_or(&Map::new()),
                None,
            )?;
        }
    }
    let paused = py::item(&state, "paused")?.clone();
    let automatic = if py::truthy(&paused) {
        json!(py::eq(
            py::get(&hold, "pause_rev", &Value::Null)?,
            py::item(&state, "rev")?
        ))
    } else {
        paused.clone()
    };
    let mut out = Map::new();
    out.insert("alerts".into(), Value::Array(alerts));
    out.insert("free".into(), json!(free));
    out.insert("bytes".into(), json!(used));
    out.insert("by_area".into(), Value::Object(usage));
    out.insert("paused".into(), paused);
    out.insert("automatic".into(), automatic);
    Ok(out)
}

/// Record the first pressure cycle, then stop allocating journal entries until recovery.
pub fn admission_held(c: &mut Store) -> Result<bool, Error> {
    let policy = limits(c, &json!({}))?;
    let report = pressure(c, &policy, true, false, None)?;
    Ok(py::truthy(&report["alerts"]))
}

/// Only defer a service poll that immediately follows its own complete, unblocked idle cycle.
pub fn unchanged(c: &Store) -> Result<bool, Error> {
    // `c.poll` is `None` outside a service poll.
    let poll = c
        .poll
        .clone()
        .ok_or_else(|| Error::raised("AttributeError"))?;
    let until = py::get(&poll, "until", &Value::Null)?.clone();
    let event: Option<(String, String, String, String)> = {
        let mut stmt = c
            .db()
            .prepare("SELECT kind,id,hash,data FROM events ORDER BY seq DESC LIMIT 1")
            .map_err(py::sql_error)?;
        let mut rows = stmt.query([]).map_err(py::sql_error)?;
        match rows.next().map_err(py::sql_error)? {
            Some(r) => Some((
                r.get(0).map_err(py::sql_error)?,
                r.get(1).map_err(py::sql_error)?,
                r.get(2).map_err(py::sql_error)?,
                r.get(3).map_err(py::sql_error)?,
            )),
            None => None,
        }
    };
    let Some((kind, id, h, data)) = event else {
        return Ok(false);
    };
    if !(kind == "telemetry"
        && id == "scheduler"
        && py::eq(&s(&h), py::get(&poll, "hash", &Value::Null)?))
    {
        return Ok(false);
    }
    let last = c
        .get("telemetry", "scheduler")?
        .unwrap_or_else(|| json!({}));
    let time = py::get(&last, "time", &Value::Null)?;
    let exact = |v: &Value| matches!(v, Value::Number(n) if n.is_i64() || n.is_u64());
    if !(exact(time) && exact(&until)) {
        return Ok(false);
    }
    let (Some(time), Some(until)) = (time.as_i64(), until.as_i64()) else {
        return Err(Error::new(FALLBACK, "poll time beyond 64 bits"));
    };
    let stamp = now();
    if !(time <= stamp && stamp < until && until <= time + MAX_POLL_WAIT) {
        return Ok(false);
    }
    let body = mw_store::stored(&data)?;
    Ok(py::eq(py::item(&body, "body")?, &last))
}

/// Python's `c.home`: the controller resolves MW_HOME before opening the context.
pub(crate) fn python_home(c: &Store) -> PathBuf {
    PathBuf::from(realpath(&c.home.to_string_lossy()))
}

/// `Path(p).resolve() == Path(p)`.
fn resolved(p: &Path) -> bool {
    let text = p.to_string_lossy();
    realpath(&text) == super::ops_writer::pathlib_str(&text)
}

/// Maintain only a bounded tail of sanitized samples, never prune operator logs.
fn sample(c: &mut Store, policy: &Map<String, Value>, job: &Value) -> Result<(), Error> {
    match sample_inner(c, policy, job) {
        // A full or read-only log filesystem cannot suppress the terminal ledger event.
        Err(e) if is_os(&e) => Ok(()),
        other => other,
    }
}

fn sample_inner(c: &mut Store, policy: &Map<String, Value>, job: &Value) -> Result<(), Error> {
    let home = python_home(c);
    let directory = home.join("logs");
    let ring = directory.join("scheduler.jsonl");
    if !resolved(&directory) || !directory.is_dir() {
        return Ok(());
    }
    let line = json!({
        "run": hash(py::item(job, "id")?)?, "time": py::item(job, "time")?,
        "stage": py::item(job, "stage")?, "due": py::item(job, "due")?,
    });
    let mut sample = canonical(&line)
        .map_err(|_| Error::raised("ValueError"))?
        .into_bytes();
    sample.push(b'\n');
    let previous = c.get("telemetry", "scheduler")?;
    let mut data: Vec<u8> = Vec::new();
    let present =
        ring.exists() || fs::symlink_metadata(&ring).is_ok_and(|m| m.file_type().is_symlink());
    if present {
        let st = fs::symlink_metadata(&ring).map_err(os)?;
        let ok = st.file_type().is_file()
            && st.nlink() == 1
            && previous.as_ref().is_some_and(py::truthy)
            && st.len() <= 4 << 20
            && {
                let bytes = fs::read(&ring).map_err(os)?;
                let expected = py::item(previous.as_ref().unwrap_or(&Value::Null), "sha256")?;
                py::eq(&s(&sha256_hex(&bytes)), expected)
            };
        if !ok {
            return Ok(());
        }
        data = fs::read(&ring).map_err(os)?;
    }
    data.extend_from_slice(&sample);
    let limit = usize::try_from(int(policy, "log_bytes")).unwrap_or(0);
    if data.len() > limit {
        let tail = &data[data.len() - limit..];
        data = match tail.iter().position(|b| *b == b'\n') {
            Some(i) => tail[i + 1..].to_vec(),
            None => Vec::new(),
        };
    }
    // This is a rebuildable cache. Its checksum belongs to the same transaction as the canonical
    // schedule sample, so interruption becomes visible.
    let stamp = now();
    let idle = super::metric_events::idle_seconds();
    let empty = json!({});
    let mut seen = py::get(previous.as_ref().unwrap_or(&empty), "idle", &json!([]))?.clone();
    if let Some(idle) = idle {
        let kept = py::iterate(&seen)?;
        let fresh = match kept.last() {
            None => true,
            Some(last) => {
                let then = py::iterate(last)?
                    .into_iter()
                    .next()
                    .ok_or_else(|| Error::raised("IndexError"))?;
                let gap = py::sub(&json!(stamp), &then)?;
                !(py::le(&json!(0), &gap)? && py::lt(&gap, &json!(30))?)
            }
        };
        if fresh {
            let mut next: Vec<Value> = kept.last().cloned().into_iter().collect();
            next.push(json!([stamp, idle]));
            seen = json!(next);
        }
    }
    let sampled = py::get(previous.as_ref().unwrap_or(&empty), "sampled", &json!(0))?.clone();
    let sampled_i = sampled
        .as_i64()
        .ok_or_else(|| Error::new(FALLBACK, "sampled is not a 64-bit integer"))?;
    let capture = stamp - sampled_i >= HOST_INTERVAL || sampled_i > stamp;
    let host = if capture {
        super::metric_events::host_sample(&home)?
    } else {
        Value::Null
    };
    write(&ring, &data, false)?;
    c.wake_by((if capture { stamp } else { sampled_i }) + HOST_INTERVAL);
    if capture {
        super::machine_room::look(c, stamp)?;
    }
    let record = json!({
        "sha256": sha256_hex(&data), "bytes": data.len(), "time": stamp, "last": hash(job)?,
        "sampled": if capture { json!(stamp) } else { sampled }, "idle": seen, "host": host,
    });
    c.put(
        "telemetry",
        "scheduler",
        record.as_object().unwrap_or(&Map::new()),
        None,
    )?;
    Ok(())
}

/// `schedule.record`: one scheduler stage, with pressure and telemetry side effects.
pub fn schedule(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let stage = py::item(a, "stage")?.clone();
    let id = py::item(a, "id")?.clone();
    let rec = py::context_get(c, "schedule", &id)?;
    let id = match &id {
        Value::String(t) if (1..=256).contains(&py::len(t)) => t.clone(),
        _ => return Err(Error::new("INVALID_ID", "")),
    };
    py::hashable(&stage)?;
    let stages = [
        "expected", "started", "progress", "success", "failed", "empty",
    ];
    let is = |x: &str| stage.as_str() == Some(x);
    require(stages.iter().any(|x| is(x)), "INVALID_STAGE", "")?;
    let terminal = TERMINAL.iter().any(|x| is(x));
    let ok = match &rec {
        None => is("expected"),
        Some(r) => {
            let prior = py::item(r, "stage")?;
            (py::eq(prior, &s("expected")) && is("started"))
                || ((py::eq(prior, &s("started")) || py::eq(prior, &s("progress")))
                    && (is("progress") || terminal))
        }
    };
    require(ok, "INVALID_SEQUENCE", "")?;
    let stamp = now();
    let t = py::get(a, "time", &json!(stamp))?.clone();
    let due = py::item(rec.as_ref().unwrap_or(a), "due")?.clone();
    let int = |v: &Value| match v {
        Value::Number(n) if n.is_i64() || n.is_u64() => Some(n.as_i64()),
        _ => None,
    };
    let valid = match (int(&due), int(&t)) {
        (Some(Some(d)), Some(Some(t))) if d >= 0 => {
            let after = match &rec {
                Some(r) => py::le(py::item(r, "time")?, &json!(t))?,
                None => true,
            };
            after && 0 <= t && t <= now() + 60
        }
        // Not an integer, or one beyond 64 bits (outside the allowed range or clock skew).
        _ => false,
    };
    require(valid, "INVALID_TIME", "")?;
    let mut data = Map::new();
    data.insert("stage".into(), stage.clone());
    data.insert("time".into(), t);
    data.insert("due".into(), due);
    if is("empty") && a.get("blocked").is_some() {
        let blocked = py::item(a, "blocked")?;
        match blocked {
            Value::String(b) => safe(b)?,
            _ => require(false, "invalid_id", "")?,
        }
        data.insert("blocked".into(), blocked.clone());
    }
    let job = c.put("schedule", &id, &data, None)?;
    let policy = limits(c, &json!({}))?;
    if is("started") && id.starts_with("scheduler-") {
        pressure(c, &policy, true, false, None)?;
    }
    if terminal {
        sample(c, &policy, &job)?;
    }
    Ok(job)
}

/// `online(c)`: the controller socket accepts a connection within 0.2 seconds.
pub fn online(c: &Store) -> bool {
    let path = python_home(c).join("mw.sock");
    let bytes = path.as_os_str().as_bytes();
    // SAFETY: a zeroed sockaddr_un filled within its bounds; the socket is closed on every path.
    #[allow(unsafe_code)]
    unsafe {
        let mut addr: libc::sockaddr_un = std::mem::zeroed();
        // Python accepts a path that fills `sun_path` without a terminator.
        if bytes.len() > addr.sun_path.len() {
            return false;
        }
        addr.sun_family = libc::AF_UNIX as libc::sa_family_t;
        for (i, b) in bytes.iter().enumerate() {
            addr.sun_path[i] = *b as libc::c_char;
        }
        let fd = libc::socket(libc::AF_UNIX, libc::SOCK_STREAM, 0);
        if fd < 0 {
            return false;
        }
        let _guard = Fd(fd);
        let flags = libc::fcntl(fd, libc::F_GETFL);
        libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK);
        let len =
            (std::mem::offset_of!(libc::sockaddr_un, sun_path) + bytes.len()) as libc::socklen_t;
        if libc::connect(fd, &addr as *const _ as *const libc::sockaddr, len) == 0 {
            return true;
        }
        let errno = *errno_ptr();
        if errno != libc::EINPROGRESS {
            return false;
        }
        let mut pfd = libc::pollfd {
            fd,
            events: libc::POLLOUT,
            revents: 0,
        };
        if libc::poll(&mut pfd, 1, 200) <= 0 {
            return false;
        }
        let mut err: libc::c_int = 0;
        let mut size = std::mem::size_of::<libc::c_int>() as libc::socklen_t;
        libc::getsockopt(
            fd,
            libc::SOL_SOCKET,
            libc::SO_ERROR,
            &mut err as *mut _ as *mut libc::c_void,
            &mut size,
        ) == 0
            && err == 0
    }
}

/// `checksum(path)`: SHA-256 of the file's bytes.
pub fn checksum(path: &Path) -> Result<String, Error> {
    Ok(sha256_hex(&fs::read(path).map_err(os)?))
}

/// The first ten fields of `os.stat_result`, which Python compares with `==`.
fn stat_tuple(st: &libc::stat) -> [i64; 10] {
    [
        i64::from(st.st_mode),
        st.st_ino as i64,
        st.st_dev as i64,
        // u16 on macOS, u64 on Linux.
        st.st_nlink as i64,
        i64::from(st.st_uid),
        i64::from(st.st_gid),
        st.st_size,
        st.st_atime,
        st.st_mtime,
        st.st_ctime,
    ]
}

fn same(a: &libc::stat, b: &libc::stat) -> bool {
    a.st_ino == b.st_ino && a.st_dev == b.st_dev
}

/// Check each content address once, relative to the opened artifact directory.
pub fn instrument_outputs(home: &Path, verify: &[(String, Value)]) -> Vec<(String, &'static str)> {
    const MISSING: &str = "missing_instrument_output";
    let all = || -> Vec<(String, &'static str)> {
        verify.iter().map(|(h, _)| (h.clone(), MISSING)).collect()
    };
    if verify.is_empty() {
        return Vec::new();
    }
    let root = home.join("artifacts");
    let Ok(directory) = open_at(None, root.as_os_str().as_bytes(), DIRECTORY) else {
        return all();
    };
    let mut faults: Vec<(String, &'static str)> = Vec::new();
    for (h, rehash) in verify {
        let fault = (|| -> Result<Option<&'static str>, Error> {
            let before = stat_at(directory.0, h.as_bytes())?;
            if !is_reg_mode(before.st_mode) {
                return Ok(Some(MISSING));
            }
            if py::truthy(rehash) {
                let file = open_at(
                    Some(directory.0),
                    h.as_bytes(),
                    libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_NONBLOCK,
                )?;
                let opened = fstat(file.0)?;
                if stat_tuple(&before) != stat_tuple(&opened) {
                    return Ok(Some("changed_instrument_output"));
                }
                let bytes = read_fd(file.0)?;
                if sha256_hex(&bytes) != *h {
                    return Ok(Some("changed_instrument_output"));
                }
                drop(file);
                if !same(&before, &stat_at(directory.0, h.as_bytes())?) {
                    return Ok(Some(MISSING));
                }
            }
            Ok(None)
        })();
        match fault {
            Ok(Some(f)) => faults.push((h.clone(), f)),
            Ok(None) => {}
            Err(_) => faults.push((h.clone(), MISSING)),
        }
    }
    let unchanged = match (fstat(directory.0), fs::symlink_metadata(&root)) {
        (Ok(st), Ok(m)) => st.st_ino as u64 == m.ino() && st.st_dev as u64 == m.dev(),
        _ => false,
    };
    if !unchanged {
        return all();
    }
    faults
}

/// Read an open descriptor to the end.
pub(crate) fn read_fd(fd: RawFd) -> Result<Vec<u8>, Error> {
    let mut out = Vec::new();
    let mut buf = vec![0u8; 1 << 16];
    loop {
        // SAFETY: the buffer is valid for its length.
        #[allow(unsafe_code)]
        let n = unsafe { libc::read(fd, buf.as_mut_ptr().cast(), buf.len()) };
        if n < 0 {
            let e = std::io::Error::last_os_error();
            if e.kind() == std::io::ErrorKind::Interrupted {
                continue;
            }
            return Err(os(e));
        }
        if n == 0 {
            return Ok(out);
        }
        out.extend_from_slice(&buf[..n as usize]);
    }
}

fn hex_digest(v: &Value) -> bool {
    v.as_str().is_some_and(|h| {
        h.chars().count() == 64 && h.chars().all(|x| "0123456789abcdef".contains(x))
    })
}

/// Keep age actionable until both commissioning provenance and all bytes are known.
pub fn instruments(
    c: &Store,
    stamp: i64,
    max_age: i64,
    deep: &Value,
    alerts: &mut Vec<Value>,
) -> Result<Vec<Value>, Error> {
    let mut rows: Vec<(&str, Value)> = Vec::new();
    for kind in ["cache", "index", "proof"] {
        for r in c.all(kind)? {
            rows.push((kind, r));
        }
    }
    let cutoff = json!(stamp - max_age);
    let mut old = Vec::new();
    for (kind, r) in &rows {
        if py::lt(py::item(r, "updated")?, &cutoff)? {
            old.push(json!(["stale_cache", kind, py::item(r, "id")?]));
        }
    }
    let mut retired: Vec<(String, Value)> = Vec::new();
    for alert in py::iterate(&commission_history::historical(c, &Value::Array(old))?)? {
        let parts = py::iterate(&alert)?;
        let [_, kind, key] = parts.as_slice() else {
            return Err(Error::raised("ValueError"));
        };
        py::hashable(kind)?;
        py::hashable(key)?;
        retired.push((kind.as_str().unwrap_or_default().to_string(), key.clone()));
    }
    let is_retired =
        |kind: &str, id: &Value| retired.iter().any(|(k, i)| k == kind && py::eq(i, id));
    let mut verify: Vec<(String, Value)> = Vec::new();
    // Per row: the output names or digests, each with its error (`None` for a digest to check).
    let mut outputs: Vec<Vec<(String, Option<&'static str>)>> = Vec::new();
    for (kind, row) in &rows {
        let id = py::item(row, "id")?;
        let refs: Vec<(String, Value)> = if *kind == "index" {
            let mut refs = Vec::new();
            for name in ["blob", "inventory", "readiness"] {
                if name == "blob" || row.get(name).is_some() {
                    refs.push((name.to_string(), py::get(row, name, &Value::Null)?.clone()));
                }
            }
            refs
        } else {
            let none = json!([]);
            match py::get(row, "evidence", &none)? {
                Value::Array(items) => items
                    .iter()
                    .map(|h| ("evidence".to_string(), h.clone()))
                    .collect(),
                _ => vec![("evidence".to_string(), Value::Null)],
            }
        };
        let mut found: Vec<(String, Option<&'static str>)> = Vec::new();
        let mut set = |key: String, value: Option<&'static str>| match found
            .iter_mut()
            .find(|(k, _)| *k == key)
        {
            Some(slot) => slot.1 = value,
            None => found.push((key, value)),
        };
        for (name, h) in refs {
            if !hex_digest(&h) {
                set(name, Some("missing_instrument_output"));
            } else {
                let h = h.as_str().unwrap_or_default().to_string();
                set(h.clone(), None);
                let flag = if py::truthy(deep) {
                    deep.clone()
                } else if is_retired(kind, id) {
                    json!(true)
                } else {
                    verify
                        .iter()
                        .find(|(k, _)| *k == h)
                        .map(|(_, v)| v.clone())
                        .unwrap_or(json!(false))
                };
                match verify.iter_mut().find(|(k, _)| *k == h) {
                    Some(slot) => slot.1 = flag,
                    None => verify.push((h, flag)),
                }
            }
        }
        outputs.push(found);
    }
    let faults = instrument_outputs(&c.home, &verify);
    let fault = |h: &str| faults.iter().find(|(k, _)| k == h).map(|(_, f)| *f);
    let mut history = Vec::new();
    for ((kind, row), refs) in rows.iter().zip(&outputs) {
        let id = py::item(row, "id")?;
        let mut errors = Vec::new();
        for (h, error) in refs {
            if let Some(reason) = error.or_else(|| fault(h)) {
                errors.push(json!([reason, kind, id, h]));
            }
        }
        if py::lt(py::item(row, "updated")?, &cutoff)? {
            let entry = json!(["stale_cache", kind, id]);
            if is_retired(kind, id) && !refs.is_empty() && errors.is_empty() {
                history.push(entry);
            } else {
                alerts.push(entry);
            }
        }
        if *kind == "proof"
            && py::eq(py::item(row, "state")?, &s("running"))
            && py::lt(
                &json!(600),
                &py::sub(&json!(stamp), py::item(row, "updated")?)?,
            )?
        {
            alerts.push(json!(["missing_verdict", id]));
        }
        alerts.extend(errors);
    }
    Ok(history)
}

fn is_int(v: Option<&Value>) -> bool {
    matches!(v, Some(Value::Number(n)) if n.is_i64() || n.is_u64())
}

fn in_terminal(v: &Value) -> bool {
    TERMINAL.iter().any(|t| py::eq(v, &s(t)))
}

fn starts(v: &Value, prefix: &str) -> Result<bool, Error> {
    match v {
        Value::String(t) => Ok(t.starts_with(prefix)),
        _ => Err(Error::raised("AttributeError")),
    }
}

/// `investigate(c, policy, deep)`: the alert scan behind `health`.
pub fn investigate(
    c: &mut Store,
    policy: &Map<String, Value>,
    deep: &Value,
) -> Result<Map<String, Value>, Error> {
    let mut alerts: Vec<Value> = Vec::new();
    let stamp = now();
    // Order only row IDs before fetching the payloads. The primary key orders random job IDs,
    // while a table scan also reads unrelated rows.
    let texts: Vec<String> = {
        let mut stmt = c
            .db()
            .prepare(
                "SELECT data FROM records WHERE rowid IN \
                 (SELECT rowid FROM records WHERE kind='schedule') ORDER BY rowid",
            )
            .map_err(py::sql_error)?;
        let rows = stmt
            .query_map([], |r| r.get::<_, String>(0))
            .map_err(py::sql_error)?;
        rows.collect::<Result<_, _>>().map_err(py::sql_error)?
    };
    let mut runs = 0i64;
    let mut latest: Option<Value> = None;
    let mut terminals = 0i64;
    let mut last_terminal: Option<Value> = None;
    let mut blocked: Value = Value::Null;
    for text in &texts {
        runs += 1;
        let r = mw_store::stored(text)?;
        let mut bad = false;
        for k in ["due", "time"] {
            let v = py::get(&r, k, &Value::Null)?;
            if !is_int(Some(v)) || py::lt(py::item(&r, k)?, &json!(0))? {
                bad = true;
                break;
            }
        }
        if bad || py::lt(&json!(stamp + 60), py::item(&r, "time")?)? {
            alerts.push(json!(["invalid_clock", py::item(&r, "id")?]));
            continue;
        }
        let stage = py::item(&r, "stage")?;
        if py::eq(stage, &s("failed"))
            || (!in_terminal(stage) && py::lt(py::item(&r, "due")?, &json!(stamp))?)
        {
            alerts.push(json!(["missed_or_failed", py::item(&r, "id")?]));
        }
        if in_terminal(stage) {
            terminals += 1;
            // Context.all orders by insertion rowid. Updating the terminal record replaces its
            // row even when multiple jobs complete in one second.
            last_terminal = Some(r.clone());
            if starts(py::item(&r, "id")?, "scheduler-")? {
                blocked = py::get(&r, "blocked", &Value::Null)?.clone();
            }
        }
        if starts(py::item(&r, "id")?, "scheduler-")? {
            let newer = match &latest {
                None => true,
                Some(l) => !py::truthy(l) || py::le(py::item(l, "time")?, py::item(&r, "time")?)?,
            };
            if newer {
                latest = Some(r);
            }
        }
    }
    if py::truthy(&blocked) {
        alerts.push(json!([blocked, "scheduler"]));
    }
    if py::truthy(&policy["controller"])
        || py::truthy(py::item(&c.need("system", "instance")?, "autonomous")?)
    {
        if !online(c) {
            alerts.push(json!(["controller_disconnected"]));
        }
        match &latest {
            None => alerts.push(json!(["missing_scheduler_proof"])),
            Some(l) => {
                if in_terminal(py::item(l, "stage")?)
                    && py::lt(
                        py::item(l, "time")?,
                        &json!(stamp - int(policy, "max_idle")),
                    )?
                {
                    alerts.push(json!(["stale_scheduler_proof"]));
                }
            }
        }
    }
    let ring = python_home(c).join("logs").join("scheduler.jsonl");
    let telemetry = c
        .get("telemetry", "scheduler")?
        .unwrap_or_else(|| json!({}));
    if terminals != 0 {
        let valid = (|| -> Result<bool, Error> {
            let last = hash(last_terminal.as_ref().unwrap_or(&Value::Null))?;
            if !py::eq(py::get(&telemetry, "last", &Value::Null)?, &s(&last)) {
                return Ok(false);
            }
            let parent = ring.parent().unwrap_or(Path::new("/"));
            if !resolved(parent) {
                return Ok(false);
            }
            if fs::symlink_metadata(&ring).is_ok_and(|m| m.file_type().is_symlink()) {
                return Ok(false);
            }
            if !fs::metadata(&ring).is_ok_and(|m| m.is_file()) {
                return Ok(false);
            }
            let size = fs::metadata(&ring).map_err(os)?.len();
            if !py::eq(&json!(size), py::get(&telemetry, "bytes", &Value::Null)?) {
                return Ok(false);
            }
            let bytes = fs::read(&ring).map_err(os)?;
            Ok(py::eq(
                &s(&sha256_hex(&bytes)),
                py::item(&telemetry, "sha256")?,
            ))
        })();
        let valid = match valid {
            Ok(v) => v,
            Err(e) if is_os(&e) => false,
            Err(e) => return Err(e),
        };
        if !valid {
            alerts.push(json!(["missing_or_changed_telemetry"]));
        } else if py::lt(
            &json!(int(policy, "log_bytes")),
            py::item(&telemetry, "bytes")?,
        )? {
            alerts.push(json!(["log_rotation_due"]));
        }
    }
    for kind in ["binding", "grant", "access", "profile"] {
        for r in c.all(kind)? {
            // A key of a place outside may end whenever the owner wants. outside.list shows it.
            // The factory works on.
            if !py::truthy(py::get(&r, "enabled", &json!(true))?)
                || py::truthy(py::get(&r, "outside", &Value::Null)?)
            {
                continue;
            }
            if let Some(expires) = r.get("expires")
                && (!is_int(Some(expires)) || py::lt(expires, &json!(stamp + 3600))?)
            {
                alerts.push(json!(["expiring", kind, py::item(&r, "id")?]));
            }
            if kind == "grant" {
                let file = match py::item(&r, "file")? {
                    Value::String(f) => f.clone(),
                    _ => return Err(Error::raised("TypeError")),
                };
                let key = c.home.join("keys").join(py::path_arg(&file)?);
                match fs::symlink_metadata(&key) {
                    Ok(m) => {
                        if !m.file_type().is_file() || m.mode() & 0o077 != 0 || m.len() == 0 {
                            alerts.push(json!(["unsafe_credential", py::item(&r, "id")?]));
                        }
                    }
                    Err(_) => alerts.push(json!(["missing_credential", py::item(&r, "id")?])),
                }
            }
        }
    }
    for route in c.all("route")? {
        if py::truthy(py::get(&route, "enabled", &Value::Null)?)
            && py::within(py::item(&route, "actions")?, &s("sync"))?
        {
            let sync = py::context_get(c, "sync", py::item(&route, "id")?)?;
            if let Some(sync) = sync
                && py::truthy(&sync)
                && !py::truthy(py::get(&sync, "complete", &Value::Null)?)
            {
                alerts.push(json!(["sync_incomplete", py::item(&route, "id")?]));
            }
        }
    }
    for r in c.all("objective_reading")? {
        let objective = py::context_get(c, "objective", py::item(&r, "id")?)?.unwrap_or(json!({}));
        if !py::eq(
            py::get(&objective, "rev", &Value::Null)?,
            py::item(&r, "revision")?,
        ) {
            continue;
        }
        let state = py::item(&r, "state")?;
        if !py::eq(state, &s("complete")) {
            let mut alert = vec![
                json!(format!("observation_{}", py::str(state))),
                py::item(&r, "id")?.clone(),
            ];
            if let Some(reason) = r.get("reason") {
                alert.push(reason.clone());
            }
            alerts.push(Value::Array(alert));
        }
        if let Some(newest) = r.get("newest_could_not_start") {
            alerts.push(json!([
                "newest_could_not_start",
                py::item(&r, "id")?,
                newest
            ]));
        }
    }
    for r in c.all("attempt")? {
        if py::eq(py::get(&r, "state", &Value::Null)?, &s("active")) {
            let worker =
                py::context_get(c, "worker", py::item(&r, "worker")?)?.unwrap_or(json!({}));
            let orphan = py::lt(py::get(&r, "expires", &json!(0))?, &json!(stamp))?
                || !py::truthy(py::get(&worker, "enabled", &Value::Null)?)
                || !py::eq(
                    py::get(&worker, "generation", &Value::Null)?,
                    py::get(&r, "generation", &Value::Null)?,
                );
            if orphan {
                alerts.push(json!(["orphan_job", py::item(&r, "id")?]));
            }
        }
    }
    for record in c.all("qualification")? {
        let state = py::item(&record, "state")?;
        if !(py::eq(state, &s("running")) || py::eq(state, &s("interrupted"))) {
            continue;
        }
        let suite = py::context_get(c, "suite", py::item(&record, "suite")?)?;
        if let Some(suite) = suite
            && py::truthy(&suite)
            && py::lt(&json!(stamp), py::item(&suite, "until")?)?
            && (py::eq(state, &s("interrupted"))
                || py::eq(py::item(&suite, "state")?, &s("interrupted"))
                || (py::eq(py::item(&suite, "state")?, &s("running"))
                    && py::le(py::item(&suite, "expires")?, &json!(stamp))?))
        {
            alerts.push(json!([
                "qualification_interrupted",
                py::item(&record, "id")?
            ]));
        }
    }
    for publication in super::ops::pending_publications(c)? {
        alerts.push(json!([
            "publication_reconciliation",
            py::item(&publication, "kind")?,
            py::item(&publication, "id")?
        ]));
    }
    for effect in c.all("effect")? {
        if py::eq(py::get(&effect, "state", &Value::Null)?, &s("uncertain")) {
            alerts.push(json!(["effect_reconciliation", py::item(&effect, "id")?]));
        }
    }
    for row in super::faults::fresh(c, stamp)? {
        alerts.push(json!([
            "unexpected_error",
            py::item(&row, "kind")?,
            py::item(&row, "of")?,
            py::item(&row, "reason")?,
            py::item(&row, "at")?
        ]));
    }
    for r in c.all("reservation")? {
        if py::eq(py::item(&r, "status")?, &s("reserved")) {
            let attempt = py::context_get(c, "attempt", py::item(&r, "id")?)?.unwrap_or(json!({}));
            if !py::eq(py::get(&attempt, "state", &Value::Null)?, &s("active")) {
                alerts.push(json!(["orphan_reservation", py::item(&r, "id")?]));
            }
        }
    }
    let history = instruments(c, stamp, int(policy, "max_cache_age"), deep, &mut alerts)?;
    let backups = c.all("backup")?;
    let mut latest_backup: Option<&Value> = None;
    for b in &backups {
        let newer = match latest_backup {
            None => true,
            Some(best) => py::lt(py::item(best, "updated")?, py::item(b, "updated")?)?,
        };
        if newer {
            latest_backup = Some(b);
        }
    }
    let overdue = match latest_backup {
        None => true,
        Some(b) => py::lt(
            py::item(b, "updated")?,
            &json!(stamp - int(policy, "max_backup_age")),
        )?,
    };
    if overdue {
        alerts.push(json!(["backup_overdue"]));
    } else if py::truthy(deep)
        && let Some(b) = latest_backup
    {
        let output = match py::item(b, "output")? {
            Value::String(o) => o.clone(),
            _ => return Err(Error::raised("TypeError")),
        };
        let target = PathBuf::from(py::path_arg(&output)?);
        let unavailable = !fs::metadata(&target).is_ok_and(|m| m.is_file())
            || fs::symlink_metadata(&target).is_ok_and(|m| m.file_type().is_symlink())
            || !py::eq(&s(&checksum(&target)?), py::item(b, "sha256")?);
        if unavailable {
            alerts.push(json!(["backup_unavailable", py::item(b, "id")?]));
        }
    }
    for tool in ["git", "docker", "age", "openssl"] {
        if which(tool).is_none() {
            alerts.push(json!(["missing_tool", tool]));
        }
    }
    let mut report = Map::new();
    report.insert("alerts".into(), Value::Array(alerts));
    report.insert("last_scheduler_cycle".into(), latest.unwrap_or(Value::Null));
    report.insert("runs".into(), json!(runs));
    report.insert("terminal".into(), json!(terminals));
    if !history.is_empty() {
        report.insert("historical".into(), Value::Array(history));
    }
    // Not an alert: the factory is well, and alerts hold up its updates.
    let mut blind = Vec::new();
    for p in c.all("project")? {
        for row in super::blind_checks::of(py::get(&p, "policy", &json!({}))?)? {
            blind.push(py::merge(&row, json!({"project": py::item(&p, "id")?})));
        }
    }
    if !blind.is_empty() {
        report.insert("never_pass".into(), Value::Array(blind));
    }
    report.insert("machine".into(), super::machine_room::report(c)?);
    Ok(report)
}

/// `c.put(..., expected)` with a request value: `None` skips the check, anything that cannot equal
/// an integer revision is stale.
fn expected(v: &Value) -> Option<i64> {
    match v {
        Value::Null => None,
        Value::Bool(b) => Some(i64::from(*b)),
        Value::Number(n) => match n.as_i64() {
            Some(i) => Some(i),
            None => {
                let f = n.as_f64().unwrap_or(f64::NAN);
                if f.fract() == 0.0 && f.abs() < 9.0e18 {
                    Some(f as i64)
                } else {
                    Some(i64::MIN)
                }
            }
        },
        _ => Some(i64::MIN),
    }
}

/// `set(a) <= allowed`.
fn keys_within(a: &Value, allowed: &[&str]) -> bool {
    a.as_object()
        .is_some_and(|m| m.keys().all(|k| allowed.contains(&k.as_str())))
}

/// `monitor(c, op, a)`: `schedule.record`, `health.configure`, `health.refresh` and `health`.
pub fn monitor(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    if op == "schedule.record" {
        return schedule(c, a);
    }
    let mut settings: Vec<&str> = DEFAULTS.iter().map(|(k, _, _)| *k).collect();
    if op == "health.configure" {
        settings.push("expected");
        require(keys_within(a, &settings), "UNKNOWN_SETTING", "")?;
        let policy = limits(c, a)?;
        let rev = expected(py::get(a, "expected", &json!(0))?);
        return c.put("health_policy", "limits", &policy, rev);
    }
    if op == "health.refresh" {
        require(keys_within(a, &["deep"]), "USE_CONFIGURED_LIMITS", "")?;
    }
    let mut policy = limits(c, a)?;
    let mut measured = None;
    if op == "health" && c.observe_storage && int(&policy, "max_bytes") == 0 {
        // The directory walk only reports usage. Keep the shared authority fence but let the
        // scheduler write. Read the ledger and its matching telemetry together after reacquiring
        // the transaction.
        c.unlock()?;
        let walked = measure(c);
        c.lock()?;
        let walked = walked?;
        let instance = c.need("system", "instance")?;
        require(
            py::eq(py::item(&instance, "uuid")?, &s(&c.instance)),
            "wrong_instance",
            "",
        )?;
        policy = limits(c, a)?;
        let synchronized = int(&policy, "max_bytes") != 0 && walked.1.is_empty();
        // A newly configured ceiling needs a synchronized measurement.
        measured = if synchronized { None } else { Some(walked) };
    }
    let mut space = pressure(c, &policy, op == "health.refresh", true, measured)?;
    let deep = py::get(a, "deep", &json!(false))?.clone();
    let mut report = investigate(c, &policy, &deep)?;
    let extra = space.shift_remove("alerts").unwrap_or(json!([]));
    if let Some(Value::Array(alerts)) = report.get_mut("alerts") {
        alerts.extend(extra.as_array().cloned().unwrap_or_default());
    }
    let free = space.get("free").cloned().unwrap_or(Value::Null);
    report.insert("storage".into(), Value::Object(space));
    report.insert("free".into(), free);
    report.insert("policy".into(), Value::Object(policy));
    report.insert("time".into(), json!(now()));
    report.insert("load".into(), loadavg()?);
    if py::truthy(py::get(a, "heartbeat", &Value::Null)?) {
        let path = match py::item(a, "heartbeat")? {
            Value::String(p) => PathBuf::from(super::ops_writer::pathlib_str(
                py::path_arg(p)?.to_str().unwrap_or_default(),
            )),
            _ => return Err(Error::raised("TypeError")),
        };
        let count = report
            .get("alerts")
            .and_then(Value::as_array)
            .map_or(0, Vec::len);
        let marker = json!({"schema": 1, "source": hash(&s(&c.instance))?, "time": now(),
                            "alert_count": count});
        let link = fs::symlink_metadata(&path).is_ok_and(|m| m.file_type().is_symlink());
        if path.exists() || link {
            let ok = fs::metadata(&path).is_ok_and(|m| m.is_file())
                && !link
                && fs::metadata(&path).map_err(os)?.len() <= 1024
                && {
                    let bytes = fs::read(&path).map_err(os)?;
                    let doc = py::json::loads(&bytes).map_err(|e| match e {
                        py::json::Loads::Invalid(name) => Error::raised(name),
                        py::json::Loads::Unrepresentable => {
                            Error::new(FALLBACK, "unrepresentable heartbeat")
                        }
                    })?;
                    py::eq(py::get(&doc, "source", &Value::Null)?, &marker["source"])
                };
            require(ok, "UNOWNED_HEARTBEAT", "")?;
        }
        let text = canonical(&marker).map_err(|_| Error::raised("ValueError"))?;
        write(&path, text.as_bytes(), false)?;
    }
    Ok(Value::Object(report))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn emergency_reports_match_python() {
        // Python 3.14 with shutil.disk_usage patched to report `free`.
        assert_eq!(emergency_report("health", 262_144), None);
        assert_eq!(
            emergency_report("tick", 1),
            Some(
                json!({"state": "held", "reason": "storage_pressure", "journal_available": false})
            )
        );
        let r = emergency_report("health", 1000).unwrap();
        assert_eq!(r["alerts"], json!([["low_disk"], ["journal_unavailable"]]));
        assert_eq!(
            r["storage"],
            json!({"paused": true, "automatic": true, "free": 1000})
        );
    }
}
