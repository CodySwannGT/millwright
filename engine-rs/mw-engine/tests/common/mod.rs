//! Shared harness for the port-d vector tests: rebuild a home from the records a Python generator
//! dumped, run the Rust function, and compare its outcome, records and events with Python's.

#![allow(dead_code)]

use mw_store::{Error, FALLBACK, Open, Store};
use serde_json::{Value, json};
use std::fs;
use std::os::unix::fs::{PermissionsExt, symlink};
use std::path::{Path, PathBuf};
use std::sync::Once;
use std::sync::atomic::{AtomicUsize, Ordering};

static CLOCK: Once = Once::new();
static HOMES: AtomicUsize = AtomicUsize::new(0);

pub fn repo() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../..")
}

/// The generator's clock: set once, before any test reads `now()`.
pub fn clock(at: i64) {
    CLOCK.call_once(|| {
        // SAFETY: set once before any test thread reads the variable; every caller passes the
        // same value from the vectors.
        unsafe { std::env::set_var("MW_SHADOW_CLOCK", at.to_string()) };
    });
    assert_eq!(std::env::var("MW_SHADOW_CLOCK").unwrap(), at.to_string());
}

pub fn vectors(module: &str) -> Value {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("tests/vectors")
        .join(format!("{module}.json"));
    let v: Value = serde_json::from_str(&fs::read_to_string(&path).unwrap()).unwrap();
    clock(v["clock"].as_i64().unwrap());
    v
}

/// A scratch directory removed on drop.
pub struct Scratch(pub PathBuf);

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

pub fn scratch(tag: &str) -> Scratch {
    let n = HOMES.fetch_add(1, Ordering::SeqCst);
    let dir = std::env::temp_dir().join(format!("mw-port-d-{}-{tag}-{n}", std::process::id()));
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(&dir).unwrap();
    Scratch(dir)
}

/// A home holding exactly `records` (rowid, kind, id, data), with its own writer fence.
pub fn home(tmp: &Path, records: &Value, files: &Value) -> Box<Store> {
    let home = tmp.join("home");
    fs::create_dir(&home).unwrap();
    fs::set_permissions(&home, fs::Permissions::from_mode(0o700)).unwrap();
    // As `Context(init=True)` makes them.
    for name in [
        "repos",
        "intelligence",
        "artifacts",
        "workspaces",
        "keys",
        "logs",
    ] {
        fs::create_dir(home.join(name)).unwrap();
    }
    let db = rusqlite::Connection::open(home.join("state.db")).unwrap();
    db.execute_batch(&fs::read_to_string(repo().join("engine/schema.sql")).unwrap())
        .unwrap();
    for row in records.as_array().unwrap() {
        db.execute(
            "insert into records(rowid,kind,id,data) values(?,?,?,?)",
            rusqlite::params![
                row[0].as_i64().unwrap(),
                row[1].as_str().unwrap(),
                row[2].as_str().unwrap(),
                row[3].as_str().unwrap()
            ],
        )
        .unwrap();
    }
    drop(db);
    let fence = tmp.join("fence");
    let token = "vectors";
    fs::write(&fence, mw_core::digest(&json!(token)).unwrap()).unwrap();
    let meta = home.join("writer.json");
    fs::write(
        &meta,
        mw_core::canonical(&json!({"path": fence.to_str().unwrap(), "token": token})).unwrap(),
    )
    .unwrap();
    fs::set_permissions(&meta, fs::Permissions::from_mode(0o600)).unwrap();
    for (rel, spec) in files.as_object().into_iter().flatten() {
        let path = home.join(rel);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        if let Some(link) = spec["link"].as_str() {
            symlink(link, &path).unwrap();
            continue;
        }
        fs::write(&path, spec["text"].as_str().unwrap_or_default()).unwrap();
        let mode = u32::from_str_radix(spec["mode"].as_str().unwrap_or("600"), 8).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(mode)).unwrap();
    }
    match Store::open(&home, &repo(), "vectors", false) {
        Open::Ready(store) => store,
        Open::Python(reason) => panic!("store needs Python: {reason}"),
        Open::Failed(e) => panic!("store failed: {e:?}"),
    }
}

/// (records, events) as the generator dumps them.
pub fn dump(c: &Store) -> (Value, Value) {
    let mut stmt = c
        .db()
        .prepare("select rowid,kind,id,data from records order by rowid")
        .unwrap();
    let records: Vec<Value> = stmt
        .query_map([], |r| {
            Ok(json!([
                r.get::<_, i64>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, String>(3)?
            ]))
        })
        .unwrap()
        .map(Result::unwrap)
        .collect();
    let mut stmt = c
        .db()
        .prepare("select kind,id,actor,at,data,prev,hash from events order by seq")
        .unwrap();
    let events: Vec<Value> = stmt
        .query_map([], |r| {
            Ok(json!([
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, i64>(3)?,
                r.get::<_, String>(4)?,
                r.get::<_, String>(5)?,
                r.get::<_, String>(6)?
            ]))
        })
        .unwrap()
        .map(Result::unwrap)
        .collect();
    (Value::Array(records), Value::Array(events))
}

/// A Rust outcome in the generator's encoding.
pub fn outcome(result: Result<Value, Error>) -> Value {
    match result {
        Ok(v) => json!({"ok": v}),
        Err(e) if e.code == FALLBACK => match e.message.strip_prefix("not ported yet: ") {
            Some(what) => json!({"pending": what}),
            None => json!({"fallback": e.message}),
        },
        Err(e) => match e.exception {
            Some(name) => json!({"raise": name}),
            None => {
                let message = if e.message == e.code {
                    String::new()
                } else {
                    e.message
                };
                json!({"error": [e.code, message]})
            }
        },
    }
}

/// Sort a list the way the generator sorts Python sets.
pub fn sorted(mut items: Vec<Value>) -> Value {
    items.sort_by_key(|v| mw_core::canonical(v).unwrap_or_default());
    Value::Array(items)
}

/// Run every case of a module's vectors through `run` and report all mismatches at once.
pub fn check(module: &str, run: impl Fn(&str, &Value, Option<&Store>) -> Result<Value, Error>) {
    check_mut(module, |name, args, c| run(name, args, c.map(|c| &*c)));
}

/// `check` for functions that write through `&mut Store`.
pub fn check_mut(
    module: &str,
    mut run: impl FnMut(&str, &Value, Option<&mut Store>) -> Result<Value, Error>,
) {
    let v = vectors(module);
    let mut failures = Vec::new();
    let cases = v["cases"].as_array().unwrap();
    for case in cases {
        let name = case["name"].as_str().unwrap();
        let fname = case["fn"].as_str().unwrap();
        let tmp = scratch(module);
        let (got, state) = if case.get("records").is_some() {
            let mut c = home(&tmp.0, &case["records"], &case["files"]);
            let got = outcome(run(fname, &case["args"], Some(&mut *c)));
            let state = dump(&c);
            (got, Some(state))
        } else {
            (outcome(run(fname, &case["args"], None)), None)
        };
        if got != case["expect"] {
            failures.push(format!(
                "{name} ({fname}): expected {}, got {got}",
                case["expect"]
            ));
            continue;
        }
        if let Some((records, events)) = state {
            if records != case["after"] {
                failures.push(format!("{name} ({fname}): records differ: {records}"));
            }
            if events != case["events"] {
                failures.push(format!("{name} ({fname}): events differ: {events}"));
            }
        }
    }
    assert!(
        failures.is_empty(),
        "{} of {} {module} vectors differ:\n{}",
        failures.len(),
        cases.len(),
        failures.join("\n")
    );
}

/// The vectors were recorded under umask 022 (their generators set it): files and folders that a
/// case creates take their modes from it in both engines, as in Python, so a login umask such as
/// 002 must not change the expected modes.
pub fn recorded_umask() {
    // SAFETY: umask only sets the process file-creation mask; every test here sets the same value.
    unsafe {
        libc::umask(0o022);
    }
}

/// The vectors were recorded on macOS, where a new symbolic link takes its permission bits from the
/// umask (0o755 here). Linux gives every link 0o777 and cannot change it, and Python there reports
/// 0o777 too. So on Linux the expected bits of each link are 0o777. Inventory rows carry the whole
/// `st_mode` ([path, mode, ...]); listing rows carry the type and the bits ([path, type, bits, ...]).
pub fn links_here(v: &Value) -> Value {
    const LINK: u64 = 0o120000;
    let mut v = v.clone();
    if cfg!(target_os = "linux") {
        fix_links(&mut v, LINK);
    }
    v
}

fn fix_links(v: &mut Value, link: u64) {
    match v {
        Value::Array(items) => {
            let is_row = items.first().is_some_and(Value::is_string) && items.len() >= 3;
            if is_row {
                match (items[1].as_u64(), items[2].as_u64()) {
                    (Some(mode), _) if mode & 0o170000 == link && mode != link => {
                        items[1] = json!(link | 0o777);
                    }
                    (Some(kind), Some(_)) if kind == link => items[2] = json!(0o777),
                    _ => {}
                }
            }
            items.iter_mut().for_each(|x| fix_links(x, link));
        }
        Value::Object(m) => m.values_mut().for_each(|x| fix_links(x, link)),
        _ => {}
    }
}
