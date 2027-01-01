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
c.put("ticket", "t-comp", dict(project="demo", state="ready", risk="Payment provider swap"))
c.put("ticket", "t-risky", dict(project="demo", state="ready", risk="secrets rotation"))
c.put("candidate", "cand-r", dict(ticket="t-risky", pins={"app": "hhh"}, changed={"app": ["src/y.py"]}))
c.put("release", "r11", dict(project="demo", state="failed", created=1766980000,
      manifest=dict(deployment=11, pins={"app": "hhh"}, version="11.0", candidate="cand-r", ticket="t-risky",
                    assurance=dict(deferred=["e2e"], blocking=[]))))
"#;

/// A separate project for the audit order of periodic traces: three exposed releases, two being
/// withdrawn, deferrals on the first two exposures and an open escape for each, and running
/// traces in each phase the measurement-free steps below drive.
const AUDIT: &str = r#"
c.put("project", "aud", dict(branch="main", repos={}, mirrors={}, dependencies={},
                             policy=dict(checks=[{"id": "e2e"}])))
def rel(rid, state, dep, previous, created, **extra):
    c.put("release", rid, dict(project="aud", state=state, created=created, manifest=dict(
        deployment=dep, pins={"app": "p" + rid[1:]}, version=f"{dep}.0", candidate="c-" + rid,
        ticket="t-demo", previous=previous), **extra))
rel("a1", "retired", 1, None, 1766800000)
rel("a2", "retired", 2, "a1", 1766810000)
rel("a3", "active", 3, "a2", 1766820000)
rel("a4", "withdrawing", 4, "a3", 1766830000, receipt="rc4")
rel("a5", "withdrawing", 5, "a3", 1766840000)
c.put("deployment", "aud", dict(active="a3"))
def defer(rid, check="e2e"):
    key = digest([rid, check])[:32]
    c.put("deferral", key, dict(project="aud", release=rid, check=check, pins={"app": "p" + rid[1:]},
                                version="x", recorded=1766990000, ticket="t-demo", risk="low", classes=[],
                                paths=["app/a.py"], state="outstanding", mode="periodic"))
    return key
k2, k3 = defer("a2"), defer("a3")
defer("a4", "lint")
defer("a5", "lint")
for rid in ("a2", "a3"):
    c.put("escape", digest(["aud", "e2e", rid]), dict(project="aud", check="e2e", release=rid, version="x",
                                                      recorded=1766995000, state="open"))
rev = c.need("project", "aud")["rev"]
base = dict(project="aud", check="e2e", state="running", active="a3", revision=dict(project=rev, format=2),
            deferrals=[k2, k3], chain=["a2", "a3"], baseline=None, phase="active", rolled_back=[], lo=0, hi=1,
            runs=[], started=1766999500, cadence_mark=None, lease=None)
c.put("assurance_trace", "t-s1", base)
c.put("assurance_trace", "t-s5", dict(base, started=1766999501))
c.put("assurance_trace", "t-s7", dict(base, deferrals=[], started=1766999502))
c.put("assurance_trace", "t-s8", dict(base, phase="history", remaining=["a2", "a1"],
                                      revision=dict(project=rev, format=3), started=1766999503,
                                      runs=[dict(release="a3", state="passed", pins={"app": "other"})]))
c.put("assurance_trace", "t-x", dict(base, remaining=[], after="a2", started=1766999504,
                                     runs=[dict(release="a3", state="failed"),
                                           dict(release="a2", state="passed", pins={"app": "p2"})]))
"#;

/// One trace step on both twins with the same replacement for `measure`: the result has `state`
/// and `pins` for whichever release the trace targets.
fn traced(t: &mut Twins, trace: &str, state: &str, pins: Value) {
    let expr = format!(
        "(setattr(assurance, 'measure', lambda c, p, target, check: dict(release=target, state={state:?}, \
         pins=json.loads({:?}), at=7)), assurance.step(c, {trace:?}, 'me'))[1]",
        text(&pins)
    );
    t.step(&expr, |c| {
        assurance::step_with(c, &json!(trace), "me", &mut |_, _, target, _| {
            Ok(json!({"release": target, "state": state, "pins": pins, "at": 7}))
        })
    });
}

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
    // Another holder's live lease: the first step refuses and the lease is handed back untouched.
    t.step("assurance.complete(c, 'trace-busy', 'me')", |c| {
        assurance::complete(c, &json!("trace-busy"), "me")
    });

    // Ticket risks name hard-to-undo classes, in any of their spellings.
    for risks in [
        json!(["Authentication flow"]),
        json!(["customer-facing sends", null, 5]),
        json!(["PAYMENT"]),
        json!(["permissions_change"]),
        json!(["author"]),
        json!(["schema migrations", "deletions!"]),
        json!(["customer_sends"]),
        json!(["Ünïcode secret"]),
        json!(["secrets_"]),
        json!(["low"]),
        json!([]),
    ] {
        for paths in [
            json!([]),
            json!(["app/src/x.py"]),
            json!(["app/src/auth.py"]),
        ] {
            let expr = format!(
                "(lambda p: assurance.classify(c, p, assurance.settings_of(c, p), json.loads({:?}), json.loads({:?})))\
                 (c.need('project', 'demo'))",
                text(&paths),
                text(&risks)
            );
            t.step(&expr, |c| {
                let p = project(c, "demo");
                let eff = assurance::settings_of(c, &p)?.unwrap_or(Value::Null);
                let paths: Vec<String> = paths
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|x| x.as_str().unwrap().to_string())
                    .collect();
                let risks = risks.as_array().unwrap().clone();
                Ok(json!(assurance::classify(c, &p, &eff, &paths, &risks)?))
            });
        }
    }
    // A ticket's risk and each companion ticket's risk block deferral; a missing companion raises.
    for (ticket, companions) in [
        (json!({"risk": "customer-facing sends"}), json!({})),
        (
            json!({"risk": "low"}),
            json!({"t-comp": {"policy_checks": ["e2e"]}}),
        ),
        (json!(null), json!({"t-comp": {}, "t-risky": {}})),
        (json!({"risk": "low"}), json!({"t-none": {}})),
    ] {
        let spec = json!({"commands": [{"id": "unit"}, {"id": "e2e"}], "companions": companions});
        let cand = json!({"id": "cand-x", "changed": {"app": ["src/x.py"]}});
        let expr = format!(
            "(lambda s, t, cand: (assurance.apply(c, c.need('project', 'demo'), t, cand, s), \
             assurance.widen(c, c.need('project', 'demo'), t, cand, s, {{}}), s)[2])\
             (json.loads({:?}), json.loads({:?}), json.loads({:?}))",
            text(&spec),
            text(&ticket),
            text(&cand)
        );
        t.step(&expr, |c| {
            let p = project(c, "demo");
            let mut s = spec.clone();
            assurance::apply(c, &p, &ticket, &cand, &mut s)?;
            assurance::widen(c, &p, &ticket, &cand, &mut s, &json!({}))?;
            Ok(s)
        });
    }
    // Debt recorded for a release whose ticket names a risk its paths do not show.
    for _ in 0..2 {
        t.step("assurance.record(c, c.need('release', 'r11'))", |c| {
            let r = c.need("release", "r11")?;
            assurance::record(c, &r).map(|_| Value::Null)
        });
    }

    let mut t = Twins::new("audit", AUDIT);
    for revision in [
        json!({"revision": {"project": 4, "format": 3}, "phase": "history"}),
        json!({"revision": {"project": 4, "format": 3}, "phase": "predecessor"}),
        json!({"revision": {"project": 4, "format": 3}, "phase": "active"}),
        json!({"revision": {"project": 4, "format": 3}}),
        json!({"revision": {"project": 4, "format": 3.0}, "phase": "bisect"}),
        json!({"revision": {"project": 4, "format": 2}, "phase": "active"}),
        json!({"revision": 4, "phase": "baseline"}),
    ] {
        t.step(
            &format!(
                "assurance.trace_revision(json.loads({:?}))",
                text(&revision)
            ),
            |_| assurance::trace_revision(&revision),
        );
    }
    // A release being withdrawn counts as exposed once it has a receipt, and pending before.
    t.step("assurance.ledger(c, c.need('project', 'aud'))", |c| {
        Ok(json!(assurance::ledger(c, &project(c, "aud"))?))
    });
    for (trace, cursor) in [
        ("t-x", json!({})),
        ("t-x", json!({"after": "a2"})),
        ("t-x", json!({"after": "a3"})),
        ("t-x", json!({"after": "zz", "retry": "a3"})),
        ("t-x", json!({"after": "a2", "retry": "a2"})),
        ("t-s8", json!({})),
        ("t-s8", json!({"retry": "a3"})),
        ("t-s8", json!([])),
    ] {
        t.step(
            &format!(
                "assurance.audit_order(c, c.need('assurance_trace', {trace:?}), json.loads({:?}))",
                text(&cursor)
            ),
            |c| {
                let tr = c.need("assurance_trace", trace)?;
                Ok(json!(assurance::audit_order(c, &tr, &cursor)?))
            },
        );
    }
    // A passing active release, then a failing earlier exposure whose predecessor passes: the
    // trace names it, keeps the open escape and remembers where the audit stopped.
    traced(&mut t, "t-s1", "passed", json!({"app": "other"}));
    traced(&mut t, "t-s1", "failed", json!({"app": "p2"}));
    traced(&mut t, "t-s1", "passed", json!({"app": "p1"}));
    // A sweep that began with a failure and visited remaining releases clears debt as periodic.
    t.step(
        "assurance.finish(c, c.need('assurance_trace', 't-x'), 'passed')",
        |c| {
            let tr = c.need("assurance_trace", "t-x")?;
            assurance::finish(c, &tr, "passed", None)
        },
    );
    // The same active failure again: audit past it instead of bisecting, checking the active
    // release's own predecessor first.
    traced(&mut t, "t-s5", "failed", json!({"app": "p3"}));
    traced(&mut t, "t-s5", "passed", json!({"app": "p2"}));
    // An unavailable earlier exposure moves the cursor and the audit goes on.
    traced(&mut t, "t-s8", "unavailable", json!({}));
    // Nothing left to audit after an unavailable active measurement.
    traced(&mut t, "t-s7", "unavailable", json!({}));
    t.step("c.need('assurance_watch', 'aud')", |c| {
        c.need("assurance_watch", "aud")
    });
}
