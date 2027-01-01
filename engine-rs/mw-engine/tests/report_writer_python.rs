//! `report_writer` compared with Python. Both twins share one writer authority, so its journal
//! beside the fence is shared too: Python runs the whole sequence first, recording each outcome and
//! the journal bytes, then the journal is removed and Rust runs the same sequence on its twin.
//! Synthetic data only.

use mw_engine::ops::report_writer;
use mw_store::{Error, FALLBACK, Open, Store};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

const CLOCK: &str = "1767000000";

fn root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../..")
}

fn entry(home: &Path, args: &[&str], stdin: Option<&str>) -> String {
    let mut cmd = Command::new("python3");
    cmd.args(["-I", "-B"])
        .arg(root().join("engine-rs/shadow/python_entry.py"))
        .arg(root().join("engine"))
        .args(args)
        .env("MW_HOME", home)
        .env("MW_SHADOW_CLOCK", CLOCK)
        .env("MW_SHADOW_SEED", "fresh")
        .current_dir(root())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit());
    let mut p = cmd.spawn().expect("python3");
    use std::io::Write;
    p.stdin
        .take()
        .unwrap()
        .write_all(stdin.unwrap_or("").as_bytes())
        .unwrap();
    let out = p.wait_with_output().unwrap();
    assert!(out.status.success(), "python failed: {args:?}");
    String::from_utf8(out.stdout).unwrap().trim().to_string()
}

fn rows(home: &Path) -> Vec<String> {
    let db = Connection::open(home.join("state.db")).unwrap();
    let mut out = Vec::new();
    for query in [
        "select kind||'/'||id||' '||data from records order by kind, id",
        "select seq||' '||kind||' '||id||' '||actor||' '||at||' '||data||' '||prev||' '||hash from events order by seq",
    ] {
        let mut stmt = db.prepare(query).unwrap();
        let found: Vec<String> = stmt
            .query_map([], |r| r.get(0))
            .unwrap()
            .map(Result::unwrap)
            .collect();
        out.extend(found);
    }
    out
}

fn outcome(result: Result<Value, Error>) -> Value {
    match result {
        Ok(v) => json!({ "ok": v }),
        Err(e) if e.code == FALLBACK => panic!("Rust fell back: {}", e.message),
        Err(e) => match e.exception {
            Some(name) => json!({ "raised": name }),
            None => json!({"error": e.code, "message": e.text()}),
        },
    }
}

fn app(installation: i64) -> Value {
    json!({"id": "gh", "project": "demo", "repository_id": 42,
           "github": {"app_id": 7, "installation_id": installation}})
}

/// The Python side: each step in its own Context, printed as one JSON list with the journal bytes.
const SCRIPT: &str = r#"
import json, os, sys
from pathlib import Path
sys.path.insert(0, "engine")
from core import Context, Error, canonical
import report_writer

home = Path(os.environ["MW_HOME"]).resolve()
app = lambda inst: {"id": "gh", "project": "demo", "repository_id": 42, "github": {"app_id": 7, "installation_id": inst}}
journal_path = home.parent.parent / "base" / ".mw-fences" / "reports-42"


def appended(c, entries):
    with report_writer.journal(c, app(9)) as (state, append):
        for e in entries:
            append(e)
        return dict(state)


def read(c):
    with report_writer.journal(c, app(9)) as (state, append):
        return dict(state)


def tamper(c, data):
    with open(journal_path, "ab") as f:
        f.write(data)
    return None


steps = [
    lambda c: report_writer.registration(c, app(9)),
    lambda c: report_writer.register(c, app(9), dict(owner="x", create=True)),
    lambda c: report_writer.register(c, app(9), report_writer.registration(c, app(9))),
    lambda c: report_writer.registration(c, app(9)),
    lambda c: report_writer.register(c, app(9), report_writer.registration(c, app(9))),
    lambda c: report_writer.registration(c, app(10)),
    lambda c: appended(c, [{"key": "k1", "n": 1}, {"key": "k2"}, {"key": "k1", "n": 2}]),
    lambda c: read(c),
    lambda c: report_writer.location(c, {"id": "gh"})[1],
    lambda c: tamper(c, b'["x", "y"]\n'),
    lambda c: read(c),
]
out = []
for i, step in enumerate(steps):
    c = Context(home, f"rw-{i}")
    try:
        result = dict(ok=step(c))
        c.unlock()
    except Error as e:
        c.db.rollback()
        result = dict(error=e.code, message=str(e))
    except Exception as e:
        c.db.rollback()
        result = dict(raised=type(e).__name__)
    c.close()
    result["journal"] = journal_path.read_bytes().decode() if journal_path.exists() else None
    out.append(result)
print(canonical(out))
"#;

#[test]
fn report_writer_matches_python() {
    // SAFETY: the only test in this binary; set before any thread reads the clock.
    #[allow(unsafe_code)]
    unsafe {
        std::env::set_var("MW_SHADOW_CLOCK", CLOCK);
    }
    let dir = std::env::temp_dir().join(format!("mw-report-writer-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    let base = dir.join("base");
    let home = base.join("home");
    std::fs::create_dir_all(&home).unwrap();
    for d in [&dir, &base, &home] {
        std::fs::set_permissions(d, std::os::unix::fs::PermissionsExt::from_mode(0o700)).unwrap();
    }
    for q in [
        r#"{"op":"setup","schema":1,"args":{}}"#,
        r#"{"op":"health","schema":1,"args":{},"request":"fresh-home"}"#,
    ] {
        entry(&home, &[], Some(q));
    }
    let (py, rs) = (dir.join("py").join("home"), dir.join("rs").join("home"));
    for twin in [&py, &rs] {
        std::fs::create_dir_all(twin.parent().unwrap()).unwrap();
        assert!(
            Command::new("cp")
                .arg("-R")
                .arg(&home)
                .arg(twin)
                .status()
                .unwrap()
                .success()
        );
    }
    let expected: Value = serde_json::from_str(&entry(&py, &["-c", SCRIPT], None)).unwrap();
    let journal = base.join(".mw-fences/reports-42");
    let _ = std::fs::remove_file(&journal);

    type Step = Box<dyn Fn(&mut Store) -> Result<Value, Error>>;
    let read = |c: &mut Store| -> Result<Value, Error> {
        report_writer::journal(c, &app(9), |_, j| Ok(Value::Object(j.state.clone())))
    };
    let steps: Vec<Step> = vec![
        Box::new(|c| report_writer::registration(c, &app(9))),
        Box::new(|c| {
            report_writer::register(c, &app(9), &json!({"owner": "x", "create": true}))
                .map(|_| Value::Null)
        }),
        Box::new(|c| {
            let plan = report_writer::registration(c, &app(9))?;
            report_writer::register(c, &app(9), &plan).map(|_| Value::Null)
        }),
        Box::new(|c| report_writer::registration(c, &app(9))),
        Box::new(|c| {
            let plan = report_writer::registration(c, &app(9))?;
            report_writer::register(c, &app(9), &plan).map(|_| Value::Null)
        }),
        Box::new(|c| report_writer::registration(c, &app(10))),
        Box::new(|c| {
            report_writer::journal(c, &app(9), |c, j| {
                for e in [
                    json!({"key": "k1", "n": 1}),
                    json!({"key": "k2"}),
                    json!({"key": "k1", "n": 2}),
                ] {
                    j.append(c, &e)?;
                }
                Ok(Value::Object(j.state.clone()))
            })
        }),
        Box::new(read),
        Box::new(|c| {
            report_writer::location(c, &json!({"id": "gh"})).map(|(_, owner)| json!(owner))
        }),
        Box::new({
            let journal = journal.clone();
            move |_| {
                use std::io::Write;
                let mut f = std::fs::OpenOptions::new()
                    .append(true)
                    .open(&journal)
                    .unwrap();
                f.write_all(b"[\"x\", \"y\"]\n").unwrap();
                Ok(Value::Null)
            }
        }),
        Box::new(read),
    ];
    let mut actual = Vec::new();
    for (i, step) in steps.iter().enumerate() {
        let Open::Ready(mut store) = Store::open(&rs, &root(), &format!("rw-{i}"), false) else {
            panic!("could not open the Rust twin");
        };
        let result = step(&mut store);
        if result.is_ok() {
            store.unlock().unwrap();
        } else {
            store.rollback();
        }
        let mut out = outcome(result);
        out["journal"] = match std::fs::read_to_string(&journal) {
            Ok(text) => json!(text),
            Err(_) => Value::Null,
        };
        actual.push(out);
    }
    for (i, (a, e)) in actual.iter().zip(expected.as_array().unwrap()).enumerate() {
        assert_eq!(
            mw_core::canonical(a).unwrap(),
            mw_core::canonical(e).unwrap(),
            "step {i}"
        );
    }
    assert_eq!(actual.len(), expected.as_array().unwrap().len());
    assert_eq!(rows(&rs), rows(&py), "stored rows");
    let _ = std::fs::remove_dir_all(&dir);
}
