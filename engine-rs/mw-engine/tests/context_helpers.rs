//! Helpers that take a Context, compared with Python on twin homes: each step calls the Python
//! function on one twin and the Rust port on the other, with the same request ID and clock, then
//! compares the result and every stored record and event. Synthetic data only; no network.
//!
//! One test function, so this process sets MW_SHADOW_CLOCK once before any thread reads it.

use mw_engine::ops::{economy_routes, execution, friction, github_app, outcome_evidence};
use mw_store::{Error, FALLBACK, Open, Store};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

const CLOCK: &str = "1767000000";

fn root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../..")
}

fn python(home: &Path, script: &str) -> String {
    let out = Command::new("python3")
        .args(["-I", "-B"])
        .arg(root().join("engine-rs/shadow/python_entry.py"))
        .arg(root().join("engine"))
        .args(["-c", script])
        .env("MW_HOME", home)
        .env("MW_SHADOW_CLOCK", CLOCK)
        .env("MW_SHADOW_SEED", "helpers")
        .current_dir(root())
        .stderr(Stdio::inherit())
        .output()
        .expect("python3");
    assert!(out.status.success(), "python failed: {script}");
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
from core import Context, Error, canonical
import economy_routes, execution, friction, github_app, outcome_evidence
"#;

/// A fresh factory with `seed` (Python statements using `c`) committed.
fn home(dir: &Path, seed: &str) -> PathBuf {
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
    let script = format!(
        "{PRELUDE}\nc = Context(Path(os.environ['MW_HOME']).resolve(), 'seed')\n{seed}\nc.unlock()\nc.close()\n"
    );
    python(&home, &script);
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
    fn new(name: &str, seed: &str) -> Self {
        let dir = std::env::temp_dir().join(format!("mw-helpers-{}-{name}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let base = home(&dir.join("base"), seed);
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
        let expected: Value = serde_json::from_str(&python(&self.py, &script)).unwrap();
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
        eprintln!(
            "step {}: {}",
            self.step,
            mw_core::canonical(&expected).unwrap()
        );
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

fn h(c: char, n: usize) -> String {
    c.to_string().repeat(n)
}

fn friction_steps() {
    let seed = r#"
s = c.need("system", "instance")
c.put("system", "instance", dict(s, autonomous=True))
os.environ["MW_SHADOW_CLOCK"] = "1766990000"
friction.observe(c, dict(project="demo", id="t1", state="ready", rev=1, updated=1), ["held", "decision:x", "capacity"])
friction.observe(c, dict(project="demo", id="t9", state="ready", rev=1, updated=1), ["held"])
c.put("ticket", "t1", dict(project="demo", state="ready"))
"#;
    let mut t = Twins::new("friction", seed);
    let observe = |c: &mut Store, ticket: Value, reasons: &[&str]| -> Result<Value, Error> {
        let reasons: Vec<String> = reasons.iter().map(|s| s.to_string()).collect();
        friction::observe(c, &ticket, &reasons).map(|_| Value::Null)
    };
    let cases: Vec<(&str, Value, Vec<&str>)> = vec![
        // Same categories at the same revision: no edge, no write.
        (
            "dict(project='demo', id='t1', state='ready', rev=1, updated=1)",
            json!({"project": "demo", "id": "t1", "state": "ready", "rev": 1, "updated": 1}),
            vec!["held", "decision:y", "capacity"],
        ),
        // A new revision closes two categories and opens two others.
        (
            "dict(project='demo', id='t1', state='ready', rev=2, updated=1)",
            json!({"project": "demo", "id": "t1", "state": "ready", "rev": 2, "updated": 1}),
            vec![
                "held",
                "a:unknown dependency",
                "conflict:z",
                "worker_busy",
                "zzz",
            ],
        ),
        // Attempt started: departed.
        (
            "dict(project='demo', id='t1', state='ready', rev=3, updated=1, attempt='a1')",
            json!({"project": "demo", "id": "t1", "state": "ready", "rev": 3, "updated": 1, "attempt": "a1"}),
            vec!["held"],
        ),
        // Inactive without an open row: nothing.
        (
            "dict(project='demo', id='t2', state='completed', rev=1, updated=1)",
            json!({"project": "demo", "id": "t2", "state": "completed", "rev": 1, "updated": 1}),
            vec![],
        ),
        // Cancelled with a later update than now: the clock wins.
        (
            "dict(project='demo', id='t9', state='rejected', rev=2, updated=1767000005)",
            json!({"project": "demo", "id": "t9", "state": "rejected", "rev": 2, "updated": 1767000005}),
            vec![],
        ),
        (
            "dict(project='demo', id='t3', state='repair', rev=1, updated=1, external_closed=False)",
            json!({"project": "demo", "id": "t3", "state": "repair", "rev": 1, "updated": 1, "external_closed": false}),
            vec!["question:q", "tracker_incomplete"],
        ),
        (
            "dict(project='demo', id='t3', state='repair', rev=1, updated=1766999000, external_closed='yes')",
            json!({"project": "demo", "id": "t3", "state": "repair", "rev": 1, "updated": 1766999000, "external_closed": "yes"}),
            vec![],
        ),
    ];
    for (py_ticket, ticket, reasons) in cases {
        let expr = format!("friction.observe(c, {py_ticket}, {reasons:?})");
        t.step(&expr, |c| observe(c, ticket, &reasons));
    }
    for project in ["demo", "other"] {
        t.step(&format!("friction.report(c, {project:?})"), |c| {
            friction::report(c, project)
        });
    }
    t.step("friction.report(c, 'bad/x')", |c| {
        friction::report(c, "bad/x")
    });
    // Manual, then paused: observations stop and reports say so.
    t.step(
        "c.put('system', 'instance', dict(c.need('system', 'instance'), autonomous=False))",
        |c| {
            let s = c.need("system", "instance")?;
            let mut s = s.as_object().unwrap().clone();
            s.insert("autonomous".into(), json!(false));
            c.put("system", "instance", &s, None)
        },
    );
    t.step(
        "friction.observe(c, dict(project='demo', id='t4', state='ready', rev=1, updated=1), ['held'])",
        |c| {
            observe(
                c,
                json!({"project": "demo", "id": "t4", "state": "ready", "rev": 1, "updated": 1}),
                &["held"],
            )
        },
    );
    t.step("friction.report(c, 'demo')", |c| {
        friction::report(c, "demo")
    });
    t.step(
        "c.put('system', 'instance', dict(c.need('system', 'instance'), paused=True))",
        |c| {
            let s = c.need("system", "instance")?;
            let mut s = s.as_object().unwrap().clone();
            s.insert("paused".into(), json!(true));
            c.put("system", "instance", &s, None)
        },
    );
    t.step("friction.report(c, 'demo')", |c| {
        friction::report(c, "demo")
    });
}

fn evidence_steps() {
    let seed = r#"
c.put("metric_peer", "p1", dict(peer="peerA", source="evidence", project="demo", enabled=True, complete=True, observed=1767000000, freshness=60))
c.put("metric_peer", "p2", dict(peer="peerB", source="evidence", project="demo", enabled=True, complete=False, observed=1767000000, freshness=60))
c.put("metric_peer", "p3", dict(peer="peerC", source="evidence", project="other", enabled=True, complete=True, observed=1767000000, freshness=60))
c.put("ticket", "t-local", dict(project="demo", state="completed"))
"#;
    let mut t = Twins::new("evidence", seed);
    let receipt = |tree: char, proof: char| json!({"tree": h(tree, 40), "artifact": h('c', 64), "proof": h(proof, 64)});
    let delivery = |work: String, release: &str, extra: Value| {
        let base = json!({"kind": "delivery", "at": 1766999000, "proof": h('1', 64), "work": work,
            "release": release, "verify": receipt('b', 'd'), "readback": receipt('b', 'e'),
            "recovery": null, "actor": null, "human": null, "cause": null, "state": "delivered"});
        mw_engine::py::merge(&base, extra)
    };
    let local = mw_core::digest(&json!(["demo", "t-local"])).unwrap();
    let decision = |case: char, truth: &str, baseline: &str, candidate: &str, extra: Value| {
        let base = json!({"kind": "decision", "at": 1766999500, "proof": h('2', 64), "study": "s1",
            "design": "agent", "case": h(case, 64), "truth": truth, "baseline": baseline,
            "candidate": candidate});
        mw_engine::py::merge(&base, extra)
    };
    let pages = vec![
        json!({"project": "demo", "producer": "peerA", "at": 1767000000, "complete": true, "events": [
            delivery(h('a', 64), "r1", json!({})),
            delivery(local.clone(), "r2", json!({"recovery": true, "actor": "agent", "cause": "rollback", "human": false})),
            delivery(h('b', 64), "r3", json!({"state": "reversed", "recovery": true, "actor": "human", "cause": "outage", "human": true})),
            decision('1', "defective", "allow", "block", json!({})),
            decision('2', "valid", "block", "investigate", json!({})),
            decision('3', "defective", "investigate", "allow", json!({"design": "control"})),
        ]}),
        // Duplicates are skipped; a superseding proof replaces; a conflicting one is refused.
        json!({"project": "demo", "producer": "peerA", "at": 1767000000, "complete": false, "events": [
            delivery(h('a', 64), "r1", json!({})),
            decision('1', "defective", "allow", "investigate", json!({"proof": h('3', 64), "supersedes": h('2', 64)})),
        ]}),
        json!({"project": "demo", "producer": "peerB", "at": 1767000000, "complete": true, "events": [
            delivery(h('d', 64), "r9", json!({"recovery": true, "actor": "agent", "cause": "rollback", "human": null})),
            delivery(h('e', 64), "r10", json!({"recovery": true, "actor": "unknown", "cause": "drift", "human": null})),
            decision('4', "valid", "allow", "allow", json!({"study": "s2"})),
        ]}),
        json!({"project": "demo", "producer": "peerB", "at": 1767000000, "complete": true, "events": [
            delivery(h('f', 64), "r1", json!({})),
        ]}),
        json!({"project": "demo", "producer": "peerA", "at": 1767000000, "complete": true, "events": [
            decision('1', "valid", "allow", "investigate", json!({"proof": h('4', 64), "supersedes": h('3', 64)})),
        ]}),
        json!({"project": "demo", "producer": "peerA", "at": 1767000000, "complete": true, "events": [
            delivery(h('a', 64), "r1", json!({"at": 1766999001})),
        ]}),
        json!({"project": "demo", "producer": "peerA", "at": 1767000000, "complete": true, "events": [
            delivery(h('a', 64), "r1", json!({"at": 1767000001})),
        ]}),
        json!({"project": "demo", "producer": "peerA", "at": 1767000000, "complete": true,
               "events": (0..101).map(|_| json!({})).collect::<Vec<_>>()}),
    ];
    for page in pages {
        let text = serde_json::to_string(&page).unwrap();
        let expr = format!("outcome_evidence.ingest(c, json.loads({text:?}), 'env-1')");
        t.step(&expr, |c| {
            outcome_evidence::ingest(c, &page, &json!("env-1"))
        });
    }
    for (project, since) in [("demo", 0), ("demo", 1766999400), ("other", 0)] {
        t.step(
            &format!("outcome_evidence.summary(c, {project:?}, {since})"),
            |c| outcome_evidence::summary(c, project, since, None),
        );
    }
    t.step(
        "outcome_evidence.summary(c, 'demo', 0, ['t-local', 't-x'])",
        |c| outcome_evidence::summary(c, "demo", 0, Some(vec![json!("t-local"), json!("t-x")])),
    );
}

fn github_steps() {
    let seed = r#"
from core import digest
source = dict(repo="octo/widgets", url="https://github.com/octo/widgets.git", branch="main", id=42)
c.put("project", "demo", dict(branch="main", policy={}, repos={}, mirrors={"app": "/nonexistent-mw/app.git"},
                              dependencies={"sources": {"app": source}}))
perms = {"issues": "write"}
app = dict(id="gh", project="demo", repo="app", branch="main", repository="octo/widgets", repository_id=42,
           actions=["issues", "sync"], enabled=True, github=dict(permissions=perms), gateway="/nonexistent-mw/gw",
           operation="op", identity=None, label="Ops")
c.put("github_app", "gh", app)
c.put("github_app", "gh-moved", dict(app, id="gh-moved", repository_id=41))
c.put("route", "gh", dict(github_app="gh", provider="github", project="demo", target="octo/widgets",
                          origin="https://api.github.com", enabled=True))
c.put("route", "gh-moved", dict(github_app="gh-moved", provider="github", project="demo", target="octo/widgets",
                                origin="https://api.github.com", enabled=True))
for ident in ("gh", "gh-moved"):
    ext = ident + "/17"
    c.put("source", digest(["demo", ext]), dict(ticket="t-" + ident, external=ext, route=ident, revision=3))
    c.put("ticket", "t-" + ident, dict(project="demo", source="github", external=ext, dedup=digest(["demo", ext]),
                                       tracker_revision=3))
"#;
    let mut t = Twins::new("github", seed);
    for (ticket, repo) in [("t-gh", "app"), ("t-gh", "other"), ("t-gh-moved", "app")] {
        t.step(
            &format!("github_app.work_item(c, c.need('ticket', {ticket:?}), {repo:?})"),
            |c| {
                let tk = c.need("ticket", ticket)?;
                github_app::work_item(c, &tk, repo).map(Value::from)
            },
        );
    }
    let variants = [
        json!({"tracker_revision": 4}),
        json!({"source": "jira"}),
        json!({"external": 17}),
        json!({"external": "gh/017"}),
        json!({"external": "gh"}),
        json!({"dedup": "x"}),
    ];
    for v in variants {
        let text = serde_json::to_string(&v).unwrap();
        t.step(
            &format!("github_app.work_item(c, dict(c.need('ticket', 't-gh'), **json.loads({text:?})), 'app')"),
            |c| {
                let tk = mw_engine::py::merge(&c.need("ticket", "t-gh")?, v);
                github_app::work_item(c, &tk, "app").map(Value::from)
            },
        );
    }
    // Tracker requests refused before any credential is requested.
    for (path, body, method) in [
        ("/repos/octo/widgets/issues?state=open", None, Some("POST")),
        (
            "/repos/octo/widgets/pulls",
            Some(json!({"title": "x"})),
            None,
        ),
        (
            "/repos/octo/other/issues",
            Some(json!({"title": "x"})),
            None,
        ),
        (
            "/repos/octo/widgets/issues",
            Some(json!({"title": "x"})),
            Some("PUT"),
        ),
        (
            "/repos/octo/widgets/../x",
            Some(json!({"title": "x"})),
            None,
        ),
    ] {
        let py_body = match &body {
            Some(b) => format!("json.loads({:?})", serde_json::to_string(b).unwrap()),
            None => "None".into(),
        };
        let py_method = match method {
            Some(m) => format!("{m:?}"),
            None => "None".into(),
        };
        t.step(
            &format!(
                "github_app.tracker(c, c.need('route', 'gh'), {path:?}, {py_body}, {py_method})"
            ),
            |c| {
                let route = c.need("route", "gh")?;
                github_app::tracker(c, &route, path, body.as_ref(), method)
            },
        );
    }
    // The moved binding fails the target check inside token(), before the gateway.
    t.step(
        "github_app.tracker(c, c.need('route', 'gh-moved'), '/repos/octo/widgets/issues', {'title': 'x'}, None)",
        |c| {
            let route = c.need("route", "gh-moved")?;
            github_app::tracker(c, &route, "/repos/octo/widgets/issues", Some(&json!({"title": "x"})), None)
        },
    );
}

fn execution_steps() {
    let seed = r#"
c.put("project", "demo", dict(policy={}, repos={}, mirrors={}))
c.put("project", "picky", dict(policy={"execution": {"providers": ["firecracker", "nope"]}}, repos={}, mirrors={}))
c.put("ticket", "t1", dict(project="demo"))
"#;
    let mut t = Twins::new("execution", seed);
    t.step("execution.require_configured(c)", |c| {
        execution::require_configured(c).map(|_| Value::Null)
    });
    t.step("execution.resolve(c, c.need('project', 'demo'))", |c| {
        let p = c.need("project", "demo")?;
        Ok(execution::resolve(c, &p, None)?.unwrap_or(Value::Null))
    });
    t.step(
        "execution.attach(c, {'conflicts': []}, c.need('project', 'demo'), c.need('ticket', 't1'))",
        |c| {
            let (p, tk) = (c.need("project", "demo")?, c.need("ticket", "t1")?);
            execution::attach(c, json!({"conflicts": []}), &p, Some(&tk))
        },
    );
    t.step("execution.resolve(c, c.need('project', 'picky'))", |c| {
        let p = c.need("project", "picky")?;
        Ok(execution::resolve(c, &p, None)?.unwrap_or(Value::Null))
    });
    t.step(
        "execution.plan(c, c.need('project', 'picky'), c.need('ticket', 't1'))",
        |c| {
            let (p, tk) = (c.need("project", "picky")?, c.need("ticket", "t1")?);
            execution::plan(c, &p, Some(&tk))
        },
    );
    t.step("execution.busy(c)", |c| execution::busy(c).map(Value::from));
    t.step("execution.local(c)", |c| {
        execution::local(c).map(Value::from)
    });
    t.step("execution.implementation()", |c| {
        execution::implementation(c).map(Value::from)
    });
    t.step("execution.protect(c)", |c| {
        execution::protect(c).map(|_| Value::Null)
    });
}

fn economy_steps() {
    let seed = r#"
c.put("project", "demo", dict(policy={}, repos={}, mirrors={}))
for name, seconds in (("pa", 30), ("pb", 90), ("pc", 60)):
    c.put("profile", name, dict(provider="offline", expected_seconds=seconds, quality=1, acceptance=1))
costs = [0.1, 0.2, 0.30000000000000004, 0.7, 1.1, 0.05, 0.4, 0.9, 0.25, 0.33]
n = 0
for stratum in ("s1", "s2"):
    for i in range(5):
        for profile in ("pa", "pb"):
            n += 1
            tid = "t%d" % n
            state = "completed" if i < 4 or stratum == "s2" else "ready"
            c.put("ticket", tid, dict(project="demo", state=state))
            if stratum == "s1":
                cost = costs[n % 10] * (1.0 if profile == "pa" else 3.0)
                slot = 20 + i
            else:
                cost = (0.1 if profile == "pa" else 1.0) + 0.01 * i
                slot = (20 if profile == "pa" else 60) + i
            first = dict(project="demo", ticket=tid, ticket_revision=1,
                         at=1766000000 + 1000 * (stratum == "s2") + 100 * i + 50 * (profile == "pb"),
                         profile=profile, profile_revision=1, comparable="cmp", stratum=stratum,
                         debit=dict(seconds=10 + i, cash=0, quota=0), equivalent=cost,
                         usage=dict(input=100 * i, output=7), coverage="reported", peers={"pa": 1, "pb": 1},
                         slot_elapsed=slot, settings={"model": {"status": "confirmed"}},
                         choice_evaluation="ev1" if profile == "pb" else None)
            c.put("reservation", "r%d" % n, first)
            if i == 1 and stratum == "s1":
                c.put("reservation", "r%d-repair" % n, dict(first, ticket_revision=2, at=first["at"] + 50,
                      profile="pc", equivalent=0.01, debit=dict(seconds=3, cash=1, quota=0)))
c.put("ticket", "t-review", dict(project="demo", state="completed", review_target="x"))
c.put("reservation", "r-review", dict(project="demo", ticket="t-review", ticket_revision=1, at=1766000001,
      profile="pa", profile_revision=1, comparable="cmp", stratum="s1", debit=dict(seconds=1, cash=0, quota=0)))
c.put("correction", "t3", dict(project="demo"))
c.put("incident", "i1", dict(ticket="t4"))
"#;
    let mut t = Twins::new("economy", seed);
    t.step("economy_routes.history(c, 'demo')", |c| {
        economy_routes::history(c, &json!("demo"), None).map(Value::Array)
    });
    for comparable in [json!(null), json!("cmp"), json!("other")] {
        let py = match &comparable {
            Value::Null => "None".to_string(),
            v => format!("{:?}", v.as_str().unwrap()),
        };
        t.step(
            &format!("economy_routes.report(c, 'demo', 'pa', 'pb', {py})"),
            |c| economy_routes::report(c, &json!("demo"), &json!("pa"), &json!("pb"), &comparable),
        );
    }
    t.step("economy_routes.report(c, 'demo', 'pa', 'pa')", |c| {
        economy_routes::report(c, &json!("demo"), &json!("pa"), &json!("pa"), &Value::Null)
    });
    t.step("economy_routes.report(c, 'demo', 'pa', 'nobody')", |c| {
        economy_routes::report(
            c,
            &json!("demo"),
            &json!("pa"),
            &json!("nobody"),
            &Value::Null,
        )
    });
    for stratum in ["s1", "s2"] {
        t.step(
            &format!(
                "economy_routes.adjustments(c, 'demo', None, {stratum:?}, {{'pa': 0.5, 'pb': 0.7}}, None, \
                 {{k: c.need('profile', k) for k in ('pa', 'pb')}})"
            ),
            |c| {
                let priors = json!({"pa": 0.5, "pb": 0.7});
                let mut profiles = serde_json::Map::new();
                for k in ["pa", "pb"] {
                    profiles.insert(k.into(), c.need("profile", k)?);
                }
                let (a, b) = economy_routes::adjustments(
                    c,
                    &json!("demo"),
                    None,
                    &json!(stratum),
                    priors.as_object().unwrap(),
                    None,
                    Some(&profiles),
                )?;
                Ok(json!([a, b]))
            },
        );
    }
    t.step(
        "economy_routes.monitor(c, dict(id='ch', project='demo', baseline=None, profile='pb'))",
        |c| {
            economy_routes::monitor(
                c,
                &json!({"id": "ch", "project": "demo", "baseline": null, "profile": "pb"}),
            )
        },
    );
}

#[test]
#[allow(unsafe_code)]
fn context_helpers_match_python() {
    // SAFETY: the only test in this binary; nothing else reads the environment concurrently.
    unsafe {
        std::env::set_var("MW_SHADOW_CLOCK", CLOCK);
    }
    friction_steps();
    evidence_steps();
    github_steps();
    execution_steps();
    economy_steps();
}
