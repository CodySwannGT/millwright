//! `engine/backup_storage.py` against vectors recorded from Python
//! (tests/vectors/backup_storage.py): budgets, plans, the pinned scratch directory and the
//! anonymous snapshot stream, on real directories named through placeholders.

mod common;

use mw_engine::ops::backup_snapshot::Frozen;
use mw_engine::ops::backup_storage as s;
use serde_json::{Map, Value, json};
use std::fs::{self, OpenOptions};
use std::io::{Seek, SeekFrom};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt, symlink};
use std::path::{Path, PathBuf};

fn hex(s: &str) -> Vec<u8> {
    (0..s.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap())
        .collect()
}

fn sub(value: &Value, env: &Map<String, Value>) -> Value {
    match value {
        Value::String(s) => {
            if let Some(v) = env.get(s) {
                v.clone()
            } else if let Some(rest) = s.strip_prefix("$tmp") {
                json!(format!("{}{rest}", env["$tmp"].as_str().unwrap()))
            } else {
                value.clone()
            }
        }
        Value::Object(m) => {
            Value::Object(m.iter().map(|(k, v)| (k.clone(), sub(v, env))).collect())
        }
        Value::Array(a) => Value::Array(a.iter().map(|v| sub(v, env)).collect()),
        _ => value.clone(),
    }
}

fn mode(path: &Path, m: u32) {
    fs::set_permissions(path, fs::Permissions::from_mode(m)).unwrap();
}

fn world(tmp: &Path) -> Map<String, Value> {
    for (name, m) in [("home", 0o700), ("scratch", 0o700), ("open", 0o755)] {
        fs::create_dir(tmp.join(name)).unwrap();
        mode(&tmp.join(name), m);
    }
    symlink("scratch", tmp.join("link")).unwrap();
    let st = fs::metadata(tmp.join("scratch")).unwrap();
    let mut env = Map::new();
    env.insert("$tmp".into(), json!(tmp.to_str().unwrap()));
    env.insert("$dev".into(), json!(st.dev()));
    env.insert("$ino".into(), json!(st.ino()));
    env.insert(
        "$home_dev".into(),
        json!(fs::metadata(tmp.join("home")).unwrap().dev()),
    );
    env.insert(
        "$open_ino".into(),
        json!(fs::metadata(tmp.join("open")).unwrap().ino()),
    );
    env
}

fn run_snapshot(tmp: &Path, a: &Value) -> Value {
    let mut plan = a[0].clone();
    let linked = plan.as_object_mut().unwrap().remove("linked").is_some();
    let scratch = tmp.join("scratch");
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .open(scratch.join("f"))
        .unwrap();
    file.set_permissions(fs::Permissions::from_mode(
        u32::from_str_radix(a[1].as_str().unwrap(), 8).unwrap(),
    ))
    .unwrap();
    if !linked {
        fs::remove_file(scratch.join("f")).unwrap();
    }
    let mut log = Vec::new();
    match s::Snapshot::new(file, &plan, &scratch) {
        Err(e) => log.push(common::outcome(Err(e))),
        Ok(mut snap) => {
            log.push(json!({"ok": null}));
            for op in a[2].as_array().unwrap() {
                let arg = &op[1];
                match op[0].as_str().unwrap() {
                    "write" => log.push(common::outcome(
                        snap.write(&hex(arg.as_str().unwrap())).map(|n| json!(n)),
                    )),
                    "tell" => log.push(json!({"ok": snap.tell()})),
                    "finish" => log.push(common::outcome(snap.finish().map(|_| Value::Null))),
                    "drain" => {
                        let mut target = Vec::new();
                        log.push(common::outcome(
                            snap.drain(&mut target).map(|()| Value::Null),
                        ));
                        log.push(json!(
                            target
                                .iter()
                                .map(|b| format!("{b:02x}"))
                                .collect::<String>()
                        ));
                    }
                    "reserve" => log.push(common::outcome(snap.reserve().map(|()| Value::Null))),
                    "chmod" => mode(
                        &scratch,
                        u32::from_str_radix(arg.as_str().unwrap(), 8).unwrap(),
                    ),
                    "rename" => fs::rename(&scratch, tmp.join("moved")).unwrap(),
                    "seek" => {
                        snap.stream
                            .seek(SeekFrom::Start(arg.as_str().unwrap().parse().unwrap()))
                            .unwrap();
                    }
                    other => panic!("no op {other}"),
                }
            }
        }
    }
    for d in [scratch, tmp.join("moved")] {
        if d.exists() {
            mode(&d, 0o700);
        }
    }
    Value::Array(log)
}

fn run(tmp: &Path, fname: &str, a: &Value) -> Value {
    match fname {
        "expansion" => {
            let members: Vec<s::Member> = a[0]
                .as_array()
                .unwrap()
                .iter()
                .map(|m| s::Member {
                    name: m[0].as_str().unwrap().into(),
                    size: m[1].as_u64().unwrap(),
                    isfile: m[2].as_bool().unwrap(),
                })
                .collect();
            let copies: Vec<(String, String)> = a[1]
                .as_array()
                .unwrap()
                .iter()
                .map(|c| (c[0].as_str().unwrap().into(), c[1].as_str().unwrap().into()))
                .collect();
            common::outcome(
                s::expansion(&members, &copies, a[2].as_u64().unwrap(), &a[3])
                    .map(|n| json!(n as u64)),
            )
        }
        "material" => common::outcome((|| {
            let mut m = s::Material::new(Path::new(a[0].as_str().unwrap()), &a[1])?;
            let block = u128::from(m.block);
            let mut out = vec![json!((m.used / block) as u64)];
            for charge in a[2].as_array().unwrap() {
                m.charge(
                    Path::new(charge[0].as_str().unwrap()),
                    charge[1].as_u64().unwrap(),
                )?;
                out.push(json!((m.used / block) as u64));
            }
            m.check(a[3].as_u64().unwrap())?;
            Ok(Value::Array(out))
        })()),
        "check_plan" => common::outcome(
            s::check_plan(Path::new(a[0].as_str().unwrap()), &a[1])
                .map(|p| json!(p.to_str().unwrap())),
        ),
        "stage" => common::outcome(s::stage(Path::new(a[0].as_str().unwrap()), &a[1], |_| {
            Ok(Value::Null)
        })),
        "snapshot" => run_snapshot(tmp, a),
        other => panic!("no Rust call for {other}"),
    }
}

#[test]
fn storage_matches_python() {
    let v = common::vectors("backup_storage");
    let mut failures = Vec::new();
    for case in v["cases"].as_array().unwrap() {
        let name = case["name"].as_str().unwrap();
        let scratch = common::scratch("storage");
        let tmp: PathBuf = fs::canonicalize(&scratch.0).unwrap();
        let env = world(&tmp);
        let got = run(
            &tmp,
            case["fn"].as_str().unwrap(),
            &sub(&case["args"], &env),
        );
        let got: Value =
            serde_json::from_str(&got.to_string().replace(tmp.to_str().unwrap(), "$tmp")).unwrap();
        // Recorded on macOS; where Linux differs (O_TMPFILE, posix_fallocate), also on Linux.
        let expect = match case.get("expect_linux") {
            Some(linux) if cfg!(target_os = "linux") => linux,
            _ => &case["expect"],
        };
        if got != *expect {
            failures.push(format!("{name}: expected {expect}, got {got}"));
        }
    }
    assert!(
        failures.is_empty(),
        "{} differ:\n{}",
        failures.len(),
        failures.join("\n")
    );
}
