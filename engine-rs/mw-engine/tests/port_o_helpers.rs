//! `guidance`, `intent_sources`, `economy_exchange` and `economy_replay` compared with Python on
//! twin homes: each step calls the Python function on one twin and the Rust port on the other, with
//! the same request ID, clock and seeded IDs, then compares the result and every stored record and
//! event. Synthetic data only; no network and no containers.
//!
//! One test function, so this process sets MW_SHADOW_CLOCK and MW_SHADOW_SEED once before any
//! thread reads them. Steps whose Python path reaches a module not in Rust yet are left out (Rust
//! would fall back to Python there); the report names them.

use mw_engine::ops::{economy_exchange, economy_replay, guidance, intent_sources};
use mw_store::{Error, FALLBACK, Open, Store};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

const CLOCK: i64 = 1_767_000_000;
const SEED: &str = "port-o";

fn root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .unwrap()
}

/// Run `script` through `python_entry.py --script`, so large fixtures need not fit in argv.
fn python(home: &Path, script: &str) -> String {
    let file = home.with_file_name("step.py");
    std::fs::write(&file, script).unwrap();
    let out = Command::new("python3")
        .args(["-I", "-B"])
        .arg(root().join("engine-rs/shadow/python_entry.py"))
        .arg(root().join("engine"))
        .arg("--script")
        .arg(&file)
        .env("MW_HOME", home)
        .env("MW_SHADOW_CLOCK", CLOCK.to_string())
        .env("MW_SHADOW_SEED", SEED)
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
        .env("MW_SHADOW_CLOCK", CLOCK.to_string())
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
import base64, json, os, sys
from pathlib import Path
from core import Context, Error, canonical, digest
import economy_exchange, economy_replay, economy_trials, guidance, intent_sources
"#;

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
    dir: PathBuf,
    py: PathBuf,
    rs: PathBuf,
    step: usize,
}

impl Drop for Twins {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

impl Twins {
    fn new(name: &str, seed: &str) -> Self {
        let dir = std::env::temp_dir().join(format!("mw-port-o-{}-{name}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let base = home(&dir.join("base"), seed);
        let (py, rs) = (dir.join("py"), dir.join("rs"));
        copy(&base, &py);
        copy(&base, &rs);
        Twins {
            dir,
            py,
            rs,
            step: 0,
        }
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
        mw_store::reset_test_ids();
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
        let shown = mw_core::canonical(&expected).unwrap();
        eprintln!(
            "step {}: {}",
            self.step,
            shown.chars().take(160).collect::<String>()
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

    /// A step on a JSON argument: Python reads it with `json.loads`, Rust gets the value.
    fn call(
        &mut self,
        python: &str,
        arg: Value,
        rust: impl FnOnce(&mut Store, &Value) -> Result<Value, Error>,
    ) {
        let text = serde_json::to_string(&arg).unwrap();
        let expr = python.replace("ARG", &format!("json.loads({text:?})"));
        self.step(&expr, |c| rust(c, &arg));
    }
}

fn h(c: char, n: usize) -> String {
    c.to_string().repeat(n)
}

// ---- guidance

fn b64(data: &[u8]) -> String {
    use std::fmt::Write;
    // Hex keeps the fixture readable in both languages.
    data.iter().fold(String::new(), |mut s, b| {
        let _ = write!(s, "{b:02x}");
        s
    })
}

fn guidance_steps() {
    let seed = r#"
fp = economy_trials.fingerprint()
c.put("profile", "pa", dict(provider="external", enabled=True, authorized=True, expires=1767999999))
c.put("profile", "pb", dict(provider="external", enabled=True, authorized=True, expires=1766000000))
c.put("suite", "s1", dict(project="demo", kind="guidance", lesson="l1", until=1767500000, state="ready", evaluator=fp, profiles={"pa": 1}))
c.put("suite", "s2", dict(project="demo", kind="guidance", lesson="l2", until=1767500000, state="finished", recurring=True, evaluator=fp, profiles={"pa": 1}))
c.put("suite", "s3", dict(project="demo", kind="guidance", lesson="l2", until=1767500000, state="finished", recurring=0, evaluator=fp, profiles={"pa": 1}))
c.put("suite", "s4", dict(project="demo", kind="guidance", lesson="l3", until=1767500000, state="running", evaluator=fp, profiles={"pb": 1}))
c.put("suite", "s5", dict(project="demo", kind="route", lesson="l1", until=1767500000, state="ready"))
c.put("suite", "s6", dict(project="other", kind="guidance", lesson="l9", until=1, state="ready"))
c.put("lesson", "l1", dict(project="demo", active=True, instruction="Prefer links.", due=1766990000, deliveries=3, acknowledged=2, bytes=120, review_seconds=4, assessment={"relative_gain": 0.25}, shared="source-links"))
c.put("lesson", "l2", dict(project="demo", active=False, instruction="Keep receipts.", due=1767100000, deliveries=1, acknowledged=0, bytes=40, review="r1", decision="keep"))
c.put("lesson", "l3", dict(project="demo", active=1, instruction="Measure.", due=1766000000, deliveries=0, acknowledged=0, bytes=0, last_review=1765000000))
c.put("lesson", "l9", dict(project="other", active=True, instruction="x", due=5, deliveries=0, acknowledged=0, bytes=0))
c.put("reservation", "r1", dict(project="demo"))
c.put("reservation", "r2", dict(project="demo"))
c.put("reservation", "r3", dict(project="demo"))
c.put("reservation", "r4", dict(project="other"))
c.put("attempt", "r1", dict(launched=True, guidance_selection=dict(mode="shadow", matched=5, proposed=3, eligible_bytes=900, proposed_bytes=500), launch_budget=dict(expires=200, started_at=100, requested=dict(seconds=150))))
c.put("attempt", "r2", dict(launched=True, guidance_selection=dict(mode="bounded", matched=4, proposed=4, eligible_bytes=10.5, proposed_bytes=2), transfer_budget=dict(expires=200, started_at=100, requested=dict(seconds=50))))
c.put("attempt", "r3", dict(launched=False, guidance_selection=dict(mode="shadow", matched=1, proposed=0, eligible_bytes=1, proposed_bytes=0), launch_budget=dict(expires=1, started_at=0, requested=dict(seconds=True))))
c.put("project", "demo", dict(branch="main", mirrors={"app": "/nonexistent-mw/app.git"}, managed=True))
"#;
    let mut t = Twins::new("guidance", seed);
    // inspect: instruction files first, size and encoding limits, both scanners.
    let big = vec![b'a'; (1 << 20) + 1];
    let sets: Vec<Vec<(&str, Vec<u8>)>> = vec![
        vec![
            ("src/app.py", b"print('hi')\n".to_vec()),
            (
                "AGENTS.md",
                b"# Rules\n- package.json#/version = \"1.2.3\"\n- config.txt:2 = \"b\"\nRun `npm test` before commit.\n"
                    .to_vec(),
            ),
            ("package.json", b"{\"version\": \"1.2.4\"}".to_vec()),
            ("config.txt", b"a\nc\n".to_vec()),
            ("docs/skills/x/SKILL.md", b"Use `make check`.\n".to_vec()),
            ("bad.bin", vec![0xff, 0xfe, 0x00]),
            ("big.txt", big),
            ("CLAUDE.md", b"<!-- mw-fact: {\"source\": \"package.json\", \"pointer\": \"/version\", \"equals\": \"1.2.4\"} -->\n<!-- mw-fact: {bad -->\n".to_vec()),
        ],
        vec![],
        vec![("s\u{212a}ill.md", b"x\n".to_vec()), ("a.md", b"y\n".to_vec())],
    ];
    for files in sets {
        let rust_files: Vec<(String, Vec<u8>)> = files
            .iter()
            .map(|(p, d)| ((*p).to_string(), d.clone()))
            .collect();
        let pairs: Vec<Value> = files.iter().map(|(p, d)| json!([p, b64(d)])).collect();
        let text = serde_json::to_string(&pairs).unwrap();
        let expr =
            format!("guidance.inspect({{p: bytes.fromhex(d) for p, d in json.loads({text:?})}})");
        t.step(&expr, |_| guidance::inspect(&rust_files));
    }
    t.step("guidance.shared(c)", |c| guidance::shared(c));
    for project in ["demo", "other", "none"] {
        t.step(&format!("guidance.maintenance(c, {project:?})"), |c| {
            guidance::maintenance(c, &json!(project))
        });
        t.step(&format!("guidance.observations(c, {project:?})"), |c| {
            guidance::observations(c, &json!(project))
        });
    }
    for args in [
        json!({}),
        json!({"project": "missing"}),
        json!({"project": "demo", "x": 1}),
        json!({"project": 5}),
        json!({"project": null}),
        json!({"project": [1]}),
    ] {
        t.call("guidance.audit(c, ARG)", args, guidance::audit);
    }
    // Malformed stored rows raise as Python does.
    t.step(
        "c.put('lesson', 'l4', dict(project='demo', active=None, instruction='x', due=1, deliveries=0, acknowledged=0, bytes=0))",
        |c| {
            let data = json!({"project": "demo", "active": null, "instruction": "x", "due": 1,
                "deliveries": 0, "acknowledged": 0, "bytes": 0});
            c.put("lesson", "l4", data.as_object().unwrap(), None)
        },
    );
    t.step("guidance.observations(c, 'demo')", |c| {
        guidance::observations(c, &json!("demo"))
    });
    t.step("guidance.maintenance(c, 'demo')", |c| {
        guidance::maintenance(c, &json!("demo"))
    });
    t.step(
        "c.put('lesson', 'l5', dict(project='demo', active=True, instruction=5, due='x', deliveries=0, acknowledged=0, bytes=0))",
        |c| {
            let data = json!({"project": "demo", "active": true, "instruction": 5, "due": "x",
                "deliveries": 0, "acknowledged": 0, "bytes": 0});
            c.put("lesson", "l5", data.as_object().unwrap(), None)
        },
    );
    t.step("guidance.maintenance(c, 'demo')", |c| {
        guidance::maintenance(c, &json!("demo"))
    });
    t.step("guidance.observations(c, 'demo')", |c| {
        guidance::observations(c, &json!("demo"))
    });
    t.step(
        "c.put('attempt', 'r3', dict(launched=True, guidance_selection=dict(mode=['x'], matched=1, proposed=0, eligible_bytes=1, proposed_bytes=0)))",
        |c| {
            let data = json!({"launched": true, "guidance_selection": {"mode": ["x"], "matched": 1,
                "proposed": 0, "eligible_bytes": 1, "proposed_bytes": 0}});
            c.put("attempt", "r3", data.as_object().unwrap(), None)
        },
    );
    t.step("guidance.observations(c, 'demo')", |c| {
        guidance::observations(c, &json!("demo"))
    });
}

// ---- intent_sources

fn git(dir: &Path, args: &[&str]) {
    let ok = Command::new("git")
        .arg("-C")
        .arg(dir)
        .args(args)
        .env("GIT_CONFIG_GLOBAL", "/dev/null")
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_AUTHOR_NAME", "t")
        .env("GIT_AUTHOR_EMAIL", "t@example.invalid")
        .env("GIT_COMMITTER_NAME", "t")
        .env("GIT_COMMITTER_EMAIL", "t@example.invalid")
        .env("GIT_AUTHOR_DATE", "2026-01-01T00:00:00Z")
        .env("GIT_COMMITTER_DATE", "2026-01-01T00:00:00Z")
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .unwrap()
        .success();
    assert!(ok, "git {args:?}");
}

fn repository(dir: &Path) -> PathBuf {
    let repo = dir.join("app");
    std::fs::create_dir_all(repo.join("conf")).unwrap();
    git(&repo, &["init", "-q", "-b", "main"]);
    let files: Vec<(&str, Vec<u8>)> = vec![
        (
            "package.json",
            br#"{"version": "1.2.3", "port": 8080, "flags": {"beta": true, "list": [10, 20, "x"]}, "dec": 1.5, "big": 99999999999999999999, "s": "\ud800", "n": null, "a~b": {"c/d": "slash"}}"#
                .to_vec(),
        ),
        (
            "conf/app.txt",
            b"port = 8080\nname = \"demo\"\nretries: +7 # max\nenabled=TRUE\ntwice=a=b\nempty = \nquote: \"x\" and \"y\"\n"
                .to_vec(),
        ),
        ("dup.txt", b"key=1\nkey=2\n".to_vec()),
        ("bad.json", b"{\"a\": 1, \"a\": 2}".to_vec()),
        (".env", b"SECRET=1\n".to_vec()),
        ("bin.dat", b"a\0b".to_vec()),
        ("latin.txt", vec![0xe9, b'\n']),
        ("big.txt", vec![b'x'; 300 * 1024]),
        ("tab\tname.txt", b"v = 1\n".to_vec()),
    ];
    for (name, data) in &files {
        std::fs::write(repo.join(name), data).unwrap();
    }
    std::os::unix::fs::symlink("package.json", repo.join("link.json")).unwrap();
    git(&repo, &["add", "-A"]);
    git(&repo, &["commit", "-q", "-m", "one"]);
    repo
}

fn intent_steps() {
    let mut t = Twins::new("intent", "");
    let scratch = t.dir.join("repos");
    std::fs::create_dir_all(&scratch).unwrap();
    let repo = repository(&scratch);
    let repo = repo.to_string_lossy().into_owned();
    let src = |repo: &str, path: &str, pointer: &str| json!({"repo": repo, "path": path, "pointer": pointer});
    let lit = |path: &str, before: &str, after: &str| json!({"repo": "app", "path": path, "before": before, "after": after});
    let fields = json!({
        "version": {"type": "string", "label": "Version", "sources": [
            src("app", "package.json", "/version"), src("app", "package.json", "/flags/list/2"),
            src("app", "package.json", "/missing"), src("app", "link.json", "/version"),
            src("app", "bad.json", "/a"), src("app", "conf", "/x"), src("app", ".env", ""),
            src("gone", "x.json", "/a"), src("nomirror", "x.json", "/a"), src("app", "nofile.json", "/a"),
            src("app", "package.json", "/s"), src("app", "package.json", "/a~0b/c~1d"),
        ]},
        "port": {"type": "integer", "label": "Port", "sources": [
            src("app", "package.json", "/port"), src("app", "package.json", "/flags/list/0"),
            src("app", "package.json", "/flags/list/01"), src("app", "package.json", "/flags/list/9"),
            src("app", "package.json", "/dec"), src("app", "package.json", "/big"),
            lit("conf/app.txt", "port = ", ""), lit("conf/app.txt", "retries:", "#"),
            lit("dup.txt", "key=", ""), lit("conf/app.txt", "name = ", ""),
        ]},
        "beta": {"type": "boolean", "label": "Beta", "sources": [
            src("app", "package.json", "/flags/beta"), lit("conf/app.txt", "enabled=", ""),
            src("app", "package.json", "/n"), lit("conf/app.txt", "twice=", "="),
            lit("conf/app.txt", "", "=b"), lit("conf/app.txt", "quote: \"", "\""),
            lit("conf/app.txt", "absent", ""), lit("conf/app.txt", "name = \"", "!"),
        ]},
        "name": {"type": "string", "label": " Name ", "sources": [
            lit("conf/app.txt", "name = \"", "\""), lit("conf/app.txt", "empty =", ""),
            lit("bin.dat", "a", ""), lit("latin.txt", "x", ""), lit("big.txt", "x", ""),
        ]},
        "nothing": {"type": "string", "label": "No sources"},
    });
    let project = json!({"mirrors": {"app": repo, "gone": "/nonexistent-mw/gone", "nomirror": ""}, "branch": "main"});
    let arg = json!([project, fields]);
    t.call("intent_sources.observations(*ARG)", arg.clone(), |_, a| {
        intent_sources::observations(&a[0], &a[1]).map(Value::from)
    });
    let variants = vec![
        json!([{"mirrors": {"app": repo}, "branch": "nope"}, {"f": {"type": "string", "label": "L", "sources": [src("app", "package.json", "/version")]}}]),
        json!([{"mirrors": {"app": repo}, "branch": "../x"}, {"f": {"type": "string", "label": "L", "sources": [src("app", "package.json", "/version")]}}]),
        json!([{"mirrors": {"app": "relative/path"}, "branch": "main"}, {"f": {"type": "string", "label": "L", "sources": [src("app", "package.json", "/version")]}}]),
        json!([{"mirrors": {"app": 5}, "branch": "main"}, {"f": {"type": "string", "label": "L", "sources": [src("app", "package.json", "/version")]}}]),
        json!([{"mirrors": {"app": format!("{repo}/")}, "branch": "main"}, {"f": {"type": "string", "label": "L", "sources": [src("app", "package.json", "/version")]}}]),
        json!([{"mirrors": {"app": format!("{repo}/.git")}, "branch": "main"}, {"f": {"type": "string", "label": "L", "sources": [src("app", "package.json", "/version")]}}]),
        json!([{"mirrors": [], "branch": "main"}, {"f": {"type": "string", "label": "L", "sources": [src("app", "package.json", "/version")]}}]),
        json!([{}, {}]),
        json!([{}, []]),
        json!([{}, {"f": {"type": "date", "label": "L"}}]),
        json!([{}, {"f": {"type": "string", "label": "  "}}]),
        json!([{}, {"f": {"type": "string", "label": "L", "extra": 1}}]),
        json!([{}, {"f": {"type": "string", "label": "L", "sources": {}}}]),
        json!([{}, {"f": {"type": "string", "label": "L", "sources": [src("a..b", "x", "/a")]}}]),
        json!([{}, {"f": {"type": "string", "label": "L", "sources": [src("_a", "x", "/a")]}}]),
        json!([{}, {"f": {"type": "string", "label": "L", "sources": [src("a", "x/../y", "/a")]}}]),
        json!([{}, {"f": {"type": "string", "label": "L", "sources": [src("a", "x/.GIT/y", "/a")]}}]),
        json!([{}, {"f": {"type": "string", "label": "L", "sources": [src("a", "c:x", "/a")]}}]),
        json!([{}, {"f": {"type": "string", "label": "L", "sources": [src("a", "x", "a")]}}]),
        json!([{}, {"f": {"type": "string", "label": "L", "sources": [src("a", "x", "/~2")]}}]),
        json!([{}, {"f": {"type": "string", "label": "L", "sources": [lit("x", "", "")]}}]),
        json!([{}, {"f": {"type": "string", "label": "L", "sources": [{"repo": "a", "path": "x", "before": "b"}]}}]),
        json!([{}, {"f": {"type": "string", "label": "L\u{7}", "sources": []}}]),
        json!([{}, {"f": {"type": "string", "label": "L", "sources": vec![src("a", "x", "/a"); 17]}}]),
    ];
    for v in variants {
        t.call("intent_sources.observations(*ARG)", v, |_, a| {
            intent_sources::observations(&a[0], &a[1]).map(Value::from)
        });
    }
    let many: serde_json::Map<String, Value> = (0..9)
        .map(|i| {
            (
                format!("f{i}"),
                json!({"type": "string", "label": "L", "sources": vec![src("x", "y", "/a"); 16]}),
            )
        })
        .collect();
    t.call(
        "intent_sources.observations(*ARG)",
        json!([{}, many]),
        |_, a| intent_sources::observations(&a[0], &a[1]).map(Value::from),
    );
    for (kind, value) in [
        (json!("integer"), json!(5)),
        (json!("integer"), json!(9007199254740992_i64)),
        (json!("integer"), json!(-9007199254740991_i64)),
        (json!("integer"), json!(true)),
        (json!("integer"), json!(5.0)),
        (json!("boolean"), json!(false)),
        (json!("boolean"), json!(0)),
        (json!("string"), json!(" x ")),
        (json!("string"), json!("  ")),
        (json!("string"), json!("a\nb")),
        (json!("string"), json!(h('x', 513))),
        (json!("other"), json!("x")),
        (json!(null), json!("x")),
    ] {
        t.call(
            "intent_sources.valid(*ARG)",
            json!([kind, value]),
            |_, a| Ok(json!(intent_sources::valid(&a[0], &a[1]))),
        );
    }
}

// ---- economy_exchange

fn exchange_steps() {
    let seed = r#"
fp = economy_trials.fingerprint()
for name in ("pa", "pb"):
    c.put("profile", name, dict(provider="external", enabled=True, authorized=True, expires=1767999999, model=name))
c.put("profile", "pc", dict(provider="external", enabled=True, authorized=True, expires=1767999999, model="pa"))
c.put("preference", "sharing", dict(enabled=True))
rows = [dict(case=digest(dict(n=1))), dict(case=digest(dict(n=2)))]
evidence = c.blob(canonical(rows).encode())
casebook = c.blob(canonical([dict(input=dict(n=1)), dict(input=dict(n=3))]).encode())
c.put("suite", "s1", dict(ticket="t1", kind="route", batch="e1", state="finished", metric="distance", until=1767500000, baseline="pa", candidate="pb"))
c.put("suite", "s2", dict(ticket="t1", kind="route", batch="e2", state="finished", metric="distance", until=1767500000, baseline="pa", candidate="pc"))
c.put("evaluation", "e1", dict(target="t1", suite="s1", pairs=8, result=dict(verdict="accepted"), evaluator=fp, profiles={"pa": 1, "pb": 1}, evidence=[evidence], casebook=casebook))
c.put("evaluation", "e2", dict(target="t1", suite="s2", pairs=8, result=dict(verdict="accepted"), evaluator=fp, profiles={"pa": 1, "pb": 2}, evidence=[evidence], casebook=casebook))
c.put("evaluation", "e3", dict(target="t1", suite="s1", pairs=7, result=dict(verdict="accepted"), evaluator=fp, profiles={}, evidence=[evidence], casebook=casebook))
c.put("proposal", "p1", dict(ticket="t1", state="untrusted", payload=dict(topic="routing")))
c.put("proposal", "p2", dict(ticket="t1", state="untrusted", payload=dict(topic="naming")))
key, public = economy_exchange.publisher(c)
binding = dict(baseline=economy_exchange.fingerprint(c, "pa"), candidate=economy_exchange.fingerprint(c, "pb"))
c.put("proposal", "p3", dict(ticket="t1", state="approved", evaluation="e1", binding=binding, expires=1767400000))
c.put("proposal", "p4", dict(ticket="t1", state="approved", evaluation="e1", binding=binding, expires=1767400000, contributor=digest(public)))
c.put("proposal", "p5", dict(ticket="t1", state="approved", evaluation="e1", binding=binding, expires=1766000000))
c.put("proposal", "p6", dict(ticket="t1", state="approved", evaluation="e1", binding=dict(binding, baseline="x"), expires=1767400000))
c.put("proposal", "p7", dict(ticket="t1", state="approved", evaluation="e1", binding=dict(binding, schema=1), expires=1767400000))
c.put("contributor", digest("-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEA" + "C" * 44 + "\n-----END PUBLIC KEY-----\n"), dict(public="x"))
c.put("ticket", "t1", dict(project="demo"))
c.put("ticket", "t2", dict(project="demo", area="api", risk="low", profiles=["pa", "pb", "pc"]))
c.put("ticket", "t3", dict(project="demo", area="web", role="review", profiles=["pa", "pb"]))
import economy
c.put("choice", digest([economy._class(c.need("ticket", "t3")), "review"]), dict(endorsed=9999999999))
c.put("suite", "s9", dict(state="running", expires=1766999000, batch="b9"))
c.put("suite", "s10", dict(state="running", expires=1767999000, batch="b10"))
c.put("suite", "s11", dict(state="finished", batch="b11"))
c.put("qualification", "q1", dict(ticket="t0", state="running", suite="s9", retry_suite="s0"))
c.put("qualification", "q2", dict(ticket="t0", state="running", suite="s10"))
c.put("qualification", "q3", dict(ticket="t0", state="running", suite="s11"))
c.put("qualification", "q4", dict(ticket="t0", state="running", suite="nope"))
c.put("qualification", "q5", dict(ticket="t0", state="accepted", suite="s9"))
c.put("qualification", "q6", dict(ticket="t0", state="running", suite="s9"))
"#;
    let mut t = Twins::new("exchange", seed);
    let handle =
        |op: &'static str| move |c: &mut Store, a: &Value| economy_exchange::handle(c, op, a);
    t.call(
        "economy_exchange.handle(c, 'learning.publisher', ARG)",
        json!({}),
        handle("learning.publisher"),
    );
    let public = {
        let Open::Ready(c) = Store::open(&t.rs, &root(), "peek", true) else {
            panic!("open");
        };
        let p = economy_exchange::publisher(&c).unwrap().1;
        c.rollback();
        p
    };
    let fake = format!(
        "-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEA{}\n-----END PUBLIC KEY-----\n",
        h('C', 44)
    );
    for a in [
        json!({"public": "nope", "enabled": true, "expected": 0}),
        json!({"public": 5, "enabled": true, "expected": 0}),
        json!({"public": fake.replace("CCCC", "CCC\u{e9}"), "enabled": true, "expected": 0}),
        json!({"public": fake, "enabled": true, "expected": 0}),
        json!({"public": public, "enabled": true}),
        json!({"public": public, "enabled": true, "expected": 3}),
        json!({"public": public, "enabled": "yes", "expected": 0}),
        json!({"public": public, "enabled": true, "expected": 1.0}),
        json!({"public": public, "enabled": true, "expected": true}),
    ] {
        t.call(
            "economy_exchange.handle(c, 'learning.pin', ARG)",
            a,
            handle("learning.pin"),
        );
    }
    for a in [
        json!({"proposal": "nope", "evaluation": "e1", "expected": 1}),
        json!({"proposal": "p2", "evaluation": "e1", "expected": 1}),
        json!({"proposal": "p1", "evaluation": "nope", "expected": 1}),
        json!({"proposal": "p1", "evaluation": "e3", "expected": 1}),
        json!({"proposal": "p1", "evaluation": "e2", "expected": 1}),
        json!({"proposal": "p1", "evaluation": "e1", "expected": 1}),
        json!({"proposal": ["p1"], "evaluation": "e1", "expected": 1}),
        json!({"evaluation": "e1", "expected": 1}),
    ] {
        t.call(
            "economy_exchange.handle(c, 'learning.approve', ARG)",
            a,
            handle("learning.approve"),
        );
    }
    for a in [
        json!({"proposal": "nope", "expected": 1}),
        json!({"proposal": "p1", "expected": 1}),
        json!({"proposal": "p5", "expected": 1}),
        json!({"proposal": "p6", "expected": 1}),
        json!({"proposal": "p4", "expected": 1}),
        json!({"proposal": "p7", "expected": 1}),
        json!({"proposal": "p3", "expected": 7}),
        json!({"proposal": "p3"}),
        json!({"proposal": "p3", "expected": 1}),
        json!({"proposal": "p3", "expected": 1}),
    ] {
        t.call(
            "economy_exchange.handle(c, 'learning.export', ARG)",
            a,
            handle("learning.export"),
        );
    }
    let envelope = {
        let Open::Ready(c) = Store::open(&t.rs, &root(), "peek2", true) else {
            panic!("open");
        };
        let p = c.need("proposal", "p3").unwrap();
        let bytes = c
            .read_artifact(p["envelope"].as_str().expect("signed"))
            .unwrap();
        c.rollback();
        serde_json::from_slice::<Value>(&bytes).unwrap()
    };
    t.step("c.put('preference', 'sharing', dict(enabled=False))", |c| {
        c.put(
            "preference",
            "sharing",
            json!({"enabled": false}).as_object().unwrap(),
            None,
        )
    });
    t.call(
        "economy_exchange.handle(c, 'learning.export', ARG)",
        json!({"proposal": "p3", "expected": 2}),
        handle("learning.export"),
    );
    let with = |key: &str, v: Value| {
        let mut e = envelope.clone();
        e[key] = v;
        e
    };
    let data_with = |key: &str, v: Value| {
        let mut e = envelope.clone();
        e["data"][key] = v;
        e
    };
    let signature = envelope["signature"].as_str().unwrap().to_string();
    let tampered = {
        let mut s: Vec<char> = signature.chars().collect();
        s[3] = if s[3] == 'A' { 'B' } else { 'A' };
        s.into_iter().collect::<String>()
    };
    let qualify_args = |envelope: Value| json!({"ticket": "t1", "envelope": envelope, "baseline": "pa", "candidate": "pb", "cases": []});
    let mut cases = vec![
        json!({"ticket": "t1"}),
        {
            let mut a = qualify_args(envelope.clone());
            a["retry_suite"] = json!("");
            a
        },
        {
            let mut a = qualify_args(envelope.clone());
            a["retry_suite"] = json!(5);
            a
        },
        qualify_args(json!({"data": {}})),
        qualify_args(json!(["data", "signer", "signature"])),
        qualify_args(json!("x")),
        qualify_args(json!(5)),
        qualify_args(with("signer", json!(h('0', 64)))),
        qualify_args(with("signer", json!(["x"]))),
        qualify_args(data_with("schema", json!(2))),
        qualify_args(data_with("expires", json!(1766000000))),
        qualify_args(data_with("issued", json!("soon"))),
        qualify_args(data_with("issued", json!(1767000001))),
        qualify_args(data_with("expires", json!(1767999999))),
        qualify_args(with(
            "data",
            json!([
                "schema",
                "purpose",
                "issued",
                "expires",
                "baseline",
                "candidate"
            ]),
        )),
        qualify_args(with("signature", json!("QQ"))),
        qualify_args(with("signature", json!("QR=="))),
        qualify_args(with("signature", json!("=QQ="))),
        qualify_args(with("signature", json!("QQ==QQ=="))),
        qualify_args(with("signature", json!("Q Q="))),
        qualify_args(with("signature", json!("Q"))),
        qualify_args(with("signature", json!("QQ=A"))),
        qualify_args(with("signature", json!("é"))),
        qualify_args(with("signature", json!(5))),
        qualify_args(with("signature", json!(""))),
        qualify_args(with("signature", json!(tampered))),
        qualify_args(data_with("candidate", json!("other"))),
        {
            let mut a = qualify_args(envelope.clone());
            a["ticket"] = json!("missing");
            a
        },
    ];
    cases.push(json!({"ticket": "t1", "envelope": envelope, "baseline": "pa", "candidate": "pb"}));
    for a in cases {
        t.call(
            "economy_exchange.handle(c, 'learning.qualify', ARG)",
            a,
            handle("learning.qualify"),
        );
    }
    // Past verification: the work class, profiles and an older endorsement, then the trial bounds
    // (no trial runs here).
    let points = |n: i64| json!({"input": [[0, 0], [n, 1], [2, n]]});
    for (ticket, baseline, cases) in [
        ("t2", "pa", json!([])),
        ("t2", "pc", json!([])),
        ("t2", "zz", json!([])),
        ("t3", "pa", json!([])),
        (
            "t2",
            "pa",
            json!([points(1), points(2), points(3), points(4)]),
        ),
        (
            "t2",
            "pa",
            json!([points(1), points(1), points(3), points(4)]),
        ),
        (
            "t2",
            "pa",
            json!([{"input": [[0, 0]]}, points(2), points(3), points(4)]),
        ),
    ] {
        let mut a = qualify_args(envelope.clone());
        a["ticket"] = json!(ticket);
        a["baseline"] = json!(baseline);
        a["cases"] = cases;
        t.call(
            "economy_exchange.handle(c, 'learning.qualify', ARG)",
            a,
            handle("learning.qualify"),
        );
    }
    // A withdrawn publisher is no longer trusted.
    t.call(
        "economy_exchange.handle(c, 'learning.pin', ARG)",
        json!({"public": public, "enabled": false, "expected": 2}),
        handle("learning.pin"),
    );
    t.call(
        "economy_exchange.handle(c, 'learning.qualify', ARG)",
        qualify_args(envelope.clone()),
        handle("learning.qualify"),
    );
    // Fence lost callers.
    for q in ["q1", "q2", "q3", "q4", "q5", "q6"] {
        t.step(
            &format!("economy_exchange.reconcile(c, c.need('qualification', {q:?}))"),
            |c| {
                let r = c.need("qualification", q)?;
                economy_exchange::reconcile(c, &r)
            },
        );
    }
}

// ---- economy_replay

fn replay_steps() {
    let seed = r#"
rev = "a" * 40
c.put("ticket", "t1", dict(project="demo", candidate="k1"))
c.put("ticket", "t2", dict(project="other"))
c.put("release", "r1", dict(project="demo", manifest=dict(pins={"app": rev})))
c.put("release", "r2", dict(project="other", manifest=dict(pins={"app": rev})))
c.put("candidate", "k1", dict(pins={"app": "c" * 40}, bases={"app": "b" * 40}))
c.put("project", "demo", dict(mirrors={"app": "/nonexistent-mw/app"}))
c.put("diagnostic", "d1", dict(ticket="t1", project="demo", revision=rev, size=17, queries=17, count=3))
c.put("diagnostic", "d2", dict(ticket="t9", project="demo", revision=rev, size=17, queries=17, count=3))
spec = dict(diagnostic=dict(id="d1", ticket="t1", size=17), refs=dict(candidate="c" * 40), image="x", probe="p", peer="q", source={})
c.put("comparison", "b1", dict(spec=spec, state="verified_locally", exposure="pending", evidence=[]))
c.put("comparison", "b2", dict(spec=dict(spec, diagnostic=dict(id="d1", ticket="t1", size=200)), state="verified_locally", exposure="pending", evidence=[]))
c.put("comparison", "b3", dict(spec=spec, state="unresolved", exposure="pending", evidence=[]))
c.put("replay_status", "b1", dict(exposure="confirmed", followup="f"))
c.put("replay_outcome", "o1", dict(bundle="b1", state="pending"))
c.put("replay_outcome", "o2", dict(bundle="b3", state="pending"))
import replay_bundle
c.put("comparison", "b4", dict(spec=spec, state="verified_locally", exposure="pending", evidence=[], environment=replay_bundle.environment(c)))
"#;
    let mut t = Twins::new("replay", seed);
    let handle =
        |op: &'static str| move |c: &mut Store, a: &Value| economy_replay::handle(c, op, a);
    let rev = h('a', 40);
    let capture = |extra: Value| {
        let base = json!({"ticket": "t1", "release": "r1", "revision": h('a', 40), "count": 3,
            "size": 17, "queries": 17});
        mw_engine::py::merge(&base, extra)
    };
    for a in [
        capture(json!({"ticket": "nope"})),
        capture(json!({"size": 0})),
        capture(json!({"size": 1_000_000_001})),
        capture(json!({"queries": 2.0})),
        capture(json!({"count": true})),
        json!({"ticket": "t1", "size": 1}),
        capture(json!({"release": "bad release"})),
        capture(json!({"release": h('r', 81)})),
        capture(json!({"release": "r\u{e9}"})),
        capture(json!({"release": 5})),
        capture(json!({"revision": "A".repeat(40)})),
        capture(json!({"revision": 7})),
        capture(json!({"release": "missing"})),
        capture(json!({"release": "r2"})),
        capture(json!({"revision": h('b', 40)})),
        capture(json!({})),
        capture(json!({})),
        capture(json!({"ticket": "t1", "revision": rev, "count": 1_000_000_000})),
    ] {
        t.call(
            "economy_replay.handle(c, 'diagnostic.capture', ARG)",
            a,
            handle("diagnostic.capture"),
        );
    }
    for a in [
        json!({"bundle": "b1"}),
        json!({"bundle": "b3"}),
        json!({"bundle": "nope"}),
        json!({}),
    ] {
        t.call(
            "economy_replay.handle(c, 'diagnostic.followup', ARG)",
            a,
            handle("diagnostic.followup"),
        );
    }
    for a in [
        json!({"bundle": "b1", "extra": 1}),
        json!({"bundle": "nope"}),
        json!({"diagnostic": "nope", "base": "x", "candidate": "y"}),
        json!({"diagnostic": "d1", "base": h('b', 40), "candidate": h('d', 40)}),
        json!({"diagnostic": "d1", "base": h('e', 40), "candidate": h('c', 40)}),
        json!({"diagnostic": "d1", "base": h('b', 40), "candidate": h('c', 40), "repo": "other"}),
        json!({"diagnostic": "d1", "base": h('b', 40)}),
    ] {
        t.call(
            "economy_replay.handle(c, 'reproduce', ARG)",
            a,
            handle("reproduce"),
        );
    }
    for (op, a) in [
        ("diagnostic.export", json!({"bundle": "b1"})),
        (
            "diagnostic.export",
            json!({"bundle": "nope", "output": "/x"}),
        ),
        ("diagnostic.export", json!({"bundle": "b1", "output": "/x"})),
        ("diagnostic.replay", json!({})),
        (
            "diagnostic.replay",
            json!({"file": "relative", "sha256": "x"}),
        ),
        ("reproduce", json!({"bundle": "b1"})),
        ("reproduce", json!({"bundle": "b4"})),
    ] {
        t.call(
            &format!("economy_replay.handle(c, {op:?}, ARG)"),
            a,
            move |c, a| economy_replay::handle(c, op, a),
        );
    }
    for cand in [
        json!({"ticket": "t5", "pins": {}}),
        json!({"ticket": "t9", "pins": {"app": h('c', 40)}}),
        json!({"ticket": "t1", "pins": {"app": h('f', 40)}}),
        json!({"ticket": "t1", "pins": []}),
    ] {
        t.call("economy_replay.gate(c, ARG)", cand, |c, a| {
            economy_replay::gate(c, a)
        });
    }
    // observe: production telemetry for each linked comparison.
    let spec_digest = |bundle: &str| -> String {
        let Open::Ready(c) = Store::open(&t.rs, &root(), "peek", true) else {
            panic!("open");
        };
        let comp = c.need("comparison", bundle).unwrap();
        c.rollback();
        mw_core::digest(&comp["spec"]).unwrap()
    };
    let (d1, d2) = (spec_digest("b1"), spec_digest("b2"));
    let release = |links: Value| {
        json!({"id": "rel1", "exposure": 5, "created": CLOCK - 1000,
            "manifest": {"pins": {"app": h('c', 40)}, "reproductions": links}})
    };
    let sample = |extra: Value| {
        let base = json!({"release": "rel1", "cohort": 5, "at": CLOCK - 10, "eligible": 120,
            "queries": 120, "completed": 100, "declines": 20, "reservation_errors": 0,
            "baseline_p95": 500, "minimum_size": 20});
        mw_engine::py::merge(&base, extra)
    };
    let link = json!([{"bundle": "b1", "spec": d1}]);
    let both = json!([{"bundle": "b1", "spec": d1}, {"bundle": "b2", "spec": d2}]);
    let cases = vec![
        (release(json!([])), json!({"event": "e0"})),
        (release(link.clone()), json!({"event": "e1"})),
        (
            release(link.clone()),
            json!({"event": "e2", "healthy": false}),
        ),
        (
            release(link.clone()),
            json!({"event": "e3", "healthy": 0, "duplicates": 1}),
        ),
        (
            release(link.clone()),
            json!({"event": "e4", "healthy": true, "p95": 300, "samples": 200, "checkout": sample(json!({}))}),
        ),
        (
            release(link.clone()),
            json!({"event": "e5", "healthy": true, "p95": 450, "samples": 200, "checkout": sample(json!({}))}),
        ),
        (
            release(link.clone()),
            json!({"event": "e6", "healthy": true, "samples": 200, "checkout": sample(json!({}))}),
        ),
        (
            release(link.clone()),
            json!({"event": "e7", "healthy": true, "p95": 1, "samples": 200, "checkout": sample(json!({"reservation_errors": 1, "completed": 99}))}),
        ),
        (
            release(link.clone()),
            json!({"event": "e8", "healthy": true, "p95": 1, "samples": 200, "checkout": sample(json!({"queries": 119}))}),
        ),
        (
            release(link.clone()),
            json!({"event": "e9", "healthy": true, "p95": 1, "samples": 200, "checkout": sample(json!({"eligible": 99, "queries": 99, "completed": 79}))}),
        ),
        (
            release(link.clone()),
            json!({"event": "e10", "healthy": true, "p95": 1, "samples": 200, "checkout": sample(json!({"minimum_size": 10}))}),
        ),
        (
            release(link.clone()),
            json!({"event": "e11", "healthy": true, "p95": "x", "samples": 200, "checkout": sample(json!({}))}),
        ),
        (
            release(both.clone()),
            json!({"event": "e12", "healthy": true, "p95": 300, "samples": 200, "checkout": sample(json!({}))}),
        ),
        (
            release(link.clone()),
            json!({"event": "e13", "samples": 200, "checkout": sample(json!({"extra": 1}))}),
        ),
        (
            release(link.clone()),
            json!({"event": "e14", "samples": 200, "checkout": sample(json!({"cohort": 6}))}),
        ),
        (
            release(link.clone()),
            json!({"event": "e15", "samples": 200, "checkout": sample(json!({"eligible": 1.5}))}),
        ),
        (
            release(link.clone()),
            json!({"event": "e16", "samples": 200, "checkout": sample(json!({"at": CLOCK + 1}))}),
        ),
        (
            release(link.clone()),
            json!({"event": "e17", "samples": 100, "checkout": sample(json!({}))}),
        ),
        (
            release(link.clone()),
            json!({"event": "e18", "samples": 200, "checkout": sample(json!({"completed": 101}))}),
        ),
        (
            release(link.clone()),
            json!({"event": "e19", "samples": 200, "checkout": sample(json!({"baseline_p95": 0}))}),
        ),
        (
            release(link.clone()),
            json!({"event": "e20", "samples": 200, "checkout": sample(json!({"release": "other"}))}),
        ),
        (
            release(link.clone()),
            json!({"event": "e21", "samples": 200, "checkout": "x"}),
        ),
        (
            release(link.clone()),
            json!({"event": "e22", "samples": 200, "checkout": sample(json!({"eligible": true}))}),
        ),
        (
            release(json!([{"bundle": "b1", "spec": "stale"}])),
            json!({"event": "e23"}),
        ),
        (
            release(json!([{"bundle": "b3", "spec": d1}])),
            json!({"event": "e24"}),
        ),
        (
            release(json!([{"bundle": "nope", "spec": d1}])),
            json!({"event": "e25"}),
        ),
        (release(link.clone()), json!({"healthy": true})),
    ];
    for (rel, event) in cases {
        t.call(
            "economy_replay.observe(c, *ARG)",
            json!([rel, event]),
            |c, a| economy_replay::observe(c, &a[0], &a[1]),
        );
    }
    for values in [
        json!([3.5, 1, 2, 10.25, 7]),
        json!([1, 2]),
        json!([5]),
        json!([]),
        json!([1, "a"]),
        json!([
            0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0, 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7,
            1.8, 1.9, 2.0, 2.1
        ]),
    ] {
        t.call("economy_replay.stats(ARG)", values, |_, a| {
            economy_replay::stats(a.as_array().unwrap())
        });
    }
    assess_steps(&mut t);
}

/// Probe output the Python generator below would produce for a recipe, then variants.
fn assess_steps(t: &mut Twins) {
    let generator = r#"
import random, json
def make(recipe, broken=None):
    cases = []
    for size in recipe["sizes"]:
        for d in recipe["latencies"]:
            for w, n in ((False, 1), (True, 1), (False, 2), (True, 2)):
                for r in range(recipe["runs"]):
                    items = random.Random(recipe["seed"] + r).sample(range(256), size)
                    total = sum(100 + i for i in items)
                    fault = "timeout" if r % 2 == 0 else "ok"
                    buyers = [str(j) for j in range(n)]
                    attempts = [[k, fault] for k in buyers for _ in range(2 if fault == "timeout" else 1)] + [["decline", "decline"]]
                    samples = [dict(key=b, actual=total, stock_rows=size, queries=(1 if w else size),
                                    sql_ms=0.5 * size + r, elapsed_ms=10.0 + size * (1 + d) + r * 0.25 + j * 0.125)
                               for j, b in enumerate(buyers)]
                    cases.append(dict(size=size, delay=d, warm=w, threads=n, run=r, items=items,
                        decline=dict(actual="declined"), repeat=dict(actual=total), fault=fault, samples=samples,
                        inventory_ok=True, reservations=len(items) * n,
                        orders=[[k, total, repr(sorted(items))] for k in buyers],
                        effects=[[k, total] for k in buyers], callbacks=[[k, 2, "paid"] for k in buyers],
                        paid=n, tries=len(attempts), attempts=attempts))
    last = dict(samples=[dict(key="1", actual=101), dict(key="2", actual="sold out")], inventory_ok=True,
                reservations=1, orders=[["1", 101, "[1]"]], effects=[["1", 101]], callbacks=[["1", 2, "paid"]],
                paid=1, tries=2, attempts=[["1", "timeout"], ["1", "timeout"]])
    return dict(cases=cases, last_item=last, overlap=["101", "sold out"], charged=1, interfaces=["lo"],
                python="3.14", sqlite="3.50", arch="arm64")
out = []
for recipe in (dict(sizes=[1, 10, 30], latencies=[0, 0.5], runs=3, seed=71),
               dict(sizes=[2, 6, 25], latencies=[0, 1], runs=4, seed=-3)):
    out.append([make(recipe), recipe])
print(json.dumps(out))
"#;
    let made: Value = serde_json::from_str(&python(&t.py, generator)).unwrap();
    let mut cases: Vec<(Value, Value)> = Vec::new();
    for pair in made.as_array().unwrap() {
        cases.push((pair[0].clone(), pair[1].clone()));
    }
    let (data, recipe) = cases[0].clone();
    let edit = |f: &dyn Fn(&mut Value)| {
        let mut d = data.clone();
        f(&mut d);
        d
    };
    let variants = vec![
        edit(&|d| d["interfaces"] = json!(["lo", "eth0"])),
        edit(&|d| d["cases"][0]["samples"][0]["actual"] = json!(1)),
        edit(&|d| d["cases"][1]["items"][0] = json!(255)),
        edit(&|d| d["cases"][2]["run"] = json!(9)),
        edit(&|d| d["cases"][3]["fault"] = json!("other")),
        edit(&|d| {
            d["cases"].as_array_mut().unwrap().pop();
        }),
        edit(&|d| d["cases"][0]["size"] = json!(1.0)),
        edit(&|d| d["cases"][0]["delay"] = json!([0])),
        edit(&|d| d["cases"][0]["samples"][0]["sql_ms"] = json!("slow")),
        edit(&|d| d["last_item"]["samples"][1]["actual"] = json!(101)),
        edit(&|d| d["charged"] = json!(2)),
        edit(&|d| {
            d.as_object_mut().unwrap().remove("arch");
        }),
        edit(&|d| d["cases"][4]["warm"] = json!(1)),
        edit(&|d| d["cases"][4]["threads"] = json!(2.0)),
        edit(&|d| d["cases"][0]["samples"][0]["queries"] = json!(true)),
        edit(&|d| d["cases"] = json!({})),
    ];
    for (d, r) in cases
        .into_iter()
        .chain(variants.into_iter().map(|d| (d, recipe.clone())))
    {
        t.call("economy_replay.assess(c, *ARG)", json!([d, r]), |c, a| {
            economy_replay::assess(c, &a[0], &a[1])
        });
    }
    let bad_recipes = vec![
        json!({"sizes": [1, 10, 30], "latencies": [0, 0.5], "runs": 3.0, "seed": 71}),
        json!({"sizes": [1, 10, 30], "latencies": [0, 0.5], "runs": 3, "seed": "x"}),
        json!({"sizes": [], "latencies": [0, 0.5], "runs": 3, "seed": 71}),
        json!({"sizes": [1, 10, 30], "latencies": [0, 0.5], "runs": 3, "seed": 71.0}),
    ];
    for r in bad_recipes {
        t.call(
            "economy_replay.assess(c, *ARG)",
            json!([data, r]),
            |c, a| economy_replay::assess(c, &a[0], &a[1]),
        );
    }
}

#[test]
#[allow(unsafe_code)]
fn port_o_helpers_match_python() {
    // SAFETY: the only test in this binary; nothing else reads the environment concurrently.
    unsafe {
        std::env::set_var("MW_SHADOW_CLOCK", CLOCK.to_string());
        std::env::set_var("MW_SHADOW_SEED", SEED);
    }
    guidance_steps();
    intent_steps();
    exchange_steps();
    replay_steps();
}
