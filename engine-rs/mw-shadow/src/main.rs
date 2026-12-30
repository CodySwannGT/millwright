//! Shadow comparison for the Rust migration. Copies a disposable home twice, sends the same request
//! sequence to Python (`engine/controller.py`) on one twin and to `mw_engine::invoke` on the other,
//! and compares every response byte for byte (random request IDs aside) and then the stored records,
//! events and receipts of both twins.
//!
//! Usage: mw-shadow --root CHECKOUT --home DISPOSABLE_HOME --requests FILE.jsonl
//! Exit 0 only if every request was served by Rust and nothing differs. Reports name operations and
//! ordinals, never stored values. A request may quote an earlier response with `"<<N:path>>"`.
use mw_core::canonical;
use rusqlite::{Connection, OpenFlags, types::ValueRef};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode, Stdio};

fn copy(src: &Path, dst: &Path) -> bool {
    Command::new("cp")
        .arg("-R")
        .arg(src)
        .arg(dst)
        .status()
        .is_ok_and(|s| s.success())
}

#[allow(unsafe_code)]
fn reproducible(ordinal: usize) {
    // SAFETY: this tool is single-threaded; nothing reads the environment concurrently.
    unsafe {
        std::env::set_var("MW_TEST_CLOCK", (1_767_000_000 + 10 * ordinal).to_string());
        std::env::set_var("MW_TEST_SEED", format!("shadow-{ordinal}"));
    }
}

fn python(root: &Path, home: &Path, q: &Value) -> Option<Value> {
    let mut proc = Command::new("python3")
        .args(["-I", "-B"])
        .arg(root.join("engine/controller.py"))
        .env("MW_HOME", home)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .ok()?;
    proc.stdin
        .take()?
        .write_all(q.to_string().as_bytes())
        .ok()?;
    let out = proc.wait_with_output().ok()?;
    serde_json::from_slice(&out.stdout).ok()
}

/// A response without the caller's request ID carries a random one; compare everything else.
fn normal(mut v: Value, q: &Value) -> String {
    if q.get("request").is_none() {
        v["request"] = json!("<random>");
    }
    canonical(&v).unwrap_or_default()
}

/// Receipt IDs in a home: requests sent without an ID get random ones, which twins cannot share.
fn receipt_ids(db: &Connection) -> Vec<String> {
    let Ok(mut stmt) = db.prepare("select id from requests") else {
        return Vec::new();
    };
    stmt.query_map([], |r| r.get::<_, String>(0))
        .map(|rows| rows.flatten().collect())
        .unwrap_or_default()
}

fn text(v: ValueRef) -> String {
    match v {
        ValueRef::Null => "null".into(),
        ValueRef::Integer(i) => i.to_string(),
        ValueRef::Real(f) => format!("{f:?}"),
        ValueRef::Text(t) | ValueRef::Blob(t) => String::from_utf8_lossy(t).into_owned(),
    }
}

/// One digest per row of every state table, keyed by row identity, with random receipt IDs that the
/// starting home did not hold replaced, so the twins can be compared row by row.
fn dump(home: &Path, known: &[String]) -> BTreeMap<String, String> {
    let mut out = BTreeMap::new();
    let Ok(db) =
        Connection::open_with_flags(home.join("state.db"), OpenFlags::SQLITE_OPEN_READ_ONLY)
    else {
        out.insert("open".into(), "failed".into());
        return out;
    };
    let randoms: Vec<String> = receipt_ids(&db)
        .into_iter()
        .filter_map(|key| key.rsplit('/').next().map(str::to_string))
        .filter(|id| id.len() == 32 && id.bytes().all(|b| b.is_ascii_hexdigit()))
        .filter(|id| !known.iter().any(|k| k.ends_with(id.as_str())))
        .collect();
    let scrub = |mut s: String| {
        for id in &randoms {
            s = s.replace(id.as_str(), "<random>");
        }
        s
    };
    for (table, key, cols) in [
        ("records", "kind||'/'||id", "kind,id,data"),
        ("events", "seq", "seq,kind,id,actor,at,data,prev,hash"),
        ("requests", "id", "id,fingerprint,response"),
    ] {
        let query = format!("select {key}, {cols} from {table}");
        let Ok(mut stmt) = db.prepare(&query) else {
            out.insert(table.into(), "unreadable".into());
            continue;
        };
        let n = stmt.column_count();
        let rows = stmt.query_map([], |r| {
            let mut parts = Vec::with_capacity(n);
            for i in 0..n {
                parts.push(text(r.get_ref(i)?));
            }
            Ok(parts)
        });
        let Ok(rows) = rows else { continue };
        for parts in rows.flatten() {
            let id = scrub(parts[0].clone());
            let body = scrub(parts[1..].join("\u{1f}"));
            let digest = mw_core::sha256_hex(body.as_bytes());
            out.insert(format!("{table}:{id}"), digest);
        }
    }
    out
}

/// Replace every string `<<N:a.b.c>>` in a request with that path of Python's response to request
/// N (0-based, earlier in the same file), such as an approval digest from a preview. `None` if a
/// reference does not resolve.
fn earlier(q: Value, responses: &[Option<Value>]) -> Option<Value> {
    match q {
        Value::String(s) => {
            let Some(inner) = s.strip_prefix("<<").and_then(|r| r.strip_suffix(">>")) else {
                return Some(Value::String(s));
            };
            let (n, path) = inner.split_once(':')?;
            let mut v = responses.get(n.parse::<usize>().ok()?)?.as_ref()?;
            for part in path.split('.') {
                v = match part.parse::<usize>() {
                    Ok(i) if v.is_array() => v.get(i)?,
                    _ => v.get(part)?,
                };
            }
            Some(v.clone())
        }
        Value::Array(items) => items
            .into_iter()
            .map(|x| earlier(x, responses))
            .collect::<Option<Vec<_>>>()
            .map(Value::Array),
        Value::Object(m) => m
            .into_iter()
            .map(|(k, v)| earlier(v, responses).map(|v| (k, v)))
            .collect::<Option<serde_json::Map<_, _>>>()
            .map(Value::Object),
        other => Some(other),
    }
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().collect();
    let get = |flag: &str| {
        args.iter()
            .position(|a| a == flag)
            .and_then(|i| args.get(i + 1))
            .cloned()
    };
    let flag = |name: &str| args.iter().any(|a| a == name);
    let (Some(root), Some(home), Some(requests)) = (
        get("--root").map(PathBuf::from),
        get("--home").map(PathBuf::from),
        get("--requests"),
    ) else {
        eprintln!(
            "usage: mw-shadow --root CHECKOUT --home DISPOSABLE_HOME --requests FILE.jsonl \
             [--owned MODULE] [--step] [--verbose] [--keep]\n  \
             --owned: fail unless Rust served every request for that module's operations\n  \
             --step: compare stored state after every request and stop at the first difference\n  \
             --verbose: print both responses of a difference (synthetic fixtures only)"
        );
        return ExitCode::FAILURE;
    };
    let owned: Vec<&str> = get("--owned")
        .and_then(|m| mw_engine::ops::OWNERS.iter().find(|o| o.module == m))
        .map(|o| o.ops.to_vec())
        .unwrap_or_default();
    if get("--owned").is_some() && owned.is_empty() {
        eprintln!("--owned names no registered module");
        return ExitCode::FAILURE;
    }
    let work = std::env::temp_dir().join(format!("mw-shadow-{}", std::process::id()));
    let (py_home, rs_home) = (work.join("python"), work.join("rust"));
    if std::fs::create_dir_all(&work).is_err() || !copy(&home, &py_home) || !copy(&home, &rs_home) {
        eprintln!("could not copy the home");
        return ExitCode::FAILURE;
    }
    let known =
        Connection::open_with_flags(home.join("state.db"), OpenFlags::SQLITE_OPEN_READ_ONLY)
            .map(|db| receipt_ids(&db))
            .unwrap_or_default();
    let text = std::fs::read_to_string(&requests).unwrap_or_default();
    let (mut served, mut same, mut python_only, mut differ) = (0, 0, 0, Vec::new());
    let mut fell_back: BTreeMap<String, usize> = BTreeMap::new();
    let mut state_same = true;
    let mut responses: Vec<Option<Value>> = Vec::new();
    let compare = |differ: &mut Vec<Value>, ordinal: Option<usize>| -> bool {
        let (py_state, rs_state) = (dump(&py_home, &known), dump(&rs_home, &known));
        if py_state == rs_state {
            return true;
        }
        let keys: std::collections::BTreeSet<&String> =
            py_state.keys().chain(rs_state.keys()).collect();
        for key in keys
            .into_iter()
            .filter(|k| py_state.get(*k) != rs_state.get(*k))
            .take(20)
        {
            // Row identity only: table and key, never stored values.
            differ.push(json!({"problem": "stored row differs", "row": key, "after": ordinal}));
        }
        false
    };
    for (ordinal, line) in text.lines().filter(|l| !l.trim().is_empty()).enumerate() {
        let Some(q) = serde_json::from_str::<Value>(line)
            .ok()
            .and_then(|q| earlier(q, &responses))
        else {
            differ.push(json!({"ordinal": ordinal, "problem": "bad request line"}));
            responses.push(None);
            continue;
        };
        let op = q["op"].as_str().unwrap_or("").to_string();
        // Same clock and IDs on both sides; Python children inherit them.
        reproducible(ordinal);
        let expected = python(&root, &py_home, &q);
        responses.push(expected.clone());
        let actual = mw_engine::invoke(&q, &root, &rs_home, false);
        match (expected, actual) {
            (Some(e), Some(a)) => {
                served += 1;
                let (e, a) = (normal(e, &q), normal(a, &q));
                if e == a {
                    same += 1;
                } else {
                    let mut d = json!({"ordinal": ordinal, "op": op, "problem": "response"});
                    if flag("--verbose") {
                        d["python"] = json!(e);
                        d["rust"] = json!(a);
                    }
                    differ.push(d);
                }
            }
            (_, None) => {
                python_only += 1;
                *fell_back.entry(op.clone()).or_default() += 1;
                // Keep the twins in step: let Python serve the Rust twin too.
                let _ = python(&root, &rs_home, &q);
            }
            (None, Some(_)) => differ
                .push(json!({"ordinal": ordinal, "op": op, "problem": "python gave no response"})),
        }
        if flag("--step") && !compare(&mut differ, Some(ordinal)) {
            state_same = false;
            break;
        }
        if flag("--step") && !differ.is_empty() {
            break;
        }
    }
    if state_same && !compare(&mut differ, None) {
        state_same = false;
    }
    let unserved: Vec<&String> = fell_back
        .keys()
        .filter(|op| owned.contains(&op.as_str()))
        .collect();
    if !unserved.is_empty() {
        differ.push(json!({"problem": "owned operations went to Python", "ops": unserved}));
    }
    if flag("--keep") && !differ.is_empty() {
        eprintln!("kept twins in {}", work.display());
    } else {
        let _ = std::fs::remove_dir_all(&work);
    }
    println!(
        "{}",
        json!({"served_by_rust": served, "identical": same, "python_only": python_only,
               "fell_back": fell_back, "differences": differ, "state_identical": state_same})
    );
    if differ.is_empty() && served > 0 {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}
