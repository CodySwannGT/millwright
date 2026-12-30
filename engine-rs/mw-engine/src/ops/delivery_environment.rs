//! Port of `engine/delivery_environment.py`: policy-owned environment adapters. Only verified,
//! disposable inputs cross this boundary.
//!
//! `delivery.handle` serves `DELIVERY_ENVIRONMENT` by calling this module's `handle`, so it owns
//! those operations here. `INSPECT`, `PROBE`, `INIT` and `CLOCK` are payloads that run inside the
//! pinned image; they stay Python and are kept byte for byte (`probe` digests are stored).
//!
//! Calls into modules not in Rust yet are `pending`: `delivery_readiness.contract` (every plan
//! that passes its own checks) and `delivery.inspection_plan` (`operation.plan` for checks).
//! Elapsed times use the monotonic clock, as Python's `time.monotonic()`.

use super::Owner;
use super::delivery_checks as checks;
use super::execution;
use crate::py;
use mw_core::{canonical, digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, now, require, uid};
use serde_json::{Map, Value, json};
use std::time::Instant;

pub const OWNER: Owner = Owner {
    module: "delivery_environment",
    ops: &[
        "operation.plan",
        "environment.plan",
        "environment.prepare",
        "environment.reset",
        "environment.attest",
        "environment.native",
        "environment.stop",
    ],
    calls: &[],
    handle,
};

/// `ORCHARD_COUNTS`, in Python's dict order.
pub fn orchard_counts() -> Value {
    json!({
        "visit.sqlite": {"stock": 256, "orders": 0, "booking": 0, "outbox": 0, "events": 0},
        "visit.sqlite.sink": {"notices": 0},
        "visit.sqlite.pay": {"charges": 0, "callbacks": 0, "log": 0},
    })
}

// This code runs only inside the pinned image. The signed app does not supply its own verdict.
pub const INSPECT: &str = r##"
import hashlib,json,sqlite3,tarfile,os,sys
from pathlib import Path

def observe(spec, expected_processes):
    other=[p for p in os.listdir('/proc') if p.isdecimal() and int(p) not in (1,os.getpid())]
    if len(other)!=expected_processes:raise RuntimeError('unexpected processes')
    files=set()
    with tarfile.open('/input.tar') as tf:
        for m in tf:
            path=Path('/tmp/app')/m.name
            if not path.is_file() or path.is_symlink() or path.read_bytes()!=tf.extractfile(m).read():
                raise RuntimeError('source drift')
            files.add(path)
    for p in Path('/tmp/app').rglob('*'):
        if p.is_symlink() or (not p.is_dir() and p not in files):
            raise RuntimeError('unexpected source')
    expected={'app',*spec}
    if {p.name for p in Path('/tmp').iterdir()}!=expected:
        raise RuntimeError('unregistered state')
    out={}
    for filename,tables in spec.items():
        p=Path('/tmp')/filename
        if not p.is_file() or p.is_symlink():raise RuntimeError('missing database')
        db=sqlite3.connect('file:'+str(p)+'?mode=ro',uri=True)
        db.execute('PRAGMA trusted_schema=OFF')
        names={x[0] for x in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if names!=set(tables) or db.execute('PRAGMA quick_check').fetchone()[0]!='ok':
            raise RuntimeError('schema drift')
        counts={t:db.execute('SELECT count(*) FROM "' + t + '"').fetchone()[0] for t in tables}
        if filename=='visit.sqlite':
            rows=db.execute('SELECT sku,n,cents FROM stock ORDER BY sku').fetchall()
            if rows!=[(i,100,i+100) for i in range(256)]:raise RuntimeError('stock drift')
        db.close()
        out[filename]=dict(counts=counts,sha256=hashlib.sha256(p.read_bytes()).hexdigest())
    return dict(files=len(files),databases=out,artifact=hashlib.sha256(Path('/input.tar').read_bytes()).hexdigest(),
        interfaces=sorted(x.name for x in Path("/sys/class/net").iterdir() if x.is_dir() and int((x/"flags").read_text(),16)&1),uid=os.getuid(),sqlite=sqlite3.sqlite_version)
"##;

/// `PROBE`: the independent observation, fed the expected counts on stdin.
pub fn probe() -> String {
    format!("{INSPECT}\nprint(json.dumps(observe(json.load(sys.stdin), 1)))\n")
}

pub const INIT: &str = r##"
import sqlite3,sys,time
db=sqlite3.connect('/tmp/fixture.sqlite')
db.executescript(sys.argv[1])
db.close()
time.sleep(86400)
"##;

// Explicit Python wall clock. Never adjust the host or interfere with
// monotonic time, controller deadlines, leases or transport timeouts.
pub const CLOCK: &str = r##"
import datetime as dt, os, sys, time, runpy
stamp = int(sys.argv.pop(1))
time.time = lambda: float(stamp)
time.time_ns = lambda: stamp * 10**9
class DateTime(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(stamp, tz)
    @classmethod
    def utcnow(cls):
        return cls.fromtimestamp(stamp, dt.timezone.utc).replace(tzinfo=None)
    @classmethod
    def today(cls):
        return cls.now()
class Date(dt.date):
    @classmethod
    def today(cls):
        return cls.fromtimestamp(stamp)
dt.datetime, dt.date = DateTime, Date
sys.argv.pop(0)
if sys.argv[0] == '-c':
    code = sys.argv.pop(1)
    exec(compile(code, '<clock-command>', 'exec'), {'__name__': '__main__'})
else:
    runpy.run_path(sys.argv[0], run_name='__main__')
"##;

fn s(v: &str) -> Value {
    Value::String(v.to_string())
}

fn strings(items: &[&str]) -> Vec<String> {
    items.iter().map(|x| (*x).to_string()).collect()
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn text(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

/// A stored string field used as a key or name; anything else is a TypeError in Python.
fn as_str(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

/// `type(x) is int`, for integers JSON can carry.
fn int(v: &Value) -> Option<i128> {
    match v {
        Value::Number(n) => n
            .as_i64()
            .map(i128::from)
            .or_else(|| n.as_u64().map(i128::from)),
        _ => None,
    }
}

/// `json.loads(text)` of a container's report. Reports Rust cannot hold exactly go to Python; the
/// commands before them only read container state.
fn loads(raw: &str) -> Result<Value, Error> {
    py::json::loads_str(raw).map_err(|e| match e {
        py::json::Loads::Invalid(name) => Error::raised(name),
        py::json::Loads::Unrepresentable => Error::new(FALLBACK, "unrepresentable report"),
    })
}

/// `x in container` where Python raises TypeError for a container that is not one.
fn within(container: &Value, x: &str) -> Result<bool, Error> {
    match container {
        Value::Object(_) | Value::Array(_) | Value::String(_) => Ok(py::contains(container, &s(x))),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `len(x)` for a JSON value.
fn length(v: &Value) -> Result<usize, Error> {
    match v {
        Value::Array(a) => Ok(a.len()),
        Value::Object(m) => Ok(m.len()),
        Value::String(t) => Ok(py::len(t)),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `checks.cmd(*args, ...)` with Python's defaults (`timeout=60`, `check=True`).
fn cmd(args: Vec<String>, stdin: &[u8], timeout: f64, check: bool) -> Result<(i64, String), Error> {
    checks::cmd(&args, stdin, timeout, None, check, None)
}

pub fn with_clock(command: &[String], stamp: Option<i64>) -> Result<Vec<String>, Error> {
    let Some(stamp) = stamp else {
        return Ok(command.to_vec());
    };
    require(
        command.len() >= 2
            && (command[0] == "python" || command[0] == "python3")
            && (!command[1].starts_with('-') || (command[1] == "-c" && command.len() >= 3)),
        "unsupported_clock_command",
        "",
    )?;
    let mut out = strings(&["python3", "-Bc", CLOCK]);
    out.push(stamp.to_string());
    out.extend(command[1..].iter().cloned());
    Ok(out)
}

/// Fixture capabilities shared by experimental environments and protected starts.
pub fn capabilities(adapter: &Value, cfg: &Value, baseline: &Value) -> Result<Vec<String>, Error> {
    let mut supplied = strings(&["source", "reset", "attest"]);
    if py::eq(adapter, &s("orchard")) {
        supplied.extend(strings(&["sqlite", "seed", "http", "queue", "sink"]));
    } else if py::eq(adapter, &s("sqlite")) {
        supplied.extend(strings(&["sqlite", "empty"]));
        if py::truthy(py::get(cfg, "seed", &Value::Null)?) && !py::eq(baseline, &s("empty")) {
            supplied.push("seed".into());
        }
    }
    Ok(supplied)
}

/// `delivery_readiness.contract(policy)`.
fn delivery_readiness_contract(_policy: &Value) -> Result<Value, Error> {
    Err(crate::pending("delivery_readiness.contract"))
}

/// `delivery.inspection_plan(c, task)`.
fn delivery_inspection_plan(_c: &mut Store, _task: &Value) -> Result<Value, Error> {
    Err(crate::pending("delivery.inspection_plan"))
}

/// `re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", name)`.
fn table_name(name: &str) -> bool {
    let mut chars = name.chars();
    chars
        .next()
        .is_some_and(|c| c.is_ascii_alphabetic() || c == '_')
        && chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
}

pub fn plan(c: &mut Store, args: &Value, previous: Option<&Value>) -> Result<Value, Error> {
    plan_with(c, args, previous, delivery_readiness_contract)
}

/// `plan`, with `delivery_readiness.contract` supplied (tests compare the rest with Python).
pub fn plan_with(
    c: &mut Store,
    args: &Value,
    previous: Option<&Value>,
    contract: fn(&Value) -> Result<Value, Error>,
) -> Result<Value, Error> {
    let none = Value::Null;
    let empty = json!({});
    let prev = previous.unwrap_or(&empty);
    let candidate = {
        let given = py::get(args, "candidate", &none)?;
        if py::truthy(given) {
            given.clone()
        } else {
            py::get(prev, "candidate", &none)?.clone()
        }
    };
    let run = if py::truthy(&candidate) {
        Some(c.need_value("proof", &candidate)?)
    } else {
        None
    };
    let project = match &run {
        Some(r) => c.need_value("project", py::item(r, "project")?)?,
        None => c.need_value("project", py::item(args, "project")?)?,
    };
    let pid = py::item(&project, "id")?.clone();
    require(
        py::eq(py::get(args, "project", &pid)?, &pid),
        "wrong_project",
        "",
    )?;
    let mut policy = py::item(&project, "policy")?.clone();
    let cfg = py::get(&policy, "environment", &empty)?.clone();
    let adapter = if py::truthy(py::get(&policy, "product", &none)?) {
        s("orchard")
    } else {
        py::get(&cfg, "adapter", &s("archive"))?.clone()
    };
    let ready = s("ready");
    let mut baseline = py::get(args, "baseline", py::get(prev, "baseline", &ready)?)?.clone();
    let configured = json!([]);
    let configured = py::get(&cfg, "requires", &configured)?;
    let requires = py::get(args, "requires", configured)?;
    let mut requires: Vec<String> = match requires {
        Value::Array(items) if items.iter().all(Value::is_string) => items
            .iter()
            .map(|x| x.as_str().unwrap_or_default().to_string())
            .collect(),
        _ => return Err(Error::new("invalid_capability", "")),
    };
    if py::truthy(py::get(args, "empty", &none)?)
        || py::truthy(py::get(args, "empty_intermediate", &none)?)
    {
        requires.push("empty".into());
    }
    if py::eq(&baseline, &s("empty")) || requires.iter().any(|x| x == "empty") {
        baseline = s("empty");
        requires.push("empty".into());
    }
    require(
        py::eq(&baseline, &ready) || py::eq(&baseline, &s("empty")),
        "invalid_baseline",
        "",
    )?;
    let is_empty = py::eq(&baseline, &s("empty"));
    let target = py::get(args, "target", &s("sandbox"))?.clone();
    require(
        py::eq(&target, &s("sandbox")) && !py::truthy(py::get(args, "release", &none)?),
        "sandbox_only",
        "",
    )?;
    let mut available = capabilities(&adapter, &cfg, &baseline)?;
    available.extend(strings(&["native", "clock"]));
    let earlier = py::get(py::get(prev, "plan", &empty)?, "clock", &none)?;
    let mut stamp = py::get(args, "clock", earlier)?.clone();
    if stamp.is_null() && requires.iter().any(|x| x == "clock") {
        stamp = json!(1_704_067_200);
    }
    let clock = match &stamp {
        Value::Null => None,
        v => match int(v) {
            Some(n) if (0..=253_402_214_399).contains(&n) => Some(n as i64),
            _ => return Err(Error::new("invalid_clock", "")),
        },
    };
    let mut counts = json!({});
    let mut cwd = ".";
    let mut steps = vec![s("extract verified archive")];
    let mut supported = checks::image(&policy)? == checks::PYTHON;
    let mut command = json!(["sleep", "86400"]);
    if py::eq(&adapter, &s("orchard")) {
        cwd = "app";
        command = json!(with_clock(&strings(&["python3", "server.py"]), clock)?);
        counts = orchard_counts();
        steps.push(s("start HTTP server with inseparable reset and seed"));
    } else if py::eq(&adapter, &s("sqlite")) {
        let mut sql = py::item(&cfg, "schema")?.clone();
        let expected = py::item(&cfg, "counts")?.clone();
        let valid = match &expected {
            Value::Object(m) if !m.is_empty() => m.iter().all(|(name, count)| {
                table_name(name)
                    && matches!(count, Value::Number(_))
                    && int(count).is_some_and(|n| n >= 0)
            }),
            _ => false,
        };
        require(valid, "invalid_fixture", "")?;
        steps.push(s("create SQLite schema"));
        if py::truthy(py::get(&cfg, "seed", &none)?) && !is_empty {
            steps.push(s("seed fixture"));
            let addition = match py::item(&cfg, "seed")? {
                Value::String(seed) => format!("\n{seed}"),
                _ => return Err(Error::raised("TypeError")),
            };
            // `sql += ...`: text concatenates; a list extends with the characters.
            sql = match sql {
                Value::String(t) => Value::String(t + &addition),
                Value::Array(mut items) => {
                    items.extend(addition.chars().map(|ch| s(&ch.to_string())));
                    // In place: the project's policy (hashed and returned below) holds the list.
                    if let Some(env) = policy.get_mut("environment") {
                        env["schema"] = Value::Array(items.clone());
                    }
                    Value::Array(items)
                }
                _ => return Err(Error::raised("TypeError")),
            };
        }
        let fixture = if is_empty {
            let zero: Map<String, Value> = expected
                .as_object()
                .into_iter()
                .flatten()
                .map(|(k, _)| (k.clone(), json!(0)))
                .collect();
            Value::Object(zero)
        } else {
            expected
        };
        counts["fixture.sqlite"] = fixture;
        command = json!(["python3", "-ISc", INIT, sql]);
    } else if !py::eq(&adapter, &s("archive")) {
        supported = false;
    }
    if is_empty {
        available.retain(|x| x != "seed");
    }
    let mut missing: Vec<String> = requires
        .iter()
        .filter(|x| !available.contains(x))
        .cloned()
        .collect();
    missing.sort();
    missing.dedup();
    let mut outcome = if !supported {
        "unsupported"
    } else if !missing.is_empty() {
        "unmet_requirements"
    } else {
        "planned"
    };
    let tid = match &run {
        Some(r) => py::item(r, "ticket")?.clone(),
        None => py::get(args, "ticket", &none)?.clone(),
    };
    require(
        py::eq(py::get(args, "ticket", &tid)?, &tid),
        "wrong_ticket",
        "",
    )?;
    let ticket = if py::truthy(&tid) {
        Some(c.need_value("ticket", &tid)?)
    } else {
        None
    };
    if let Some(t) = &ticket {
        require(
            !py::truthy(t) || py::eq(py::item(t, "project")?, &pid),
            "wrong_project",
            "",
        )?;
    }
    let route = execution::resolve(c, &project, ticket.as_ref())?.unwrap_or(Value::Null);
    if py::truthy(&route) && !py::eq(py::item(&route, "selected")?, &s("docker")) {
        outcome = "unsupported";
    }
    if let Some(r) = &run {
        let stale = !py::eq(
            py::get(py::get(r, "plan", &empty)?, "execution", &none)?,
            &route,
        ) || !py::truthy(py::item(r, "passed")?)
            || !py::eq(
                py::item(py::item(r, "manifest")?, "policy")?,
                &s(&hash(&policy)?),
            );
        if stale {
            outcome = "proof_required";
        }
    }
    let mut out = Map::new();
    out.insert("readiness".into(), contract(&policy)?);
    out.insert("project".into(), pid.clone());
    out.insert(
        "project_revision".into(),
        py::item(&project, "rev")?.clone(),
    );
    out.insert("candidate".into(), candidate.clone());
    let artifact = match &run {
        Some(r) => py::get(py::get(r, "manifest", &empty)?, "artifact", &none)?.clone(),
        None => Value::Null,
    };
    out.insert("artifact".into(), artifact);
    if py::truthy(&route) {
        out.insert("execution".into(), route.clone());
    }
    out.insert("policy".into(), s(&hash(&policy)?));
    out.insert("adapter".into(), adapter);
    out.insert("target".into(), target);
    out.insert("image".into(), s(&checks::image(&policy)?));
    out.insert("baseline".into(), baseline);
    out.insert(
        "capabilities".into(),
        if supported {
            json!(available)
        } else {
            json!([])
        },
    );
    out.insert("missing".into(), json!(missing));
    steps.push(s("verify isolation, archive and fixture"));
    out.insert("steps".into(), Value::Array(steps));
    out.insert("argv".into(), command);
    out.insert("cwd".into(), s(cwd));
    out.insert("expected".into(), counts);
    out.insert("outcome".into(), s(outcome));
    out.insert("executed".into(), json!(false));
    out.insert("clock".into(), json!(clock));
    out.insert(
        "clock_scope".into(),
        s("Python time.time/time_ns, datetime and date. OS, SQL and monotonic clocks remain real."),
    );
    Ok(Value::Object(out))
}

pub fn inspect_runtime(env: &Value) -> Result<Value, Error> {
    let container = as_str(py::item(env, "container")?)?;
    let raw = cmd(
        strings(&["docker", "inspect", "--type=container", container]),
        b"",
        60.0,
        true,
    )?
    .1;
    let info = match loads(&raw)? {
        Value::Array(mut items) if !items.is_empty() => items.swap_remove(0),
        Value::Array(_) => return Err(Error::raised("IndexError")),
        Value::Object(_) => return Err(Error::raised("KeyError")),
        _ => return Err(Error::raised("TypeError")),
    };
    let cfg = py::item(&info, "Config")?;
    let host = py::item(&info, "HostConfig")?;
    let none = Value::Null;
    let isolated = (|| -> Result<bool, Error> {
        let plan = py::item(env, "plan")?;
        Ok(py::eq(py::item(&info, "Id")?, py::item(env, "instance")?)
            && py::eq(
                py::get(py::item(cfg, "Labels")?, "millwright", &none)?,
                py::item(env, "id")?,
            )
            && py::eq(py::item(cfg, "Image")?, py::item(plan, "image")?)
            && py::truthy(py::item(py::item(&info, "State")?, "Running")?)
            && py::eq(py::item(cfg, "User")?, &s("65534:65534"))
            && py::eq(py::item(host, "NetworkMode")?, &s("none"))
            && py::truthy(py::item(host, "ReadonlyRootfs")?)
            && !py::truthy(py::item(host, "Privileged")?)
            && within(py::item(host, "CapDrop")?, "ALL")?
            && within(py::item(host, "Tmpfs")?, "/tmp")?
            && !py::truthy(py::get(host, "PortBindings", &none)?)
            && length(py::item(&info, "Mounts")?)? == 1
            && {
                let first = match py::item(&info, "Mounts")? {
                    Value::Array(m) => &m[0],
                    Value::Object(_) => return Err(Error::raised("KeyError")),
                    _ => return Err(Error::raised("TypeError")),
                };
                py::eq(py::item(first, "Destination")?, &s("/input.tar"))
                    && !py::truthy(py::item(first, "RW")?)
            })
    })()?;
    require(isolated, "isolation_drift", "")?;
    Ok(info)
}

pub fn observe(env: &Value, service_checked: bool) -> Result<Value, Error> {
    let spec = py::item(env, "plan")?;
    inspect_runtime(env)?;
    if py::eq(py::item(spec, "adapter")?, &s("orchard")) && !service_checked {
        checks::readback(
            as_str(py::item(env, "container")?)?,
            py::item(env, "id")?,
            None,
            None,
        )?;
    }
    let container = as_str(py::item(env, "container")?)?.to_string();
    let stdin = text(py::item(spec, "expected")?)?;
    let mut args = strings(&[
        "docker",
        "exec",
        "-i",
        &container,
        "/usr/local/bin/python3",
        "-ISc",
    ]);
    args.push(probe());
    let (rc, output) = cmd(args, stdin.as_bytes(), 12.0, false)?;
    require(
        rc == 0,
        "dirty_baseline",
        "independent probe rejected source or state",
    )?;
    let mut actual = loads(&output)?;
    let clock = py::get(spec, "clock", &Value::Null)?;
    if !clock.is_null() {
        let stamp = int(clock).ok_or_else(|| Error::new(FALLBACK, "clock is not an integer"))?;
        let probe = with_clock(
            &strings(&["python3", "-c", "import time; print(time.time_ns())"]),
            Some(i64::try_from(stamp).map_err(|_| Error::new(FALLBACK, "clock range"))?),
        )?;
        let mut args = strings(&["docker", "exec", &container]);
        args.extend(probe);
        let (_, value) = cmd(args, b"", 5.0, true)?;
        require(
            py::strip(&value) == (stamp * 1_000_000_000).to_string(),
            "dirty_baseline",
            "",
        )?;
        match &mut actual {
            Value::Object(m) => {
                m.insert("clock".into(), clock.clone());
            }
            _ => return Err(Error::raised("TypeError")),
        }
    }
    let mut counts = Map::new();
    let databases = py::item(&actual, "databases")?;
    let Value::Object(databases) = databases else {
        return Err(Error::raised("AttributeError"));
    };
    for (name, item) in databases {
        counts.insert(name.clone(), py::item(item, "counts")?.clone());
    }
    let clean = py::eq(py::item(&actual, "artifact")?, py::item(env, "artifact")?)
        && py::eq(py::item(&actual, "interfaces")?, &json!(["lo"]))
        && py::eq(py::item(&actual, "uid")?, &json!(65534))
        && py::eq(&Value::Object(counts), py::item(spec, "expected")?);
    require(clean, "dirty_baseline", "")?;
    Ok(actual)
}

/// `c.read(h)`: a stored blob, where a value that is not text is a TypeError.
fn read(c: &Store, h: &Value) -> Result<Vec<u8>, Error> {
    c.read_artifact(as_str(h)?)
}

pub fn attest(c: &mut Store, env: &Value) -> Result<Value, Error> {
    let start = Instant::now();
    let spec = py::item(env, "plan")?;
    read(c, py::item(env, "artifact")?)?;
    let actual = observe(env, false)?;
    let prior = py::get(env, "attestation", &Value::Null)?;
    if py::truthy(prior) {
        require(
            py::eq(&actual, py::item(prior, "actual")?),
            "dirty_baseline",
            "",
        )?;
    }
    let mut receipt = json!({
        "actual": actual, "environment": py::item(env, "id")?, "instance": py::item(env, "instance")?,
        "generation": py::item(env, "generation")?, "plan": hash(spec)?, "probe": hash(&s(&probe()))?,
        "verifier": c.instance, "at": now(), "elapsed": start.elapsed().as_secs_f64(), "verdict": "clean",
    });
    let h = c.blob(text(&receipt)?.as_bytes())?;
    receipt["hash"] = s(&h);
    c.event("attestation", as_str(py::item(env, "id")?)?, &receipt)?;
    Ok(receipt)
}

/// `re.fullmatch("[a-f0-9]{64}", instance)`.
fn container_id(instance: &str) -> bool {
    instance.len() == 64
        && instance
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// `quarantine(c, e, err)`: always ends the request with `err`, or with a failure on the way.
pub fn quarantine(c: &mut Store, e: &Value, err: Error) -> Error {
    match isolate(c, e, &err) {
        Ok(()) => err,
        Err(other) => other,
    }
}

fn isolate(c: &mut Store, e: &Value, err: &Error) -> Result<(), Error> {
    // A logical flag alone leaves a polluting background job running. Address
    // this disposable worker by immutable instance ID, never by a reusable name.
    let mut isolated = false;
    let instance = as_str(py::item(e, "instance")?)?.to_string();
    if container_id(&instance) {
        let attempt = (|| -> Result<bool, Error> {
            cmd(
                strings(&["docker", "rm", "-f", &instance]),
                b"",
                60.0,
                false,
            )?;
            let rows = cmd(
                strings(&["docker", "ps", "-aq", "--no-trunc"]),
                b"",
                60.0,
                true,
            )?
            .1;
            Ok(!py::splitlines(&rows).contains(&instance.as_str()))
        })();
        match attempt {
            Ok(v) => isolated = v,
            Err(x) if py::is_error(&x) => {}
            Err(x) => return Err(x),
        }
    }
    if !isolated {
        let fault = json!({
            "environment": py::item(e, "id")?, "project": py::item(e, "project")?,
            "generation": py::item(e, "generation")?, "reason": err.code, "operator_action": "isolate runtime",
        });
        c.put(
            "isolation_fault",
            &instance,
            fault.as_object().expect("dict"),
            None,
        )?;
    }
    let id = as_str(py::item(e, "id")?)?.to_string();
    let record = py::merge(
        e,
        json!({"state": "quarantined", "reason": err.code, "destroyed": isolated}),
    );
    c.put("environment", &id, record.as_object().expect("dict"), None)?;
    c.checkpoint()
}

pub fn operation_plan(c: &mut Store, args: &Value) -> Result<Value, Error> {
    let task = c.need_value("ticket", py::item(args, "ticket")?)?;
    let project = c.need_value("project", py::item(&task, "project")?)?;
    let operation = py::item(args, "operation")?.clone();
    let mut request = json!({
        "operation": operation, "ticket": py::item(&task, "id")?, "ticket_revision": py::item(&task, "rev")?,
        "project": py::item(&project, "id")?, "policy": hash(py::item(&project, "policy")?)?,
        "executed": false, "outcome": "planned",
    });
    let is = |name: &str| py::eq(&operation, &s(name));
    if is("environment") {
        let a = py::merge(args, json!({"project": py::item(&project, "id")?}));
        let spec = plan(c, &a, None)?;
        return Ok(py::merge(&request, spec));
    }
    if is("check") || is("test") || is("verification") {
        let spec = delivery_inspection_plan(c, &task)?;
        let environment = py::item(&spec, "environment")?;
        let unmet = py::truthy(py::item(environment, "missing")?)
            || py::truthy(py::item(&spec, "conflicts")?)
            || (!(py::truthy(py::item(&spec, "commands")?)
                || py::truthy(py::item(&spec, "remote")?))
                && !py::truthy(py::get(
                    py::item(&project, "policy")?,
                    "static_only",
                    &Value::Null,
                )?));
        request["executor"] = spec;
        request["command"] = s("check.run");
        if unmet {
            request["outcome"] = s("unmet_requirements");
        }
    } else if is("reproduction") {
        let mut records = Vec::new();
        let tid = py::item(&task, "id")?;
        for v in c.all("diagnostic")? {
            if py::eq(py::item(&v, "ticket")?, tid) {
                records.push(py::item(&v, "id")?.clone());
            }
        }
        let path = c.root.join("engine").join("economy_probe.py");
        let probe = std::fs::read(&path).map_err(|e| super::embedded::os_error(&e, Some(&path)))?;
        let unmet = records.is_empty();
        let updates = json!({"command": "reproduce", "image": checks::PYTHON, "diagnostics": records,
                             "probe": sha256_hex(&probe)});
        request = py::merge(&request, updates);
        if unmet {
            request["outcome"] = s("unmet_requirements");
        }
    } else if is("delivery") {
        let pid = py::item(&project, "id")?;
        let verified = c.get_value("verified", pid)?.unwrap_or(json!({}));
        let policy = py::item(&project, "policy")?;
        let fallback = s(if py::truthy(py::get(policy, "product", &Value::Null)?) {
            "local-container"
        } else {
            "local-archive"
        });
        let remote = py::get(policy, "remote_target", &json!({}))?.clone();
        let target = py::get(&remote, "origin", &fallback)?.clone();
        let candidate = py::get(&task, "candidate", &Value::Null)?.clone();
        request = py::merge(
            &request,
            json!({"command": "release.run", "stages": ["development", "staging", "production-equivalent"],
                   "target": target, "candidate": candidate}),
        );
        let unmet = !py::truthy(&request["candidate"])
            || !py::eq(
                py::get(&verified, "candidate", &Value::Null)?,
                &request["candidate"],
            );
        if unmet {
            request["outcome"] = s("unmet_requirements");
        }
    } else {
        request["outcome"] = s("unsupported");
    }
    Ok(request)
}

fn put(c: &Store, kind: &str, id: &str, data: &Value) -> Result<Value, Error> {
    match data {
        Value::Object(m) => c.put(kind, id, m, None),
        _ => Err(Error::raised("TypeError")),
    }
}

pub fn handle(c: &mut Store, op: &str, args: &Value) -> Result<Value, Error> {
    if op == "operation.plan" {
        return operation_plan(c, args);
    }
    if op == "environment.plan" {
        return plan(c, args, None);
    }
    let mut old = None;
    if op != "environment.prepare" {
        let o = c.need_value("environment", py::item(args, "environment")?)?;
        let candidate = py::item(&o, "candidate")?;
        require(
            py::eq(py::get(args, "candidate", candidate)?, candidate),
            "wrong_candidate",
            "",
        )?;
        if op != "environment.stop" || py::contains(args, &s("generation")) {
            require(
                py::eq(
                    py::get(args, "generation", &Value::Null)?,
                    py::item(&o, "generation")?,
                ),
                "wrong_generation",
                "",
            )?;
        }
        if op == "environment.stop" {
            if py::eq(py::item(&o, "state")?, &s("stopped")) {
                return Ok(py::merge(&o, json!({"outcome": "no_op"})));
            }
            if let Err(err) = remove(py::item(&o, "container")?) {
                if !py::is_error(&err) {
                    return Err(err);
                }
                return Err(quarantine(c, &o, err));
            }
            let id = as_str(py::item(&o, "id")?)?.to_string();
            return put(
                c,
                "environment",
                &id,
                &py::merge(&o, json!({"state": "stopped"})),
            );
        }
        let state = py::item(&o, "state")?;
        require(
            ["ready", "experimental", "quarantined"]
                .iter()
                .any(|x| py::eq(state, &s(x))),
            "wrong_generation",
            "",
        )?;
        let quarantined = py::eq(state, &s("quarantined"));
        if op == "environment.attest" {
            require(!quarantined, "quarantined", "")?;
            return match attest(c, &o) {
                Ok(receipt) => Ok(receipt),
                Err(err) if py::is_error(&err) => Err(quarantine(c, &o, err)),
                Err(err) => Err(err),
            };
        }
        if op == "environment.native" {
            require(!quarantined && c.role == "owner", "denied", "")?;
            let planned = plan(c, &json!({}), Some(&o))?;
            let outcome = py::item(&planned, "outcome")?;
            require(
                py::eq(outcome, &s("planned")),
                if py::eq(outcome, &s("proof_required")) {
                    "proof_required"
                } else {
                    "execution_requirements"
                },
                "",
            )?;
            match inspect_runtime(&o) {
                Ok(_) => {}
                Err(err) if py::is_error(&err) => return Err(quarantine(c, &o, err)),
                Err(err) => return Err(err),
            }
            let argv: Vec<String> = match py::item(args, "argv")? {
                Value::Array(items) if !items.is_empty() && items.iter().all(Value::is_string) => {
                    items
                        .iter()
                        .map(|x| x.as_str().unwrap_or_default().to_string())
                        .collect()
                }
                _ => return Err(Error::new("invalid_argv", "")),
            };
            let clock = py::get(py::item(&o, "plan")?, "clock", &Value::Null)?;
            let clock = match clock {
                Value::Null => None,
                v => Some(
                    int(v)
                        .and_then(|n| i64::try_from(n).ok())
                        .ok_or_else(|| Error::raised("TypeError"))?,
                ),
            };
            let argv = with_clock(&argv, clock)?;
            let id = as_str(py::item(&o, "id")?)?.to_string();
            put(
                c,
                "environment",
                &id,
                &py::merge(&o, json!({"state": "experimental"})),
            )?;
            c.checkpoint()?;
            let start = Instant::now();
            let mut command = strings(&["docker", "exec", "-w", "/tmp/app"]);
            command.push(as_str(py::item(&o, "container")?)?.to_string());
            command.extend(argv);
            let (rc, output) = cmd(command, b"", 30.0, false)?;
            let outcome = if rc == 126 || rc == 127 {
                "unsupported"
            } else if rc != 0 {
                "failed"
            } else {
                "succeeded"
            };
            let elapsed = start.elapsed().as_secs_f64();
            let evidence = c.blob(output.as_bytes())?;
            return Ok(json!({
                "outcome": outcome, "exit": rc, "output": py::slice(&output, Some(-4000), None),
                "elapsed": elapsed, "evidence": [evidence],
            }));
        }
        old = Some(o);
    }
    let spec = plan(c, args, old.as_ref())?;
    let outcome = py::item(&spec, "outcome")?;
    if !py::eq(outcome, &s("planned")) {
        let missing = text(py::item(&spec, "missing")?)?;
        return Err(Error::new(&py::str(outcome), missing));
    }
    require(
        py::truthy(py::item(&spec, "candidate")?),
        "proof_required",
        "",
    )?;
    let artifact = py::item(&spec, "artifact")?.clone();
    read(c, &artifact)?;
    let id = match &old {
        Some(o) => py::item(o, "id")?.clone(),
        None => s(&uid()),
    };
    let generation = match &old {
        Some(o) => py::add(py::item(o, "generation")?, &json!(1))?,
        None => json!(1),
    };
    let mut env = json!({
        "candidate": py::item(&spec, "candidate")?, "artifact": artifact, "project": py::item(&spec, "project")?,
        "plan": spec.clone(), "id": id, "generation": generation, "baseline": py::item(&spec, "baseline")?,
        "container": format!("mw-{}", uid()), "state": "ready",
    });
    let start = Instant::now();
    if let Err(err) = start_runtime(c, &mut env, old.as_ref()) {
        if let Err(cleanup) = remove(&env["container"]) {
            if !py::is_error(&cleanup) {
                return Err(cleanup);
            }
            let fault = py::merge(&env, json!({"reason": cleanup.code}));
            let container = as_str(&env["container"])?.to_string();
            put(c, "isolation_fault", &container, &fault)?;
            c.checkpoint()?;
        }
        return Err(err);
    }
    env["elapsed"] = json!(start.elapsed().as_secs_f64());
    let id = as_str(&env["id"])?.to_string();
    put(c, "environment", &id, &env)
}

/// `checks.remove(name)` for a stored container name.
fn remove(name: &Value) -> Result<(), Error> {
    match name {
        Value::String(n) => checks::remove(n, None),
        v if !py::truthy(v) => Ok(()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// The `try` block of a prepare or reset: launch, attest, then retire the old runtime.
fn start_runtime(c: &mut Store, env: &mut Value, old: Option<&Value>) -> Result<(), Error> {
    let spec = env["plan"].clone();
    let artifact = c.home.join("artifacts").join(as_str(&spec["artifact"])?);
    let project = c.need_value("project", py::item(&spec, "project")?)?;
    let policy = py::item(&project, "policy")?;
    let (_, instance) = checks::launch(
        &artifact,
        policy,
        py::item(&spec, "argv")?,
        py::item(&spec, "cwd")?,
        checks::Launch {
            persistent: true,
            name: Some(as_str(&env["container"])?.to_string()),
            runtime_id: py::str(&env["id"]),
            ..Default::default()
        },
    )?;
    env["instance"] = s(py::strip(&instance));
    let receipt = attest(c, env)?;
    env["attestation"] = receipt;
    if let Some(o) = old
        && let Err(err) = remove(py::item(o, "container")?)
    {
        if !py::is_error(&err) {
            return Err(err);
        }
        return Err(quarantine(c, o, err));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{check, vectors};
    use crate::ops::twin::{Twin, show};

    #[test]
    fn matches_python_vectors() {
        for case in vectors("delivery_environment") {
            let a = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "with_clock" => {
                    let command: Vec<String> = a[0]
                        .as_array()
                        .unwrap()
                        .iter()
                        .map(|x| x.as_str().unwrap().to_string())
                        .collect();
                    with_clock(&command, a[1].as_i64()).map(|v| json!(v))
                }
                "capabilities" => capabilities(&a[0], &a[1], &a[2]).map(|v| json!(v)),
                other => panic!("{other}"),
            };
            check(&case, got);
        }
    }

    /// The payloads are Python's bytes: receipts store `digest(PROBE)`.
    #[test]
    fn payloads_are_byte_identical() {
        for (text, want) in [
            (INSPECT, "INSPECT"),
            (INIT, "INIT"),
            (CLOCK, "CLOCK"),
            (probe().as_str(), "PROBE"),
        ] {
            let out = crate::ops::twin::run_python(
                &[
                    "-c",
                    &format!(
                        "import sys; sys.path.insert(0, 'engine'); import hashlib, delivery_environment as d; print(hashlib.sha256(d.{want}.encode()).hexdigest())"
                    ),
                ],
                b"",
                &crate::ops::twin::root(),
            );
            assert_eq!(
                String::from_utf8(out).unwrap().trim(),
                sha256_hex(text.as_bytes()),
                "{want}"
            );
        }
        assert_eq!(
            hash(&s(&probe())).unwrap(),
            "8542f7ef19756d0456db49bcd03de54ff6324843fadbaa9940b4b12c760f9e99"
        );
    }

    fn stub(_policy: &Value) -> Result<Value, Error> {
        Ok(json!({"stub": true}))
    }

    /// `plan` past `delivery_readiness.contract` (stubbed on both sides), on one twin home.
    #[test]
    fn plans_match_python() {
        let twin = Twin::new();
        let c = twin.store();
        let put = |kind: &str, id: &str, v: Value| {
            c.put(kind, id, v.as_object().unwrap(), None).unwrap();
        };
        let sqlite = json!({"adapter": "sqlite", "schema": "create table t(x)", "counts": {"t": 2, "u": 0},
                            "seed": "insert into t values(1)"});
        for (name, policy) in [
            ("demo", json!({})),
            ("sqlite", json!({"environment": sqlite})),
            (
                "sqlnoseed",
                json!({"environment": {"adapter": "sqlite", "schema": "s", "counts": {"t": 1}}}),
            ),
            (
                "sqllist",
                json!({"environment": py::merge(&sqlite, json!({"schema": ["a"]}))}),
            ),
            (
                "orchard",
                json!({"product": true, "environment": {"requires": ["http", "clock"]}}),
            ),
            ("custom", json!({"environment": {"adapter": "postgres"}})),
            (
                "image",
                json!({"image": format!("other@sha256:{}", "b".repeat(64))}),
            ),
            (
                "needs",
                json!({"environment": {"requires": ["sqlite", "seed", "clock"]}}),
            ),
        ] {
            put("project", name, json!({"policy": policy, "gaps": []}));
        }
        let policy_digest = hash(&json!({})).unwrap();
        put("ticket", "t-demo", json!({"project": "demo"}));
        put(
            "proof",
            "p-1",
            json!({"project": "demo", "ticket": "t-demo", "passed": true, "plan": {},
                                   "manifest": {"artifact": "0".repeat(64), "policy": policy_digest}}),
        );
        put(
            "proof",
            "p-failed",
            json!({"project": "demo", "ticket": "t-demo", "passed": false, "plan": {},
                                        "manifest": {"artifact": "0".repeat(64), "policy": policy_digest}}),
        );
        put(
            "proof",
            "p-stale",
            json!({"project": "demo", "ticket": "t-demo", "passed": true, "plan": {},
                                       "manifest": {"policy": "x"}}),
        );
        put(
            "proof",
            "p-route",
            json!({"project": "demo", "ticket": "t-demo", "passed": true,
                                       "plan": {"execution": {"selected": "docker"}},
                                       "manifest": {"artifact": "1", "policy": policy_digest}}),
        );
        c.commit().unwrap();
        drop(c);
        let previous = json!({"candidate": "p-1", "baseline": "empty", "plan": {"clock": 5}});
        let cases = [
            (json!({"project": "demo"}), Value::Null),
            (
                json!({"project": "demo", "requires": ["clock"]}),
                Value::Null,
            ),
            (
                json!({"project": "demo", "requires": ["clock", "sqlite"], "clock": 0}),
                Value::Null,
            ),
            (json!({"project": "demo", "empty": true}), Value::Null),
            (
                json!({"project": "demo", "empty_intermediate": 1, "baseline": "ready"}),
                Value::Null,
            ),
            (
                json!({"project": "demo", "baseline": "empty", "requires": ["empty", "empty"]}),
                Value::Null,
            ),
            (json!({"project": "demo", "ticket": "t-demo"}), Value::Null),
            (json!({"project": "sqlite"}), Value::Null),
            (
                json!({"project": "sqlite", "baseline": "empty"}),
                Value::Null,
            ),
            (
                json!({"project": "sqlite", "requires": ["seed", "native"]}),
                Value::Null,
            ),
            (json!({"project": "sqlnoseed"}), Value::Null),
            (json!({"project": "sqllist"}), Value::Null),
            (json!({"project": "orchard"}), Value::Null),
            (
                json!({"project": "orchard", "clock": 253402214399u64}),
                Value::Null,
            ),
            (
                json!({"project": "orchard", "baseline": "empty"}),
                Value::Null,
            ),
            (json!({"project": "custom"}), Value::Null),
            (json!({"project": "image"}), Value::Null),
            (json!({"project": "needs"}), Value::Null),
            (json!({"candidate": "p-1"}), Value::Null),
            (json!({"candidate": "p-failed"}), Value::Null),
            (json!({"candidate": "p-stale"}), Value::Null),
            (
                json!({"candidate": "p-route", "project": "demo", "ticket": "t-demo"}),
                Value::Null,
            ),
            (json!({}), previous.clone()),
            (
                json!({"baseline": "ready", "clock": null}),
                previous.clone(),
            ),
        ];
        let code = format!(
            "import delivery_environment, delivery_readiness, json\ndelivery_readiness.contract = lambda p: {{'stub': True}}\nfor a, prev in json.loads({:?}):\n    show(delivery_environment.plan, Context(home, 'r'), a, prev)",
            serde_json::to_string(&cases.iter().map(|(a, p)| json!([a, p])).collect::<Vec<_>>())
                .unwrap()
        );
        let python = twin.python(&code);
        for ((a, prev), want) in cases.iter().zip(&python) {
            let mut c = twin.store();
            let previous = if prev.is_null() { None } else { Some(prev) };
            let got = show(plan_with(&mut c, a, previous, stub));
            assert_eq!(
                canonical(&got).unwrap(),
                canonical(want).unwrap(),
                "{a} {prev}"
            );
        }
        assert!(python.iter().any(|r| r["ok"]["outcome"] == "planned"));
        assert!(
            python
                .iter()
                .any(|r| r["ok"]["outcome"] == "proof_required")
        );
        assert!(
            python
                .iter()
                .any(|r| r["ok"]["outcome"] == "unmet_requirements")
        );
        assert!(python.iter().any(|r| r["ok"]["outcome"] == "unsupported"));
    }
}
