//! `quality` helpers no operation reaches in Rust yet (`portfolio`, `scan`, `adjudicate`, `plan` in
//! read-only mode), compared with Python on twin homes seeded by engine-rs/shadow/quality/seed.py.
//! Each step calls the Python function on one twin and the Rust port on the other, with the same
//! request ID and clock, then compares the result and every stored record and event. Scans run with
//! `time.perf_counter` fixed at 0.0 on both sides. Synthetic data only; no network.
//!
//! One test function, so this process sets MW_SHADOW_CLOCK once before any thread reads it.

use mw_engine::ops::quality;
use mw_store::{Error, FALLBACK, Open, Store};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

const CLOCK: &str = "1767000000";

fn root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../..")
}

fn python(home: &Path, args: &[&str], stdin: Option<&str>, seed: &str) -> String {
    let mut p = Command::new("python3")
        .args(["-I", "-B"])
        .arg(root().join("engine-rs/shadow/python_entry.py"))
        .arg(root().join("engine"))
        .args(args)
        .env("MW_HOME", home)
        .env("MW_SHADOW_CLOCK", CLOCK)
        .env("MW_SHADOW_SEED", seed)
        .current_dir(root())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .spawn()
        .expect("python3");
    {
        use std::io::Write;
        let mut input = p.stdin.take().unwrap();
        input.write_all(stdin.unwrap_or("").as_bytes()).unwrap();
    }
    let out = p.wait_with_output().unwrap();
    assert!(out.status.success(), "python failed: {args:?}");
    String::from_utf8(out.stdout).unwrap().trim().to_string()
}

const PRELUDE: &str = r#"
import json, os, sys, types
from pathlib import Path
sys.path.insert(0, "engine")
from core import Context, Error, canonical
import quality
quality.time = types.SimpleNamespace(perf_counter=lambda: 0.0)
pins = {"main": "a" * 40}
def src(text):
    return {"src/new.py": (None, text.encode())}
"#;

/// Reviews that retire `py.mutable-default` in `demo` automatically, as the shadow fixture does.
const GRADED: &str = r#"
p = c.need("project", "demo")
scans = c.need("fixture", "scans")
for name in ("s1", "s2", "s4", "s5", "s3"):
    spec = quality.trial(p, "py.mutable-default")
    quality.review(c, p, spec, dict(scan=scans[name], defects=[], reference="r", expected=1))
    p = c.need("project", "demo")
"#;

fn home(dir: &Path) -> PathBuf {
    let home = dir.join("home");
    std::fs::create_dir_all(&home).unwrap();
    for d in [dir, &home] {
        std::fs::set_permissions(d, std::os::unix::fs::PermissionsExt::from_mode(0o700)).unwrap();
    }
    for q in [
        r#"{"op":"setup","schema":1,"args":{}}"#,
        r#"{"op":"health","schema":1,"args":{},"request":"fresh-home"}"#,
    ] {
        python(&home, &[], Some(q), "fresh");
    }
    let seed = root().join("engine-rs/shadow/quality/seed.py");
    let root_arg = root();
    python(
        &home,
        &[
            "--script",
            seed.to_str().unwrap(),
            root_arg.to_str().unwrap(),
        ],
        None,
        "seed",
    );
    let script = format!(
        "{PRELUDE}\nc = Context(Path(os.environ['MW_HOME']).resolve(), 'graded')\n{GRADED}\nc.unlock()\nc.close()\n"
    );
    python(&home, &["-c", &script], None, "graded");
    home
}

fn copy(src: &Path, dst: &Path) {
    assert!(
        Command::new("cp")
            .arg("-R")
            .arg(src)
            .arg(dst)
            .status()
            .unwrap()
            .success()
    );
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

struct Twins {
    py: PathBuf,
    rs: PathBuf,
    step: usize,
}

impl Twins {
    fn new(name: &str) -> Self {
        let dir = std::env::temp_dir().join(format!("mw-quality-{}-{name}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let base = home(&dir.join("base"));
        let (py, rs) = (dir.join("py"), dir.join("rs"));
        copy(&base, &py);
        copy(&base, &rs);
        Twins { py, rs, step: 0 }
    }

    /// Run `expr` in Python and `rust` on the twin, then compare results and stored rows.
    fn step(&mut self, expr: &str, rust: impl FnOnce(&mut Store) -> Result<Value, Error>) {
        self.step += 1;
        let request = format!("h-{}", self.step);
        let script = format!(
            "{PRELUDE}\nc = Context(Path(os.environ['MW_HOME']).resolve(), {request:?})\n\
             try:\n    out = dict(ok=({expr}))\n    c.unlock()\n\
             except Error as e:\n    c.db.rollback()\n    out = dict(error=e.code, message=str(e))\n\
             except Exception as e:\n    c.db.rollback()\n    out = dict(raised=type(e).__name__)\n\
             print(json.dumps(out))\nc.close()\n"
        );
        let expected: Value =
            serde_json::from_str(&python(&self.py, &["-c", &script], None, "helpers")).unwrap();
        let Open::Ready(mut store) = Store::open(&self.rs, &root(), &request, false) else {
            panic!("could not open the Rust twin");
        };
        let result = rust(&mut store);
        if result.is_ok() {
            store.unlock().unwrap();
        } else {
            store.rollback();
        }
        drop(store);
        let actual = outcome(result);
        // Key order too: the controller prints responses as built.
        assert_eq!(
            serde_json::to_string(&actual).unwrap(),
            serde_json::to_string(&expected).unwrap(),
            "step {} result: {expr}",
            self.step
        );
        assert_eq!(
            rows(&self.rs),
            rows(&self.py),
            "step {} stored rows: {expr}",
            self.step
        );
    }
}

fn source(n: &str) -> String {
    format!(
        "import subprocess\n\n\ndef f{n}(x=[]):\n    subprocess.run(f\"echo {{x}}\", shell=True)\n    return x\n"
    )
}

fn body(text: &str) -> quality::Files {
    vec![("src/new.py".to_string(), text.as_bytes().to_vec())]
}

fn project(c: &Store, id: &str) -> Value {
    c.need("project", id).unwrap()
}

#[test]
fn quality_helpers_match_python() {
    // SAFETY: set before any thread of this process reads the clock.
    unsafe { std::env::set_var("MW_SHADOW_CLOCK", CLOCK) };
    let mut t = Twins::new("helpers");
    let zero = || 0.0;
    for id in [
        "demo",
        "manual",
        "reactish",
        "rubyish",
        "nativeish",
        "plain",
    ] {
        t.step(
            &format!("quality.portfolio(c, c.need('project', {id:?}))"),
            |c| quality::portfolio(c, &project(c, id)),
        );
    }
    let pins = json!({"main": "a".repeat(40)});
    let scan = |phase: &'static str,
                candidate: Value,
                edit: bool,
                intake: bool,
                id: &'static str,
                text: String| {
        let pins = pins.clone();
        let phase = json!(phase);
        move |c: &mut Store| {
            let p = project(c, id);
            quality::scan_timed(
                c,
                &p,
                &body(&text),
                &pins,
                &pins,
                &phase,
                &candidate,
                edit,
                intake,
                &zero,
            )
        }
    };
    let cases: Vec<(&'static str, &'static str, Value, bool, bool, String)> = vec![
        (
            "demo",
            "holdout",
            json!("cand-1"),
            false,
            false,
            source("9"),
        ),
        ("demo", "history", Value::Null, false, false, source("1")),
        ("demo", "history", Value::Null, true, false, source("8")),
        ("demo", "bad", Value::Null, false, false, source("8")),
        ("manual", "history", Value::Null, false, false, source("6")),
        (
            "manual",
            "holdout",
            json!("c2"),
            false,
            false,
            source("7").replace("x=[]", "x=[], y={}"),
        ),
        ("manual", "history", Value::Null, false, true, source("5")),
        ("plain", "history", Value::Null, false, false, source("5")),
        (
            "demo",
            "history",
            Value::Null,
            false,
            false,
            "def g(:\n    pass\n\ntry:\n    g()\nexcept Exception:\n    pass\n".into(),
        ),
    ];
    for (id, phase, candidate, edit, intake, text) in cases {
        let py_candidate = match &candidate {
            Value::Null => "None".to_string(),
            other => other.to_string(),
        };
        let expr = format!(
            "quality.scan(c, c.need('project', {id:?}), src({text:?}), pins, pins, phase={phase:?}, \
             candidate={py_candidate}, edit={}, intake={})",
            if edit { "True" } else { "False" },
            if intake { "True" } else { "False" },
        );
        t.step(&expr, scan(phase, candidate, edit, intake, id, text));
    }
    // Portfolios after the new scans: live cases for the retired rule, new history.
    for id in ["demo", "manual"] {
        t.step(
            &format!("quality.portfolio(c, c.need('project', {id:?}))"),
            |c| quality::portfolio(c, &project(c, id)),
        );
    }
}
