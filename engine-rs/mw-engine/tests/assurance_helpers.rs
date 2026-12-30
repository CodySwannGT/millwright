//! `assurance` helpers that no ported operation reaches yet (release planning, debt recording,
//! scheduling and trace steps), compared with Python on twin homes: each step calls the Python
//! function on one twin and the Rust port on the other, with the same request ID and clock, then
//! compares the result and every stored record and event. Synthetic data only; nothing runs a check.
//!
//! One test function, so this process sets MW_SHADOW_CLOCK once before any thread reads it.

use mw_engine::ops::assurance;
use mw_store::{Error, FALLBACK, Open, Store};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

const CLOCK: &str = "1767000000";

fn root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../..")
}

fn python(home: &Path, args: &[&str]) -> String {
    let out = Command::new("python3")
        .args(["-I", "-B"])
        .arg(root().join("engine-rs/shadow/python_entry.py"))
        .arg(root().join("engine"))
        .args(args)
        .env("MW_HOME", home)
        .env("MW_SHADOW_CLOCK", CLOCK)
        .env("MW_SHADOW_SEED", "helpers")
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

const PRELUDE: &str = r#"
import json, os, sys
from pathlib import Path
sys.path.insert(0, "engine")
from core import Context, Error, canonical, digest
import assurance
"#;

/// The shadow seed of `engine-rs/shadow/assurance`, then `extra` (Python statements using `c`).
fn home(dir: &Path, extra: &str) -> PathBuf {
    let home = dir.join("home");
    std::fs::create_dir_all(&home).unwrap();
    for d in [dir, &home] {
        std::fs::set_permissions(d, std::os::unix::fs::PermissionsExt::from_mode(0o700)).unwrap();
    }
    controller(&home, r#"{"op":"setup","schema":1,"args":{}}"#);
    controller(
        &home,
        r#"{"op":"health","schema":1,"args":{},"request":"fresh-home"}"#,
    );
    let seed = root().join("engine-rs/shadow/assurance/seed.py");
    let root_text = root().display().to_string();
    python(&home, &["--script", seed.to_str().unwrap(), &root_text]);
    let script = format!(
        "{PRELUDE}\nc = Context(Path(os.environ['MW_HOME']).resolve(), 'seed-helpers')\n{extra}\nc.unlock()\nc.close()\n"
    );
    python(&home, &["-c", &script]);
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
        Err(e) if e.code == FALLBACK => json!({ "fallback": e.message }),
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
    fn new(name: &str, extra: &str) -> Self {
        let dir = std::env::temp_dir().join(format!("mw-assurance-{}-{name}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let base = home(&dir.join("base"), extra);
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
             print(canonical(out))\nc.close()\n"
        );
        let expected: Value = serde_json::from_str(&python(&self.py, &["-c", &script])).unwrap();
        let Open::Ready(mut store) = Store::open(&self.rs, &root(), &request, false) else {
            panic!("could not open the Rust twin");
        };
        let result = rust(&mut store);
        if result.is_ok() {
            store.unlock().unwrap();
        } else {
            store.rollback();
        }
        let actual = outcome(result);
        assert_eq!(
            mw_core::canonical(&actual).unwrap(),
            mw_core::canonical(&expected).unwrap(),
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

fn project(c: &Store, id: &str) -> Value {
    c.need("project", id).unwrap()
}

fn text(v: &Value) -> String {
    serde_json::to_string(v).unwrap()
}

/// Configure demo (cleared escapes, migrations recorded on the active release) and add releases
/// and traces for the planning and trace steps below.
const EXTRA: &str = r#"
r2 = c.need("release", "r2")
c.put("release", "r2", dict(r2, manifest=dict(r2["manifest"], previous="r1",
      migrations=[dict(id="m1", phase="expand", revision=1, read=1)])))
a = dict(project="demo", expected=0, clear=["esc0", "esc1"],
         settings={"tier": "prototype", "placement": {"e2e": {"mode": "periodic", "severity": "low"},
                   "unit": {"mode": "periodic", "severity": "low", "cadence_seconds": 3600}}})
assurance.configure(c, dict(a, approve=assurance.configure(c, a)["approve"]))
c.put("candidate", "cand-1", dict(ticket="t-demo", pins={"app": "fff"}, changed={"app": ["src/x.py"]}))
c.put("release", "r9", dict(project="demo", state="installing", created=1766960000,
      manifest=dict(deployment=9, pins={"app": "fff"}, version="9.0", candidate="cand-1", ticket="t-demo",
                    assurance=dict(settings="s", deferred=["e2e"], blocking=["unit"], tier="prototype"))))
c.put("release", "r10", dict(project="demo", state="retired", created=1766970000,
      manifest=dict(deployment=10, pins={"app": "ggg"}, version="10.0", candidate="cand-1", ticket="t-demo",
                    reconciliation=dict(material=["lib/auth/token.py"]), rollout=dict(post_deploy=["unit"]),
                    assurance=dict(deferred=["e2e", "unit"], blocking=["lint"]))))
trace = dict(project="demo", check="e2e", state="running", active="r2", revision={"project": 1, "format": 2},
             deferrals=[digest(["r2", "e2e"])[:32]], chain=["r1", "r2"], baseline=None, phase="active",
             rolled_back=[digest(["r1", "e2e"])[:32]], lo=0, hi=1,
             runs=[dict(release="r2", state="passed", pins={"app": "bbb"}),
                   dict(release="r1", state="failed", pins={"app": "aaa"})],
             started=1766999100, cadence_mark=1766000000, lease=dict(holder="me", expires=1767000500))
c.put("assurance_trace", "trace-d", trace)
c.put("assurance_trace", "trace-e", dict(trace, phase="history", remaining=["r1", "r0"], cadence_mark=None,
                                         revision=1, lease=None, runs=trace["runs"][:1]))
c.put("assurance_trace", "trace-g", dict(trace, check="unit", runs=trace["runs"][:1], cadence_mark=None))
c.put("assurance_trace", "trace-h", dict(trace, project="bare", lease=dict(holder="me", expires=1)))
c.put("assurance_trace", "trace-f", dict(trace, phase="bisect", runs=[dict(release="r1", state="unavailable")]))
"#;

#[test]
fn assurance_helpers_match_python() {
    // SAFETY: the only test in this binary; set before any thread reads the clock.
    #[allow(unsafe_code)]
    unsafe {
        std::env::set_var("MW_SHADOW_CLOCK", CLOCK);
        std::env::set_var("MW_SHADOW_SEED", "helpers");
    }
    let mut t = Twins::new("helpers", EXTRA);
    let spec = json!({"commands": [{"id": "unit"}, {"id": "lint"}, {"id": "e2e"}, {"id": "smoke"}],
                      "acceptance": {"policy_checks": ["lint"], "criteria": [{"checks": ["smoke"]}, {}]},
                      "companions": {"x": {"policy_checks": ["e2e"]}}});
    let candidates = [
        json!(null),
        json!({"id": "cand-x", "changed": {"app": ["src/x.py"]}}),
        json!({"id": "cand-x", "changed": {"app": ["src/x.py"], "lib": ["a.py"]}}),
        json!({"id": "cand-x", "changed": {"app": ["src/Auth/login.py"]}}),
        json!({"id": "cand-x", "changed": {"app": ["src/auth.py"]}}),
        json!({"id": "cand-x", "changed": {"app": [], "lib": []}}),
        json!({"id": "cand-1", "changed": {"app": ["src/x.py"]}}),
        json!({"changed": {"app": "abc"}}),
        json!({"changed": {"app": [1]}}),
        json!({"changed": ["app"]}),
    ];
    let specs = [
        spec.clone(),
        json!({"commands": [{"id": "e2e"}, {"id": "unit"}]}),
        json!({"commands": [{"id": "e2e"}]}),
        json!({"commands": [{"id": "e2e"}, {"id": "e2e"}, {"id": "unit"}]}),
        json!({"commands": []}),
    ];
    for (project_id, ticket) in [("demo", json!({"risk": "high"})), ("bare", json!(null))] {
        for cand in &candidates {
            for s in &specs {
                let expr = format!(
                    "(lambda s: (assurance.apply(c, c.need('project', {project_id:?}), json.loads({:?}), json.loads({:?}), s), s)[1])(json.loads({:?}))",
                    text(&ticket),
                    text(cand),
                    text(s)
                );
                t.step(&expr, |c| {
                    let p = project(c, project_id);
                    let mut s = s.clone();
                    assurance::apply(c, &p, &ticket, cand, &mut s)?;
                    Ok(s)
                });
            }
        }
    }
    // widen after apply, with reconciliation paths and companions' acceptance.
    for (cand, material) in [
        (
            json!({"id": "cand-x", "changed": {"app": ["src/x.py"]}}),
            json!(["db/migrations/1.sql"]),
        ),
        (
            json!({"id": "cand-x", "changed": {"app": ["src/x.py"]}}),
            json!([]),
        ),
        (json!(null), json!(["a"])),
    ] {
        let expr = format!(
            "(lambda s, cand: (assurance.apply(c, c.need('project', 'demo'), None, cand, s), \
             assurance.widen(c, c.need('project', 'demo'), None, cand, s, dict(material=json.loads({:?}))), s)[2])\
             (json.loads({:?}), json.loads({:?}))",
            text(&material),
            text(
                &json!({"commands": [{"id": "unit"}, {"id": "e2e"}, {"id": "lint"}],
                         "companions": {"x": {"policy_checks": ["e2e"]}}})
            ),
            text(&cand)
        );
        t.step(&expr, |c| {
            let p = project(c, "demo");
            let mut s = json!({"commands": [{"id": "unit"}, {"id": "e2e"}, {"id": "lint"}],
                               "companions": {"x": {"policy_checks": ["e2e"]}}});
            assurance::apply(c, &p, &Value::Null, &cand, &mut s)?;
            assurance::widen(
                c,
                &p,
                &Value::Null,
                &cand,
                &mut s,
                &json!({"material": material}),
            )?;
            Ok(s)
        });
    }
    for s in [
        json!({"a": 1}),
        json!({"assurance": {"settings": "x", "deferred": [], "blocking": [], "reasons": {}}}),
        json!({"assurance": {"settings": "x"}}),
    ] {
        t.step(
            &format!("assurance.keyed(json.loads({:?}))", text(&s)),
            |_| assurance::keyed(&s),
        );
    }
    // Debt recording for created releases, twice (the second finds the records).
    for rid in ["r9", "r10", "r10", "r2"] {
        t.step(
            &format!("assurance.record(c, c.need('release', {rid:?}))"),
            |c| {
                let r = c.need("release", rid)?;
                assurance::record(c, &r).map(|_| Value::Null)
            },
        );
    }
    for pid in ["demo", "tp", "bare", "busy"] {
        t.step(
            &format!("assurance.due(c, c.need('project', {pid:?}))"),
            |c| {
                let p = project(c, pid);
                Ok(match assurance::due(c, &p)? {
                    Some((when, check)) => json!([when, check]),
                    None => Value::Null,
                })
            },
        );
        t.step(
            &format!("assurance.lease_seconds(c.need('project', {pid:?}))"),
            |c| assurance::lease_seconds(&project(c, pid)).map(Value::from),
        );
    }
    t.step("sorted(assurance.owes(c))", |c| {
        let mut v = assurance::owes(c)?;
        v.sort_by(|a, b| a.as_str().cmp(&b.as_str()));
        Ok(Value::Array(v))
    });
    for trace in ["trace-d", "trace-e", "trace-f", "trace-a", "trace-busy"] {
        t.step(
            &format!("assurance.target_of(c.need('assurance_trace', {trace:?}))"),
            |c| assurance::target_of(&c.need("assurance_trace", trace)?),
        );
        t.step(
            &format!("assurance.current_trace(c, c.need('assurance_trace', {trace:?}))"),
            |c| {
                let tr = c.need("assurance_trace", trace)?;
                assurance::current_trace(c, &tr).map(Value::from)
            },
        );
        for holder in ["me", "other"] {
            t.step(
                &format!("assurance.leased(c.need('assurance_trace', {trace:?}), {holder:?})"),
                |c| assurance::leased(&c.need("assurance_trace", trace)?, holder).map(Value::from),
            );
        }
    }
    t.step("assurance.unfinished(c)", |c| {
        assurance::unfinished(c, None).map(Value::Array)
    });
    // Trace bookkeeping that needs no measurement.
    t.step("assurance.take(c, c.need('assurance_trace', 'trace-d'), 'other', c.need('project', 'demo'))", |c| {
        let tr = c.need("assurance_trace", "trace-d")?;
        assurance::take(c, &tr, "other", &project(c, "demo"))
    });
    t.step(
        "assurance.take(c, c.need('assurance_trace', 'trace-d'), 'me', c.need('project', 'demo'))",
        |c| {
            let tr = c.need("assurance_trace", "trace-d")?;
            assurance::take(c, &tr, "me", &project(c, "demo"))
        },
    );
    t.step(
        "assurance.save(c, c.need('assurance_trace', 'trace-e'))",
        |c| {
            let tr = c.need("assurance_trace", "trace-e")?;
            assurance::save(c, &tr)
        },
    );
    t.step(
        "assurance.history(c, c.need('assurance_trace', 'trace-e'), ['r0'])",
        |c| {
            let tr = c.need("assurance_trace", "trace-e")?;
            assurance::history(c, &tr, vec![json!("r0")])
        },
    );
    t.step(
        "assurance.attribute(c, c.need('assurance_trace', 'trace-e'), 'r2')",
        |c| {
            let tr = c.need("assurance_trace", "trace-e")?;
            assurance::attribute(c, &tr, &json!("r2"))
        },
    );
    for (trace, outcome) in [
        ("trace-d", "passed"),
        ("trace-g", "partial"),
        ("trace-f", "superseded"),
        ("trace-c", "superseded"),
        ("trace-a", "partial"),
    ] {
        t.step(
            &format!("assurance.finish(c, c.need('assurance_trace', {trace:?}), {outcome:?})"),
            |c| {
                let tr = c.need("assurance_trace", trace)?;
                assurance::finish(c, &tr, outcome, None)
            },
        );
    }
    t.step(
        "assurance.history(c, c.need('assurance_trace', 'trace-e'), [])",
        |c| {
            let tr = c.need("assurance_trace", "trace-e")?;
            assurance::history(c, &tr, vec![])
        },
    );
    t.step(
        "assurance.start(c, c.need('project', 'demo'), 'e2e', 'holder-1')",
        |c| assurance::start(c, &project(c, "demo"), &json!("e2e"), "holder-1"),
    );
    t.step(
        "assurance.start(c, c.need('project', 'demo'), 'e2e', 'holder-2')",
        |c| assurance::start(c, &project(c, "demo"), &json!("e2e"), "holder-2"),
    );
    for (trace, holder) in [
        ("trace-busy", "me"),
        ("trace-h", "other"),
        ("trace-h", "me"),
    ] {
        t.step(
            &format!("assurance.release(c, {trace:?}, {holder:?})"),
            |c| assurance::release(c, &json!(trace), holder).map(|_| Value::Null),
        );
    }
    // One tick: the tp trace that is no longer current is superseded; nothing is measured.
    t.step("(assurance.schedule(c), c.recheck)", |c| {
        assurance::schedule(c)?;
        Ok(json!([null, c.recheck]))
    });
    t.step("assurance.complete(c, 'trace-c', 'rpc:x')", |c| {
        assurance::complete(c, &json!("trace-c"), "rpc:x")
    });
}
