//! `engine/ops_writer.py` against vectors recorded from Python (tests/vectors/ops_writer.py):
//! the same declarative filesystem scenarios, the same calls, and the directory left behind.

mod common;

use mw_engine::ops::ops_writer as w;
use mw_store::Error;
use serde_json::{Value, json};
use std::cell::RefCell;
use std::fs::{self, File, OpenOptions};
use std::os::unix::fs::{FileExt, MetadataExt, PermissionsExt, symlink};
use std::path::{Path, PathBuf};

fn hex(s: &str) -> Vec<u8> {
    (0..s.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap())
        .collect()
}

fn text(b: &[u8]) -> String {
    b.iter().map(|x| format!("{x:02x}")).collect()
}

fn mode(m: &str) -> fs::Permissions {
    fs::Permissions::from_mode(u32::from_str_radix(m, 8).unwrap())
}

fn setup(root: &Path, steps: &Value) {
    for step in steps.as_array().unwrap() {
        let rel = root.join(step[1].as_str().unwrap());
        match step[0].as_str().unwrap() {
            "file" => {
                fs::create_dir_all(rel.parent().unwrap()).unwrap();
                fs::write(&rel, hex(step[2].as_str().unwrap())).unwrap();
                fs::set_permissions(&rel, mode(step[3].as_str().unwrap())).unwrap();
            }
            "dir" => {
                fs::create_dir_all(&rel).unwrap();
                fs::set_permissions(&rel, mode(step[2].as_str().unwrap())).unwrap();
            }
            "link" => symlink(step[2].as_str().unwrap(), &rel).unwrap(),
            "hard" => fs::hard_link(root.join(step[2].as_str().unwrap()), &rel).unwrap(),
            "rm" => {
                let st = fs::symlink_metadata(&rel).unwrap();
                if st.is_dir() {
                    fs::remove_dir_all(&rel).unwrap();
                } else {
                    fs::remove_file(&rel).unwrap();
                }
            }
            other => panic!("no step {other}"),
        }
    }
}

/// Python's `tmpXXXXXXXX` and `.transfer-XXXXXXXX` staging names, normalized.
fn name(rel: &str) -> String {
    let (dir, base) = match rel.rfind('/') {
        Some(i) => (&rel[..=i], &rel[i + 1..]),
        None => ("", rel),
    };
    let random = |s: &str| {
        s.len() == 8
            && s.bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
    };
    if let Some(rest) = base.strip_prefix("tmp")
        && random(rest)
    {
        return format!("{dir}tmp*");
    }
    if let Some(rest) = base.strip_prefix(".transfer-")
        && random(rest)
    {
        return format!("{dir}.transfer-*");
    }
    rel.to_string()
}

fn walk(root: &Path, dir: &Path, out: &mut Vec<Value>) {
    let mut entries: Vec<PathBuf> = fs::read_dir(dir)
        .unwrap()
        .map(|e| e.unwrap().path())
        .collect();
    entries.sort();
    for path in entries {
        let rel = path
            .strip_prefix(root)
            .unwrap()
            .to_str()
            .unwrap()
            .to_string();
        let st = fs::symlink_metadata(&path).unwrap();
        let mut row = vec![
            json!(name(&rel)),
            json!(st.mode() & 0o170000),
            json!(st.mode() & 0o7777),
        ];
        if st.is_file() {
            row.push(json!(st.nlink()));
            row.push(json!(text(&fs::read(&path).unwrap())));
        } else if st.file_type().is_symlink() {
            row.push(json!(fs::read_link(&path).unwrap().to_str().unwrap()));
        }
        out.push(Value::Array(row));
        if st.is_dir() {
            walk(root, &path, out);
        }
    }
}

fn listing(root: &Path) -> Value {
    let mut out = Vec::new();
    walk(root, root, &mut out);
    out.sort_by_key(|v| v.to_string());
    Value::Array(out)
}

fn mutate(root: &Path, rel: &str, then: &Value) {
    let path = root.join(rel);
    match then.as_str() {
        Some("replace") => {
            let other = root.join("other");
            fs::write(&other, "other").unwrap();
            fs::rename(&other, &path).unwrap();
        }
        Some("unlink") => fs::remove_file(&path).unwrap(),
        Some("hardlink") => fs::hard_link(&path, root.join("second")).unwrap(),
        Some("symlink") => {
            fs::remove_file(&path).unwrap();
            symlink("elsewhere", &path).unwrap();
        }
        None => {}
        Some(other) => panic!("no mutation {other}"),
    }
}

fn run(root: &Path, fname: &str, a: &Value) -> (Value, Value) {
    let rel = a[0].as_str().unwrap();
    let path = root.join(rel);
    match fname {
        "write" => (
            common::outcome(
                w::write(&path, &hex(a[1].as_str().unwrap()), a[2].as_bool().unwrap())
                    .map(|()| Value::Null),
            ),
            Value::Null,
        ),
        "private" => (
            common::outcome(w::private(&path).map(Value::String)),
            Value::Null,
        ),
        "exclusive" => {
            let other = a[1].as_str().map(|held| {
                let f = File::open(&path).unwrap();
                if held == "ex" {
                    f.lock().unwrap();
                } else {
                    f.lock_shared().unwrap();
                }
                f
            });
            let owner = File::open(&path).unwrap();
            let result = common::outcome(w::exclusive(&owner).map(|()| Value::Null));
            let probe = File::open(&path).unwrap();
            let seen = if probe.try_lock_shared().is_ok() {
                "free"
            } else {
                "locked"
            };
            drop((probe, owner, other));
            (result, json!(seen))
        }
        "current" => {
            let owner = File::open(&path).unwrap();
            mutate(root, rel, &a[1]);
            (
                common::outcome(w::current(&owner, &path).map(|b| json!(text(&b)))),
                Value::Null,
            )
        }
        "verify_transfer" => {
            let owner = File::open(&path).unwrap();
            let r = w::verify_transfer(&owner, &path, &a[1], a[2].as_str().unwrap());
            (common::outcome(r.map(|b| json!(text(&b)))), Value::Null)
        }
        "transfer" => {
            let owner = OpenOptions::new()
                .read(true)
                .write(true)
                .open(&path)
                .unwrap();
            let observed = hex(a[1].as_str().unwrap());
            let (target, archive, how) = (
                a[2].as_str().unwrap(),
                a[3].as_str().unwrap(),
                a[4].as_str().unwrap(),
            );
            let calls = RefCell::new(Vec::<String>::new());
            if how == "changed" {
                mutate(root, rel, &json!("replace"));
            }
            let mut commit = || -> Result<(), Error> {
                calls.borrow_mut().push("commit".into());
                if how == "commit error" {
                    return Err(Error::new("RETIRE_FAILED", ""));
                }
                if how == "commit replaces" {
                    mutate(root, rel, &json!("replace"));
                }
                Ok(())
            };
            let commit: Option<&mut dyn FnMut() -> Result<(), Error>> = if how.starts_with("commit")
            {
                Some(&mut commit)
            } else {
                None
            };
            let result = w::transfer(&owner, &path, &observed, target, archive, commit, || {
                calls.borrow_mut().push("body".into());
                if how == "body error" {
                    return Err(Error::new("BODY_FAILED", ""));
                }
                Ok(json!("done"))
            });
            let mut old = vec![0u8; 1024];
            let n = owner.read_at(&mut old, 0).unwrap();
            old.truncate(n);
            let calls = calls.borrow().clone();
            (
                common::outcome(result),
                json!({"calls": calls, "old": text(&old)}),
            )
        }
        other => panic!("no Rust call for {other}"),
    }
}

#[test]
fn scenarios_match_python() {
    common::recorded_umask();
    let v = common::vectors("ops_writer");
    let mut failures = Vec::new();
    for case in v["cases"].as_array().unwrap() {
        let label = case["name"].as_str().unwrap();
        let tmp = common::scratch("writer");
        let root = fs::canonicalize(&tmp.0).unwrap().join("d");
        fs::create_dir(&root).unwrap();
        setup(&root, &case["steps"]);
        let (got, seen) = run(&root, case["fn"].as_str().unwrap(), &case["args"]);
        let after = listing(&root);
        for dir in [root.clone()].into_iter().chain(
            fs::read_dir(&root)
                .unwrap()
                .map(|e| e.unwrap().path())
                .filter(|p| p.is_dir()),
        ) {
            let _ = fs::set_permissions(&dir, mode("700"));
        }
        // Recorded on macOS: on Linux, symbolic links have 0o777 (common::links_here).
        let (expect, saw, left) = (
            common::links_here(&case["expect"]),
            common::links_here(&case["seen"]),
            common::links_here(&case["after"]),
        );
        if got != expect {
            failures.push(format!("{label}: expected {expect}, got {got}"));
        }
        if seen != saw {
            failures.push(format!("{label}: saw {seen}, Python saw {saw}"));
        }
        if after != left {
            failures.push(format!("{label}: left {after}, Python left {left}"));
        }
    }
    assert!(
        failures.is_empty(),
        "{} differ:\n{}",
        failures.len(),
        failures.join("\n")
    );
}

fn observe(c: &mw_store::Store, tmp: &Path) -> Value {
    let mut seen = serde_json::Map::new();
    let meta = c.home.join("writer.json");
    let mut record = Value::Null;
    if let Ok(st) = fs::symlink_metadata(&meta)
        && !st.file_type().is_symlink()
    {
        seen.insert("meta_mode".into(), json!(st.mode() & 0o777));
        record = fs::read_to_string(&meta)
            .ok()
            .and_then(|t| serde_json::from_str(&t).ok())
            .unwrap_or(Value::Null);
    }
    if let Some(p) = record.get("path").and_then(Value::as_str) {
        let path = PathBuf::from(p);
        let in_fences = path
            .parent()
            .and_then(Path::file_name)
            .is_some_and(|n| n == ".mw-fences");
        let shown = if in_fences {
            "fences/*".to_string()
        } else if let Ok(rel) = path.strip_prefix(tmp) {
            rel.to_str().unwrap().to_string()
        } else {
            "outside".to_string()
        };
        seen.insert("path".into(), json!(shown));
        let token = record.get("token").cloned().unwrap_or(Value::Null);
        let hex64 = token.as_str().is_some_and(|t| {
            t.len() == 64
                && t.bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        });
        seen.insert(
            "token".into(),
            if hex64 {
                json!("64 hex")
            } else {
                token.clone()
            },
        );
        let valid = fs::read_to_string(&path).is_ok_and(|t| t == mw_core::digest(&token).unwrap());
        seen.insert("valid".into(), json!(valid));
        let authority = c.get("writer", "primary").unwrap();
        seen.insert(
            "authority".into(),
            match authority {
                None => Value::Null,
                Some(a) => {
                    json!(a.get("authority") == Some(&json!(mw_core::digest(&json!(p)).unwrap())))
                }
            },
        );
    }
    let fences = tmp.join(".mw-fences");
    if let Ok(st) = fs::symlink_metadata(&fences)
        && st.is_dir()
    {
        let mut rows: Vec<(String, Value)> = fs::read_dir(&fences)
            .unwrap()
            .map(|e| {
                let e = e.unwrap();
                let n = e.file_name().to_str().unwrap().to_string();
                let ok = n.len() == 32
                    && n.bytes()
                        .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b));
                let m = e.metadata().unwrap().mode() & 0o777;
                (n, json!([m, ok]))
            })
            .collect();
        rows.sort_by(|a, b| a.0.cmp(&b.0));
        seen.insert(
            "fences".into(),
            Value::Array(rows.into_iter().map(|r| r.1).collect()),
        );
        seen.insert("fences_mode".into(), json!(st.mode() & 0o777));
    }
    seen.insert("locked".into(), json!(c.writer_lock().is_some()));
    if c.writer_lock().is_some() {
        // Python opens `_writer_lock.name`: the fence named in writer.json, or `fence` when held.
        let name = record
            .get("path")
            .and_then(Value::as_str)
            .map(PathBuf::from)
            .unwrap_or_else(|| tmp.join("fence"));
        let probe = File::open(name).unwrap();
        seen.insert("shared".into(), json!(probe.try_lock().is_err()));
    }
    let list = |sql: &str| -> Value {
        let mut stmt = c.db().prepare(sql).unwrap();
        let rows: Vec<Value> = stmt
            .query_map([], |r| {
                Ok(json!([r.get::<_, String>(0)?, r.get::<_, String>(1)?]))
            })
            .unwrap()
            .map(Result::unwrap)
            .collect();
        Value::Array(rows)
    };
    seen.insert(
        "records".into(),
        list("select kind,id from records order by rowid"),
    );
    seen.insert(
        "events".into(),
        list("select kind,id from events order by seq"),
    );
    Value::Object(seen)
}

#[test]
fn fence_matches_python() {
    let v = common::vectors("ops_writer");
    let mut failures = Vec::new();
    for case in v["fences"].as_array().unwrap() {
        let label = case["name"].as_str().unwrap();
        let scratch = common::scratch("fence");
        let tmp = fs::canonicalize(&scratch.0).unwrap();
        // Open with an enrolled writer, then restore exactly Python's records and release the lock.
        let before = case["records"].as_array().unwrap();
        let mut rows: Vec<Value> = before
            .iter()
            .filter(|r| r[1] != "retirement")
            .cloned()
            .collect();
        if !rows.iter().any(|r| r[1] == "writer") {
            rows.push(json!([
                9999,
                "writer",
                "primary",
                "{\"authority\":\"open\"}"
            ]));
        }
        let mut c = common::home(&tmp, &json!(rows), &json!({}));
        drop(c.take_writer_lock());
        c.db()
            .execute_batch("delete from records; delete from events")
            .unwrap();
        for r in before {
            c.db()
                .execute(
                    "insert into records(rowid,kind,id,data) values(?,?,?,?)",
                    rusqlite::params![
                        r[0].as_i64().unwrap(),
                        r[1].as_str().unwrap(),
                        r[2].as_str().unwrap(),
                        r[3].as_str().unwrap()
                    ],
                )
                .unwrap();
        }
        setup(&tmp, &case["mutations"]);
        if case["held"] == json!(true) {
            c.hold_writer_lock(File::open(tmp.join("fence")).unwrap(), tmp.join("fence"));
        }
        let got = common::outcome(w::fence(&mut c).map(|()| Value::Null));
        let seen = observe(&c, &tmp);
        if got != case["expect"] {
            failures.push(format!("{label}: expected {}, got {got}", case["expect"]));
        }
        if seen != case["seen"] {
            failures.push(format!("{label}: saw {seen}, Python saw {}", case["seen"]));
        }
    }
    assert!(
        failures.is_empty(),
        "{} differ:\n{}",
        failures.len(),
        failures.join("\n")
    );
}
