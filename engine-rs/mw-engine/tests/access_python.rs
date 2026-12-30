//! `access.grant` writes its token to the caller's output path, which twin homes in
//! `shadow/run.sh` would share. Here each twin (seeded by `shadow/access/seed.py`) gets its own
//! output path: Python's handler runs on one, Rust's on the other, with the same request ID, clock
//! and seeded IDs, then the result, every stored record and event, and the token file are compared.
//! Synthetic data only.
//!
//! One test function, so this process sets MW_SHADOW_CLOCK once before any thread reads it.

use mw_engine::ops::access;
use mw_store::{Error, FALLBACK, Open, Store};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

const CLOCK: &str = "1767000000";
const NOW: i64 = 1_767_000_000;

fn root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .unwrap()
}

fn python(home: &Path, seed: &str, args: &[&str]) -> String {
    let out = Command::new("python3")
        .args(["-I", "-B"])
        .arg(root().join("engine-rs/shadow/python_entry.py"))
        .arg(root().join("engine"))
        .args(args)
        .env("MW_HOME", home)
        .env("MW_SHADOW_CLOCK", CLOCK)
        .env("MW_SHADOW_SEED", seed)
        .current_dir(root())
        .stderr(Stdio::inherit())
        .output()
        .expect("python3");
    assert!(out.status.success(), "python failed: {args:?}");
    String::from_utf8(out.stdout).unwrap().trim().to_string()
}

fn controller(home: &Path, q: &str) {
    let mut p = Command::new("python3")
        .args(["-I", "-B"])
        .arg(root().join("engine-rs/shadow/python_entry.py"))
        .arg(root().join("engine"))
        .env("MW_HOME", home)
        .env("MW_SHADOW_CLOCK", CLOCK)
        .env("MW_SHADOW_SEED", "fresh")
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .spawn()
        .expect("python3");
    use std::io::Write;
    p.stdin.take().unwrap().write_all(q.as_bytes()).unwrap();
    assert!(p.wait().unwrap().success());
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
        Err(e) if e.code == FALLBACK => json!({ "fallback": e.message }),
        Err(e) => match e.exception {
            Some(name) => json!({ "raised": name }),
            None => json!({"error": e.code, "message": e.text()}),
        },
    }
}

const STEP: &str = r#"
import json, os, sys
from pathlib import Path
sys.path.insert(0, "engine")
from core import Context, Error, canonical
import access
c = Context(Path(os.environ["MW_HOME"]).resolve(), sys.argv[1])
a = json.loads(sys.argv[2])
if a.get("output") is not None:
    a["output"] = sys.argv[3] + a["output"]
try:
    out = dict(ok=access.handle(c, "access.grant", a))
    c.unlock()
except Error as e:
    c.db.rollback()
    out = dict(error=e.code, message=str(e))
except Exception as e:
    c.db.rollback()
    out = dict(raised=type(e).__name__)
print(canonical(out))
c.close()
"#;

#[test]
fn access_grant_matches_python() {
    // SAFETY: the only test in this binary; set before any thread reads the clock.
    #[allow(unsafe_code)]
    unsafe {
        std::env::set_var("MW_SHADOW_CLOCK", CLOCK);
        std::env::set_var("MW_SHADOW_SEED", "grant");
    }
    let dir = std::env::temp_dir().join(format!("mw-access-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(dir.join("base/home")).unwrap();
    for d in [dir.join("base"), dir.join("base/home")] {
        std::fs::set_permissions(&d, std::os::unix::fs::PermissionsExt::from_mode(0o700)).unwrap();
    }
    let dir = dir.canonicalize().unwrap();
    let base = dir.join("base/home");
    controller(&base, r#"{"op":"setup","schema":1,"args":{}}"#);
    controller(
        &base,
        r#"{"op":"health","schema":1,"args":{},"request":"fresh-home"}"#,
    );
    let seed = root().join("engine-rs/shadow/access/seed.py");
    let root_text = root().display().to_string();
    python(
        &base,
        "seed",
        &["--script", seed.to_str().unwrap(), &root_text],
    );
    let (py, rs) = (dir.join("py"), dir.join("rs"));
    for (twin, out) in [(&py, "py-out"), (&rs, "rs-out")] {
        assert!(
            Command::new("cp")
                .arg("-R")
                .arg(&base)
                .arg(twin)
                .status()
                .unwrap()
                .success()
        );
        std::fs::create_dir_all(dir.join(out)).unwrap();
    }
    // Present on both sides before the steps that find it there.
    for out in ["py-out", "rs-out"] {
        std::fs::write(dir.join(out).join("taken"), b"x").unwrap();
    }
    let grant = |extra: Value| {
        let mut a = json!({"attempt": "a1", "ticket": "t1", "expires": NOW + 3600,
                           "actions": ["logs", "status"], "actor": "ana"});
        a.as_object_mut()
            .unwrap()
            .extend(extra.as_object().unwrap().clone());
        a
    };
    let cases = [
        grant(json!({"output": "/token-1"})),
        grant(
            json!({"output": "/token-2", "actions": ["preview", "evidence"], "environment": "e1"}),
        ),
        grant(json!({"output": "/token-3", "actions": ["preview"], "environment": "e3"})),
        grant(json!({"output": "/token-4", "service": "web", "actor": "bob"})),
        grant(json!({"output": "/taken"})),
        grant(json!({"output": "/missing/dir/token"})),
        grant(json!({"output": "/nul\u{0}token"})),
        grant(json!({"output": "/token-5", "actor": "../bad"})),
        grant(json!({"output": "/token-6", "expires": NOW + 86401})),
        grant(json!({"output": "/token-7", "actions": ["logs", "admin"]})),
        grant(json!({"output": "/token-8", "service": "ssh"})),
        grant(json!({})),
    ];
    for (n, a) in cases.iter().enumerate() {
        let request = format!("grant-{n}");
        let text = a.to_string();
        let py_prefix = dir.join("py-out").display().to_string();
        // A seed per case, so each grant draws a new token.
        let expected: Value = serde_json::from_str(&python(
            &py,
            &request,
            &["-c", STEP, &request, &text, &py_prefix],
        ))
        .unwrap();
        let Open::Ready(mut store) = Store::open(&rs, &root(), &request, false) else {
            panic!("could not open the Rust twin");
        };
        // SAFETY: the only test in this binary, which runs its cases one at a time.
        #[allow(unsafe_code)]
        unsafe {
            std::env::set_var("MW_SHADOW_SEED", &request);
        }
        mw_store::reset_test_ids();
        let mut ours = a.clone();
        if let Some(o) = a.get("output").and_then(Value::as_str) {
            ours["output"] = json!(format!("{}{o}", dir.join("rs-out").display()));
        }
        let result = access::handle(&mut store, "access.grant", &ours);
        if result.is_ok() {
            store.unlock().unwrap();
        } else {
            store.rollback();
        }
        drop(store);
        let actual = outcome(result);
        assert_eq!(actual, expected, "case {n}: {text}");
        if std::env::var("MW_ACCESS_SHOW").is_ok() {
            eprintln!("case {n}: {actual}");
        }
        assert_eq!(rows(&rs), rows(&py), "case {n} stored rows: {text}");
        if let Some(o) = a.get("output").and_then(Value::as_str) {
            let read = |side: &str| std::fs::read(format!("{}{o}", dir.join(side).display())).ok();
            assert_eq!(read("rs-out"), read("py-out"), "case {n} token file");
        }
    }
    let _ = std::fs::remove_dir_all(&dir);
}
