//! `engine/ops_health.py` (helper-only) compared with Python on twin homes: each step calls the
//! Python function on one twin and the Rust port on the other, with the same request ID and clock,
//! then compares the result and every stored record and event. Disk space, load and the bytes of
//! the database itself differ between twins and runs, so those fields are masked; the scheduler
//! ring and heartbeat files are compared byte for byte. Synthetic data only.
//!
//! `ops.pending_publications` is not in Rust: Rust steps pass a copy of it (`investigate_with`),
//! and Python's own runs on the other twin. Calls Rust leaves to Python (`pause`, a host sample)
//! are patched in Python to raise what Rust returns.
//!
//! One test function, so this process sets MW_SHADOW_CLOCK once before any thread reads it.

use mw_engine::ops::ops_health as health;
use mw_store::{Error, FALLBACK, Open, Store};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

const CLOCK: &str = "1767000000";
const NOW: i64 = 1_767_000_000;

fn root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .unwrap()
}

fn python(home: &Path, args: &[&str]) -> String {
    let out = Command::new("python3")
        .args(["-I", "-B"])
        .arg(root().join("engine-rs/shadow/python_entry.py"))
        .arg(root().join("engine"))
        .args(args)
        .env("MW_HOME", home)
        .env("MW_SHADOW_CLOCK", CLOCK)
        .env("MW_SHADOW_SEED", "health")
        .current_dir(root())
        .stderr(Stdio::inherit())
        .output()
        .expect("python3");
    assert!(out.status.success(), "python failed: {args:?}");
    String::from_utf8(out.stdout).unwrap().trim().to_string()
}

fn controller(home: &Path, q: &str) {
    let mut p = Command::new("python3")
        .args(["-I", "-B"])
        .arg(root().join("engine-rs/shadow/python_entry.py"))
        .arg(root().join("engine"))
        .env("MW_HOME", home)
        .env("MW_SHADOW_CLOCK", CLOCK)
        .env("MW_SHADOW_SEED", "fresh")
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .spawn()
        .expect("python3");
    use std::io::Write;
    p.stdin.take().unwrap().write_all(q.as_bytes()).unwrap();
    assert!(p.wait().unwrap().success());
}

const PRELUDE: &str = r#"
import json, os, sys
from pathlib import Path
sys.path.insert(0, "engine")
from core import Context, Error, canonical, digest
import metric_events, ops_health

class Pending(Exception):
    pass

def pending(what):
    def raiser(*_args, **_kwargs):
        raise Pending(what)
    return raiser

def last_hash(c):
    return c.db.execute("select hash from events order by seq desc limit 1").fetchone()[0]
"#;

fn home(dir: &Path, extra: &str) -> PathBuf {
    let home = dir.join("home");
    std::fs::create_dir_all(&home).unwrap();
    for d in [dir, &home] {
        std::fs::set_permissions(d, std::os::unix::fs::PermissionsExt::from_mode(0o700)).unwrap();
    }
    controller(&home, r#"{"op":"setup","schema":1,"args":{}}"#);
    controller(
        &home,
        r#"{"op":"health","schema":1,"args":{},"request":"fresh-home"}"#,
    );
    let script = format!(
        "{PRELUDE}\nc = Context(Path(os.environ['MW_HOME']).resolve(), 'seed-health')\n{extra}\nc.unlock()\nc.close()\n"
    );
    python(&home, &["-c", &script]);
    home
}

fn copy(src: &Path, dst: &Path) {
    assert!(
        Command::new("cp")
            .arg("-R")
            .arg(src)
            .arg(dst)
            .status()
            .unwrap()
            .success()
    );
}

fn rows(home: &Path) -> Vec<String> {
    let db = Connection::open(home.join("state.db")).unwrap();
    let mut out = Vec::new();
    for query in [
        "select kind||'/'||id||' '||data from records order by kind, id",
        "select seq||' '||kind||' '||id||' '||actor||' '||at||' '||data||' '||prev||' '||hash from events order by seq",
    ] {
        let mut stmt = db.prepare(query).unwrap();
        let found: Vec<String> = stmt
            .query_map([], |r| r.get(0))
            .unwrap()
            .map(Result::unwrap)
            .collect();
        out.extend(found);
    }
    out
}

fn outcome(result: Result<Value, Error>) -> Value {
    match result {
        Ok(v) => json!({ "ok": v }),
        Err(e) if e.code == FALLBACK => json!({ "fallback": e.message }),
        Err(e) => match e.exception {
            Some(name) => json!({ "raised": name }),
            None => json!({"error": e.code, "message": e.text()}),
        },
    }
}

/// Drop what differs between twins and runs: free space, load and the database's own bytes.
fn mask(v: &mut Value) {
    match v {
        Value::Object(m) => {
            for k in ["free", "load"] {
                if let Some(x) = m.get_mut(k) {
                    *x = json!("masked");
                }
            }
            if let Some(Value::Object(areas)) = m.get_mut("by_area") {
                areas.shift_remove("authority");
                if let Some(x) = m.get_mut("bytes") {
                    *x = json!("masked");
                }
            }
            for x in m.values_mut() {
                mask(x);
            }
        }
        Value::Array(a) => a.iter_mut().for_each(mask),
        _ => {}
    }
}

/// `ops.pending_publications`, which Python keeps.
fn publications(c: &Store) -> Result<Vec<Value>, Error> {
    let mut out = Vec::new();
    for (kind, state) in [("git_effect", "pending"), ("github_effect", "uncertain")] {
        for r in c.all(kind)? {
            if r.get("state") == Some(&json!(state)) {
                out.push(json!({"kind": kind, "id": r["id"]}));
            }
        }
    }
    Ok(out)
}

struct Twins {
    py: PathBuf,
    rs: PathBuf,
    step: usize,
}

impl Twins {
    fn new(name: &str, extra: &str) -> Self {
        let dir = std::env::temp_dir().join(format!("mw-health-{}-{name}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        // `logs` must resolve to itself for the scheduler ring: no /var -> /private/var link.
        let dir = dir.canonicalize().unwrap();
        let base = home(&dir.join("base"), extra);
        let (py, rs) = (dir.join("py"), dir.join("rs"));
        copy(&base, &py);
        copy(&base, &rs);
        Twins { py, rs, step: 0 }
    }

    /// Run `body` (Python statements setting `out`) and `rust` on the twins; compare.
    fn step(&mut self, body: &str, rust: impl FnOnce(&mut Store) -> Result<Value, Error>) -> Value {
        self.step += 1;
        let request = format!("h-{}", self.step);
        let indented: String = body.lines().map(|l| format!("    {l}\n")).collect();
        let script = format!(
            "{PRELUDE}\nc = Context(Path(os.environ['MW_HOME']).resolve(), {request:?})\n\
             try:\n{indented}    out = dict(ok=out)\n    c.unlock()\n\
             except Pending as e:\n    c.db.rollback()\n    out = dict(fallback=e.args[0])\n\
             except Error as e:\n    c.db.rollback()\n    out = dict(error=e.code, message=str(e))\n\
             except Exception as e:\n    c.db.rollback()\n    out = dict(raised=type(e).__name__)\n\
             print(canonical(out))\nc.close()\n"
        );
        let mut expected: Value =
            serde_json::from_str(&python(&self.py, &["-c", &script])).unwrap();
        let Open::Ready(mut store) = Store::open(&self.rs, &root(), &request, false) else {
            panic!("could not open the Rust twin");
        };
        let result = rust(&mut store);
        if result.is_ok() {
            store.unlock().unwrap();
        } else {
            store.rollback();
        }
        drop(store);
        let mut actual = outcome(result);
        mask(&mut actual);
        mask(&mut expected);
        assert_eq!(
            mw_core::canonical(&actual).unwrap(),
            mw_core::canonical(&expected).unwrap(),
            "step {} result: {body}",
            self.step
        );
        assert_eq!(
            rows(&self.rs),
            rows(&self.py),
            "step {} stored rows: {body}",
            self.step
        );
        for file in ["logs/scheduler.jsonl", "heartbeat.json"] {
            assert_eq!(
                std::fs::read(self.rs.join(file)).ok(),
                std::fs::read(self.py.join(file)).ok(),
                "step {} file {file}: {body}",
                self.step
            );
        }
        if std::env::var("MW_HEALTH_SHOW").is_ok() {
            eprintln!("step {}: {}", self.step, actual);
        }
        actual
    }
}

/// Synthetic records for every alert `investigate` raises, and a scheduler run with its ring.
const EXTRA: &str = r#"
import hashlib, stat
metric_events.host_sample = lambda home: {"load": [0.25, 0.5, 0.75]}
NOW = 1767000000
def raw(kind, id, data):
    c.db.execute("insert or replace into records values(?,?,?)", (kind, id, canonical(dict(data, id=id))))
c.put("health_policy", "limits", ops_health.limits(c, dict(disk_floor=0)))
for stage, t in (("expected", NOW - 60), ("started", NOW - 50), ("success", NOW - 40)):
    ops_health.schedule(c, dict(id="scheduler-1", stage=stage, due=NOW - 55, time=t))
raw("schedule", "job-bad-clock", dict(stage="expected", due="soon", time=NOW))
raw("schedule", "job-future", dict(stage="expected", due=NOW, time=NOW + 120))
raw("schedule", "job-late", dict(stage="expected", due=NOW - 1000, time=NOW - 2000))
raw("schedule", "job-failed", dict(stage="failed", due=NOW - 10, time=NOW - 5))
raw("binding", "b-soon", dict(expires=NOW + 100))
raw("binding", "b-later", dict(expires=NOW + 10**6))
raw("access", "a-off", dict(enabled=False, expires=1))
raw("profile", "p-text", dict(expires="soon"))
keys = c.home / "keys"
for name, mode, text in (("loose.key", 0o644, b"k"), ("good.key", 0o600, b"k"), ("empty.key", 0o600, b"")):
    (keys / name).write_bytes(text)
    (keys / name).chmod(mode)
for g, f in (("g-missing", "missing.key"), ("g-loose", "loose.key"), ("g-good", "good.key"), ("g-empty", "empty.key")):
    raw("grant", g, dict(file=f, expires=NOW + 10**6))
raw("route", "r-sync", dict(enabled=True, actions=["sync"]))
raw("sync", "r-sync", dict(complete=False))
raw("route", "r-none", dict(enabled=True, actions=["sync", "deliver"]))
raw("route", "r-text", dict(enabled=True, actions="sync"))
raw("sync", "r-text", dict(complete=True))
raw("route", "r-off", dict(enabled=False, actions=["sync"]))
raw("worker", "w1", dict(enabled=True, generation=1))
raw("attempt", "a-ok", dict(state="active", worker="w1", generation=1, expires=NOW + 100))
raw("attempt", "a-gen", dict(state="active", worker="w1", generation=2, expires=NOW + 100))
raw("attempt", "a-ghost", dict(state="active", worker="ghost", expires=NOW + 100))
raw("attempt", "a-expired", dict(state="active", worker="w1", generation=1))
raw("attempt", "a-done", dict(state="done", worker="ghost"))
raw("suite", "s1", dict(until=NOW + 100, state="running", expires=NOW - 1))
raw("suite", "s2", dict(until=NOW + 100, state="running", expires=NOW + 50))
raw("qualification", "q-run", dict(state="running", suite="s1"))
raw("qualification", "q-int", dict(state="interrupted", suite="s2"))
raw("qualification", "q-fine", dict(state="running", suite="s2"))
raw("qualification", "q-done", dict(state="passed", suite="s1"))
raw("git_effect", "ge1", dict(state="pending"))
raw("github_effect", "gh1", dict(state="uncertain"))
raw("github_effect", "gh2", dict(state="done"))
raw("effect", "x1", dict(state="uncertain"))
raw("effect", "x2", dict(state="applied"))
raw("reservation", "res-orphan", dict(status="reserved"))
raw("reservation", "a-ok", dict(status="reserved"))
raw("reservation", "a-done", dict(status="released"))
artifacts = c.home / "artifacts"
good = b"instrument output"
h_good = hashlib.sha256(good).hexdigest()
(artifacts / h_good).write_bytes(good)
h_changed = hashlib.sha256(b"original").hexdigest()
(artifacts / h_changed).write_bytes(b"tampered")
h_dir = hashlib.sha256(b"dir").hexdigest()
(artifacts / h_dir).mkdir()
h_missing = hashlib.sha256(b"missing").hexdigest()
raw("cache", "c-old", dict(updated=NOW - 10**7, evidence=[h_good]))
raw("cache", "c-text", dict(updated=NOW, evidence="notalist"))
raw("cache", "c-changed", dict(updated=NOW, evidence=[h_changed, "short"]))
raw("index", "i1", dict(updated=NOW, blob=h_good, inventory=h_dir))
raw("index", "i2", dict(updated=NOW, readiness=h_missing))
raw("proof", "p-run", dict(updated=NOW - 1000, state="running", evidence=[h_good, h_changed]))
raw("proof", "p-done", dict(updated=NOW, state="passed"))
backup = c.home.parent.parent / "backup.tar"
backup.write_bytes(b"backup bytes")
raw("backup", "bk-old", dict(updated=NOW - 10**6, output=str(backup), sha256="0" * 64))
raw("backup", "bk-new", dict(updated=NOW - 10, output=str(backup), sha256=hashlib.sha256(b"backup bytes").hexdigest()))
"#;

#[test]
fn ops_health_matches_python() {
    // SAFETY: the only test in this binary; set before any thread reads the clock.
    #[allow(unsafe_code)]
    unsafe {
        std::env::set_var("MW_SHADOW_CLOCK", CLOCK);
        std::env::set_var("MW_SHADOW_SEED", "health");
    }
    let mut t = Twins::new("main", EXTRA);

    // limits: stored policy with overrides, every validation in order.
    for a in [
        json!({}),
        json!({"max_bytes": -1}),
        json!({"controller": 1}),
        json!({"controller": true, "max_idle": 5}),
        json!({"log_bytes": 100}),
        json!({"log_bytes": 5_000_000}),
        json!({"max_idle": 0}),
        json!({"log_bytes": "x"}),
        json!({"disk_floor": 1.5}),
        json!({"max_cache_age": false}),
    ] {
        let text = a.to_string();
        t.step(
            &format!("out = ops_health.limits(c, json.loads({text:?}))"),
            |c| Ok(Value::Object(health::limits(c, &a)?)),
        );
    }

    // health.configure: unknown settings, stale and odd revisions, then a stored policy.
    for a in [
        json!({"bogus": 1}),
        json!({"max_idle": 30, "expected": 5}),
        json!({"max_idle": 30, "expected": "1"}),
        json!({"max_idle": 0, "expected": 1}),
        json!({"max_idle": 30, "expected": 1.0}),
        json!({"max_idle": 45}),
        json!({"max_idle": 45, "expected": null}),
    ] {
        let text = a.to_string();
        t.step(
            &format!("out = ops_health.monitor(c, 'health.configure', json.loads({text:?}))"),
            |c| health::monitor(c, "health.configure", &a),
        );
    }

    // schedule.record: argument errors in Python's order, then a run through to its sample.
    let host = "metric_events.host_sample = pending('not ported yet: metric_events.host_sample')\n";
    for a in [
        json!({"id": "x"}),
        json!({"stage": "expected"}),
        json!({"stage": "expected", "id": 7, "due": NOW}),
        json!({"stage": "expected", "id": "", "due": NOW}),
        json!({"stage": "expected", "id": "x".repeat(257), "due": NOW}),
        json!({"stage": "bogus", "id": "job-1", "due": NOW}),
        json!({"stage": ["expected"], "id": "job-1", "due": NOW}),
        json!({"stage": "started", "id": "job-1", "due": NOW}),
        json!({"stage": "expected", "id": "job-1"}),
        json!({"stage": "expected", "id": "job-1", "due": "soon"}),
        json!({"stage": "expected", "id": "job-1", "due": -1}),
        json!({"stage": "expected", "id": "job-1", "due": 9_223_372_036_854_775_808u64}),
        json!({"stage": "expected", "id": "job-1", "due": NOW, "time": NOW + 61}),
        json!({"stage": "expected", "id": "job-1", "due": NOW, "time": -1}),
        json!({"stage": "expected", "id": "job-1", "due": NOW, "time": 1.5}),
        json!({"stage": "expected", "id": "job-1", "due": NOW, "time": true}),
        json!({"stage": "expected", "id": "job-1", "due": NOW + 30, "time": NOW - 20}),
        json!({"stage": "expected", "id": "job-1", "due": NOW}),
        json!({"stage": "started", "id": "job-1", "time": NOW - 30}),
        json!({"stage": "started", "id": "job-1"}),
        json!({"stage": "progress", "id": "job-1", "due": 5}),
        json!({"stage": "progress", "id": "job-1"}),
        json!({"stage": "empty", "id": "job-1", "blocked": "../up"}),
        json!({"stage": "empty", "id": "job-1", "blocked": 5}),
        json!({"stage": "empty", "id": "job-1", "blocked": "held_by_operator"}),
        json!({"stage": "success", "id": "job-1"}),
        json!({"stage": "expected", "id": "scheduler-2", "due": NOW + 5}),
        json!({"stage": "started", "id": "scheduler-2"}),
        json!({"stage": "failed", "id": "scheduler-2"}),
        json!({"stage": "expected", "id": "scheduler-3", "due": NOW + 5}),
        json!({"stage": "started", "id": "scheduler-3"}),
        json!({"stage": "empty", "id": "scheduler-3", "blocked": "storage_hold"}),
    ] {
        let text = a.to_string();
        t.step(
            &format!("{host}out = ops_health.monitor(c, 'schedule.record', json.loads({text:?}))"),
            |c| health::monitor(c, "schedule.record", &a),
        );
    }

    // unchanged: no poll, a poll that matches the latest telemetry event, and ones that do not.
    t.step("out = ops_health.unchanged(c)", |c| {
        Ok(json!(health::unchanged(c)?))
    });
    for (until, matching) in [
        (json!(NOW + 5), true),
        (json!(NOW + 5), false),
        (json!(NOW), true),
        (json!(NOW + 60), true),
        (json!("later"), true),
        (json!(null), true),
    ] {
        let hash = if matching { "last_hash(c)" } else { "'other'" };
        let text = until.to_string();
        t.step(
            &format!("c.poll = dict(hash={hash}, until=json.loads({text:?}))\nout = ops_health.unchanged(c)"),
            |c| {
                let last: String = c
                    .db()
                    .query_row(
                        "select hash from events order by seq desc limit 1",
                        [],
                        |r| r.get(0),
                    )
                    .unwrap();
                let hash = if matching { last } else { "other".into() };
                c.poll = Some(json!({"hash": hash, "until": until}));
                Ok(json!(health::unchanged(c)?))
            },
        );
    }

    // health and its refresh: every alert above, deep and shallow, with and without a heartbeat.
    let publish = |c: &mut Store, op: &str, a: &Value| health::monitor_with(c, op, a, publications);
    for a in [
        json!({}),
        json!({"deep": true}),
        json!({"deep": 1, "controller": true}),
        json!({"log_bytes": 256}),
    ] {
        let text = a.to_string();
        t.step(
            &format!("out = ops_health.monitor(c, 'health', json.loads({text:?}))"),
            |c| publish(c, "health", &a),
        );
    }
    t.step(
        "out = ops_health.monitor(c, 'health.refresh', {'max_idle': 5})",
        |c| publish(c, "health.refresh", &json!({"max_idle": 5})),
    );
    t.step("out = ops_health.monitor(c, 'health.refresh', {})", |c| {
        publish(c, "health.refresh", &json!({}))
    });
    t.step(
        "out = ops_health.monitor(c, 'health', dict(heartbeat=str(c.home / 'heartbeat.json')))",
        |c| {
            let path = c.home.join("heartbeat.json").to_str().unwrap().to_string();
            publish(c, "health", &json!({"heartbeat": path}))
        },
    );
    // The marker is ours now, so it is replaced.
    t.step(
        "out = ops_health.monitor(c, 'health', dict(heartbeat=str(c.home / 'heartbeat.json')))",
        |c| {
            let path = c.home.join("heartbeat.json").to_str().unwrap().to_string();
            publish(c, "health", &json!({"heartbeat": path}))
        },
    );
    for (name, text) in [
        ("foreign.json", r#"{"source": "someone else"}"#),
        ("broken.json", "{not json"),
        ("list.json", "[1, 2]"),
    ] {
        for dir in [&t.py, &t.rs] {
            std::fs::write(dir.join(name), text).unwrap();
        }
        t.step(
            &format!(
                "out = ops_health.monitor(c, 'health', dict(heartbeat=str(c.home / {name:?})))"
            ),
            |c| {
                let path = c.home.join(name).to_str().unwrap().to_string();
                publish(c, "health", &json!({"heartbeat": path}))
            },
        );
    }
    t.step(
        "out = ops_health.monitor(c, 'health', dict(heartbeat=5))",
        |c| publish(c, "health", &json!({"heartbeat": 5})),
    );

    // A host sample is due again. The sample reads live load, so only Rust runs: it records the
    // sample with the ring; the transaction is then rolled back and the ring restored.
    let ring = t.rs.join("logs/scheduler.jsonl");
    let before = std::fs::read(&ring).unwrap();
    let Open::Ready(mut c) = Store::open(&t.rs, &root(), "h-host", false) else {
        panic!("could not open the Rust twin");
    };
    let mut telemetry = c.need("telemetry", "scheduler").unwrap();
    telemetry["sampled"] = json!(NOW - 300);
    let data = telemetry.as_object().unwrap().clone();
    c.put("telemetry", "scheduler", &data, None).unwrap();
    for (stage, extra) in [
        ("expected", json!({"due": NOW})),
        ("started", json!({})),
        ("success", json!({})),
    ] {
        let mut a = json!({"id": "job-host", "stage": stage});
        a.as_object_mut()
            .unwrap()
            .extend(extra.as_object().unwrap().clone());
        let got = outcome(health::monitor(&mut c, "schedule.record", &a));
        assert!(got.get("ok").is_some(), "{got}");
    }
    let telemetry = c.need("telemetry", "scheduler").unwrap();
    assert_eq!(telemetry["sampled"], json!(NOW));
    assert!(telemetry["host"].is_object(), "{telemetry}");
    let after = std::fs::read(&ring).unwrap();
    assert!(after.len() > before.len());
    assert_eq!(telemetry["sha256"], json!(mw_core::sha256_hex(&after)));
    c.rollback();
    drop(c);
    std::fs::write(&ring, &before).unwrap();

    // A changed backup and a changed scheduler ring.
    t.step(
        "c.put('backup', 'bk-new', dict(c.need('backup', 'bk-new'), sha256='0' * 64))\n\
         out = ops_health.monitor(c, 'health', dict(deep=True))",
        |c| {
            let mut b = c.need("backup", "bk-new")?;
            b["sha256"] = json!("0".repeat(64));
            c.put("backup", "bk-new", b.as_object().unwrap(), None)?;
            publish(c, "health", &json!({"deep": true}))
        },
    );
    for dir in [&t.py, &t.rs] {
        let ring = dir.join("logs/scheduler.jsonl");
        let mut bytes = std::fs::read(&ring).unwrap();
        bytes.extend_from_slice(b"{}\n");
        std::fs::write(&ring, bytes).unwrap();
    }
    t.step("out = ops_health.monitor(c, 'health', {})", |c| {
        publish(c, "health", &json!({}))
    });
    // The changed ring is left alone, and its sample skipped.
    t.step(
        "out = [ops_health.schedule(c, dict(id='job-2', stage=s, due=1767000000)) for s in ('expected', 'started', 'success')]",
        |c| {
            let mut out = Vec::new();
            for s in ["expected", "started", "success"] {
                out.push(health::schedule(c, &json!({"id": "job-2", "stage": s, "due": NOW}))?);
            }
            Ok(Value::Array(out))
        },
    );

    // pressure: a hold left from an earlier cycle is cleared once alerts are gone; new alerts
    // pause through `c.call`, which Rust leaves to Python.
    t.step(
        "c.put('health_hold', 'storage', dict(pause_rev=99, causes=[['low_disk']]))\nout = ops_health.admission_held(c)",
        |c| {
            let hold = json!({"pause_rev": 99, "causes": [["low_disk"]]});
            c.put("health_hold", "storage", hold.as_object().unwrap(), None)?;
            Ok(json!(health::admission_held(c)?))
        },
    );
    t.step(
        "c.call = pending('pause is not in Rust yet')\nout = ops_health.pressure(c, dict(ops_health.limits(c, {}), disk_floor=2**62), apply=True)",
        |c| {
            let mut policy = health::limits(c, &json!({}))?;
            policy.insert("disk_floor".into(), json!(1u64 << 62));
            Ok(Value::Object(health::pressure(c, &policy, true, false, None)?))
        },
    );
    t.step(
        "out = ops_health.pressure(c, dict(ops_health.limits(c, {}), disk_floor=2**62, max_bytes=1), detailed=True)",
        |c| {
            let mut policy = health::limits(c, &json!({}))?;
            policy.insert("disk_floor".into(), json!(1u64 << 62));
            policy.insert("max_bytes".into(), json!(1));
            Ok(Value::Object(health::pressure(c, &policy, false, true, None)?))
        },
    );
    t.step("out = ops_health.emergency(c.home, 'tick')", |c| {
        Ok(health::emergency(&c.home, "tick")?.unwrap_or(Value::Null))
    });

    // A stale index or proof needs `readiness.workloads`, which Rust leaves to Python.
    t.step(
        "import commission_history\ncommission_history.historical = pending('not ported yet: readiness.workloads')\n\
         out = ops_health.monitor(c, 'health', dict(max_cache_age=0))",
        |c| publish(c, "health", &json!({"max_cache_age": 0})),
    );
}
