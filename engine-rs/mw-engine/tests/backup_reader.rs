//! `engine/backup_reader.py` against vectors recorded from Python
//! (tests/vectors/backup_reader.py): gzip and zstd tar archives read through `contents` the way
//! `ops.restore` reads them.

mod common;

use mw_engine::ops::backup_reader;
use serde_json::{Value, json};
use std::fs;

fn hex(s: &str) -> Vec<u8> {
    (0..s.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap())
        .collect()
}

fn text(b: &[u8]) -> String {
    b.iter().map(|x| format!("{x:02x}")).collect()
}

#[test]
fn archives_match_python() {
    let v = common::vectors("backup_reader");
    let tmp = common::scratch("reader");
    let path = tmp.0.join("backup.tgz");
    let mut failures = Vec::new();
    for case in v["archives"].as_array().unwrap() {
        let name = case[0].as_str().unwrap();
        fs::write(&path, hex(case[1].as_str().unwrap())).unwrap();
        let every = case[2].as_bool().unwrap();
        let result = backup_reader::contents(&path, |archive| {
            let mut log = Vec::new();
            while let Some(m) = archive.next()? {
                let mut row = vec![
                    json!(text(&m.name)),
                    json!(text(&[m.kind])),
                    json!(m.size as i64),
                    json!(m.mode as i64),
                    json!(text(&m.linkname)),
                    json!(m.isfile()),
                    json!(m.issparse()),
                ];
                if every || (m.isfile() && !m.issparse()) {
                    let mut out = Vec::new();
                    if archive.extract(&m, &mut out)? {
                        row.push(json!(mw_core::sha256_hex(&out)));
                    } else {
                        row.push(Value::Null);
                    }
                }
                log.push(Value::Array(row));
            }
            Ok(Value::Array(log))
        });
        let got = common::outcome(result);
        if got != case[3] {
            failures.push(format!("{name}: expected {}, got {got}", case[3]));
        }
    }
    assert!(
        failures.is_empty(),
        "{} archives differ:\n{}",
        failures.len(),
        failures.join("\n")
    );
}
