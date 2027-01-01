//! `ops_controls` against outcomes recorded from `engine/ops_controls.py` by vectors/ops_controls.py:
//! `supported`, `initial`, `swap`, and a local `Authority` reading and changing a registry file that
//! is missing, valid, invalid, a list, oversized, UTF-16, a symlink or a hard link.

mod common;

use mw_engine::ops::ops_controls as oc;
use mw_store::{Error, FALLBACK};
use serde_json::{Value, json};
use std::fs;
use std::path::Path;

fn outcome(result: Result<Value, Error>) -> Value {
    match result {
        Ok(v) => json!({ "ok": v }),
        Err(e) if e.code == FALLBACK => json!({"fallback": true}),
        Err(e) => match e.exception {
            Some(name) => json!({ "raised": name }),
            None => json!({"error": e.code, "message": e.text()}),
        },
    }
}

fn same(actual: &Value, expected: &Value, what: &str) {
    assert_eq!(
        serde_json::to_string(actual).unwrap(),
        serde_json::to_string(expected).unwrap(),
        "{what}"
    );
}

/// The same files the generator wrote for one scenario.
fn build(dir: &Path, name: &str, mode: &str, good: &Value) {
    fs::create_dir_all(dir).unwrap();
    let content: Option<Vec<u8>> = match name {
        "missing" => None,
        // Python's json.dumps(state): ", " and ": " separators, insertion order.
        "valid" => Some(mw_engine::py::dumps(good, &mw_engine::py::Dumps::default()).into_bytes()),
        "invalid" => Some(b"{".to_vec()),
        "list" => Some(b"[1, 2]".to_vec()),
        "big" => Some([" ".repeat(1024 * 1024).as_bytes(), b"{}"].concat()),
        "utf16" => {
            let text = mw_engine::py::dumps(good, &mw_engine::py::Dumps::default());
            let mut bytes = vec![0xff, 0xfe];
            for unit in text.encode_utf16() {
                bytes.extend(unit.to_le_bytes());
            }
            Some(bytes)
        }
        other => panic!("unknown scenario {other}"),
    };
    let path = dir.join("controls.json");
    if let Some(content) = content {
        let real = dir.join("real.json");
        fs::write(&real, content).unwrap();
        match mode {
            "symlink" => std::os::unix::fs::symlink(&real, &path).unwrap(),
            "hardlink" => fs::hard_link(&real, &path).unwrap(),
            _ => fs::rename(&real, &path).unwrap(),
        }
    }
}

#[test]
fn controls_match_python() {
    let v: Value = serde_json::from_str(
        &fs::read_to_string(
            common::repo().join("engine-rs/mw-engine/tests/vectors/ops_controls.json"),
        )
        .unwrap(),
    )
    .unwrap();
    for case in v["supported"].as_array().unwrap() {
        assert_eq!(
            json!(oc::supported(&case["state"])),
            case["supported"],
            "supported {}",
            case["state"]
        );
        assert_eq!(
            json!(oc::initial(&case["state"])),
            case["initial"],
            "initial {}",
            case["state"]
        );
    }
    for case in v["swap"].as_array().unwrap() {
        let result =
            oc::swap(&case["state"], &json!("plan-1"), &case["owner"]).map(|(a, b)| json!([a, b]));
        same(
            &outcome(result),
            &case["result"],
            &format!("swap {}", case["state"]),
        );
    }
    let tmp = common::scratch("ops-controls");
    let records = json!([
        [
            1,
            "system",
            "instance",
            "{\"id\":\"instance\",\"rev\":1,\"uuid\":\"u1\"}"
        ],
        [2, "writer", "primary", "{\"id\":\"primary\",\"rev\":1}"],
    ]);
    let mut c = common::home(&tmp.0, &records, &json!({}));
    let (good, target) = (&v["good"], &v["target"]);
    for (i, case) in v["local"].as_array().unwrap().iter().enumerate() {
        let (name, mode) = (
            case["name"].as_str().unwrap(),
            case["mode"].as_str().unwrap(),
        );
        let dir = tmp.0.join(format!("case-{i}"));
        build(&dir, name, mode, good);
        let path = dir.join("controls.json");
        let spec = json!(path.to_str().unwrap());
        let mut auth = oc::Authority::new(&c, &spec).unwrap();
        let read = outcome(auth.read(&mut c));
        if name == "utf16" && mode == "plain" {
            // Python decodes UTF-16 and UTF-32 JSON; Rust hands such a registry to Python.
            assert_eq!(read, json!({"fallback": true}));
            continue;
        }
        same(&read, &case["read"], &format!("read {name}/{mode}"));
        let expected = case.get("expected").unwrap_or(good);
        let wanted = case.get("target").unwrap_or(target);
        let change = outcome(auth.change(&mut c, expected, wanted).map(|()| Value::Null));
        same(&change, &case["change"], &format!("change {name}/{mode}"));
        let after = fs::read(&path)
            .ok()
            .map(|b| b.iter().map(|&x| x as char).collect::<String>());
        assert_eq!(json!(after), case["after"], "file after {name}/{mode}");
    }
    // The registry's parent is locked without blocking a second holder.
    let auth = oc::Authority::new(
        &c,
        &json!(tmp.0.join("case-3/controls.json").to_str().unwrap()),
    )
    .unwrap();
    let held = auth.lock().unwrap();
    assert!(held.is_some());
    let second = oc::Authority::new(&c, &json!(tmp.0.join("case-3/x").to_str().unwrap())).unwrap();
    assert_eq!(
        second.lock().unwrap_err().exception.as_deref(),
        Some("BlockingIOError")
    );
    drop(held);
    assert!(second.lock().unwrap().is_some());
}
