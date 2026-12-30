//! `engine/ops_lisa_versions.py` against vectors recorded from Python
//! (tests/vectors/ops_lisa_versions.py): Python's JSON reader (with Bun's JSONC), the C
//! `datetime.fromisoformat`, receipts, gate inventories and installations on disk.

mod common;

use mw_engine::ops::ops_lisa_versions::{self as lv, Failure, J};
use serde_json::{Map, Value, json};
use std::fs;
use std::os::unix::fs::symlink;

fn hex(s: &str) -> Vec<u8> {
    (0..s.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap())
        .collect()
}

fn tagged(v: &J) -> Value {
    match v {
        J::Null => Value::Null,
        J::Bool(b) => json!(b),
        J::Int(s) => json!({"int": s}),
        J::Float(f) => {
            let bits: String = f.to_be_bytes().iter().map(|b| format!("{b:02x}")).collect();
            json!({"float": bits})
        }
        J::Str(s) => json!(s),
        J::List(a) => Value::Array(a.iter().map(tagged).collect()),
        J::Dict(m) => {
            json!({"dict": m.iter().map(|(k, x)| json!([k, tagged(x)])).collect::<Vec<_>>()})
        }
    }
}

fn parsed(r: Result<J, Failure>) -> Value {
    match r {
        Ok(v) => json!({"ok": serde_json::to_string(&tagged(&v)).unwrap()}),
        Err(Failure::Value) => json!("value"),
        Err(Failure::Fallback) => json!("fallback"),
    }
}

#[test]
fn documents_match_python() {
    let v = common::vectors("ops_lisa_versions");
    let mut failures = Vec::new();
    for case in v["documents"].as_array().unwrap() {
        let data = match case[0].as_str().unwrap() {
            "oversize" => {
                let mut d = b"{\"a\": \"".to_vec();
                d.extend(std::iter::repeat_n(b'x', 16 * 1024 * 1024));
                d.extend_from_slice(b"\"}");
                d
            }
            h => hex(h),
        };
        let got = parsed(lv::document(&data, case[1].as_bool().unwrap()));
        if got != case[2] {
            failures.push(format!(
                "{:?} bun={}: expected {}, got {got}",
                String::from_utf8_lossy(&data),
                case[1],
                case[2]
            ));
        }
    }
    assert!(
        failures.is_empty(),
        "{} documents differ:\n{}",
        failures.len(),
        failures.join("\n")
    );
}

#[test]
fn isoformat_matches_python() {
    let v = common::vectors("ops_lisa_versions");
    let mut failures = Vec::new();
    for case in v["isoformats"].as_array().unwrap() {
        let text = case[0].as_str().unwrap();
        let got = json!(lv::isoformat(text));
        if got != case[1] {
            failures.push(format!("{text:?}: expected {}, got {got}", case[1]));
        }
    }
    assert!(
        failures.is_empty(),
        "{} isoformats differ:\n{}",
        failures.len(),
        failures.join("\n")
    );
}

#[test]
fn versions_receipts_and_gates_match_python() {
    let v = common::vectors("ops_lisa_versions");
    let mut failures = Vec::new();
    for case in v["versions"].as_array().unwrap() {
        let got = json!(lv::version_match(case[0].as_str().unwrap()));
        if got != case[1] {
            failures.push(format!("version {}: got {got}", case[0]));
        }
    }
    for case in v["receipts"].as_array().unwrap() {
        let got = match lv::receipt_info(&hex(case[0].as_str().unwrap())) {
            Ok(info) => json!({"ok": info}),
            Err(Failure::Value) => json!("value"),
            Err(Failure::Fallback) => json!("fallback"),
        };
        if got != case[1] {
            failures.push(format!(
                "receipt {}: expected {}, got {got}",
                case[0], case[1]
            ));
        }
    }
    for case in v["gates"].as_array().unwrap() {
        let scripts = lv::loads(&case[1].to_string()).unwrap();
        let got = common::outcome(
            lv::gate_inventory(&hex(case[0].as_str().unwrap()), &scripts).map(|g| json!(g)),
        );
        if got != case[2] {
            failures.push(format!(
                "gates {}: expected {}, got {got}",
                case[0], case[2]
            ));
        }
    }
    assert!(
        failures.is_empty(),
        "{} differ:\n{}",
        failures.len(),
        failures.join("\n")
    );
}

#[test]
fn installations_match_python() {
    let v = common::vectors("ops_lisa_versions");
    let mut failures = Vec::new();
    for case in v["installations"].as_array().unwrap() {
        let name = case[0].as_str().unwrap();
        let spec = &case[1];
        let tmp = common::scratch("lisa");
        let base = fs::canonicalize(&tmp.0).unwrap();
        let root = base.join("repo");
        fs::create_dir(&root).unwrap();
        for (rel, content) in spec["disk"].as_object().into_iter().flatten() {
            let path = root.join(rel);
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            if let Some(link) = content.get("link") {
                symlink(link.as_str().unwrap(), &path).unwrap();
            } else if content.get("dir").is_some() {
                fs::create_dir_all(&path).unwrap();
            } else if let Some(size) = content.get("size") {
                fs::write(&path, vec![0u8; size.as_u64().unwrap() as usize]).unwrap();
            } else {
                fs::write(&path, content.as_str().unwrap()).unwrap();
            }
        }
        let snapshot: Vec<(String, Vec<u8>)> = spec["snapshot"]
            .as_object()
            .into_iter()
            .flatten()
            .map(|(k, v)| (k.clone(), v.as_str().unwrap().as_bytes().to_vec()))
            .collect();
        let mut sources = Map::new();
        for (k, v) in spec["sources"].as_object().into_iter().flatten() {
            let v = match v.as_str() {
                Some(rel) if k == "receipt" => json!(root.join(rel).to_str().unwrap()),
                _ => v.clone(),
            };
            sources.insert(k.clone(), v);
        }
        let mut unknown = Vec::new();
        let result = lv::installation(&root, &snapshot, &sources, &mut unknown);
        let got = match result {
            Err(e) if e.code == mw_store::FALLBACK => json!("fallback"),
            other => json!({"result": common::outcome(other), "unknown": unknown}),
        };
        if got != case[2] {
            failures.push(format!("{name}: expected {}, got {got}", case[2]));
        }
    }
    assert!(
        failures.is_empty(),
        "{} installations differ:\n{}",
        failures.len(),
        failures.join("\n")
    );
}
