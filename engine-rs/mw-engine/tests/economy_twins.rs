//! Economy helpers other operations call (`reserve`, `check_storage`, `settle`, `forecast`,
//! `run_import`, `replay_pending`), `economy_report.report` and `replay_bundle.export`/`load`,
//! compared with Python on twin homes.
//! Each step calls the Python function on one twin and the Rust port on the other, with the same
//! request ID, clock and seeded IDs, then compares the result and every stored record and event.
//!
//! Both twins run from a private copy of the engine whose `node_modules/playwright` is a fake
//! driver: the page under test tells it what to report (`<!--fake {...}-->`), so the real `node`
//! process, its exit codes, labels and diagnostics are exercised without a browser or network.
//! Synthetic data only. One test function, so this process sets its environment once.

use mw_engine::ops::{economy, economy_report, replay_bundle};
use mw_store::{Error, FALLBACK, Open, Store};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

const CLOCK: &str = "1767000000";

fn repo() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../..")
}

const FAKE_PLAYWRIGHT: &str = r#"
// A stand-in for Playwright: the page names what each theme renders.
exports.chromium = {
  async launch() {
    return {
      async newContext({ colorScheme }) {
        let html = '';
        return {
          async route() {},
          async newPage() {
            return {
              async setContent(h) { html = h; },
              locator() {
                return {
                  async evaluateAll() {
                    const m = html.match(/<!--fake (.*?)-->/s);
                    const spec = m ? JSON.parse(m[1]) : {};
                    if (spec.stderr) process.stderr.write(spec.stderr);
                    if (spec.raw !== undefined) {
                      process.stdout.write(spec.raw);
                      process.exit(spec.code ?? 0);
                    }
                    if (spec.fail === colorScheme) {
                      const e = new Error('fake');
                      if (spec.timeout) e.name = 'TimeoutError';
                      throw e;
                    }
                    const v = spec[colorScheme];
                    if (v === undefined) return { count: 0, value: null };
                    if (Array.isArray(v)) return { count: v[0], value: v[1] };
                    return { count: 1, value: v };
                  },
                };
              },
            };
          },
          async close() {},
        };
      },
      async close() {},
    };
  },
};
"#;

/// A private installation: a copy of `engine/` and the fake driver.
fn installation(dir: &Path) -> PathBuf {
    let root = dir.join("root");
    std::fs::create_dir_all(root.join("node_modules/playwright")).unwrap();
    assert!(
        Command::new("cp")
            .arg("-R")
            .arg(repo().join("engine"))
            .arg(root.join("engine"))
            .status()
            .unwrap()
            .success()
    );
    std::fs::write(
        root.join("node_modules/playwright/index.js"),
        FAKE_PLAYWRIGHT,
    )
    .unwrap();
    root
}

fn python(root: &Path, home: &Path, seed: &str, script: &str) -> String {
    let out = Command::new("python3")
        .args(["-I", "-B"])
        .arg(repo().join("engine-rs/shadow/python_entry.py"))
        .arg(root.join("engine"))
        .args(["-c", script])
        .env("MW_HOME", home)
        .env("MW_SHADOW_CLOCK", CLOCK)
        .env("MW_SHADOW_SEED", seed)
        .current_dir(root)
        .stderr(Stdio::inherit())
        .output()
        .expect("python3");
    assert!(out.status.success(), "python failed: {script}");
    String::from_utf8(out.stdout).unwrap().trim().to_string()
}

fn controller(root: &Path, home: &Path, q: &str) {
    let mut p = Command::new("python3")
        .args(["-I", "-B"])
        .arg(repo().join("engine-rs/shadow/python_entry.py"))
        .arg(root.join("engine"))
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
import base64, hashlib, io, json, os, sys, tarfile
from pathlib import Path
sys.path.insert(0, "engine")
from core import Context, Error, canonical, digest
import economy, economy_report, replay_bundle
"#;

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

/// Replace the values of `keys` (wall-clock measurements) with their JSON type.
fn mask(mut v: Value, keys: &[&str]) -> Value {
    fn walk(v: &mut Value, keys: &[&str]) {
        match v {
            Value::Object(m) => {
                for (k, x) in m.iter_mut() {
                    if keys.contains(&k.as_str()) {
                        *x = json!(if x.is_f64() { "float" } else { "other" });
                    } else {
                        walk(x, keys);
                    }
                }
            }
            Value::Array(a) => a.iter_mut().for_each(|x| walk(x, keys)),
            _ => {}
        }
    }
    walk(&mut v, keys);
    v
}

/// Stored records (not the hash-chained events), with `keys` masked.
fn records(home: &Path, keys: &[&str]) -> Vec<Value> {
    let db = Connection::open(home.join("state.db")).unwrap();
    let mut stmt = db
        .prepare("select kind, id, data from records order by kind, id")
        .unwrap();
    stmt.query_map([], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, String>(2)?,
        ))
    })
    .unwrap()
    .map(|r| {
        let (k, i, d) = r.unwrap();
        json!([k, i, mask(serde_json::from_str(&d).unwrap(), keys)])
    })
    .collect()
}

struct Twins {
    root: PathBuf,
    dir: PathBuf,
    py: PathBuf,
    rs: PathBuf,
    step: usize,
}

impl Twins {
    /// A fresh factory with `seed` (Python statements using `c` and `DIR`) committed.
    fn new(name: &str, seed: &str) -> Self {
        let dir = std::env::temp_dir().join(format!("mw-report-{}-{name}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::set_permissions(&dir, std::os::unix::fs::PermissionsExt::from_mode(0o700))
            .unwrap();
        let root = installation(&dir);
        let base = dir.join("base");
        std::fs::create_dir_all(&base).unwrap();
        std::fs::set_permissions(&base, std::os::unix::fs::PermissionsExt::from_mode(0o700))
            .unwrap();
        controller(&root, &base, r#"{"op":"setup","schema":1,"args":{}}"#);
        controller(
            &root,
            &base,
            r#"{"op":"health","schema":1,"args":{},"request":"fresh-home"}"#,
        );
        let script = format!(
            "{PRELUDE}\nDIR = {dir:?}\nc = Context(Path(os.environ['MW_HOME']).resolve(), 'seed')\n{seed}\nc.unlock()\nc.close()\n",
            dir = dir.to_str().unwrap()
        );
        python(&root, &base, "seed", &script);
        let (py, rs) = (dir.join("py"), dir.join("rs"));
        for twin in [&py, &rs] {
            assert!(
                Command::new("cp")
                    .arg("-R")
                    .arg(&base)
                    .arg(twin)
                    .status()
                    .unwrap()
                    .success()
            );
        }
        Twins {
            root,
            dir,
            py,
            rs,
            step: 0,
        }
    }

    /// Run `expr` in Python and `rust` on the twin, then compare results and stored rows.
    /// `{twin}` in `expr` reads as the twin's own name (`py` or `rs`).
    fn step(&mut self, expr: &str, rust: impl FnOnce(&mut Store) -> Result<Value, Error>) {
        self.step += 1;
        let request = format!("h-{}", self.step);
        let expr = expr.replace("{twin}", "py");
        let script = format!(
            "{PRELUDE}\nc = Context(Path(os.environ['MW_HOME']).resolve(), {request:?})\n\
             try:\n    out = dict(ok=({expr}))\n    c.unlock()\n\
             except Error as e:\n    c.db.rollback()\n    out = dict(error=e.code, message=str(e))\n\
             except Exception as e:\n    c.db.rollback()\n    out = dict(raised=type(e).__name__)\n\
             print(canonical(out))\nc.close()\n"
        );
        let expected: Value =
            serde_json::from_str(&python(&self.root, &self.py, "helpers", &script)).unwrap();
        let Open::Ready(mut store) = Store::open(&self.rs, &self.root, &request, false) else {
            panic!("could not open the Rust twin");
        };
        mw_store::reset_test_ids();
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

    /// A step Rust must hand to Python (a call into a module not ported yet). Python runs it on
    /// both twins (wall-clock `masked` keys aside, the results must agree) and rolls back, so the
    /// twins stay level for the steps that follow.
    fn fallback(
        &mut self,
        expr: &str,
        masked: &[&str],
        rust: impl FnOnce(&mut Store) -> Result<Value, Error>,
    ) {
        self.step += 1;
        let request = format!("h-{}", self.step);
        let Open::Ready(mut store) = Store::open(&self.rs, &self.root, &request, false) else {
            panic!("could not open the Rust twin");
        };
        mw_store::reset_test_ids();
        let result = rust(&mut store);
        store.rollback();
        drop(store);
        match result {
            Err(e) if e.code == FALLBACK => {
                eprintln!("step {}: fell back: {}", self.step, e.message)
            }
            other => panic!(
                "step {} should fall back: {:?}",
                self.step,
                other.map_err(|e| e.code)
            ),
        }
        let script = format!(
            "{PRELUDE}\nc = Context(Path(os.environ['MW_HOME']).resolve(), {request:?})\n\
             try:\n    out = dict(ok=({expr}))\n\
             except Error as e:\n    out = dict(error=e.code, message=str(e))\n\
             except Exception as e:\n    out = dict(raised=type(e).__name__)\n\
             c.db.rollback()\nprint(canonical(out))\nc.close()\n"
        );
        let py: Value =
            serde_json::from_str(&python(&self.root, &self.py, "helpers", &script)).unwrap();
        let rs: Value =
            serde_json::from_str(&python(&self.root, &self.rs, "helpers", &script)).unwrap();
        eprintln!(
            "step {}: Python {}",
            self.step,
            mw_core::canonical(&py).unwrap()
        );
        assert_eq!(mask(py, masked), mask(rs, masked));
        assert_eq!(
            records(&self.rs, masked),
            records(&self.py, masked),
            "step {} records",
            self.step
        );
    }

    /// A step whose result holds wall-clock measurements: `masked` keys are compared by type only,
    /// and stored records (not the hash-chained events) are compared the same way.
    fn masked(
        &mut self,
        expr: &str,
        masked: &[&str],
        rust: impl FnOnce(&mut Store) -> Result<Value, Error>,
    ) {
        self.step += 1;
        let request = format!("h-{}", self.step);
        let script = format!(
            "{PRELUDE}\nc = Context(Path(os.environ['MW_HOME']).resolve(), {request:?})\n\
             try:\n    out = dict(ok=({expr}))\n    c.unlock()\n\
             except Error as e:\n    c.db.rollback()\n    out = dict(error=e.code, message=str(e))\n\
             except Exception as e:\n    c.db.rollback()\n    out = dict(raised=type(e).__name__)\n\
             print(canonical(out))\nc.close()\n"
        );
        let expected: Value =
            serde_json::from_str(&python(&self.root, &self.py, "helpers", &script)).unwrap();
        let Open::Ready(mut store) = Store::open(&self.rs, &self.root, &request, false) else {
            panic!("could not open the Rust twin");
        };
        mw_store::reset_test_ids();
        let result = rust(&mut store);
        if result.is_ok() {
            store.unlock().unwrap();
        } else {
            store.rollback();
        }
        let actual = mask(outcome(result), masked);
        assert_eq!(
            actual,
            mask(expected, masked),
            "step {} result: {expr}",
            self.step
        );
        assert_eq!(
            records(&self.rs, masked),
            records(&self.py, masked),
            "step {} records",
            self.step
        );
    }

    /// A step whose result holds wall-clock measurements, compared as `masked` does and then
    /// rolled back on both twins, so the twins stay level for the steps that follow.
    fn masked_rollback(
        &mut self,
        expr: &str,
        masked: &[&str],
        rust: impl FnOnce(&mut Store) -> Result<Value, Error>,
    ) {
        self.step += 1;
        let request = format!("h-{}", self.step);
        let script = format!(
            "{PRELUDE}\nc = Context(Path(os.environ['MW_HOME']).resolve(), {request:?})\n\
             try:\n    out = dict(ok=({expr}))\n\
             except Error as e:\n    out = dict(error=e.code, message=str(e))\n\
             except Exception as e:\n    out = dict(raised=type(e).__name__)\n\
             c.db.rollback()\nprint(canonical(out))\nc.close()\n"
        );
        let expected: Value =
            serde_json::from_str(&python(&self.root, &self.py, "helpers", &script)).unwrap();
        let Open::Ready(mut store) = Store::open(&self.rs, &self.root, &request, false) else {
            panic!("could not open the Rust twin");
        };
        mw_store::reset_test_ids();
        let result = rust(&mut store);
        store.rollback();
        drop(store);
        eprintln!(
            "step {}: {}",
            self.step,
            mw_core::canonical(&expected).unwrap()
        );
        assert_eq!(
            mask(outcome(result), masked),
            mask(expected, masked),
            "step {} result: {expr}",
            self.step
        );
        assert_eq!(
            rows(&self.rs),
            rows(&self.py),
            "step {} stored rows",
            self.step
        );
    }

    /// The same Python statement on both twins (setup between steps).
    fn both(&mut self, statement: &str) {
        for home in [self.py.clone(), self.rs.clone()] {
            let script = format!(
                "{PRELUDE}\nDIR = {dir:?}\nc = Context(Path(os.environ['MW_HOME']).resolve(), 'edit')\n{statement}\nc.unlock()\nc.close()\n",
                dir = self.dir.to_str().unwrap()
            );
            python(&self.root, &home, "edit", &script);
        }
    }
}

const REPORT_SEED: &str = r#"
def artifact(files):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as t:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return c.blob(out.getvalue())

def page(**spec):
    return ("<html><button class=sign-in>Go</button><!--fake " + json.dumps(spec) + "--></html>").encode()

def release(rid, state, files, ticket, previous=None, **extra):
    manifest = dict(artifact=artifact(files) if isinstance(files, dict) else files, ticket=ticket,
                    evidence="ev-" + rid, run="run-" + rid, verifier="ver-" + rid, previous=previous,
                    project="demo", candidate="cand-" + rid, **extra)
    c.put("release", rid, dict(project="demo", state=state, manifest=manifest))

c.put("project", "demo", dict(policy=dict(
    product=True, themes=["light", "dark"], protected_themes=["dark", 3],
    surfaces={
        "header": dict(path="app/header.html", selector="h1", property="color", audience="staff"),
        "one": dict(path="app/one.html", selector="a", property="color", aliases=["twin"]),
        "two": dict(path="app/two.html", selector="a", property="color", aliases=["twin"]),
        "abs": dict(path="/etc/x.html", selector="a", property="color"),
        "dots": dict(path="app/../x.html", selector="a", property="color"),
        "text": dict(path="app/x.txt", selector="a", property="color"),
        "long": dict(path="app/x.html", selector="x" * 257, property="color"),
        "nosel": dict(path="app/x.html", property="color"),
        "badpath": dict(path=7, selector="a", property="color"),
    })))
c.put("project", "plain", dict(policy=dict(surfaces=[["main", dict(path="app/index.html", selector="b", property="color")]])))
c.put("project", "listy", dict(policy=dict(surfaces="ab")))
c.put("project", "aliasy", dict(policy=dict(surfaces=dict(s=dict(path="app/index.html", selector="b", property="color", aliases=5)))))

c.put("ticket", "t1", dict(project="demo", acceptance=["Rendered light sign-in background-color blue",
      "Rendered dark sign-in background-color black"], design=[]))
c.put("ticket", "t2", dict(project="demo", acceptance=["Ship it"], design=[
      dict(selector="button.sign-in", property="background-color", light="blue", dark="white")]))
c.put("ticket", "t7", dict(project="demo", acceptance="Rendered light sign-in background-color pink"))

release("r1", "retired", {"README": b"x", "app/index.html": page(light="red", dark="black")}, "t1")
release("r2", "active", {"app/index.html": page(light="blue", dark="white", stderr="warn")}, "t2", "r1")
release("r3", "retired", {"app/index.html": page(light="red", dark="black")}, "t1")
release("r4", "retired", "f" * 64, "t7", "r2")
release("r5", "retired", {"app/other.html": b"x"}, "t7")
release("r6", "retired", {"app/index.html": page(fail="dark")}, "t7")
release("r7", "retired", {"app/index.html": page(fail="light", timeout=True)}, "t7")
release("r8", "retired", {"app/index.html": page(raw="{not json")}, "t7")
release("r9", "retired", {"app/index.html": page(raw='{"light":{"count":1,"value":"a"},"light":{"count":1,"value":"a"}}')}, "t7")
release("r10", "retired", {"app/index.html": page(raw='{"light":{"count":1,"value":"a"}}')}, "t7")
release("r11", "retired", {"app/index.html": page(light=[2, None], dark="x")}, "t7")
release("r12", "retired", {"app/index.html": page(light="", dark="x")}, "t7")
release("r13", "retired", {"app/index.html": page(raw="oops", code=3)}, "t7")
release("r14", "retired", {"app/index.html": page(raw="Browser replay error at dark.content", code=1)}, "t7")
release("r15", "retired", {"app/index.html": page(raw="Browser replay error at dark", code=1)}, "t7")
release("r16", "retired", {"app/index.html": page(light=[1, None], dark="x")}, "t7")
release("r17", "retired", {"app/index.html": page(raw='{"light":{"count":true,"value":"a"},"dark":{"count":1,"value":"b"}}')}, "t7")
release("r18", "retired", {"app/index.html": b"\xff"}, "t7")
release("r19", "retired", {"app/index.html": page(light="lime", dark="navy")}, "t9")
c.put("release", "x1", dict(project="other", state="active", manifest={}))
"#;

fn report_steps() {
    let mut t = Twins::new("report", REPORT_SEED);
    let report =
        |a: Value| move |c: &mut Store| -> Result<Value, Error> { economy_report::report(c, &a) };
    let run = |t: &mut Twins, a: Value| {
        let expr = format!(
            "economy_report.report(c, json.loads({:?}))",
            mw_core::canonical(&a).unwrap()
        );
        t.step(&expr, report(a));
    };
    let base = |extra: Value| {
        let mut a =
            json!({"project": "demo", "surface": "login", "theme": "light", "expected": "blue"});
        for (k, v) in extra.as_object().unwrap() {
            a[k] = v.clone();
        }
        a
    };
    // Arguments and surfaces.
    run(
        &mut t,
        json!({"surface": "login", "theme": "light", "expected": "blue"}),
    );
    run(&mut t, base(json!({"theme": "blue"})));
    run(&mut t, base(json!({"theme": ["light"]})));
    run(&mut t, base(json!({"expected": ""})));
    run(&mut t, base(json!({"expected": "x".repeat(201)})));
    run(&mut t, base(json!({"expected": 5})));
    run(&mut t, base(json!({"project": "nope"})));
    run(&mut t, base(json!({"surface": "nothing"})));
    run(&mut t, base(json!({"surface": "twin"})));
    run(&mut t, base(json!({"surface": ["login"]})));
    for surface in ["abs", "dots", "text", "long", "nosel", "badpath"] {
        run(&mut t, base(json!({"surface": surface})));
    }
    run(&mut t, base(json!({"surface": "header"})));
    run(
        &mut t,
        base(json!({"surface": "header", "audience": "staff", "current": "x1"})),
    );
    run(
        &mut t,
        json!({"project": "plain", "surface": "main", "theme": "dark", "expected": "b"}),
    );
    run(
        &mut t,
        json!({"project": "listy", "surface": "a", "theme": "dark", "expected": "b"}),
    );
    run(
        &mut t,
        json!({"project": "aliasy", "surface": "s", "theme": "dark", "expected": "b"}),
    );
    let mut no_surface = base(json!({}));
    no_surface.as_object_mut().unwrap().shift_remove("surface");
    run(&mut t, no_surface);
    // History.
    run(&mut t, base(json!({"current": "zz"})));
    run(&mut t, base(json!({"first": "zz"})));
    run(&mut t, base(json!({"first": "r3"})));
    run(&mut t, base(json!({"first": ["r3"]})));
    run(&mut t, base(json!({})));
    // Classifications that need no follow-up ticket.
    run(&mut t, base(json!({"first": "r1"})));
    run(&mut t, base(json!({"first": "r1"})));
    run(
        &mut t,
        base(json!({"theme": "dark", "expected": "black", "first": "r1"})),
    );
    run(&mut t, base(json!({"theme": "dark", "expected": "white"})));
    run(&mut t, base(json!({"expected": "red"})));
    run(
        &mut t,
        base(json!({"intent": "preference", "themes": ["dark"], "expected": "teal"})),
    );
    run(
        &mut t,
        base(json!({"intent": "preference", "themes": [], "expected": "teal"})),
    );
    run(
        &mut t,
        base(json!({"intent": "preference", "themes": "light", "expected": "teal"})),
    );
    run(
        &mut t,
        base(json!({"intent": "preference", "themes": ["blue"], "expected": "teal"})),
    );
    run(
        &mut t,
        base(json!({"intent": "preference", "themes": null, "expected": "teal"})),
    );
    run(
        &mut t,
        base(json!({"intent": ["x"], "theme": "dark", "expected": "white"})),
    );
    // Replays that fail or cannot sample.
    for current in [
        "r4", "r5", "r6", "r7", "r8", "r9", "r10", "r11", "r12", "r13", "r14", "r15", "r16", "r17",
        "r18", "r19",
    ] {
        run(
            &mut t,
            base(json!({"current": current, "expected": "lime"})),
        );
    }
    // The original design check, as the correction's detector reads it.
    let proof_with = |passed: &str, extra: &str| {
        format!(
            "c.put('verification', 'run-r1', dict(passed={passed}, run='run-r1', verifier='ver-r1', \
             evidence='ev-r1', manifest=dict(artifact=c.need('release', 'r1')['manifest']['artifact'], \
             ticket='t1', project='demo', candidate='cand-r1'){extra}))"
        )
    };
    let proof = |extra: &str| proof_with("True", extra);
    let screens = |checks: &str| {
        format!(
            ", integrated=dict(ui=dict(evidence=[dict(colorScheme='dark'), dict(colorScheme='light', themeChecks={checks})]))"
        )
    };
    let rule =
        "dict(selector='button.sign-in', property='background-color', light='{v}', dark='black')";
    let check = "dict(selector='button.sign-in', property='background-color', value='{v}')";
    let variants: Vec<(String, String)> = vec![
        (proof(""), "[]".into()),
        (proof_with("1", ""), "[]".into()),
        (
            proof(&screens("[]")).replace("run='run-r1'", "run='other'"),
            "[]".into(),
        ),
        (
            proof(&screens("[]")).replace("candidate='cand-r1'", "candidate=None"),
            "[]".into(),
        ),
        (proof(&screens("[]")), "[]".into()),
        (
            proof(&screens(&format!("[{}]", check.replace("{v}", "blue")))),
            format!("[{}]", rule.replace("{v}", "blue")),
        ),
        (
            proof(&screens(&format!("[{}]", check.replace("{v}", "green")))),
            format!("[{}]", rule.replace("{v}", "green")),
        ),
        (
            proof(&screens(&format!("[{}]", check.replace("{v}", "green")))),
            format!("[{}]", rule.replace("{v}", "blue")),
        ),
        (
            proof(&screens(&format!(
                "[{}, {}]",
                check.replace("{v}", "a"),
                check.replace("{v}", "b")
            ))),
            format!(
                "[{}, {}]",
                rule.replace("{v}", "a"),
                rule.replace("{v}", "b")
            ),
        ),
        (
            proof(
                ", integrated=dict(ui=dict(evidence=[dict(colorScheme='light'), dict(colorScheme='light')]))",
            ),
            "[]".into(),
        ),
        (proof(", integrated=dict(ui=5)"), "[]".into()),
        (
            proof(", integrated=dict(ui=dict(evidence=[3]))"),
            "[]".into(),
        ),
        (proof(&screens("[]")), "5".into()),
        (proof(&screens("[]")), "[dict(selector='a')]".into()),
    ];
    for (n, (verification, design)) in variants.into_iter().enumerate() {
        t.both(&verification);
        t.both(&format!(
            "c.put('ticket', 't1', dict(c.need('ticket', 't1'), design={design}))"
        ));
        run(
            &mut t,
            base(json!({"first": "r1", "intent": format!("d{n}")})),
        );
    }
}

const ECONOMY_SEED: &str = r#"
base = dict(branch="main", repos={}, mirrors={}, dependencies={}, policy={})
for name in ("demo", "other", "full"):
    c.put("project", name, dict(base))
c.put("project", "managed", dict(base, managed=True))
c.put("allowance", "project-full", dict(reserve_disk=1 << 60))
c.put("allowance", "factory", dict(limits=dict(cash=5), mode="balanced"))
c.put("profile", "fast", dict(model="m-fast", provider="claude", enabled=True, quota=10, timeout=600,
      price={"input": 3, "output": 15}))
c.put("profile", "slow", dict(model="m-slow", provider="codex", enabled=False, quota=4))
c.put("profile", "metered", dict(model="m-met", enabled=True, metered=True, enforced_cash=9))
ticket = dict(project="demo", state="ready", title="One", tries=0, acceptance=["a"], scope=["app/a.py"],
              kind="feature", profiles=["fast", "slow", "metered"])
c.put("ticket", "t-none", dict(ticket, mandatory=True, model="other", risk="high", tools=["x"]))
c.put("ticket", "t-ok", dict(ticket, profiles=["fast"]))
c.put("ticket", "t-budget", dict(ticket, budget=dict(seconds="x")))
c.put("ticket", "t-spent", dict(ticket, budget=dict(seconds=0)))
c.put("ticket", "t-parent", dict(ticket, project="other"))
c.put("ticket", "t-child", dict(ticket, parent="t-parent"))
c.put("ticket", "t-full", dict(ticket, project="full"))
c.put("ticket", "t-plan", dict(ticket, state="planning"))
limits = dict(cash=0, seconds=10, compute=10, quota=1, storage=100, experiments=0)
reservation = dict(project="demo", ticket="t-ok", role="implementation", profile="fast", provider="claude",
                   model="m-fast", effort=None, requested=dict(model=None, effort=None, mandatory=None),
                   profile_revision=1, ticket_revision=1,
                   scopes=["factory", "project:demo", "ticket:t-ok"], debit=dict(limits), limits=dict(limits),
                   at=1766990000, status="reserved", forecast=dict(pricing={}, baseline={}), metered=False,
                   comparable="c", stratum="s", peers={"fast": 1})
c.put("reservation", "dup", reservation)
c.put("reservation", "cs", dict(reservation, limits=dict(limits, storage=200)))
c.put("reservation", "plain", reservation)
c.put("reservation", "done", dict(reservation, status="settled"))
c.put("reservation", "cancel", dict(reservation, ticket="t-plan"))
c.put("attempt", "cancel", dict(worker="local", ticket="t-plan"))
os.makedirs(DIR + "/ws/a/b")
Path(DIR + "/ws/one").write_bytes(b"x" * 30)
Path(DIR + "/ws/a/b/two").write_bytes(b"y" * 50)
os.symlink(DIR + "/ws/one", DIR + "/ws/a/link")
os.makedirs(DIR + "/big")
Path(DIR + "/big/three").write_bytes(b"z" * 150)
c.put("capacity", "cap", dict(project="demo", floor=1, max=4, rate=10, startup=2, cooldown=30, splittable=True,
      current=3, changed=0, low=0, cost=0, freshness=30))
c.put("capacity", "single", dict(project="demo", floor=1, max=4, rate=10, startup=2, cooldown=30,
      splittable=False, current=3, changed=0, low=0, cost=0, freshness=30))
c.put("ticket", "t-rep", dict(ticket, candidate="cand", project="managed"))
c.put("ticket", "t-plain", dict(ticket, candidate="cand"))
c.put("candidate", "cand", dict(pins={"app": "p1"}, bases={"app": "b1"}))
c.put("diagnostic", "d1", dict(ticket="t-plain", size=5))
c.put("diagnostic", "d2", dict(ticket="t-rep", size=17))
c.put("comparison", "k2", dict(spec=dict(diagnostic=dict(id="d2"), refs=dict(candidate="p1"))))
"#;

fn economy_steps() {
    let mut t = Twins::new("economy", ECONOMY_SEED);
    let dir = t.dir.to_str().unwrap().to_string();
    fn ticket(c: &Store, id: &str) -> Value {
        c.need("ticket", id).unwrap()
    }
    // Reservations that end before Python's feedback prediction (not ported yet).
    for (id, attempt) in [
        ("t-ok", "dup"),
        ("t-none", "n1"),
        ("t-budget", "n2"),
        ("t-spent", "n3"),
        ("t-child", "n4"),
        ("t-full", "n5"),
    ] {
        t.step(
            &format!("economy.reserve(c, c.need('ticket', {id:?}), {attempt:?})"),
            move |c| economy::reserve(c, &ticket(c, id), attempt),
        );
    }
    // feedback.prediction is in Rust now: reserve is served, its monotonic start masked.
    t.masked_rollback(
        "economy.reserve(c, c.need('ticket', 't-ok'), 'n6')",
        &["started_ns"],
        |c| economy::reserve(c, &ticket(c, "t-ok"), "n6"),
    );
    // Forecasts for the ticket's own profile and a selected one.
    for selected in [None, Some("slow"), Some("missing")] {
        let py = selected.map_or("None".to_string(), |s| format!("{s:?}"));
        t.step(
            &format!("economy.forecast(c, c.need('ticket', 't-ok'), {py})"),
            move |c| {
                let s = selected.map(|s| json!(s));
                economy::forecast(c, &ticket(c, "t-ok"), s.as_ref())
            },
        );
    }
    // Storage measured across workspace paths.
    for paths in [
        json!({"w": format!("{dir}/ws")}),
        json!({"w": format!("{dir}/ws")}),
        json!({"w": format!("{dir}/missing")}),
        json!({"w": format!("{dir}/ws"), "v": format!("{dir}/big")}),
    ] {
        let text = mw_core::canonical(&paths).unwrap();
        t.step(
            &format!("economy.check_storage(c, 'cs', json.loads({text:?}))"),
            move |c| economy::check_storage(c, "cs", &paths),
        );
    }
    t.step("economy.check_storage(c, 'nope', {})", |c| {
        economy::check_storage(c, "nope", &json!({}))
    });
    // Settlement of an already settled reservation, and an unused cancelled claim.
    t.step(
        "economy.settle(c, c.need('ticket', 't-ok'), 'done', None)",
        |c| economy::settle(c, &ticket(c, "t-ok"), "done", &Value::Null),
    );
    t.step(
        "economy.settle(c, c.need('ticket', 't-ok'), 'plain', None)",
        |c| economy::settle(c, &ticket(c, "t-ok"), "plain", &Value::Null),
    );
    t.step(
        "economy.settle(c, c.need('ticket', 't-plan'), 'cancel', dict(outcome='cancelled', input=5))",
        |c| {
            economy::settle(
                c,
                &ticket(c, "t-plan"),
                "cancel",
                &json!({"outcome": "cancelled", "input": 5}),
            )
        },
    );
    // Replays: skipped where unmanaged or already compared; otherwise `reproduce` (not ported).
    t.step(
        "economy.replay_pending(c, c.need('ticket', 't-plain'))",
        |c| {
            let t = ticket(c, "t-plain");
            economy::replay_pending(c, &t).map(|()| Value::Null)
        },
    );
    t.step(
        "economy.replay_pending(c, c.need('ticket', 't-rep'))",
        |c| {
            let t = ticket(c, "t-rep");
            economy::replay_pending(c, &t).map(|()| Value::Null)
        },
    );
    // No project on the diagnostic: Python's `reproduce` stops at a KeyError, before any process.
    t.both("c.put('diagnostic', 'd3', dict(ticket='t-rep', size=40))");
    t.fallback(
        "economy.replay_pending(c, c.need('ticket', 't-rep'))",
        &[],
        |c| {
            let t = ticket(c, "t-rep");
            economy::replay_pending(c, &t).map(|()| Value::Null)
        },
    );
    // Imports last: the receipt's timings differ run to run (in Python too), so stored rows are
    // compared with them masked from here on.
    let timings = [
        "started_in",
        "wall",
        "throughput",
        "slot_seconds",
        "updated",
    ];
    for (cap, job, rows) in [
        (
            "cap",
            "j1",
            json!([{"sku": 1, "quantity": 2}, {"sku": 2, "quantity": 3}, {"sku": 1, "quantity": 4}, {"sku": 9, "quantity": 0}]),
        ),
        (
            "cap",
            "j1",
            json!([{"sku": 1, "quantity": 2}, {"sku": 2, "quantity": 3}, {"sku": 1, "quantity": 4}, {"sku": 9, "quantity": 0}]),
        ),
        ("cap", "j1", json!([{"sku": 1, "quantity": 2}])),
        (
            "single",
            "j2",
            json!([{"sku": 5, "quantity": 1}, {"sku": 6, "quantity": 1}]),
        ),
        ("cap", "j3", json!([{"sku": 7, "quantity": 1}])),
    ] {
        let a = json!({"id": cap, "job": job, "rows": rows});
        let text = mw_core::canonical(&a).unwrap();
        t.masked(
            &format!("economy.capacity(c, 'capacity.import', json.loads({text:?}))"),
            &timings,
            move |c| economy::capacity(c, "capacity.import", &a),
        );
    }
}

const BUNDLE_SEED: &str = r#"
env = replay_bundle.environment(c)
for name in ("economy_probe.py", "economy_peer.py"):
    c.blob((c.root / "engine" / name).read_bytes())
src = {arm: c.blob(("source of " + arm).encode()) for arm in replay_bundle.ARMS}
raw = c.blob(b"raw sample")
secret = c.blob(b"key AKIA" + b"A" * 16)
spec = dict(probe=env["generator"], peer=env["adapter"], source=src, refs=list(replay_bundle.ARMS),
            image=replay_bundle.PYTHON, threshold=replay_bundle.THRESHOLD,
            recipe=dict(sizes=[1, 10, 17], latencies=[0, 0.5], runs=3, seed=7),
            diagnostic=dict(project="demo", size=17))
comp = dict(spec=spec, state="passed", evidence=[raw], samples=[dict(raw=raw), dict(other=1)], environment=env)
c.put("comparison", "b1", comp)
c.put("comparison", "b-running", dict(comp, state="running"))
c.put("comparison", "b-env", dict(comp, environment=dict(env, image="other")))
c.put("comparison", "b-secret", dict(comp, evidence=[secret], samples=[dict(raw=secret)]))
c.put("comparison", "b-badref", dict(comp, evidence=[5]))

os.makedirs(DIR + "/bundles", exist_ok=True)
def write(name, package, text=None):
    data = (text if text is not None else canonical(package)).encode()
    Path(DIR + "/bundles/" + name).write_bytes(data)
    return digest(data)

def package(comp=None, objects=None):
    comp = comp or c.need("comparison", "b1")
    if objects is None:
        objects = {h: base64.b64encode(c.read(h)).decode() for h in replay_bundle.references(comp)}
    return dict(schema=1, origin="peer-instance", comparison=comp, objects=objects)

good = package()
sums = dict(
    good=write("good.json", good),
    spaced=write("spaced.json", good, json.dumps(good)),
    schema=write("schema.json", dict(good, schema=2)),
    env=write("env.json", package(dict(good["comparison"], environment=dict(env, image="x")))),
    image=write("image.json", package(dict(good["comparison"], spec=dict(spec, image="x")))),
    refs=write("refs.json", package(dict(good["comparison"], spec=dict(spec, refs=["base"])))),
    evidence=write("evidence.json", package(dict(good["comparison"], evidence=[]))),
    recipe=write("recipe.json", package(dict(good["comparison"], spec=dict(spec, recipe=dict(spec["recipe"], runs=2))))),
    b64=write("b64.json", package(objects=dict(good["objects"], **{raw: "!!!!"}))),
    pad=write("pad.json", package(objects=dict(good["objects"], **{raw: "cmF3IHNhbXBsZQ"}))),
    wrong=write("wrong.json", package(objects=dict(good["objects"], **{raw: base64.b64encode(b"other").decode()}))),
    extra=write("extra.json", package(objects=dict(good["objects"], **{"0" * 64: ""}))),
    notjson=write("notjson.json", None, "{nope"),
    nondict=write("nondict.json", [1]),
)
os.symlink(DIR + "/bundles/good.json", DIR + "/bundles/link.json")
os.makedirs(DIR + "/bundles/dir.json")
c.put("system", "sums", sums)
os.makedirs(DIR + "/out/py")
os.makedirs(DIR + "/out/rs")
Path(DIR + "/out/py/taken.json").write_bytes(b"x")
Path(DIR + "/out/rs/taken.json").write_bytes(b"x")
"#;

fn bundle_steps() {
    let mut t = Twins::new("bundle", BUNDLE_SEED);
    let dir = t.dir.to_str().unwrap().to_string();
    let sums = {
        let Open::Ready(store) = Store::open(&t.rs, &t.root, "read", false) else {
            panic!("could not open the Rust twin");
        };
        let sums = store.need("system", "sums").unwrap();
        store.rollback();
        sums
    };
    // Exports: each twin writes to its own directory, so names are the same per twin.
    let exports: Vec<Value> = vec![
        json!({"bundle": "b1"}),
        json!({"bundle": "b1", "output": "out.json", "x": 1}),
        json!({"bundle": "nope", "output": "{dir}/out/{twin}/a.json"}),
        json!({"bundle": "b-running", "output": "{dir}/out/{twin}/a.json"}),
        json!({"bundle": "b-env", "output": "{dir}/out/{twin}/a.json"}),
        json!({"bundle": "b-secret", "output": "{dir}/out/{twin}/a.json"}),
        json!({"bundle": "b-badref", "output": "{dir}/out/{twin}/a.json"}),
        json!({"bundle": "b1", "output": "relative.json"}),
        json!({"bundle": "b1", "output": 5}),
        json!({"bundle": "b1", "output": "{home}/inside.json"}),
        json!({"bundle": "b1", "output": "{dir}/out/{twin}/taken.json"}),
        json!({"bundle": "b1", "output": "{dir}/out/{twin}/missing/a.json"}),
        json!({"bundle": "b1", "output": "{dir}/out/{twin}/./a.json"}),
        json!({"bundle": "b1", "output": "{dir}/out/{twin}/a.json"}),
    ];
    for a in exports {
        let text = mw_core::canonical(&a).unwrap().replace("{dir}", &dir);
        let home_of = |twin: &str| {
            std::fs::canonicalize(t.dir.join(twin))
                .unwrap()
                .to_str()
                .unwrap()
                .to_string()
        };
        let py_text = text.replace("{home}", &home_of("py"));
        let rs_text = text
            .replace("{home}", &home_of("rs"))
            .replace("{twin}", "rs");
        let rs_args: Value = serde_json::from_str(&rs_text).unwrap();
        t.step(
            &format!("replay_bundle.export(c, json.loads({py_text:?}))"),
            move |c| replay_bundle::export(c, &rs_args),
        );
    }
    let loads: Vec<(String, Value)> = [
        ("good", "good"),
        ("good", "spaced"),
        ("spaced", "spaced"),
        ("schema", "schema"),
        ("env", "env"),
        ("image", "image"),
        ("refs", "refs"),
        ("evidence", "evidence"),
        ("recipe", "recipe"),
        ("b64", "b64"),
        ("pad", "pad"),
        ("wrong", "wrong"),
        ("extra", "extra"),
        ("notjson", "notjson"),
        ("nondict", "nondict"),
        ("link", "good"),
        ("dir", "good"),
        ("absent", "good"),
    ]
    .iter()
    .map(|(file, sum)| (format!("{dir}/bundles/{file}.json"), sums[*sum].clone()))
    .collect();
    let mut cases: Vec<Value> = loads
        .into_iter()
        .map(|(file, sum)| json!({"file": file, "sha256": sum}))
        .collect();
    cases.push(json!({"file": "bundles/good.json", "sha256": sums["good"]}));
    cases.push(json!({"file": format!("{dir}/bundles/good.json")}));
    cases.push(json!({"file": format!("{dir}/bundles/good.json"), "sha256": 5}));
    for a in cases {
        let text = mw_core::canonical(&a).unwrap();
        t.step(
            &format!("list(replay_bundle.load(c, json.loads({text:?})))"),
            move |c| replay_bundle::load(c, &a).map(|(spec, prov)| json!([spec, prov])),
        );
    }
}

#[test]
#[allow(unsafe_code)]
fn economy_helpers_match_python() {
    // SAFETY: the only test in this binary; nothing else reads the environment concurrently.
    unsafe {
        std::env::set_var("MW_SHADOW_CLOCK", CLOCK);
        std::env::set_var("MW_SHADOW_SEED", "helpers");
    }
    economy_steps();
    report_steps();
    bundle_steps();
}
