//! Test support for helper modules: recorded Python vectors and disposable stores.
//!
//! `vectors/gen.py` runs the Python functions on synthetic inputs and records each outcome as
//! `{"ok": value}`, `{"error": code, "message": text}` (a `core.Error`) or `{"raised": TypeName}`.
//! `store` builds a home with the same rows the generator gives the Python functions.

use mw_core::{canonical, digest};
use mw_store::{Error, Open, Store};
use serde_json::{Value, json};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

pub fn root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../..")
}

/// The recorded cases of `vectors/<name>.json`.
pub fn vectors(name: &str) -> Vec<Value> {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join(format!("vectors/{name}.json"));
    let text = std::fs::read_to_string(&path).unwrap_or_else(|_| panic!("{}", path.display()));
    let v: Value = serde_json::from_str(&text).unwrap();
    let cases: Vec<Value> = v.as_array().unwrap().iter().map(joined).collect();
    assert!(!cases.is_empty(), "{name} has no cases");
    cases
}

/// `gen.pieces` undone: `{"$join": [pieces]}` is the string it was split from.
fn joined(v: &Value) -> Value {
    match v {
        Value::Object(m) if m.len() == 1 && m.contains_key("$join") => {
            let parts = m["$join"].as_array().expect("$join pieces");
            Value::String(
                parts
                    .iter()
                    .map(|p| p.as_str().expect("$join piece"))
                    .collect(),
            )
        }
        Value::Object(m) => Value::Object(m.iter().map(|(k, x)| (k.clone(), joined(x))).collect()),
        Value::Array(a) => Value::Array(a.iter().map(joined).collect()),
        other => other.clone(),
    }
}

/// A Rust outcome in the generator's form.
pub fn outcome(got: Result<Value, Error>) -> Value {
    match got {
        Ok(v) => json!({"ok": v}),
        Err(e) => match e.exception {
            Some(name) => json!({"raised": name}),
            None => json!({"error": e.code, "message": e.text()}),
        },
    }
}

/// Require the Rust outcome to equal the recorded Python outcome, integers and floats distinct.
pub fn check(case: &Value, got: Result<Value, Error>) {
    let got = outcome(got);
    assert_eq!(
        canonical(&got).unwrap(),
        canonical(&case["expect"]).unwrap(),
        "case {}",
        canonical(case).unwrap()
    );
}

static HOMES: AtomicU64 = AtomicU64::new(0);

/// A disposable home, removed when dropped.
pub struct Home(pub PathBuf);

impl Drop for Home {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

/// A store over a fresh home holding `rows` (`[kind, id, data]`, inserted as given, in order),
/// `events` (`[kind, id, body]`) and `artifacts` (hex-encoded blobs), at schema `version`. The instance is
/// "inst"; the request is "req".
pub fn store(rows: &Value, events: &Value, artifacts: &Value, version: i64) -> (Home, Box<Store>) {
    let n = HOMES.fetch_add(1, Ordering::SeqCst);
    let dir = std::env::temp_dir().join(format!("mw-engine-test-{}-{n}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(dir.join("artifacts")).unwrap();
    std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700)).unwrap();
    let home = Home(dir.clone());
    let lock = dir.join("writer.lock");
    std::fs::write(&lock, digest(&json!("token")).unwrap()).unwrap();
    let meta = json!({"path": lock.to_str().unwrap(), "token": "token"}).to_string();
    {
        use std::io::Write;
        let mut f = std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(dir.join("writer.json"))
            .unwrap();
        f.write_all(meta.as_bytes()).unwrap();
    }
    let db = rusqlite::Connection::open(dir.join("state.db")).unwrap();
    db.execute_batch(&std::fs::read_to_string(root().join("engine/schema.sql")).unwrap())
        .unwrap();
    db.execute_batch(&format!("pragma user_version={version}"))
        .unwrap();
    let insert = |kind: &str, id: &str, data: &Value| {
        db.execute(
            "insert into records values(?,?,?)",
            (kind, id, canonical(data).unwrap()),
        )
        .unwrap();
    };
    insert("system", "instance", &json!({"uuid": "inst"}));
    insert("writer", "primary", &json!({}));
    for row in rows.as_array().into_iter().flatten() {
        insert(row[0].as_str().unwrap(), row[1].as_str().unwrap(), &row[2]);
    }
    for (seq, e) in events.as_array().into_iter().flatten().enumerate() {
        let data = json!({"schema": 1, "request": "req", "instance": "inst", "body": e[2]});
        db.execute(
            "insert into events(kind,id,actor,at,data,prev,hash) values(?,?,'owner',0,?,'',?)",
            (
                e[0].as_str().unwrap(),
                e[1].as_str().unwrap(),
                canonical(&data).unwrap(),
                format!("h{seq}"),
            ),
        )
        .unwrap();
    }
    for text in artifacts.as_array().into_iter().flatten() {
        let bytes = &unhex(text.as_str().unwrap());
        std::fs::write(
            dir.join("artifacts").join(mw_core::sha256_hex(bytes)),
            bytes,
        )
        .unwrap();
    }
    drop(db);
    match Store::open(&dir, &root(), "req", false) {
        Open::Ready(s) => (home, s),
        other => panic!("store: {other:?}"),
    }
}

/// `store` for a recorded case: its `rows`, `events`, `artifacts` and `version` (default 4).
pub fn case_store(case: &Value) -> (Home, Box<Store>) {
    store(
        &case["rows"],
        &case["events"],
        &case["artifacts"],
        case["version"].as_i64().unwrap_or(4),
    )
}

pub fn unhex(s: &str) -> Vec<u8> {
    (0..s.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap())
        .collect()
}
