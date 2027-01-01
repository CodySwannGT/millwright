//! `engine/backup_snapshot.py` against vectors recorded from Python
//! (tests/vectors/backup_snapshot.py): FrozenTar parts, inventory, expand and relocate_projects.

mod common;

use mw_engine::ops::backup_snapshot::{self as b, Frozen};
use serde_json::{Value, json};
use std::fs;
use std::os::unix::fs::{MetadataExt, PermissionsExt, symlink};
use std::path::{Path, PathBuf};

fn mode(path: &Path, m: &Value) {
    let m = u32::from_str_radix(m.as_str().unwrap(), 8).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(m)).unwrap();
}

fn setup(root: &Path, steps: &Value) {
    for step in steps.as_array().unwrap() {
        let rel = root.join(step[1].as_str().unwrap());
        match step[0].as_str().unwrap() {
            "file" => {
                fs::create_dir_all(rel.parent().unwrap()).unwrap();
                fs::write(&rel, step[2].as_str().unwrap()).unwrap();
                mode(&rel, &step[3]);
            }
            "dir" => {
                fs::create_dir_all(&rel).unwrap();
                mode(&rel, &step[2]);
            }
            "link" => {
                fs::create_dir_all(rel.parent().unwrap()).unwrap();
                symlink(step[2].as_str().unwrap(), &rel).unwrap();
            }
            other => panic!("no step {other}"),
        }
    }
}

fn walk(root: &Path, dir: &Path, out: &mut Vec<(String, Value)>) {
    for entry in fs::read_dir(dir).unwrap() {
        let path = entry.unwrap().path();
        let rel = path
            .strip_prefix(root)
            .unwrap()
            .to_str()
            .unwrap()
            .to_string();
        let st = fs::symlink_metadata(&path).unwrap();
        let mut row = vec![
            json!(rel),
            json!(st.mode() & 0o170000),
            json!(st.mode() & 0o7777),
        ];
        if st.is_file() {
            row.push(json!(fs::read_to_string(&path).unwrap()));
        } else if st.file_type().is_symlink() {
            row.push(json!(fs::read_link(&path).unwrap().to_str().unwrap()));
        }
        out.push((rel, Value::Array(row)));
        if st.is_dir() {
            walk(root, &path, out);
        }
    }
}

/// Python's `sorted(root.rglob("*"))`: paths compare part by part.
fn listing(root: &Path) -> Value {
    let mut out = Vec::new();
    walk(root, root, &mut out);
    out.sort_by(|a, b| {
        let pa: Vec<&str> = a.0.split('/').collect();
        let pb: Vec<&str> = b.0.split('/').collect();
        pa.cmp(&pb)
    });
    Value::Array(out.into_iter().map(|r| r.1).collect())
}

fn unlock(dir: &Path) {
    if let Ok(st) = fs::symlink_metadata(dir)
        && st.is_dir()
    {
        let _ = fs::set_permissions(dir, fs::Permissions::from_mode(0o700));
        if let Ok(entries) = fs::read_dir(dir) {
            for e in entries.flatten() {
                unlock(&e.path());
            }
        }
    }
}

fn run(tmp: &Path, case: &Value) -> (Value, Value) {
    let a = &case["args"];
    match case["fn"].as_str().unwrap() {
        "frozen" => {
            let home = tmp.join("home");
            if a[2] == json!(true) {
                fs::create_dir(&home).unwrap();
                mode(&home, &json!("700"));
            }
            let mut ft = b::FrozenTar::new(&home);
            if let Some(part) = a[0].as_u64() {
                ft.part_size = part;
                ft.max_parts = a[1].as_u64().unwrap() as usize;
            }
            let mut log = Vec::new();
            for op in a[3].as_array().unwrap() {
                match op[0].as_str().unwrap() {
                    "write" => log.push(common::outcome(
                        ft.write(op[1].as_str().unwrap().as_bytes())
                            .map(|n| json!(n)),
                    )),
                    "tell" => log.push(json!(ft.tell())),
                    "parts" => log.push(json!(ft.parts.len())),
                    "drain" => {
                        let mut target = Vec::new();
                        log.push(common::outcome(ft.drain(&mut target).map(|()| Value::Null)));
                        log.push(json!(String::from_utf8(target).unwrap()));
                    }
                    other => panic!("no op {other}"),
                }
            }
            drop(ft);
            let after = if a[2] == json!(true) {
                listing(&home)
            } else {
                Value::Null
            };
            (Value::Array(log), after)
        }
        "inventory" => {
            setup(tmp, &a[0]);
            let roots: Vec<&str> = a[1]
                .as_array()
                .unwrap()
                .iter()
                .map(|r| r.as_str().unwrap())
                .collect();
            let got = b::inventory(tmp, &roots).map(|entries| {
                let mut rows: Vec<Value> = entries
                    .iter()
                    .map(|(p, g)| {
                        let rel = if p == tmp {
                            ".".to_string()
                        } else {
                            let r = p.strip_prefix(tmp).unwrap().to_str().unwrap();
                            mw_engine::ops::ops_writer::pathlib_str(r)
                        };
                        let dir = g.2 & 0o170000 == 0o040000;
                        json!([rel, g.2, if dir { 0 } else { g.3 }, 6])
                    })
                    .collect();
                rows.sort_by_key(|r| r.to_string());
                Value::Array(rows)
            });
            unlock(tmp);
            (common::outcome(got), Value::Null)
        }
        "expand" => {
            setup(tmp, &a[0]);
            let got = common::outcome(b::expand(tmp, &a[1]).map(|()| Value::Null));
            (got, listing(tmp))
        }
        "relocate" => {
            let c = common::home(tmp, &case["records"], &json!({}));
            setup(&c.home, &a[0]);
            let old = match a[2].as_str().unwrap() {
                "$home" => c.home.to_str().unwrap().to_string(),
                other => other.to_string(),
            };
            let projects = a[1].as_array().unwrap();
            let stage = c.home.join("stage");
            let got =
                common::outcome(b::relocate_projects(&c, &stage, &old, projects).map(|v| json!(v)));
            let after = if stage.exists() {
                listing(&stage)
            } else {
                Value::Null
            };
            (got, after)
        }
        other => panic!("no Rust call for {other}"),
    }
}

/// The vectors were recorded on macOS, where a new symbolic link takes its permission bits from the
/// umask (0o755 here). Linux gives every link 0o777 and cannot change it, and Python there reports
/// 0o777 too. So on Linux the expected bits of each link are 0o777. Inventory rows carry the whole
/// `st_mode` ([path, mode, ...]); listing rows carry the type and the bits ([path, type, bits, ...]).
fn on_this_platform(v: &Value) -> Value {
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

#[test]
fn snapshot_matches_python() {
    let v = common::vectors("backup_snapshot");
    let mut failures = Vec::new();
    for case in v["cases"].as_array().unwrap() {
        let name = case["name"].as_str().unwrap();
        let scratch = common::scratch("snapshot");
        let tmp: PathBuf = fs::canonicalize(&scratch.0).unwrap();
        // As `tempfile.mkdtemp` makes it.
        mode(&tmp, &json!("700"));
        let (got, after) = run(&tmp, case);
        unlock(&tmp);
        let expect = on_this_platform(&case["expect"]);
        if got != expect {
            failures.push(format!("{name}: expected {expect}, got {got}"));
        }
        let want = on_this_platform(&case.get("after").cloned().unwrap_or(Value::Null));
        if after != want {
            failures.push(format!("{name}: left {after}, Python left {want}"));
        }
    }
    assert!(
        failures.is_empty(),
        "{} differ:\n{}",
        failures.len(),
        failures.join("\n")
    );
}
