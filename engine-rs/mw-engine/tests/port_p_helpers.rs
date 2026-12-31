//! Helpers from feedback, code_review and delivery_transport that other modules call, compared
//! with Python on twin homes (the same harness as context_helpers.rs): each step calls the Python
//! function on one twin and the Rust port on the other, with the same request ID and clock, then
//! compares the result and every stored record and event. Synthetic data only; no network.
//!
//! One test function, so this process sets MW_SHADOW_CLOCK once before any thread reads it.

use mw_engine::ops::{code_review, delivery_transport, feedback};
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
import code_review, delivery_transport, feedback, capabilities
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
        let dir = std::env::temp_dir().join(format!("mw-port-p-{}-{name}", std::process::id()));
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

fn need(c: &Store, kind: &str, id: &str) -> Result<Value, Error> {
    c.need(kind, id)
}

fn feedback_steps() {
    let seed = r#"
c.put("project", "demo", dict(branch="main", repos={}, mirrors={}, dependencies={}, policy={}))
c.put("profile", "fast", dict(model="m-fast"))
c.put("profile", "slow", dict(model="m-slow"))
c.put("profile", "slow", dict(model="m-slow"))
c.put("ticket", "t1", dict(project="demo", tries=0, version=2, state="submitted"))
c.put("ticket", "t2", dict(project="demo", tries=1, state="submitted"))
c.put("ticket", "t3", dict(project="demo", tries=0, state="submitted"))
c.put("ticket", "t4", dict(project="demo", tries=0, state="submitted", forecast=dict(pricing={"m": {"input": 2, "output": 4}})))
c.put("prediction", "t1", dict(ticket="t1", version=2, profile="fast", profile_revision=1))
c.put("prediction", "t2", dict(ticket="t2", version=0, profile="fast", profile_revision=1))
c.put("prediction", "t3", dict(ticket="t3", version=0, profile="slow", profile_revision=1))
for i, (share, version) in enumerate([(True, 2), (False, 2), (True, 0), (True, 2), (True, 2), (True, 2), (True, 2), (True, 2)]):
    c.put("handoff", f"n{i}", dict(ticket="t1", kind="next", summary=f"s{i}", evidence=["e"], revision=i, version=version, share=share))
c.put("handoff", "m1", dict(ticket="t2", kind="next", summary="m", evidence=[], revision=1, version=0, share=1))
c.put("effort", "t4", dict(ticket="t4"))
c.put("active_meter", "a" * 64, dict())
for i, state in enumerate(["completed", "suspended", "cancelled", "rejected", "ready", "completed"]):
    c.put("ticket", f"c{i}", dict(project="demo", role="implementation", state=state, tries=i % 3))
c.put("ticket", "c9", dict(project="demo", role="implementation", state="ready", tries=2, review_handoff={}))
c.put("reservation", "r1", dict(ticket="c1", ticket_revision=1, at=5, prediction={"p": 1}, coverage="reported", settings={"model": {"status": "confirmed"}}))
c.put("reservation", "r2", dict(ticket="c1", ticket_revision=0, at=9, coverage="reported", unpriced=True))
c.put("reservation", "r3", dict(ticket="c2", ticket_revision=1, at=1, coverage="partial"))
c.put("reservation", "r4", dict(ticket="c9", ticket_revision=1, at=1, coverage="reported", settings={"model": {"status": "confirmed"}}))
c.put("handoff", "hc", dict(ticket="c2"))
c.put("external_usage", "x1", dict(ticket="c9", stream="b" * 64, stage="plan", tokens={"input": 1}, api_equivalent=None))
"#;
    let mut t = Twins::new("feedback", seed);
    for ticket in ["t1", "t2", "t3"] {
        t.step(
            &format!("feedback.shared(c, c.need('ticket', {ticket:?}))"),
            |c| {
                Ok(Value::Array(feedback::shared(
                    c,
                    &need(c, "ticket", ticket)?,
                )?))
            },
        );
        t.step(
            &format!("feedback.prediction(c, c.need('ticket', {ticket:?}))"),
            |c| feedback::prediction(c, &need(c, "ticket", ticket)?),
        );
    }
    for sample in [0, 1, 3, 20] {
        t.step(&format!("feedback.coverage(c, 'demo', {sample})"), |c| {
            feedback::coverage(c, &json!("demo"), &json!(sample))
        });
    }
    t.step("feedback.coverage(c, 'nope', 5)", |c| {
        feedback::coverage(c, &json!("nope"), &json!(5))
    });
    let interval = |stream: char, start: i64, end: i64| {
        json!({"ticket": "t4", "stream": stream.to_string().repeat(64), "stage": "plan", "model": "m",
               "start": {"input": start, "output": 0}, "end": {"input": end, "output": 1}})
    };
    for (stream, start, end, metered) in [
        ('a', 0, 10, true),
        ('a', 0, 10, false),
        ('c', 0, 10, false),
        ('c', 0, 10, true),
        ('c', 5, 20, true),
        ('c', 10, 20, true),
    ] {
        let a = interval(stream, start, end);
        let text = serde_json::to_string(&a).unwrap();
        let flag = if metered { "True" } else { "False" };
        t.step(
            &format!(
                "feedback.usage(c, c.need('ticket', 't4'), json.loads({text:?}), metered={flag})"
            ),
            |c| feedback::usage(c, &need(c, "ticket", "t4")?, &a, metered),
        );
    }
    t.step("feedback.external(c, {'t4', 'c9', 'zz'})", |c| {
        feedback::external(c, &[json!("t4"), json!("c9"), json!("zz")])
    });
    for (expr, row) in [
        ("dict(a=1)", json!({"a": 1})),
        (
            "dict(input=1, output=2, read=3)",
            json!({"input": 1, "output": 2, "read": 3}),
        ),
        (
            "dict(input=1, output=2**63)",
            json!({"input": 1, "output": 9223372036854775808u64}),
        ),
        ("[1]", json!([1])),
    ] {
        t.step(&format!("feedback.counter({expr})"), |_| {
            feedback::counter(&row)
        });
    }
}

fn code_review_steps() {
    let seed = r#"
from core import digest
key = lambda env: capabilities.key("demo", "millwright.code-review", env)
review = dict(providers=["rev-a", "rev-b"], effort="high")
policy = dict(code_review=review, required=["millwright.code-review"])
c.put("project", "demo", dict(branch="main", repos={}, mirrors={}, dependencies={}, policy=policy))
c.put("project", "plain", dict(branch="main", repos={}, mirrors={}, dependencies={}, policy={}))
c.put("project", "unbound", dict(branch="main", repos={}, mirrors={}, dependencies={}, policy=policy))
c.put("capability", key("rev-a"), dict(project="demo", source=dict(kind="read"), nonce="n-a", environment="rev-a"))
c.put("capability", key("rev-b"), dict(project="demo", source=dict(kind="gateway", subject="s"), nonce="n-b", environment="rev-b"))
c.put("candidate", "k0", dict(project="demo", changed={}, ticket="t", attempt="a"))
c.put("candidate", "k1", dict(project="demo", changed={"app": ["x.py"]}, ticket="t", attempt="a"))
c.put("candidate", "kr", dict(project="demo", changed={"app": ["x.py"]}, ticket="t", attempt="a"))
c.put("candidate", "ku", dict(project="unbound", changed={"app": ["x.py"]}, ticket="t", attempt="a"))
c.put("review_rejection", "kr", dict(decision=dict(state="changes_requested", receipt="r1")))
c.put("review_rejection", "k1", dict(decision=dict(state="approved", receipt="r2", binding="n-b")))
"#;
    let mut t = Twins::new("code_review", seed);
    let policies = [
        "{}",
        r#"{"code_review": {"providers": ["a"], "effort": "low"}, "required": ["millwright.code-review"]}"#,
        r#"{"code_review": {"providers": ["a", "a"], "effort": "low"}, "required": ["millwright.code-review"]}"#,
        r#"{"code_review": {"providers": ["bad id"], "effort": "low"}, "required": ["millwright.code-review"]}"#,
        r#"{"code_review": {"providers": [5, "bad id"], "effort": "low"}, "required": ["millwright.code-review"]}"#,
        r#"{"code_review": {"providers": [], "effort": "low"}}"#,
        r#"{"code_review": {"providers": ["a"], "effort": "max"}}"#,
        r#"{"code_review": {"providers": ["a"], "effort": "low", "x": 1}}"#,
        r#"{"code_review": [], "required": []}"#,
        r#"{"code_review": {"providers": ["a"], "effort": "low"}, "required": ["millwright.code-review", "millwright.code-review"]}"#,
        r#"{"code_review": {"providers": ["a"], "effort": "low"}, "required": "millwright.code-review"}"#,
        r#"{"code_review": {"providers": ["a"], "effort": "low"}, "required": ["millwright.code-review"], "checks": [{"id": "millwright.code-review"}]}"#,
        r#"{"code_review": {"providers": ["a"], "effort": "low"}, "required": ["millwright.code-review"], "remote_checks": [{"id": "x"}, {"other": 1}]}"#,
        r#"{"code_review": {"providers": ["a"], "effort": "low"}, "required": ["millwright.code-review"], "checks": null}"#,
        r#"{"code_review": {"providers": ["a"], "effort": "low"}, "required": ["millwright.code-review"], "checks": {"millwright.code-review": 1}}"#,
    ];
    for text in policies {
        let settings: Value = serde_json::from_str(text).unwrap();
        t.step(&format!("code_review.policy(json.loads({text:?}))"), |_| {
            code_review::policy(&settings)
        });
    }
    for project in ["demo", "unbound"] {
        t.step(
            &format!("code_review.binding(c, c.need('project', {project:?}))"),
            |c| code_review::binding(c, &need(c, "project", project)?),
        );
    }
    t.step("code_review.binding(c, c.need('project', 'plain'))", |c| {
        code_review::binding(c, &need(c, "project", "plain")?)
    });
    for (project, cand) in [
        ("demo", "k0"),
        ("plain", "k1"),
        ("demo", "kr"),
        ("demo", "k1"),
        ("unbound", "ku"),
    ] {
        t.step(
            &format!("code_review.status(c, c.need('project', {project:?}), c.need('candidate', {cand:?}))"),
            |c| code_review::status(c, &need(c, "project", project)?, &need(c, "candidate", cand)?),
        );
        t.step(
            &format!(
                "code_review.gate(c, c.need('project', {project:?}), c.need('candidate', {cand:?}))"
            ),
            |c| {
                code_review::gate(
                    c,
                    &need(c, "project", project)?,
                    &need(c, "candidate", cand)?,
                )
            },
        );
    }
    for (project, pr) in [
        ("plain", r#"{}"#),
        ("plain", r#"{"code_review": {"binding": "n-b"}}"#),
        ("demo", r#"{}"#),
        ("demo", r#"{"code_review": {"binding": "n-b"}}"#),
        ("demo", r#"{"code_review": {"binding": "n-a"}}"#),
        ("demo", r#"{"code_review": {}}"#),
    ] {
        let pr_value: Value = serde_json::from_str(pr).unwrap();
        t.step(
            &format!("code_review.confirm(c, c.need('project', {project:?}), json.loads({pr:?}))"),
            |c| {
                code_review::confirm(c, &need(c, "project", project)?, &pr_value)
                    .map(|_| Value::Null)
            },
        );
    }
    t.step(
        "code_review.confirm(c, dict(c.need('project', 'demo'), rev=7), {'code_review': {'binding': 'n-b'}})",
        |c| {
            let p = mw_engine::py::merge(&need(c, "project", "demo")?, json!({"rev": 7}));
            code_review::confirm(c, &p, &json!({"code_review": {"binding": "n-b"}})).map(|_| Value::Null)
        },
    );
}

fn transport_steps() {
    let seed = r#"
from core import digest
news = dict(audience="public", format="markdown", language="en", consent_until=1767999999,
            origin="https://notes.example/", credential="g-notes", corrections=True)
old = dict(audience="public", format="markdown", consent_until=1, origin="https://notes.example", credential="g-notes")
other = dict(audience="public", format="markdown", consent_until=1767999999, origin="https://elsewhere.example",
             credential="g-notes", corrections=True)
c.put("project", "demo", dict(branch="main", repos={}, mirrors={}, dependencies={}, policy=dict(
    destinations=dict(news=news, old=old, other=other), telemetry=dict(source="obs", credential="g-tel"))))
c.put("project", "quiet", dict(branch="main", repos={}, mirrors={}, dependencies={}, policy=dict(
    destinations=dict(news=news), telemetry=dict(source="", credential="g-tel"))))
c.put("grant", "g-notes", dict(url="https://notes.example", project="demo", action="announce", actors=["owner"]))
c.put("deployment", "demo", dict(active="rel-1"))
c.put("deployment", "quiet", dict(active="rel-1", pending="rel-2"))
c.put("release", "rel-1", dict(state="withdrawn", manifest=dict(version="1.2.3"), created=1766000000, exposure=5))
c.put("release", "rel-2", dict(state="active", manifest=dict(version="1.2.4")))
c.put("announcement", "ann-1", dict(project="demo", release="rel-1", destination="news", target=digest(news),
                                    draft="d1", state="corrected", correction="c-1"))
c.put("announcement", "ann-2", dict(project="demo", release="rel-1", destination="news", target="0" * 64,
                                    draft="d2", state="sent"))
c.put("announcement", "ann-3", dict(project="demo", release="rel-2", destination="news", target=digest(news),
                                    draft="d3", state="sent"))
for i, (state, started, last, dest) in enumerate([
        ("pending", 1766999000, None, "news"), ("waiting", 1766990000, "absent", "bad name"),
        ("waiting", 1766999990, "waiting", "news"), ("confirmed", 1766990000, "sent", "news"),
        ("pending", 1766990000, "odd", 5), ("waiting", 1766990000, "unavailable", {"x": 1}),
        ("pending", "late", "absent", "news")]):
    c.put("delivery_effect", f"e{i}", dict(project="demo", action="announce", state=state, started=started,
                                          last_readback=last, destination=dest))
import hashlib, hmac
(c.home / "keys").mkdir(exist_ok=True)
(c.home / "keys" / "tel.key").write_text("telemetry-key\n")
(c.home / "keys" / "tel.key").chmod(0o600)
c.put("project", "tele", dict(branch="main", repos={}, mirrors={}, dependencies={}, policy=dict(
    telemetry=dict(source="obs", credential="g-off"))))
c.put("project", "lost", dict(branch="main", repos={}, mirrors={}, dependencies={}, policy=dict(
    telemetry=dict(source="obs", credential="g-lost"))))
tel = dict(project="demo", action="telemetry:obs", actors=["owner"], enabled=True, expires=1767999999, file="tel.key")
c.put("grant", "g-tel", tel)
c.put("grant", "g-off", dict(tel, project="tele", enabled=False))
c.put("grant", "g-lost", dict(tel, project="lost", file="gone.key"))
def signed(project, key=b"telemetry-key", **sample):
    sample = dict(dict(source="obs", at=1766999990, sequence=1, cohort=5), **sample)
    message = canonical(["millwright.telemetry.v1", c.instance, project, sample])
    return dict(sample, signature=hmac.new(key, message.encode(), hashlib.sha256).hexdigest())
c.put("fixture", "good", dict(request=signed("demo")))
c.put("fixture", "next", dict(request=signed("demo", sequence=2, at=1766999995)))
c.put("fixture", "wrong", dict(request=signed("demo", key=b"other")))
c.put("fixture", "cohort", dict(request=signed("demo", cohort=6, sequence=9)))
c.put("fixture", "old", dict(request=signed("demo", at=1, sequence=9)))
c.put("fixture", "off", dict(request=signed("tele")))
c.put("fixture", "lost", dict(request=signed("lost")))
c.put("delivery_effect", "eci", dict(project="demo", action="ci", state="pending", started=1, destination="news"))
"#;
    let mut t = Twins::new("transport", seed);
    for project in ["demo", "quiet"] {
        t.step(
            &format!("delivery_transport.announcement_readbacks(c, {project:?})"),
            |c| delivery_transport::announcement_readbacks(c, &json!(project)).map(Value::Array),
        );
    }
    let drafts = [
        (
            r#"{"project": "demo", "draft": "d9", "destination": "news"}"#,
            r#"{"id": "d9", "body": "", "format": "markdown", "language": "en"}"#,
        ),
        (
            r#"{"project": "demo", "draft": "d9", "destination": "news"}"#,
            r#"{"id": "d8", "body": "x", "format": "markdown", "language": "en"}"#,
        ),
        (
            r#"{"project": "demo", "draft": "d9", "destination": "nope"}"#,
            r#"{"id": "d9", "body": "x", "format": "markdown", "language": "en"}"#,
        ),
        (
            r#"{"project": "demo", "draft": "d9", "destination": "old"}"#,
            r#"{"id": "d9", "body": "x", "format": "markdown", "language": "en"}"#,
        ),
        (
            r#"{"project": "demo", "draft": "d9", "destination": "news", "audience": "team"}"#,
            r#"{"id": "d9", "body": "x", "format": "markdown", "language": "en"}"#,
        ),
        (
            r#"{"project": "demo", "draft": "d9", "destination": "news"}"#,
            r#"{"id": "d9", "body": "x", "format": "html", "language": "en"}"#,
        ),
        (
            r#"{"project": "demo", "draft": "d9", "destination": "news"}"#,
            r#"{"id": "d9", "body": "x", "format": "markdown", "language": "es"}"#,
        ),
        (
            r#"{"project": "quiet", "draft": "d9", "destination": "news"}"#,
            r#"{"id": "d9", "body": "x", "format": "markdown", "language": "en"}"#,
        ),
        (
            r#"{"project": "demo", "draft": "d9", "destination": "other"}"#,
            r#"{"id": "d9", "body": "x", "format": "markdown", "language": "en"}"#,
        ),
        (
            r#"{"project": "demo", "draft": "d9", "destination": ["news"]}"#,
            r#"{"id": "d9", "body": "x", "format": "markdown", "language": "en"}"#,
        ),
    ];
    for (a, draft) in drafts {
        let (av, dv): (Value, Value) = (
            serde_json::from_str(a).unwrap(),
            serde_json::from_str(draft).unwrap(),
        );
        t.step(
            &format!("delivery_transport.publish(c, json.loads({a:?}), json.loads({draft:?}))"),
            |c| delivery_transport::publish(c, &av, &dv),
        );
    }
    for a in [
        r#"{"receipt": "ann-1", "release": "rel-1"}"#,
        r#"{"receipt": "ann-1", "release": "rel-2"}"#,
        r#"{"receipt": "ann-2", "release": "rel-1"}"#,
        r#"{"receipt": "ann-3", "release": "rel-2"}"#,
        r#"{"receipt": "nope"}"#,
        r#"{"release": "rel-1"}"#,
    ] {
        let av: Value = serde_json::from_str(a).unwrap();
        t.step(
            &format!("delivery_transport.compensate(c, json.loads({a:?}))"),
            |c| delivery_transport::compensate(c, &av),
        );
    }
    let target =
        |origin: &str, credential: &str| json!({"origin": origin, "credential": credential});
    for (origin, credential) in [
        ("https://elsewhere.example", "g-notes"),
        ("https://notes.example", "g-none"),
    ] {
        let tv = target(origin, credential);
        t.step(
            &format!("delivery_transport.deliver(c, 'demo', {{'origin': {origin:?}, 'credential': {credential:?}}}, 'ci', {{}})"),
            |c| delivery_transport::deliver(c, &json!("demo"), &tv, "ci", &json!({}), false, &Value::Null),
        );
    }
    // An approved receiver whose grant is out of scope: ops.secret audits and refuses.
    for action in ["ci", "announce"] {
        t.step(
            &format!("delivery_transport.deliver(c, 'demo', {{'origin': 'https://notes.example', 'credential': 'g-notes'}}, {action:?}, {{}})"),
            |c| {
                let tv = target("https://notes.example", "g-notes");
                delivery_transport::deliver(c, &json!("demo"), &tv, action, &json!({}), false, &Value::Null)
            },
        );
    }
    t.step(
        "delivery_transport.deliver(c, 'demo', {'origin': 5, 'credential': 'g-notes'}, 'ci', {})",
        |c| {
            delivery_transport::deliver(
                c,
                &json!("demo"),
                &json!({"origin": 5, "credential": "g-notes"}),
                "ci",
                &json!({}),
                false,
                &Value::Null,
            )
        },
    );
    for (spec, manifest) in [
        (r#"{"no_charge": true, "cases": []}"#, r#"{}"#),
        (r#"{"no_charge": 1, "cases": ["a"]}"#, r#"{}"#),
        (
            r#"{"no_charge": true, "cases": ["a"], "id": "ci", "verifier": "v", "origin": "https://x.example", "credential": "g-notes"}"#,
            r#"{"pins": {}, "artifact": "a"}"#,
        ),
        (
            r#"{"no_charge": true, "cases": ["a"], "id": "ci", "verifier": "v"}"#,
            r#"{"pins": {}}"#,
        ),
    ] {
        let (sv, mv): (Value, Value) = (
            serde_json::from_str(spec).unwrap(),
            serde_json::from_str(manifest).unwrap(),
        );
        t.step(
            &format!("delivery_transport.attest(c, c.need('project', 'demo'), json.loads({spec:?}), json.loads({manifest:?}))"),
            |c| delivery_transport::attest(c, &need(c, "project", "demo")?, &sv, &mv, false),
        );
    }
    // Through ops.secret: the scoped key, its audit event, then freshness and the cursor.
    for (project, fixture) in [
        ("demo", "good"),
        ("demo", "good"),
        ("demo", "wrong"),
        ("demo", "cohort"),
        ("demo", "old"),
        ("demo", "next"),
        ("tele", "off"),
        ("lost", "lost"),
    ] {
        t.step(
            &format!("delivery_transport.authenticate_sample(c, c.need('project', {project:?}), c.need('release', 'rel-1'), c.need('fixture', {fixture:?})['request'])"),
            |c| {
                let (p, r) = (need(c, "project", project)?, need(c, "release", "rel-1")?);
                let request = need(c, "fixture", fixture)?["request"].clone();
                delivery_transport::authenticate_sample(c, &p, &r, &request).map(|_| Value::Null)
            },
        );
    }
    for (project, request) in [
        ("quiet", r#"{}"#),
        ("demo", r#"{"source": "other", "signature": "00"}"#),
        ("demo", r#"{"source": "obs", "signature": "AB"}"#),
        ("demo", r#"{"source": "obs", "signature": 5}"#),
        ("demo", r#"{"source": "obs"}"#),
    ] {
        let rv: Value = serde_json::from_str(request).unwrap();
        t.step(
            &format!("delivery_transport.authenticate_sample(c, c.need('project', {project:?}), c.need('release', 'rel-1'), json.loads({request:?}))"),
            |c| {
                let (p, r) = (need(c, "project", project)?, need(c, "release", "rel-1")?);
                delivery_transport::authenticate_sample(c, &p, &r, &rv).map(|_| Value::Null)
            },
        );
    }
}

#[test]
#[allow(unsafe_code)]
fn port_p_helpers_match_python() {
    // SAFETY: the only test in this binary; nothing else reads the environment concurrently.
    unsafe {
        std::env::set_var("MW_SHADOW_CLOCK", CLOCK);
    }
    feedback_steps();
    code_review_steps();
    transport_steps();
}
