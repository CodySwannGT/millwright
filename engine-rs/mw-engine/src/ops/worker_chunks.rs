//! Port of `engine/worker_chunks.py`: a resumable offline checkout. Persist an inventory, never a
//! second source copy. Helper-only: `worker_transfer` (`checkout`, `read`, `current`) and
//! `worker_capacity` (`ceiling`, `preflight`) call it.
//!
//! `git.prepare` is reached with `crate::call`. `read` compares the lease with the wall clock
//! (`time.time()`), as Python does.

use super::{delivery_inputs, economy, work};
use crate::py;
use mw_core::{canonical, sha256_hex};
use mw_store::{Error, FALLBACK, Store, require};
use serde_json::{Map, Value, json};
use std::ffi::CString;
use std::fs::File;
use std::io::{Read, Seek, SeekFrom};
use std::os::fd::FromRawFd;
use std::os::unix::fs::MetadataExt;

pub const PART: i64 = 2 << 20;
pub const INDEX_LIMIT: i64 = 4 << 20;

fn at<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::at(v, key)
}

fn get(v: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get_opt(v, key)?.cloned().unwrap_or(Value::Null))
}

fn eq(a: &Value, b: &Value) -> bool {
    py::eq(a, b)
}

fn canon(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

fn need(c: &Store, kind: &str, id: &Value) -> Result<Value, Error> {
    c.need_value(kind, id)
}

fn put(c: &Store, kind: &str, id: &Value, data: &Value) -> Result<Value, Error> {
    let (Value::String(id), Value::Object(map)) = (id, data) else {
        return Err(Error::new(FALLBACK, "non-text record id"));
    };
    c.put(kind, id, map, None)
}

/// `c.read(h)` of a stored artifact named by a value.
fn read_artifact(c: &Store, h: &Value) -> Result<Vec<u8>, Error> {
    match h {
        Value::String(h) => c.read_artifact(h),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `json.loads(bytes)`.
fn loads(data: &[u8]) -> Result<Value, Error> {
    match py::json::loads(data) {
        Ok(v) => Ok(v),
        Err(py::json::Loads::Invalid(name)) => Err(Error::raised(name)),
        Err(py::json::Loads::Unrepresentable) => Err(Error::new(FALLBACK, "unrepresentable JSON")),
    }
}

// ---- Calls into other modules --------------------------------------------------------------------

fn agents_qualified(c: &mut Store, worker: &Value) -> Result<Value, Error> {
    work::agents_qualified(c, worker)
}

fn agents_launch_budget(c: &mut Store, x: &Value, spec: &Value) -> Result<Value, Error> {
    super::agents::launch_budget(c, x, spec)
}

/// `agents.workspace_tree(w)`: `{name: [sha, executable]}`.
fn agents_workspace_tree(w: &Value) -> Result<Value, Error> {
    super::agents::workspace_tree(w, None)
}

fn agents_restore(c: &mut Store, t: &Value, w: &Value) -> Result<(), Error> {
    super::agents::restore(c, t, w)
}

/// `ops_health.limits(c, a)`.
pub fn ops_health_limits(c: &mut Store, a: &Value) -> Result<Value, Error> {
    Ok(Value::Object(super::ops_health::limits(c, a)?))
}

/// `ops_health.pressure(c, policy)`.
pub fn ops_health_pressure(c: &mut Store, policy: &Value) -> Result<Value, Error> {
    let Value::Object(policy) = policy else {
        return Err(Error::raised("TypeError"));
    };
    Ok(Value::Object(super::ops_health::pressure(
        c, policy, false, false, None,
    )?))
}

// ---- The checkout -------------------------------------------------------------------------------

/// `ceiling(project, requested)`: the approved transfer size in bytes.
pub fn ceiling(project: &Value, requested: &Value) -> Result<i64, Error> {
    let policy = at(project, "policy")?;
    let approved = get(policy, "worker_transfer_mib")?;
    let mib = |v: &Value| -> Option<i64> {
        if is_int(v) {
            v.as_i64().filter(|n| (1..=96).contains(n))
        } else {
            None
        }
    };
    let approved = mib(&approved);
    require(approved.is_some(), "transfer_not_enabled", "")?;
    let requested = mib(requested);
    require(requested.is_some(), "transfer_limit", "")?;
    let (approved, requested) = (approved.unwrap_or(0), requested.unwrap_or(0));
    let limit = delivery_inputs::limits(policy)?.0;
    Ok((approved.min(requested) << 20).min(limit))
}

/// The running state of `preflight(entries, limit, storage)`'s loop.
#[derive(Default)]
struct Sizing {
    rows: Vec<Value>,
    size: i64,
}

impl Sizing {
    /// One entry: `size += length; require(size <= limit, "transfer_limit")`.
    fn add(&mut self, row: &delivery_inputs::Row, limit: &Value) -> Result<(), Error> {
        let (_, name, mode, _, length) = row;
        self.size += length;
        require(py::le(&json!(self.size), limit)?, "transfer_limit", "")?;
        self.rows
            .push(json!([name, length, "0".repeat(64), mode & 0o111 != 0]));
        Ok(())
    }

    fn finish(self, storage: &Value) -> Result<i64, Error> {
        let (rows, size) = (self.rows, self.size);
        let placeholder = "0".repeat(64);
        let blocks = vec![json!(placeholder); py::floordiv(size + PART - 1, PART) as usize];
        let meta = canon(
            &json!({"version": 1, "files": rows, "total": size, "part": PART,
                                 "blocks": blocks}),
        )?
        .len() as i64;
        require(meta <= INDEX_LIMIT, "transfer_limit", "")?;
        // The checkout also has Git metadata. Measure actual usage after checkout.
        require(py::lt(&json!(size + meta), storage)?, "storage_budget", "")?;
        Ok(size)
    }
}

/// `preflight(entries, limit, storage)`: the source bytes of the approved pins, checked before an
/// independent worktree exists.
pub fn preflight(
    entries: &[delivery_inputs::Row],
    limit: i64,
    storage: &Value,
) -> Result<i64, Error> {
    // Every SHA-256 is the same length. Size the exact manifest representation
    // from the approved Git pins before creating an independent worktree.
    let mut sizing = Sizing::default();
    let limit = json!(limit);
    for row in entries {
        sizing.add(row, &limit)?;
    }
    sizing.finish(storage)
}

/// `preflight(delivery_inputs.entries(project, pins, git), limit, storage)`. Python's generator is
/// consumed lazily, so a size refusal comes before any later entry's own check, as here.
pub fn preflight_source(
    project: &Value,
    pins: &Value,
    git: &mut delivery_inputs::Git,
    limit: &Value,
    storage: &Value,
) -> Result<i64, Error> {
    let mut sizing = Sizing::default();
    delivery_inputs::entries(project, pins, git, &mut |_, row| sizing.add(&row, limit))?;
    sizing.finish(storage)
}

pub fn permitted(c: &mut Store, ticket: &Value) -> Result<Value, Error> {
    require(c.role == "worker", "worker_token_required", "")?;
    let actor = Value::String(c.actor.clone());
    agents_qualified(c, &actor)?;
    let project = need(c, "project", at(ticket, "project")?)?;
    let workers = py::get_default(at(&project, "policy")?, "workers", &json!([]))?.clone();
    let ok = py::within(&workers, &actor)?
        && py::within(
            at(&c.need("worker", &c.actor)?, "roles")?,
            at(ticket, "role")?,
        )?
        && super::ticket_start::portable(c, &project, ticket)?;
    require(ok, "denied", "")?;
    require(
        !py::truthy(at(&c.need("system", "instance")?, "paused")?),
        "paused",
        "",
    )?;
    let limits = ops_health_limits(c, &json!({}))?;
    let pressure = ops_health_pressure(c, &limits)?;
    require(
        !py::truthy(at(&pressure, "alerts")?),
        "storage_pressure",
        "",
    )?;
    Ok(project)
}

/// `current(c, args)`: the worker's live lease and its checkout, as `(attempt, workspace)`.
pub fn current(c: &mut Store, args: &Value) -> Result<(Value, Value), Error> {
    require(c.role == "worker", "worker_token_required", "")?;
    let x = need(c, "attempt", at(args, "attempt")?)?;
    let ok = eq(at(&x, "worker")?, &json!(c.actor))
        && eq(at(&x, "fence")?, at(args, "fence")?)
        && py::truthy(&get(&x, "manifest")?)
        && eq(at(&x, "manifest")?, at(args, "manifest")?)
        && eq(at(&x, "state")?, &json!("active"))
        && !py::truthy(&get(&x, "launched")?);
    require(ok, "stale_attempt", "")?;
    let t = need(c, "ticket", at(&x, "ticket")?)?;
    let ok =
        eq(at(&t, "state")?, &json!("implementing")) && eq(&get(&t, "attempt")?, at(&x, "id")?);
    require(ok, "stale_attempt", "")?;
    permitted(c, &t)?;
    let lease = work::current(c, at(&t, "id")?)?;
    require(eq(at(&lease, "id")?, at(&x, "id")?), "stale_attempt", "")?;
    let spec = loads(&read_artifact(c, at(&x, "context")?)?)?;
    agents_launch_budget(c, &x, &spec)?;
    let w = need(c, "workspace", at(&x, "id")?)?;
    let ok = !py::truthy(&get(&w, "removed")?)
        && !py::truthy(&get(&w, "storage")?)
        && eq(at(&w, "ticket")?, at(&t, "id")?);
    require(ok, "workspace_changed", "")?;
    Ok((x, w))
}

/// `os.open(path, flags, dir_fd=dir)`.
fn open_at(dir: Option<i32>, path: &str, flags: i32) -> Result<i32, Error> {
    let name = CString::new(path).map_err(|_| Error::raised("ValueError"))?;
    // SAFETY: `name` is a valid C string and `dir` an open descriptor (or AT_FDCWD).
    #[allow(unsafe_code)]
    let fd = unsafe { libc::openat(dir.unwrap_or(libc::AT_FDCWD), name.as_ptr(), flags) };
    if fd < 0 {
        return Err(py::os_error(&std::io::Error::last_os_error()));
    }
    Ok(fd)
}

fn close(fd: i32) {
    // SAFETY: `fd` was opened here and is closed once.
    #[allow(unsafe_code)]
    unsafe {
        libc::close(fd);
    }
}

/// `source_file(paths, name, executable)`: open one checked inventory name without following links,
/// including intermediate checkout directories.
pub fn source_file(paths: &Value, name: &str, executable: bool) -> Result<File, Error> {
    // Only names from the controller's checked inventory. Open each component
    // without following links, including intermediate checkout directories.
    let mut parts = name.split('/');
    let repo = parts.next().unwrap_or_default();
    let names: Vec<&str> = parts.collect();
    let ok = !names.is_empty()
        && names
            .iter()
            .all(|n| !matches!(*n, "" | "." | ".." | ".git"));
    require(ok, "unsafe_file", "")?;
    let flags = libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_CLOEXEC;
    let root = match py::value::getitem(paths, repo)? {
        Value::String(x) => x.clone(),
        _ => return Err(Error::raised("TypeError")),
    };
    let mut directory = open_at(None, &root, flags | libc::O_DIRECTORY)?;
    let opened = (|| -> Result<i32, Error> {
        for item in &names[..names.len() - 1] {
            let sub = open_at(Some(directory), item, flags | libc::O_DIRECTORY)?;
            close(directory);
            directory = sub;
        }
        open_at(
            Some(directory),
            names[names.len() - 1],
            flags | libc::O_NONBLOCK,
        )
    })();
    close(directory);
    let fd = opened?;
    // SAFETY: `fd` is a freshly opened descriptor owned by the returned File.
    #[allow(unsafe_code)]
    let file = unsafe { File::from_raw_fd(fd) };
    let info = file.metadata().map_err(|e| py::os_error(&e))?;
    let regular = info.mode() & crate::pylib::modes::S_IFMT == crate::pylib::modes::S_IFREG;
    if !regular || info.nlink() != 1 || (info.mode() & 0o111 != 0) != executable {
        drop(file);
        return Err(Error::new("workspace_changed", ""));
    }
    Ok(file)
}

/// `stream.read(n)`: up to `n` bytes, fewer only at the end.
fn read_up_to(file: &mut File, n: u64) -> Result<Vec<u8>, Error> {
    let mut data = Vec::new();
    file.take(n)
        .read_to_end(&mut data)
        .map_err(|e| py::os_error(&e))?;
    Ok(data)
}

/// `[sha, executable]` of one inventory entry.
fn entry(v: &Value) -> Result<(Value, bool), Error> {
    match v {
        Value::Array(pair) if pair.len() == 2 => Ok((pair[0].clone(), py::truthy(&pair[1]))),
        Value::Array(_) => Err(Error::raised("ValueError")),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `inventory(w, limit)`: scan with the same private-file, link, count and content rules as inline
/// pulls, and return the canonical manifest bytes.
pub fn inventory(w: &Value, limit: i64) -> Result<Vec<u8>, Error> {
    // Scan with the same private-file, link, count and content rules as inline pulls.
    let tree = agents_workspace_tree(w)?;
    let Value::Object(tree) = tree else {
        return Err(Error::raised("AttributeError"));
    };
    let mut names: Vec<&String> = tree.keys().collect();
    names.sort();
    let (mut rows, mut hashes) = (Vec::new(), Vec::new());
    let mut tail: Vec<u8> = Vec::new();
    let mut total = 0i64;
    let part = PART as usize;
    for name in names {
        let (sha, mode) = entry(&tree[name])?;
        let mut stream = source_file(at(w, "paths")?, name, mode)?;
        let size = stream.metadata().map_err(|e| py::os_error(&e))?.len() as i64;
        total += size;
        require(total <= limit, "transfer_limit", "")?;
        let data = read_up_to(&mut stream, size as u64 + 1)?;
        drop(stream);
        require(
            data.len() as i64 == size && eq(&json!(sha256_hex(&data)), &sha),
            "workspace_changed",
            "",
        )?;
        rows.push(json!([name, size, sha, mode]));
        for chunk in data.chunks(part) {
            tail.extend_from_slice(chunk);
            if tail.len() >= part {
                hashes.push(json!(sha256_hex(&tail[..part])));
                tail.drain(..part);
            }
        }
    }
    if !tail.is_empty() {
        hashes.push(json!(sha256_hex(&tail)));
    }
    let raw = canon(
        &json!({"version": 1, "files": rows, "total": total, "part": PART,
                            "blocks": hashes}),
    )?
    .into_bytes();
    require(raw.len() as i64 <= INDEX_LIMIT, "transfer_limit", "")?;
    Ok(raw)
}

pub fn checkout(c: &mut Store, a: &Value) -> Result<Value, Error> {
    require(c.role == "worker", "worker_token_required", "")?;
    let ok = match a {
        Value::Object(m) => {
            m.len() == 3
                && ["ticket", "expected", "mib"]
                    .iter()
                    .all(|k| m.contains_key(*k))
                && is_int(&m["expected"])
        }
        _ => false,
    };
    require(ok, "invalid_transfer", "")?;
    let ticket = need(c, "ticket", at(a, "ticket")?)?;
    let project = permitted(c, &ticket)?;
    let maximum = ceiling(&project, at(a, "mib")?)?;
    let actor = json!(c.actor);
    let x = work::claim(
        c,
        &json!({"ticket": at(&ticket, "id")?, "expected": at(a, "expected")?, "worker": actor}),
        false,
        false,
    )?;
    let route = at(&x, "route")?.clone();
    let profile = need(c, "profile", at(&route, "profile")?)?;
    require(
        eq(at(&profile, "provider")?, &json!("offline")),
        "denied",
        "",
    )?;
    let storage = at(at(&route, "limits")?, "storage")?.clone();
    let limit = if py::lt(&storage, &json!(maximum))? {
        storage.clone()
    } else {
        json!(maximum)
    };
    // Inputs Rust cannot hold exactly go to Python before `git.prepare` writes a checkout.
    let bound = limit
        .as_i64()
        .ok_or_else(|| Error::new(FALLBACK, "non-integer transfer limit"))?;
    let xid = match at(&x, "id")? {
        Value::String(id) => id.clone(),
        _ => return Err(Error::new(FALLBACK, "non-text attempt id")),
    };
    let w = crate::call(
        c,
        "git.prepare",
        &json!({"ticket": at(&ticket, "id")?, "attempt": at(&x, "id")?, "chunk_limit": limit}),
    )?;
    if py::truthy(&get(&ticket, "checkpoint")?) {
        agents_restore(c, &ticket, &w)?;
    }
    let raw = inventory(&w, bound)?;
    let peak = economy::check_storage(c, &xid, at(&w, "paths")?)?;
    let used = py::add(&peak, &json!(raw.len()))?;
    require(py::le(&used, &storage)?, "storage_budget", "")?;
    let manifest = c.blob(&raw)?;
    let booked = c.need("reservation", &xid)?;
    put(
        c,
        "reservation",
        &json!(xid),
        &py::merge(&booked, json!({"peak_storage": used})),
    )?;
    let fresh = need(c, "ticket", at(&ticket, "id")?)?;
    work::transition(
        c,
        &fresh,
        "implementing",
        &json!("remote worker acquired"),
        json!({}),
    )?;
    let mut brief = loads(&read_artifact(c, at(&x, "context")?)?)?;
    let budget = agents_launch_budget(c, &x, &brief)?;
    brief["budget"] = budget.clone();
    put(
        c,
        "attempt",
        &json!(xid),
        &py::merge(&x, json!({"transfer_budget": budget, "manifest": manifest})),
    )?;
    let result = json!({
        "attempt": xid, "fence": at(&x, "fence")?, "expires": at(&budget, "expires")?,
        "context": brief, "manifest": manifest, "limit": limit, "bases": at(&w, "bases")?,
    });
    current(c, &result)?;
    Ok(result)
}

/// `block(paths, manifest, number)`: one verified part of the checkout, base64 encoded.
pub fn block(paths: &Value, manifest: &Value, number: &Value) -> Result<String, Error> {
    let blocks = py::iterate(at(manifest, "blocks")?)?;
    let n = number
        .as_i64()
        .filter(|n| is_int(number) && *n >= 0 && (*n as usize) < blocks.len());
    require(n.is_some(), "invalid_range", "")?;
    let n = n.unwrap_or(0);
    let start = n * PART;
    let total = at(manifest, "total")?;
    let end = py::Num::of(total)?;
    let py::Num::Int(total) = end else {
        return Err(Error::new(FALLBACK, "non-integer manifest total"));
    };
    let end = total.min(start + PART);
    let (mut pos, mut data) = (0i64, Vec::new());
    for row in py::iterate(at(manifest, "files")?)? {
        let Value::Array(fields) = &row else {
            return Err(Error::raised("TypeError"));
        };
        let [name, length, _, mode] = fields.as_slice() else {
            return Err(Error::raised("ValueError"));
        };
        let length = length
            .as_i64()
            .filter(|_| is_int(length))
            .ok_or_else(|| Error::new(FALLBACK, "non-integer file length"))?;
        let nxt = pos + length;
        if nxt > start && length != 0 {
            let Value::String(name) = name else {
                return Err(Error::raised("AttributeError"));
            };
            let mut stream = source_file(paths, name, py::truthy(mode))?;
            let size = stream.metadata().map_err(|e| py::os_error(&e))?.len() as i64;
            require(size == length, "workspace_changed", "")?;
            let left = 0.max(start - pos);
            stream
                .seek(SeekFrom::Start(left as u64))
                .map_err(|e| py::os_error(&e))?;
            let want = end.min(nxt) - pos - left;
            data.extend(read_up_to(&mut stream, want.max(0) as u64)?);
        }
        pos = nxt;
        if pos >= end {
            break;
        }
    }
    let ok = data.len() as i64 == end - start && eq(&json!(sha256_hex(&data)), &blocks[n as usize]);
    require(ok, "workspace_changed", "")?;
    Ok(super::replay_bundle::b64encode(&data))
}

pub fn read(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let ok = match a {
        Value::Object(m) => {
            m.len() == 4
                && ["attempt", "fence", "manifest", "index"]
                    .iter()
                    .all(|k| m.contains_key(*k))
        }
        _ => false,
    };
    require(ok, "invalid_transfer", "")?;
    let (x, w) = current(c, a)?;
    let manifest = loads(&read_artifact(c, at(&x, "manifest")?)?)?;
    let index = at(a, "index")?.clone();
    let result = if eq(&index, &json!("manifest")) {
        manifest
    } else if eq(&index, &json!("ready")) {
        let mut expected = Map::new();
        for row in py::iterate(at(&manifest, "files")?)? {
            let Value::Array(fields) = &row else {
                return Err(Error::raised("TypeError"));
            };
            let [name, _, sha, mode] = fields.as_slice() else {
                return Err(Error::raised("ValueError"));
            };
            let Value::String(name) = name else {
                return Err(Error::new(FALLBACK, "non-text manifest name"));
            };
            expected.insert(name.clone(), json!([sha, mode]));
        }
        require(
            eq(&agents_workspace_tree(&w)?, &Value::Object(expected)),
            "workspace_changed",
            "",
        )?;
        json!({"verified": true})
    } else {
        json!({"data": block(at(&w, "paths")?, &manifest, &index)?})
    };
    let now = SystemTimeValue::wall();
    let ok = py::le(at(&x, "started")?, &now)?
        && py::lt(&now, at(at(&x, "transfer_budget")?, "expires")?)?;
    require(ok, "stale_attempt", "")?;
    let Value::Object(result) = result else {
        return Err(Error::raised("TypeError"));
    };
    let mut out = Map::new();
    out.insert("attempt".into(), at(&x, "id")?.clone());
    out.insert("manifest".into(), at(&x, "manifest")?.clone());
    out.insert("index".into(), index);
    for (k, v) in result {
        // `dict(..., **result)` refuses a repeated keyword.
        if out.contains_key(&k) {
            return Err(Error::raised("TypeError"));
        }
        out.insert(k, v);
    }
    Ok(Value::Object(out))
}

/// `time.time()` as a value.
struct SystemTimeValue;

impl SystemTimeValue {
    fn wall() -> Value {
        let t = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs_f64())
            .unwrap_or(0.0);
        json!(t)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ceiling_and_preflight_match_python() {
        // Vectors recorded with Python 3.14: worker_chunks.ceiling and worker_chunks.preflight.
        let project = json!({"policy": {"worker_transfer_mib": 3}});
        assert_eq!(ceiling(&project, &json!(2)).unwrap(), 2 << 20);
        assert_eq!(ceiling(&project, &json!(50)).unwrap(), 3 << 20);
        let e = ceiling(&json!({"policy": {}}), &json!(2)).unwrap_err();
        assert_eq!(e.code, "transfer_not_enabled");
        let e = ceiling(&json!({"policy": {"worker_transfer_mib": true}}), &json!(2)).unwrap_err();
        assert_eq!(e.code, "transfer_not_enabled");
        let e = ceiling(&project, &json!(97)).unwrap_err();
        assert_eq!(e.code, "transfer_limit");
        let e = ceiling(&project, &json!(2.0)).unwrap_err();
        assert_eq!(e.code, "transfer_limit");
        let rows: Vec<delivery_inputs::Row> = vec![
            (json!("/m"), "app/a.py".into(), 0o100644, vec![], 10),
            (
                json!("/m"),
                "app/run.sh".into(),
                0o100755,
                vec![],
                5_000_000,
            ),
        ];
        assert_eq!(
            preflight(&rows, 6 << 20, &json!(100_000_000)).unwrap(),
            5_000_010
        );
        let e = preflight(&rows, 1 << 20, &json!(100_000_000)).unwrap_err();
        assert_eq!(e.code, "transfer_limit");
        let e = preflight(&rows, 6 << 20, &json!(5_000_010)).unwrap_err();
        assert_eq!(e.code, "storage_budget");
        // size 5000010 + meta 450 bytes must stay below the storage limit.
        assert_eq!(
            preflight(&rows, 6 << 20, &json!(5_000_461)).unwrap(),
            5_000_010
        );
        let e = preflight(&rows, 6 << 20, &json!(5_000_460)).unwrap_err();
        assert_eq!(e.code, "storage_budget");
    }
}
