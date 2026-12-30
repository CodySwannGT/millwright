//! The operations `engine/core.py` serves itself in `Context.call`: `platform.notes`,
//! `audit.verify`, `record`, `list` and `evidence`. `setup` stays with Python until `cost.policy`
//! and `worker_policy` move.

use super::Owner;
use crate::py;
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store, require};
use serde_json::{Value, json};

pub const OWNER: Owner = Owner {
    module: "core",
    ops: &[
        "platform.notes",
        "audit.verify",
        "record",
        "list",
        "evidence",
    ],
    calls: &[],
    handle,
};

/// `a["key"]` where Python would raise KeyError for a missing key.
fn arg<'a>(a: &'a Value, key: &str) -> Result<&'a Value, Error> {
    a.get(key).ok_or_else(|| Error::raised("KeyError"))
}

/// A string argument passed to SQLite: Python binds str, int and float; others raise.
fn text_arg(a: &Value, key: &str) -> Result<String, Error> {
    match arg(a, key)? {
        Value::String(s) => Ok(s.clone()),
        // sqlite3 would bind these as numbers, which never match text keys: rare, leave to Python.
        Value::Number(_) | Value::Bool(_) | Value::Null => {
            Err(Error::new(FALLBACK, "non-text key"))
        }
        _ => Err(Error::raised("ProgrammingError")),
    }
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    match op {
        "platform.notes" => {
            let text = std::fs::read_to_string(c.root.join("docs/changelog.json"))
                .map_err(|_| Error::raised("FileNotFoundError"))?;
            let notes: Value = serde_json::from_str(&text)
                .map_err(|_| Error::new(FALLBACK, "changelog unreadable"))?;
            // An integer too large for 64 bits reads as a float here but stays an integer in Python.
            if has_wide_number(&notes) {
                return Err(Error::new(
                    FALLBACK,
                    "changelog number outside Rust's exact range",
                ));
            }
            Ok(notes)
        }
        "audit.verify" => {
            let mut prev = String::new();
            let mut n = 0u64;
            for (cols, hash) in c.events()? {
                let linked = cols[5].as_str() == Some(prev.as_str());
                let ok = linked
                    && digest(&Value::Array(cols))
                        .map(|h| h == hash)
                        .unwrap_or(false);
                require(ok, "audit_corrupt", "")?;
                prev = hash;
                n += 1;
            }
            Ok(json!({"count": n, "head": prev}))
        }
        "record" => {
            let (kind, id) = (text_arg(a, "kind")?, text_arg(a, "id")?);
            c.need(&kind, &id)
        }
        "list" => {
            let kind = text_arg(a, "kind")?;
            if kind == "project" && a.get("workloads") == Some(&Value::Bool(true)) {
                // readiness.workloads is not in Rust yet.
                return Err(Error::new(FALLBACK, "readiness.workloads"));
            }
            Ok(Value::Array(c.all(&kind)?))
        }
        "evidence" => {
            let hash = match arg(a, "hash")? {
                Value::String(s) => s.clone(),
                _ => return Err(Error::raised("TypeError")),
            };
            let bytes = c.read_artifact(&hash)?;
            let text = py::slice(&String::from_utf8_lossy(&bytes), None, Some(100_000));
            Ok(json!({"hash": hash, "text": text}))
        }
        _ => Err(Error::new("unknown_operation", "Try millwright --help")),
    }
}

fn has_wide_number(v: &Value) -> bool {
    match v {
        Value::Number(n) => n.as_f64().is_some_and(|f| {
            !n.is_i64() && !n.is_u64() && f.fract() == 0.0 && f.abs() >= 9.007_199_254_740_992e15
        }),
        Value::Array(items) => items.iter().any(has_wide_number),
        Value::Object(map) => map.values().any(has_wide_number),
        _ => false,
    }
}
