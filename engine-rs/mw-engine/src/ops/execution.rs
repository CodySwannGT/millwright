//! Port of `engine/execution.py`: controller verification providers. Policy filters before
//! preference, independently of inference.
//!
//! Every module it calls is in Rust.

use super::Owner;
use crate::py;
use mw_core::{canonical, digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, require, safe};
use serde_json::{Map, Value, json};
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use std::time::{Instant, SystemTime, UNIX_EPOCH};

pub const OWNER: Owner = Owner {
    module: "execution",
    ops: &[
        "execution.plan",
        "execution.configure",
        "execution.sandbox",
        "execution.compare",
    ],
    calls: &[],
    handle,
};

/// `CAPABILITIES`, in Python's dict order.
pub const CAPABILITIES: &[(&str, &[&str])] = &[
    ("docker", &["offline", "clean_workspace"]),
    (
        "firecracker",
        &[
            "offline",
            "clean_workspace",
            "private_daemon",
            "separate_kernel",
            "fresh_vm",
        ],
    ),
];

fn capability(name: &str) -> Option<&'static [&'static str]> {
    CAPABILITIES
        .iter()
        .find(|(n, _)| *n == name)
        .map(|(_, caps)| *caps)
}

fn known(name: &str) -> bool {
    CAPABILITIES.iter().any(|(_, caps)| caps.contains(&name))
}

fn default_settings() -> Value {
    json!({"providers": ["docker"]})
}

fn key_error() -> Error {
    Error::raised("KeyError")
}

fn item<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    match d {
        Value::Object(m) => m.get(key).ok_or_else(key_error),
        _ => Err(Error::raised("TypeError")),
    }
}

fn get<'a>(d: &'a Value, key: &str, default: &'a Value) -> Result<&'a Value, Error> {
    match d {
        Value::Object(m) => Ok(m.get(key).unwrap_or(default)),
        _ => Err(Error::raised("AttributeError")),
    }
}

fn has(d: &Value, key: &str) -> bool {
    match d {
        Value::Object(m) => m.contains_key(key),
        Value::Array(a) => a.iter().any(|x| x == key),
        _ => false,
    }
}

fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn storage(e: rusqlite::Error) -> Error {
    Error::new("storage", e.to_string())
}

fn user_version(c: &Store) -> Result<i64, Error> {
    c.db()
        .query_row("pragma user_version", [], |r| r.get(0))
        .map_err(storage)
}

/// `c.need(kind, value)` for any JSON value, as sqlite3 binds it.
fn need_value(c: &Store, kind: &str, id: &Value) -> Result<Value, Error> {
    match id {
        Value::String(s) => c.need(kind, s),
        // sqlite3 binds these as numbers, which can match text keys by affinity: leave to Python.
        Value::Number(_) | Value::Bool(_) | Value::Null => {
            Err(Error::new(FALLBACK, "non-text key"))
        }
        _ => Err(Error::raised("ProgrammingError")),
    }
}

pub fn validate(settings: &Value, ticket: bool) -> Result<(), Error> {
    let valid: &[&str] = if ticket {
        &["requires"]
    } else {
        &["providers", "requires", "max_seconds", "max_memory_mib"]
    };
    let ok = match settings {
        Value::Object(m) => !m.is_empty() && m.keys().all(|k| valid.contains(&k.as_str())),
        _ => false,
    };
    require(ok, "invalid_execution", "")?;
    for (key, providers) in [("providers", true), ("requires", false)] {
        if let Some(names) = settings.get(key) {
            let ok = match names {
                Value::Array(list) if !list.is_empty() => {
                    let strs: Option<Vec<&str>> = list
                        .iter()
                        .map(|n| match n.as_str() {
                            Some(s)
                                if (providers && capability(s).is_some())
                                    || (!providers && known(s)) =>
                            {
                                Some(s)
                            }
                            _ => None,
                        })
                        .collect();
                    strs.is_some_and(|mut s| {
                        let n = s.len();
                        s.sort();
                        s.dedup();
                        s.len() == n
                    })
                }
                _ => false,
            };
            require(ok, "invalid_execution", key)?;
        }
    }
    for (key, floor, maximum) in [("max_seconds", 1, 300), ("max_memory_mib", 6, 3072)] {
        if let Some(v) = settings.get(key) {
            let ok = is_int(v) && v.as_i64().is_some_and(|n| floor <= n && n <= maximum);
            require(ok, "invalid_execution", key)?;
        }
    }
    Ok(())
}

pub fn protect(c: &mut Store) -> Result<(), Error> {
    // Old readers would silently ignore mandatory isolation on new work.
    if user_version(c)? < 3 {
        c.db()
            .execute_batch("pragma user_version=3")
            .map_err(storage)?;
    }
    Ok(())
}

/// Only factory approval can raise the reader version needed for rollback and recovery.
pub fn require_configured(c: &mut Store) -> Result<(), Error> {
    let registration = config(c)?;
    let approved = py::truthy(get(&registration, "approval", &Value::Null)?);
    require(
        approved && user_version(c)? >= 3,
        "execution_not_configured",
        "approve execution.configure on this factory first",
    )
}

pub fn local(c: &mut Store) -> Result<String, Error> {
    let worker = c.need("worker", "local")?;
    let none = Value::Null;
    let system = c.need("system", "instance")?;
    dig(&json!([
        c.instance,
        item(&worker, "generation")?,
        get(&worker, "qualified", &none)?,
        get(&worker, "fingerprint", &none)?,
        item(&worker, "slots")?,
        item(&system, "slots")?,
    ]))
}

/// A Python OSError subclass name for an I/O failure.
fn os_error(e: &std::io::Error) -> Error {
    let name = match e.kind() {
        std::io::ErrorKind::NotFound => "FileNotFoundError",
        std::io::ErrorKind::PermissionDenied => "PermissionError",
        std::io::ErrorKind::IsADirectory => "IsADirectoryError",
        std::io::ErrorKind::NotADirectory => "NotADirectoryError",
        std::io::ErrorKind::AlreadyExists => "FileExistsError",
        _ => "OSError",
    };
    Error::raised(name)
}

/// `fnmatch("execution*.*", name)`, case-sensitive as `PosixPath.glob`.
fn implementation_file(name: &str) -> bool {
    name.strip_prefix("execution")
        .is_some_and(|rest| rest.contains('.'))
}

pub fn implementation(c: &Store) -> Result<String, Error> {
    let root = c.root.join("engine");
    let mut files: Vec<PathBuf> = Vec::new();
    for entry in std::fs::read_dir(&root).map_err(|e| os_error(&e))? {
        let entry = entry.map_err(|e| os_error(&e))?;
        if entry.file_name().to_str().is_some_and(implementation_file) {
            files.push(entry.path());
        }
    }
    for name in [
        "delivery_checks.py",
        "delivery_inputs.py",
        "core.py",
        "quality_assets.py",
    ] {
        files.push(root.join(name));
    }
    let mut hashes = Map::new();
    for path in files {
        let bytes = std::fs::read(&path).map_err(|e| os_error(&e))?;
        let name = path
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_default();
        hashes.insert(name, json!(sha256_hex(&bytes)));
    }
    dig(&Value::Object(hashes))
}

pub fn config(c: &Store) -> Result<Value, Error> {
    Ok(c.get("execution", "local")?
        .unwrap_or_else(|| json!({"rev": 0, "settings": default_settings()})))
}

pub fn requested(c: &Store, a: &Value) -> Result<Value, Error> {
    let allowed = ["settings", "expected", "approve"];
    let keys_ok = a
        .as_object()
        .is_some_and(|m| m.keys().all(|k| allowed.contains(&k.as_str())));
    let expected = a.get("expected").unwrap_or(&Value::Null);
    let ok = keys_ok && is_int(expected) && py::eq(expected, item(&config(c)?, "rev")?);
    require(ok, "stale_revision", "")?;
    let settings = a.get("settings").cloned().unwrap_or(Value::Null);
    validate(&settings, false)?;
    Ok(settings)
}

fn providers_of(settings: &Value) -> Result<Value, Error> {
    Ok(get(settings, "providers", &json!([]))?.clone())
}

pub fn preview(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let settings = requested(c, a)?;
    let worker = local(c)?;
    let implementation = implementation(c)?;
    let version = user_version(c)?;
    let scope = json!({
        "instance": c.instance, "settings": settings, "expected": a["expected"],
        "worker": worker, "implementation": implementation,
        "minimum_reader": version.max(3),
    });
    let mut scope = scope;
    if has(&providers_of(&settings)?, "firecracker") {
        let kit = match super::execution_firecracker::seal() {
            Ok(kit) => kit,
            Err(e) if py::raised(&e, "OSError") => {
                return Err(Error::new(
                    "executor_unavailable",
                    "install the offline kit on a qualified Linux host",
                ));
            }
            Err(e) => return Err(e),
        };
        scope["kit"] = kit;
        scope["qualification_seconds"] = json!(90);
        scope["guest_memory_mib"] = json!(1536);
        scope["guest_vcpus"] = json!(1);
    }
    Ok(scope)
}

/// The qualification boot of a firecracker `configure`: a fresh guest must prove its isolation and
/// echo a one-time challenge. Returns the guest's evidence.
fn qualify(c: &mut Store, scope: &Value) -> Result<Value, Error> {
    use super::delivery_checks as checks;
    use super::execution_firecracker as fc;
    let tmp = fc::temporary_directory("tmp")?;
    let package = c.root.clone();
    let body = (|| -> Result<Value, Error> {
        let path = tmp.join("input.tar");
        let challenge = mw_store::uid();
        let archive = checks::tar(&[("probe".to_string(), 0o444, challenge.as_bytes().to_vec())])?;
        std::fs::write(&path, archive).map_err(|e| os_error(&e))?;
        let argv = json!([
            "python3",
            "-ISc",
            "import os,pathlib,socket\n\
             assert os.getuid()==65534 and os.statvfs('/').f_flag & os.ST_RDONLY\n\
             assert [n for _,n in socket.if_nameindex()]==['lo']\n\
             assert not pathlib.Path('/var/run/docker.sock').exists()\n\
             root = pathlib.Path('/sys/fs/cgroup')\n\
             assert (root/'pids.max').read_text().strip()=='64'\n\
             assert (root/'memory.max').read_text().strip()=='536870912'\n\
             quota,period=map(int,(root/'cpu.max').read_text().split())\n\
             assert quota==period and quota>0\n\
             print('MW_OK ' + open('probe').read())"
        ]);
        let mut guard = |_artifact: &str| -> Result<(), Error> {
            let ok = !busy(c)?
                && py::eq(item(scope, "worker")?, &json!(local(c)?))
                && py::eq(item(scope, "expected")?, item(&config(c)?, "rev")?)
                && py::eq(item(scope, "implementation")?, &json!(implementation(c)?));
            require(ok, "superseded", "")
        };
        let (rc, text, probe) = fc::launch(
            &package,
            item(scope, "kit")?,
            &path,
            &json!({}),
            &argv,
            &json!("."),
            b"",
            Instant::now() + std::time::Duration::from_secs(90),
            Some(&mut guard),
        )?;
        let lines = py::splitlines(&text);
        let last = lines.last().copied();
        require(
            rc == 0 && last == Some(format!("MW_OK {challenge}").as_str()),
            "qualification_failed",
            "",
        )?;
        Ok(probe)
    })();
    // TemporaryDirectory's cleanup runs last; its failure replaces any earlier outcome.
    std::fs::remove_dir_all(&tmp).map_err(|e| os_error(&e))?;
    body
}

pub fn busy(c: &Store) -> Result<bool, Error> {
    let row: Option<i64> = c
        .db()
        .query_row(
            "select 1 from records where kind in ('attempt','proof') \
             and json_extract(data, '$.state') in ('active','running') limit 1",
            [],
            |r| r.get(0),
        )
        .map(Some)
        .or_else(|e| match e {
            rusqlite::Error::QueryReturnedNoRows => Ok(None),
            e => Err(storage(e)),
        })?;
    Ok(row.is_some())
}

pub fn configure(c: &mut Store, a: &Value) -> Result<Value, Error> {
    requested(c, a)?;
    let approving = has(a, "approve");
    if approving {
        require(!busy(c)?, "busy", "")?;
    }
    // Avoid retaining the controller writer while hashing the guest image or booting.
    c.unlock()?;
    let unlocked = (|| -> Result<Result<(Value, Value), Value>, Error> {
        let scope = preview(c, a)?;
        let sha = dig(&scope)?;
        if !approving {
            return Ok(Err(
                json!({"scope": scope, "approve": sha, "applied": false}),
            ));
        }
        require(py::eq(&a["approve"], &json!(sha)), "approval_changed", "")?;
        let probe = if has(&scope, "kit") {
            qualify(c, &scope)?
        } else {
            json!({})
        };
        Ok(Ok((scope, probe)))
    })();
    // finally: c.lock()
    let relocked = c.lock();
    let (scope, probe) = match unlocked {
        Ok(Ok(done)) => {
            relocked?;
            done
        }
        Ok(Err(preview)) => {
            relocked?;
            return Ok(preview);
        }
        Err(e) => {
            relocked?;
            return Err(e);
        }
    };
    let same = py::eq(&scope["worker"], &json!(local(c)?))
        && py::eq(&scope["implementation"], &json!(implementation(c)?))
        && py::eq(&scope["expected"], item(&config(c)?, "rev")?);
    require(same, "superseded", "")?;
    require(!busy(c)?, "busy", "")?;
    if has(&scope, "kit") {
        let host = super::execution_firecracker::host()?;
        require(
            json!(host) == *item(item(&scope, "kit")?, "host")?,
            "superseded",
            "",
        )?;
    }
    protect(c)?;
    let record = py::merge(&scope, json!({"approval": a["approve"], "probe": probe}));
    let expected = a["expected"]
        .as_i64()
        .ok_or_else(|| Error::new(FALLBACK, "expected outside 64 bits"))?;
    c.put(
        "execution",
        "local",
        record.as_object().unwrap_or(&Map::new()),
        Some(expected),
    )
}

/// `delivery_inputs.limits(policy)`: source bytes, memory MiB and scratch MiB.
fn limits(policy: &Value) -> Result<(i64, i64, i64), Error> {
    super::delivery_inputs::limits(policy)
}

/// `delivery_checks.image(policy) != delivery_checks.PYTHON`.
fn custom_image(policy: &Value) -> Result<bool, Error> {
    Ok(super::delivery_checks::image(policy)? != super::delivery_checks::PYTHON)
}

/// `min(a, b, ...)`: the first of the smallest, by Python ordering.
fn min_value(values: &[Value]) -> Result<Value, Error> {
    let mut best = values[0].clone();
    for v in &values[1..] {
        match py::cmp(v, &best) {
            Some(std::cmp::Ordering::Less) => best = v.clone(),
            Some(_) => {}
            None => return Err(Error::raised("TypeError")),
        }
    }
    Ok(best)
}

/// Return a stable decision suitable for proof keys. Never start a process here.
pub fn plan(c: &mut Store, project: &Value, ticket: Option<&Value>) -> Result<Value, Error> {
    if let Some(t) = ticket.filter(|t| py::truthy(t)) {
        require(
            py::eq(item(t, "project")?, item(project, "id")?),
            "wrong_project",
            "",
        )?;
    }
    let registration = config(c)?;
    let factory = item(&registration, "settings")?.clone();
    let policy = item(project, "policy")?.clone();
    let empty = json!({});
    let choices = get(&policy, "execution", &empty)?.clone();
    let ticket_or = ticket
        .filter(|t| py::truthy(t))
        .cloned()
        .unwrap_or(json!({}));
    let request = get(&ticket_or, "execution", &empty)?.clone();
    validate(&factory, false)?;
    if has(&policy, "execution") {
        validate(&choices, false)?;
    }
    if has(&ticket_or, "execution") {
        validate(&request, true)?;
    }
    let mut needed: Vec<String> = Vec::new();
    for s in [&factory, &choices, &request] {
        let list = get(s, "requires", &json!([]))?.clone();
        for n in list.as_array().cloned().unwrap_or_default() {
            let n = n
                .as_str()
                .ok_or_else(|| Error::raised("TypeError"))?
                .to_string();
            if !needed.contains(&n) {
                needed.push(n);
            }
        }
    }
    needed.sort();
    let enabled = get(&factory, "providers", &default_settings()["providers"])?.clone();
    let allowed = get(&choices, "providers", &enabled)?.clone();
    let mut order: Vec<String> = Vec::new();
    let list = |v: &Value| -> Result<Vec<String>, Error> {
        v.as_array()
            .ok_or_else(|| Error::raised("TypeError"))?
            .iter()
            .map(|x| {
                x.as_str()
                    .map(String::from)
                    .ok_or_else(|| Error::raised("TypeError"))
            })
            .collect()
    };
    let (enabled_names, allowed_names) = (list(&enabled)?, list(&allowed)?);
    for name in allowed_names
        .iter()
        .chain(enabled_names.iter())
        .cloned()
        .chain(CAPABILITIES.iter().map(|(n, _)| n.to_string()))
    {
        if !order.contains(&name) {
            order.push(name);
        }
    }
    let timeout = get(&policy, "timeout", &json!(90))?.clone();
    // Match the check runner, which has always accepted a fractional project timeout.
    let finite = match &timeout {
        Value::Number(n) if n.is_f64() => n.as_f64().is_some_and(f64::is_finite),
        v => is_int(v),
    };
    require(
        finite && py::cmp(&timeout, &json!(0)) == Some(std::cmp::Ordering::Greater),
        "invalid_resource_limit",
        "",
    )?;
    let seconds = min_value(&[
        timeout,
        json!(300),
        get(&factory, "max_seconds", &json!(300))?.clone(),
        get(&choices, "max_seconds", &json!(300))?.clone(),
    ])?;
    let (size, memory, scratch) = limits(&policy)?;
    let ceiling = min_value(&[
        get(&factory, "max_memory_mib", &json!(3072))?.clone(),
        get(&choices, "max_memory_mib", &json!(3072))?.clone(),
    ])?;
    let mut reasons = Map::new();
    let mut eligible: Vec<String> = Vec::new();
    for name in &order {
        let mut why: Vec<String> = Vec::new();
        if !py::truthy(item(&c.need("worker", "local")?, "enabled")?) {
            why.push("worker_disabled".into());
        }
        if !enabled_names.contains(name) {
            why.push("disabled".into());
        }
        if !allowed_names.contains(name) {
            why.push("project_policy".into());
        }
        if py::cmp(&json!(memory), &ceiling) == Some(std::cmp::Ordering::Greater) {
            why.push("memory".into());
        }
        let caps = capability(name).ok_or_else(key_error)?;
        for key in &needed {
            if !caps.contains(&key.as_str()) {
                why.push(format!("missing:{key}"));
            }
        }
        if name == "firecracker" && why.is_empty() {
            let product = py::truthy(get(&policy, "product", &Value::Null)?);
            if product
                || custom_image(&policy)?
                || memory > 512
                || size > 128 << 20
                || scratch > 196
            {
                why.push("unsupported_workload".into());
            }
            if !available(c, &registration)? {
                why.push("requalify".into());
            }
        }
        if why.is_empty() {
            eligible.push(name.clone());
        } else {
            reasons.insert(name.clone(), json!(why));
        }
    }
    let capabilities: Map<String, Value> = CAPABILITIES
        .iter()
        .map(|(k, v)| (k.to_string(), json!(v)))
        .collect();
    let worker = local(c)?;
    Ok(json!({
        "scope": "local_checks", "selected": eligible.first(), "eligible": eligible,
        "blocked": reasons, "requires": needed, "capabilities": capabilities,
        "revision": item(&registration, "rev")?, "seconds": seconds, "memory_mib": memory,
        "policy": dig(&policy)?, "worker": worker, "registration": dig(&registration)?,
        "project": item(project, "id")?, "project_revision": item(project, "rev")?,
        "ticket": get(&ticket_or, "id", &Value::Null)?,
        "ticket_version": get(&ticket_or, "version", &json!(0))?,
        "ticket_requirements": dig(&request)?,
    }))
}

/// Whether the registered firecracker kit still matches this host. Errors read as unavailable.
pub fn available(c: &mut Store, registration: &Value) -> Result<bool, Error> {
    let attempt = (|| -> Result<bool, Error> {
        let none = Value::Null;
        let empty = json!({});
        if !py::truthy(get(registration, "kit", &none)?) {
            return Ok(false);
        }
        let probe = get(registration, "probe", &empty)?;
        if get(probe, "clean", &none)? != &json!(true) {
            return Ok(false);
        }
        if !py::eq(item(registration, "worker")?, &json!(local(c)?)) {
            return Ok(false);
        }
        if !py::eq(
            item(registration, "implementation")?,
            &json!(implementation(c)?),
        ) {
            return Ok(false);
        }
        let host = super::execution_firecracker::host()?;
        Ok(json!(host) == *item(item(registration, "kit")?, "host")?)
    })();
    match attempt {
        // except (Error, OSError): core.Error and OSError subclasses read as unavailable.
        Err(e) if e.code != FALLBACK && (e.exception.is_none() || is_os_error(&e)) => Ok(false),
        other => other,
    }
}

fn is_os_error(e: &Error) -> bool {
    e.exception.as_deref().is_some_and(|n| {
        matches!(
            n,
            "OSError"
                | "FileNotFoundError"
                | "PermissionError"
                | "IsADirectoryError"
                | "NotADirectoryError"
                | "FileExistsError"
        )
    })
}

pub fn resolve(
    c: &mut Store,
    project: &Value,
    ticket: Option<&Value>,
) -> Result<Option<Value>, Error> {
    let ticket_or = ticket
        .filter(|t| py::truthy(t))
        .cloned()
        .unwrap_or(json!({}));
    if has(item(project, "policy")?, "execution")
        || has(&ticket_or, "execution")
        || py::truthy(item(&config(c)?, "rev")?)
    {
        return plan(c, project, ticket).map(Some);
    }
    Ok(None)
}

pub fn attach(
    c: &mut Store,
    mut spec: Value,
    project: &Value,
    ticket: Option<&Value>,
) -> Result<Value, Error> {
    if let Some(choice) = resolve(c, project, ticket)?.filter(py::truthy) {
        let selected = py::truthy(item(&choice, "selected")?);
        spec["execution"] = choice;
        if !selected {
            item(&spec, "conflicts")?;
            spec["conflicts"]
                .as_array_mut()
                .ok_or_else(|| Error::raised("AttributeError"))?
                .push(json!("execution_requirements"));
        }
    }
    Ok(spec)
}

pub fn current(c: &mut Store, decision: &Value) -> Result<(Value, Option<Value>), Error> {
    let p = need_value(c, "project", item(decision, "project")?)?;
    let t = if py::truthy(item(decision, "ticket")?) {
        Some(need_value(c, "ticket", &decision["ticket"])?)
    } else {
        None
    };
    let fresh = plan(c, &p, t.as_ref())?;
    let t_or = t.clone().unwrap_or(json!({}));
    let none = Value::Null;
    let ok = py::eq(&fresh, decision)
        && py::truthy(item(decision, "selected")?)
        && !py::truthy(get(&t_or, "hold", &none)?)
        && !py::contains(
            &json!(["cancelled", "rejected"]),
            get(&t_or, "state", &none)?,
        );
    require(ok, "superseded", "")?;
    Ok((p, t))
}

/// `adapter(name)`: installed code only. Policy cannot name a plugin, path or shell.
fn adapter(name: &str) -> Result<(), Error> {
    match name {
        "docker" | "firecracker" => Ok(()),
        _ => Err(Error::new("execution_requirements", "")),
    }
}

/// `dispatch`'s `guard(artifact)`: the same artifact, decision, study idleness and budget.
fn guard(
    c: &mut Store,
    choice: &Value,
    expected: &str,
    study: Option<&Study>,
    lease: Option<&(Value, Value)>,
    until: f64,
    artifact: &str,
) -> Result<(), Error> {
    require(artifact == expected, "artifact_changed", "")?;
    current(c, choice)?;
    if study.is_some() {
        let ok = !busy(c)? && !py::truthy(item(&c.need("system", "instance")?, "paused")?);
        require(ok, "busy", "")?;
    } else if let Some((tid, sid)) = lease {
        let slot = super::work::current(c, tid)?;
        require(py::eq(item(&slot, "id")?, sid), "stale_attempt", "")?;
    }
    require(monotonic() < until, "budget_exhausted", "")
}

/// `time.monotonic()`: seconds on a clock that never goes back.
pub fn monotonic() -> f64 {
    static START: OnceLock<Instant> = OnceLock::new();
    START.get_or_init(Instant::now).elapsed().as_secs_f64() + 1.0
}

/// `time.time()`.
fn wall() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// A disposable study: its provider and monotonic deadline.
pub struct Study {
    pub provider: String,
    pub deadline: f64,
}

/// Common boundary for registered commands, JSON observations and disposable experiments.
#[allow(clippy::too_many_arguments)]
pub fn dispatch(
    c: &mut Store,
    choice: &Value,
    path: &Path,
    policy: &Value,
    argv: &Value,
    cwd: &Value,
    stdin: &[u8],
    study: Option<&Study>,
) -> Result<(i64, String, Value), Error> {
    let (project, ticket) = current(c, choice)?;
    let provider = match study {
        None => py::str(item(choice, "selected")?),
        Some(s) => s.provider.clone(),
    };
    require(
        py::contains(item(choice, "eligible")?, &json!(provider))
            && py::eq(policy, item(&project, "policy")?),
        "execution_requirements",
        "",
    )?;
    let started = monotonic();
    let seconds = item(choice, "seconds")?
        .as_f64()
        .ok_or_else(|| Error::raised("TypeError"))?;
    let mut until = started + seconds;
    // `(ticket["id"], slot["id"])` of the lease the check runs under, if any.
    let mut lease: Option<(Value, Value)> = None;
    if let Some(s) = study {
        until = until.min(s.deadline);
    } else if let Some(t) = ticket
        .as_ref()
        .filter(|t| t.get("attempt").is_some_and(py::truthy))
    {
        let tid = item(t, "id")?.clone();
        let slot = super::work::current(c, &tid)?;
        let clock = monotonic();
        let expires = py::Num::of(item(&slot, "expires")?)?.float();
        let limit = clock + expires - wall();
        if limit < until {
            until = limit;
        }
        lease = Some((tid, item(&slot, "id")?.clone()));
    }
    require(until > started, "budget_exhausted", "")?;
    // Stored artifacts already have a trusted content ID. Never derive a new authority from a
    // reread of possibly changed bytes. Transient baselines are built in a private directory and
    // pinned before copying.
    let expected = if path.parent() == Some(c.home.join("artifacts").as_path()) {
        require(!path.is_symlink(), "artifact_changed", "")?;
        let name = path
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_default();
        c.read_artifact(&name)?;
        name
    } else {
        sha256_hex(&std::fs::read(path).map_err(|e| os_error(&e))?)
    };
    let mut receipt = json!({"provider": provider, "decision": dig(choice)?, "artifact": expected,
                             "request": mw_store::uid(), "at": mw_store::now()});
    guard(
        c,
        choice,
        &expected,
        study,
        lease.as_ref(),
        until,
        &expected,
    )?;
    let registration = config(c)?;
    require(
        py::eq(&json!(dig(&registration)?), item(choice, "registration")?),
        "superseded",
        "",
    )?;
    let kit = if provider == "firecracker" {
        item(&registration, "kit")?.clone()
    } else {
        Value::Null
    };
    adapter(&provider)?;
    let deadline =
        Instant::now() + std::time::Duration::from_secs_f64((until - monotonic()).max(0.0));
    let package = c.root.clone();
    let (rc, log, mut details) = {
        let mut check =
            |artifact: &str| guard(c, choice, &expected, study, lease.as_ref(), until, artifact);
        if provider == "docker" {
            super::execution_docker::launch(
                &kit,
                path,
                policy,
                argv,
                cwd,
                stdin,
                deadline,
                Some(&mut check),
            )?
        } else {
            super::execution_firecracker::launch(
                &package,
                &kit,
                path,
                policy,
                argv,
                cwd,
                stdin,
                deadline,
                Some(&mut check),
            )?
        }
    };
    if let Some(stderr) = details
        .as_object_mut()
        .and_then(|m| m.shift_remove("stderr"))
    {
        receipt["stderr"] = stderr;
    }
    if provider == "firecracker" {
        receipt["guest"] = details;
    } else {
        receipt["engine"] = item(&details, "engine")?.clone();
    }
    guard(
        c,
        choice,
        &expected,
        study,
        lease.as_ref(),
        until,
        &expected,
    )?;
    receipt["elapsed"] = json!(monotonic() - started);
    receipt["clean"] = json!(true);
    Ok((rc, log, receipt))
}

/// Run one registered check through the selected provider, or the default runner without a choice.
pub fn run(
    c: &mut Store,
    spec: &Value,
    path: &Path,
    policy: &Value,
    check: &Value,
    study: Option<&Study>,
) -> Result<Value, Error> {
    run_at(c, spec, path, policy, check, study, &Value::Null)
}

/// `run(..., place=place)`: with a place, each command of the check runs on that machine.
pub fn run_at(
    c: &mut Store,
    spec: &Value,
    path: &Path,
    policy: &Value,
    check: &Value,
    study: Option<&Study>,
    place: &Value,
) -> Result<Value, Error> {
    use super::delivery_checks as checks;
    let none = Value::Null;
    let choice = get(spec, "execution", &none)?.clone();
    let package = c.root.clone();
    if py::truthy(place) {
        require(
            !py::truthy(&choice) && study.is_none(),
            "execution_requirements",
            "",
        )?;
        let grant = item(&c.need_value("reach", place)?, "grant")?.clone();
        let store: &Store = c;
        let there = |t: &super::reach::There| super::reach::check(store, place, path, t);
        let result = {
            let mut execute = |argv: &Value, cwd: &Value| -> Result<(i64, String), Error> {
                checks::launch(
                    path,
                    policy,
                    argv,
                    cwd,
                    checks::Launch {
                        there: Some(&there),
                        ..checks::Launch::default()
                    },
                )
            };
            checks::test_command(&package, path, policy, check, Some(&mut execute))?
        };
        return Ok(py::merge(&result, json!({"place": place, "grant": grant})));
    }
    if !py::truthy(&choice) {
        require(
            study.is_none() && !py::truthy(item(&config(c)?, "rev")?) && !has(policy, "execution"),
            "superseded",
            "",
        )?;
        return checks::test_command(&package, path, policy, check, None);
    }
    let mut receipt = Map::new();
    let result = {
        let mut execute = |argv: &Value, cwd: &Value| -> Result<(i64, String), Error> {
            let (rc, log, evidence) = dispatch(c, &choice, path, policy, argv, cwd, b"", study)?;
            if let Value::Object(m) = evidence {
                receipt.extend(m);
            }
            Ok((rc, log))
        };
        checks::test_command(&package, path, policy, check, Some(&mut execute))?
    };
    Ok(py::merge(&result, json!({"execution": receipt})))
}

/// One cold command against a verified candidate. No writes returned to the workspace.
pub fn sandbox(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let none = Value::Null;
    let cmd = a.get("argv").unwrap_or(&none);
    let keys_ok = a.as_object().is_some_and(|m| {
        m.keys()
            .all(|k| matches!(k.as_str(), "candidate" | "argv" | "approve"))
    });
    let argv_ok = match cmd {
        Value::Array(list) if !list.is_empty() && list.len() <= 128 => {
            list.iter()
                .all(|x| x.as_str().is_some_and(|s| !s.contains('\0')))
                && list[0].as_str().is_some_and(|s| !s.is_empty())
                && canonical(cmd).is_ok_and(|t| py::len(&t) < 32768)
        }
        _ => false,
    };
    require(keys_ok && argv_ok, "invalid_argv", "")?;
    let candidate = match a.get("candidate") {
        Some(Value::String(s)) => {
            safe(s)?;
            s.clone()
        }
        _ => return Err(Error::new("invalid_id", "")),
    };
    let run = c.need("proof", &candidate)?;
    let choice = get(item(&run, "plan")?, "execution", &none)?.clone();
    let ok = py::truthy(&choice)
        && get(&run, "passed", &none)? == &json!(true)
        && item(&run, "verifier")? == &json!(c.instance)
        && item(&run, "state")? == "passed";
    require(ok, "proof_required", "")?;
    let (project, ticket) = current(c, &choice)?;
    let ok = py::eq(item(&run, "project")?, item(&project, "id")?)
        && match &ticket {
            Some(t) if py::truthy(t) => py::eq(item(t, "id")?, item(&run, "ticket")?),
            _ => false,
        };
    require(ok, "superseded", "")?;
    let artifact = item(item(&run, "manifest")?, "artifact")?.clone();
    require(
        py::contains(item(&run, "evidence")?, &artifact),
        "proof_required",
        "",
    )?;
    let scope = json!({
        "instance": c.instance, "verification": item(&run, "run")?, "project": item(&project, "id")?,
        "artifact": artifact, "execution": choice, "command": dig(cmd)?, "disposable": true,
    });
    let sha = dig(&scope)?;
    if !has(a, "approve") {
        return Ok(json!({"scope": scope, "approve": sha, "executed": false}));
    }
    require(py::eq(&a["approve"], &json!(sha)), "approval_changed", "")?;
    super::execution_study::idle(c)?;
    let path = c.home.join("artifacts").join(
        artifact
            .as_str()
            .ok_or_else(|| Error::raised("TypeError"))?,
    );
    c.unlock()?;
    let outcome = (|| {
        let policy = item(&project, "policy")?;
        let study = Study {
            provider: py::str(item(&choice, "selected")?),
            deadline: monotonic()
                + item(&choice, "seconds")?
                    .as_f64()
                    .ok_or_else(|| Error::raised("TypeError"))?,
        };
        dispatch(
            c,
            &choice,
            &path,
            policy,
            cmd,
            &json!("."),
            b"",
            Some(&study),
        )
    })();
    c.lock()?;
    let (rc, log, receipt) = outcome?;
    current(c, &choice)?;
    let ok = py::eq(
        item(&c.need("proof", text_id(item(&run, "id")?)?)?, "rev")?,
        item(&run, "rev")?,
    ) && py::eq(item(&receipt, "artifact")?, &artifact);
    require(ok, "superseded", "")?;
    let request = text_id(item(&receipt, "request")?)?.to_string();
    let observation = c.put(
        "execution_experiment",
        &request,
        py::merge(&scope, json!({"receipt": receipt, "rc": rc}))
            .as_object()
            .ok_or_else(|| Error::raised("TypeError"))?,
        None,
    )?;
    Ok(json!({
        "experiment": observation, "executed": true, "output": py::slice(&log, Some(-4000), None),
        "evidence_for_release": false,
    }))
}

/// A record key read from stored data: text, or Python's sqlite3 binding (left to Python).
fn text_id(v: &Value) -> Result<&str, Error> {
    match v {
        Value::String(s) => Ok(s),
        Value::Array(_) | Value::Object(_) => Err(Error::raised("ProgrammingError")),
        _ => Err(Error::new(FALLBACK, "non-text key")),
    }
}

/// Serialize owner experiments and qualification across the interval the controller releases its
/// SQLite writer, without blocking a health read, pause, or an ordinary controller transaction.
fn owner_slot<T>(c: &mut Store, body: impl FnOnce(&mut Store) -> T) -> Result<T, Error> {
    let file = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(c.home.join(".execution.lock"))
        .map_err(|e| os_error(&e))?;
    match file.try_lock() {
        Ok(()) => {}
        Err(std::fs::TryLockError::WouldBlock) => return Err(Error::new("busy", "")),
        Err(std::fs::TryLockError::Error(e)) => return Err(os_error(&e)),
    }
    let result = body(c);
    drop(file);
    Ok(result)
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    require(c.role == c.actor && c.actor == "owner", "denied", "")?;
    if has(a, "approve") {
        return owner_slot(c, |c| invoke(c, op, a))?;
    }
    invoke(c, op, a)
}

pub fn invoke(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    match op {
        "execution.configure" => configure(c, a),
        "execution.plan" => {
            let keys: Vec<&String> = a
                .as_object()
                .ok_or_else(|| Error::raised("TypeError"))?
                .keys()
                .collect();
            require(
                keys.len() == 1 && (keys[0] == "project" || keys[0] == "ticket"),
                "invalid_execution",
                "",
            )?;
            let t = match a.get("ticket") {
                Some(id) => Some(need_value(c, "ticket", id)?),
                None => None,
            };
            let project_id = match &t {
                Some(t) if py::truthy(t) => item(t, "project")?.clone(),
                _ => a["project"].clone(),
            };
            let p = need_value(c, "project", &project_id)?;
            plan(c, &p, t.as_ref())
        }
        "execution.sandbox" => sandbox(c, a),
        "execution.compare" => super::execution_study::compare(c, a),
        _ => Err(Error::new("unknown_operation", "")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validate_matches_python() {
        // execution.validate(...) outcomes from Python 3.14: (settings, ticket, error code/message).
        let cases = [
            (json!({"providers": ["docker"]}), false, None),
            (
                json!({"requires": ["fresh_vm", "offline"], "max_seconds": 300}),
                false,
                None,
            ),
            (json!({"requires": ["offline"]}), true, None),
            (json!({}), false, Some(("invalid_execution", ""))),
            (json!([]), false, Some(("invalid_execution", ""))),
            (
                json!({"providers": ["docker"]}),
                true,
                Some(("invalid_execution", "")),
            ),
            (json!({"bogus": 1}), false, Some(("invalid_execution", ""))),
            (
                json!({"providers": []}),
                false,
                Some(("invalid_execution", "providers")),
            ),
            (
                json!({"providers": ["docker", "docker"]}),
                false,
                Some(("invalid_execution", "providers")),
            ),
            (
                json!({"providers": ["offline"]}),
                false,
                Some(("invalid_execution", "providers")),
            ),
            (
                json!({"requires": ["docker"]}),
                false,
                Some(("invalid_execution", "requires")),
            ),
            (
                json!({"max_seconds": 0}),
                false,
                Some(("invalid_execution", "max_seconds")),
            ),
            (
                json!({"max_seconds": 300.0}),
                false,
                Some(("invalid_execution", "max_seconds")),
            ),
            (
                json!({"max_seconds": true}),
                false,
                Some(("invalid_execution", "max_seconds")),
            ),
            (
                json!({"max_memory_mib": 5}),
                false,
                Some(("invalid_execution", "max_memory_mib")),
            ),
            (json!({"max_memory_mib": 3072}), false, None),
        ];
        for (settings, ticket, want) in cases {
            let got = validate(&settings, ticket)
                .err()
                .map(|e| (e.code, e.message));
            let want = want.map(|(c, m)| (c.to_string(), m.to_string()));
            assert_eq!(got, want, "{settings} {ticket}");
        }
    }

    #[test]
    fn implementation_files() {
        for (name, ok) in [
            ("execution.py", true),
            ("execution_boot.sh", true),
            ("execution", false),
            ("executions", false),
            ("Execution.py", false),
            ("x_execution.py", false),
        ] {
            assert_eq!(implementation_file(name), ok, "{name}");
        }
    }

    #[test]
    fn min_keeps_the_first_of_equals() {
        assert_eq!(
            min_value(&[json!(300.0), json!(300), json!(301)]).unwrap(),
            json!(300.0)
        );
        assert_eq!(
            min_value(&[json!(90), json!(300), json!(30)]).unwrap(),
            json!(30)
        );
    }
}
