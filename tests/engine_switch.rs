//! The binary serves engine requests in-process with Rust, falling back to Python (src/engine.rs).
//! These tests drive the built `millwright` on twin homes, one with `MW_ENGINE=python` and one
//! with the default, and compare what callers see: stdout, and every stored row.
//!
//! The requests come from the shadow fixtures (engine-rs/shadow), which prove the engine itself
//! byte for byte under a fixed clock. Here the clock is real, so a write may stamp a different
//! second or random ID on each twin: a pair that differs only there is counted separately, and the
//! test requires most pairs to be byte-identical. Needs `python3`, as the binary's fallback does.
//!
//! Every expectation follows this build's landing stage (`mw_engine::stage`, engine-rs/LANDING.md):
//! an operation its stage does not serve goes to Python and is recorded as such, and in the first
//! stage every request goes straight to Python with nothing recorded. Checks runs these tests for
//! every stage (engine-rs/tools/stages.py).
use serde_json::{Value, json};
use std::fs;
use std::io::Write;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};

const BIN: &str = env!("CARGO_BIN_EXE_millwright");
/// The fallback record beside a home: `NAME.engine-fallbacks.jsonl` in its parent folder.
fn record_of(home: &Path) -> PathBuf {
    let name = home.file_name().unwrap().to_str().unwrap();
    home.with_file_name(format!("{name}.engine-fallbacks.jsonl"))
}

fn root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
}

/// What the binary records for one owner request of `op` that Rust declines at the start, in this
/// build's stage: `None` when Rust serves it, and also in the first stage, which hands every request
/// to Python before the engine and records nothing.
fn declined(op: &str) -> Option<&'static str> {
    if !mw_engine::stage::entry("controller") || mw_engine::ops::served(op) {
        None
    } else if mw_engine::ops::owned_closure(op) {
        Some("staged")
    } else {
        Some("unported")
    }
}

/// Whether this build's stage serves `op` in Rust at all.
fn served(op: &str) -> bool {
    mw_engine::stage::entry("controller") && mw_engine::ops::served(op)
}

/// The record lines expected for `ops` in turn, when each would otherwise be served and record
/// `otherwise` (`None`: nothing), in this build's stage.
fn expected(ops: &[(&str, Option<&str>)]) -> Vec<(Value, Value)> {
    ops.iter()
        .filter_map(|(op, otherwise)| {
            let why = if served(op) { *otherwise } else { declined(op) };
            why.map(|w| (json!(op), json!(w)))
        })
        .collect()
}

fn reasons(home: &Path) -> Vec<(Value, Value)> {
    fallbacks(home)
        .iter()
        .map(|l| (l["op"].clone(), l["reason"].clone()))
        .collect()
}

/// A private scratch folder, removed afterwards.
struct Scratch(PathBuf);

impl Scratch {
    fn new(name: &str) -> Scratch {
        static N: AtomicU64 = AtomicU64::new(0);
        let dir = std::env::temp_dir().join(format!(
            "mw-switch-{name}-{}-{}",
            std::process::id(),
            N.fetch_add(1, Ordering::SeqCst)
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        fs::set_permissions(&dir, fs::Permissions::from_mode(0o700)).unwrap();
        Scratch(dir)
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// `millwright rpc` with one request on stdin; stdout as the caller reads it.
fn rpc(home: &Path, q: &Value, python: bool) -> Vec<u8> {
    let mut cmd = Command::new(BIN);
    cmd.arg("rpc")
        .env("MW_HOME", home)
        .env_remove("MW_ENGINE")
        .current_dir(home.parent().unwrap())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    if python {
        cmd.env("MW_ENGINE", "python");
    }
    let mut child = cmd.spawn().expect("millwright");
    child
        .stdin
        .take()
        .unwrap()
        .write_all(q.to_string().as_bytes())
        .unwrap();
    child.wait_with_output().unwrap().stdout
}

/// Python run with the shadow tools' fixed clock and IDs, to seed state no request can create.
fn seed_python(home: &Path, args: &[&str]) {
    let status = Command::new("python3")
        .args(["-I", "-B"])
        .arg(root().join("engine-rs/shadow/python_entry.py"))
        .arg(root().join("engine"))
        .args(args)
        .env("MW_HOME", home)
        .env("MW_SHADOW_CLOCK", "1767000000")
        .env("MW_SHADOW_SEED", "seed")
        .stdout(Stdio::null())
        .status()
        .unwrap();
    assert!(status.success(), "seed {args:?}");
}

/// A fresh factory: setup, one write for the writer fence, then the fixture's seed if any.
fn base(dir: &Path, seed: Option<&Path>) -> PathBuf {
    let home = dir.join("base");
    fs::create_dir(&home).unwrap();
    fs::set_permissions(&home, fs::Permissions::from_mode(0o700)).unwrap();
    for q in [
        json!({"op": "setup", "schema": 1, "args": {}}),
        json!({"op": "health", "schema": 1, "args": {}, "request": "fresh-home"}),
    ] {
        let out: Value = serde_json::from_slice(&rpc(&home, &q, true)).unwrap();
        assert_eq!(out["ok"], true, "{out}");
    }
    if let Some(seed) = seed {
        let r = root();
        seed_python(
            &home,
            &["--script", seed.to_str().unwrap(), r.to_str().unwrap()],
        );
    }
    home
}

fn twin(base: &Path, name: &str) -> PathBuf {
    let to = base.parent().unwrap().join(name);
    let ok = Command::new("cp")
        .arg("-Rp")
        .arg(base)
        .arg(&to)
        .status()
        .unwrap()
        .success();
    assert!(ok);
    to
}

/// Every stored row, in a stable order, as text.
fn state(home: &Path) -> String {
    let db = rusqlite::Connection::open_with_flags(
        home.join("state.db"),
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    )
    .unwrap();
    let mut out = String::new();
    for query in [
        "select kind, id, data from records order by kind, id",
        "select seq, kind, id, actor, at, data, prev, hash from events order by seq",
        "select id, fingerprint, response from requests order by id",
    ] {
        let mut stmt = db.prepare(query).unwrap();
        let n = stmt.column_count();
        let mut rows = stmt.query([]).unwrap();
        while let Some(row) = rows.next().unwrap() {
            for i in 0..n {
                let v: rusqlite::types::Value = row.get(i).unwrap();
                out.push_str(&format!("{v:?}\t"));
            }
            out.push('\n');
        }
    }
    out
}

/// Text with what a real clock and random IDs change masked: 32-hex IDs, 64-hex digests
/// (event hashes chain over timestamps), epoch seconds of this era and CPU seconds measured.
fn masked(text: &str) -> String {
    clock_masked(&cpu_masked(text))
}

/// `"cpu_seconds":N` masked: process CPU time is measured, never reproducible.
fn cpu_masked(text: &str) -> String {
    number_masked(text, "cpu_seconds", "<cpu>")
}

/// Every number after `"key":` replaced with `label`, also inside stored JSON text where the quotes
/// are escaped.
fn number_masked(text: &str, key: &str, label: &str) -> String {
    let mut text = text.to_string();
    let mut from = 0;
    while let Some(at) = text[from..].find(key) {
        let mut start = from + at + key.len();
        start += text[start..]
            .find(|c: char| !matches!(c, '\\' | '"' | ':'))
            .unwrap_or(0);
        let end = start
            + text[start..]
                .find(|c: char| !(c.is_ascii_digit() || c == '.' || c == 'e' || c == '-'))
                .unwrap_or(text.len() - start);
        if end > start {
            text.replace_range(start..end, label);
        }
        from = start;
    }
    text
}

fn clock_masked(text: &str) -> String {
    let b = text.as_bytes();
    let mut out = String::with_capacity(text.len());
    let mut i = 0;
    while i < b.len() {
        let run = b[i..].iter().take_while(|c| c.is_ascii_hexdigit()).count();
        let bounded = i == 0 || !b[i - 1].is_ascii_alphanumeric();
        let ends = b.get(i + run).is_none_or(|c| !c.is_ascii_alphanumeric());
        if bounded && ends && (run == 32 || run == 64) {
            out.push_str("<id>");
            i += run;
            continue;
        }
        let digits = b[i..].iter().take_while(|c| c.is_ascii_digit()).count();
        if bounded && digits == 10 && (b[i] == b'1' || b[i] == b'2') {
            out.push_str("<time>");
            i += digits;
            // A fraction of the same timestamp.
            if b.get(i) == Some(&b'.') {
                i += 1 + b[i + 1..].iter().take_while(|c| c.is_ascii_digit()).count();
            }
            continue;
        }
        let step = text[i..].chars().next().unwrap().len_utf8();
        out.push_str(&text[i..i + step]);
        i += step;
    }
    out
}

/// Response fields that carry a clock reading or a measured duration. A response may differ from
/// Python's only in these and in random IDs, so a slow or loaded machine cannot fail the comparison
/// and no other difference hides behind them.
const CLOCK: &[&str] = &["cpu_seconds", "detail_since", "since", "until", "updated"];

/// Where `p` and `r` differ in something other than a `CLOCK` number or a random ID: the path
/// of the first such place.
fn unexplained(p: &Value, r: &Value, key: &str, path: &str) -> Option<String> {
    let id = |s: &str| (s.len() == 32 || s.len() == 64) && s.bytes().all(|c| c.is_ascii_hexdigit());
    match (p, r) {
        _ if p == r => None,
        (Value::Number(_), Value::Number(_)) if CLOCK.contains(&key) => None,
        (Value::String(a), Value::String(b)) if id(a) && id(b) => None,
        (Value::Object(a), Value::Object(b)) if a.len() == b.len() => {
            a.iter().find_map(|(k, v)| {
                let at = format!("{path}.{k}");
                match b.get(k) {
                    Some(w) => unexplained(v, w, k, &at),
                    None => Some(at),
                }
            })
        }
        (Value::Array(a), Value::Array(b)) if a.len() == b.len() => a
            .iter()
            .zip(b)
            .enumerate()
            .find_map(|(i, (v, w))| unexplained(v, w, key, &format!("{path}[{i}]"))),
        _ => Some(format!("{path} (key {key:?})")),
    }
}

/// Every path under `home` with its permission bits (the fallback record lives beside the home,
/// never in it). Python's controller runs under umask 077; in-process requests get the same.
fn modes(home: &Path) -> Vec<(String, u32)> {
    fn walk(base: &Path, dir: &Path, out: &mut Vec<(String, u32)>) {
        for entry in fs::read_dir(dir).unwrap() {
            let path = entry.unwrap().path();
            let meta = fs::symlink_metadata(&path).unwrap();
            let rel = path
                .strip_prefix(base)
                .unwrap()
                .to_string_lossy()
                .into_owned();
            if rel == "mw.sock" || rel == "controller.lock" {
                continue;
            }
            out.push((rel, meta.permissions().mode() & 0o7777));
            if meta.is_dir() {
                walk(base, &path, out);
            }
        }
    }
    let mut out = Vec::new();
    walk(home, home, &mut out);
    out.sort();
    out
}

/// Same paths and permission bits on both twins, and whatever the requests created (absent from
/// `base`) readable by the owner only. Git object names (which hash commit times) are masked.
fn same_modes(base: &Path, python: &Path, rust: &Path) -> usize {
    let object = |c: &str| matches!(c.len(), 2 | 38) && c.bytes().all(|b| b.is_ascii_hexdigit());
    let shape = |v: Vec<(String, u32)>| -> Vec<(String, u32)> {
        let mut v: Vec<(String, u32)> = v
            .into_iter()
            .map(|(n, m)| {
                let parts: Vec<&str> = n
                    .split('/')
                    .map(|c| if object(c) { "<obj>" } else { c })
                    .collect();
                (masked(&parts.join("/")), m)
            })
            .collect();
        // As a set: two objects may or may not share a fan-out folder.
        v.sort();
        v.dedup();
        v
    };
    let before = modes(base);
    let (p, r) = (shape(modes(python)), shape(modes(rust)));
    assert_eq!(p, r, "same files and modes");
    let mut created = 0;
    for (name, mode) in modes(rust) {
        if !before.iter().any(|(n, _)| *n == name) {
            assert_eq!(mode & 0o077, 0, "{name}: private");
            created += 1;
        }
    }
    created
}

fn fallbacks(home: &Path) -> Vec<Value> {
    fs::read_to_string(record_of(home))
        .unwrap_or_default()
        .lines()
        .map(|l| serde_json::from_str(l).unwrap())
        .collect()
}

#[derive(Default, Debug)]
struct Tally {
    /// Byte-identical stdout.
    exact: usize,
    /// Identical but for the CPU seconds a metrics scan measured.
    cpu: usize,
    /// Identical but for the fields named in `CLOCK` and random IDs.
    masked: usize,
    /// Files and folders the requests created in the home, with the same private modes.
    created: usize,
    /// Requests Rust served, or would have, but handed to Python, with a record.
    fell_back: usize,
    /// Requests this stage does not serve, each recorded with the reason it gives (`declined`).
    staged: usize,
}

/// Run one fixture's requests on twin homes and compare stdout after each, and the stored rows at
/// the end. Requests that quote earlier responses or scratch paths (`<<...>>`) are left out.
fn compare(fixture: &str, seed: Option<&str>) -> Tally {
    let dir = Scratch::new("cmp");
    let base = base(&dir.0, seed.map(|s| root().join(s)).as_deref());
    let python = twin(&base, "python");
    let rust = twin(&base, "rust");
    let text = fs::read_to_string(root().join(fixture)).unwrap();
    let mut tally = Tally::default();
    for (n, line) in text.lines().enumerate() {
        if line.trim().is_empty() || line.contains("<<") {
            continue;
        }
        // Without a request ID each side draws a random one: the comparison masks it.
        let q: Value = serde_json::from_str(line).unwrap();
        let op = q["op"].as_str().unwrap_or_default();
        let before = fallbacks(&rust).len();
        let p = rpc(&python, &q, true);
        let r = rpc(&rust, &q, false);
        let added: Vec<Value> = fallbacks(&rust)[before..]
            .iter()
            .map(|l| l["reason"].clone())
            .collect();
        // Only the owner's requests are recorded (src/engine.rs): a worker or token holder's never.
        let caller = q.get("token").is_some_and(|t| !t.is_null())
            || q.get("restricted")
                .is_some_and(|r| !matches!(r, Value::Null | Value::Bool(false)));
        match declined(op).filter(|_| !caller) {
            Some(why) => {
                assert_eq!(added, [json!(why)], "{fixture}:{n}: {op} in this stage");
                tally.staged += 1;
            }
            None if !added.is_empty() => tally.fell_back += 1,
            None => {}
        }
        let (p, mut r) = (String::from_utf8(p).unwrap(), String::from_utf8(r).unwrap());
        assert!(!p.is_empty(), "{fixture}:{n}: Python printed nothing");
        if q.get("request").is_none() {
            // Each side drew its own request ID: give Rust's answer Python's before comparing.
            let id = |t: &str| {
                serde_json::from_str::<Value>(t).ok()?["request"]
                    .as_str()
                    .map(String::from)
            };
            if let (Some(pid), Some(rid)) = (id(&p), id(&r)) {
                r = r.replace(&rid, &pid);
            }
        }
        if p == r {
            tally.exact += 1;
        } else if cpu_masked(&p) == cpu_masked(&r) {
            tally.cpu += 1;
        } else {
            let (pv, rv): (Value, Value) = (
                serde_json::from_str(&p).unwrap_or_else(|_| panic!("{fixture}:{n}: {p}")),
                serde_json::from_str(&r).unwrap_or_else(|_| panic!("{fixture}:{n}: {r}")),
            );
            if let Some(at) = unexplained(&pv, &rv, "", "") {
                panic!("{fixture}:{n}: responses differ at {at}\npython {p}\nrust   {r}");
            }
            tally.masked += 1;
        }
    }
    // Receipts keyed by random request IDs sort differently once masked: compare as sets of rows.
    let rows = |home: &Path| {
        let mut v: Vec<String> = masked(&state(home)).lines().map(String::from).collect();
        v.sort();
        v
    };
    let (ps, rs) = (rows(&python), rows(&rust));
    for (row, (a, b)) in ps.iter().zip(&rs).enumerate() {
        assert_eq!(a, b, "{fixture}: stored row {row} differs");
    }
    assert_eq!(ps.len(), rs.len(), "{fixture}: row counts");
    tally.created = same_modes(&base, &python, &rust);
    assert!(
        fallbacks(&python).is_empty(),
        "MW_ENGINE=python records nothing"
    );
    if !mw_engine::stage::entry("controller") {
        assert!(
            !record_of(&rust).exists(),
            "the first stage records nothing"
        );
    }
    eprintln!("{fixture}: {tally:?}");
    tally
}

#[test]
fn served_in_process_like_python() {
    let mut total = Tally::default();
    for (fixture, seed) in [
        ("engine-rs/shadow/core/basics.jsonl", None),
        (
            "engine-rs/shadow/capabilities/inventory.jsonl",
            Some("engine-rs/shadow/capabilities/seed.py"),
        ),
        (
            "engine-rs/shadow/guardrails/report.jsonl",
            Some("engine-rs/shadow/guardrails/seed.py"),
        ),
        (
            "engine-rs/shadow/metrics/queries.jsonl",
            Some("engine-rs/shadow/metrics/seed.py"),
        ),
        (
            "engine-rs/shadow/access/grants.jsonl",
            Some("engine-rs/shadow/access/seed.py"),
        ),
    ] {
        let t = compare(fixture, seed);
        total.exact += t.exact;
        total.cpu += t.cpu;
        total.masked += t.masked;
        total.created += t.created;
        total.fell_back += t.fell_back;
        total.staged += t.staged;
    }
    eprintln!("total: {total:?}");
    let compared = total.exact + total.cpu + total.masked;
    assert!(compared >= 150, "{total:?}");
    // Rust served the bulk of what this stage serves.
    assert!(total.fell_back * 10 <= compared - total.staged, "{total:?}");
}

#[test]
fn core_requests_never_fall_back() {
    let t = compare("engine-rs/shadow/core/basics.jsonl", None);
    assert_eq!(t.fell_back, 0, "{t:?}");
    assert_eq!(t.exact, 15, "reads match byte for byte: {t:?}");
}

/// A stored integer beyond 64 bits: Rust cannot hold it exactly, declines before any effect, and
/// Python answers. The binary records the fallback (operation and reason only).
#[test]
fn inexact_state_falls_back_to_python_and_is_recorded() {
    let dir = Scratch::new("inexact");
    let base = base(&dir.0, None);
    let r = root();
    seed_python(
        &base,
        &[
            "-c",
            "import os, sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); \
             from core import Context; \
             c = Context(Path(os.environ['MW_HOME']).resolve(), 'seed'); \
             c.put('ticket', 'big', dict(title='secret-title', size=2**70)); c.unlock(); c.close()",
            r.join("engine").to_str().unwrap(),
        ],
    );
    let python = twin(&base, "python");
    let rust = twin(&base, "rust");
    let q = json!({"op": "record", "schema": 1, "args": {"kind": "ticket", "id": "big"}, "request": "big-1"});
    let p = rpc(&python, &q, true);
    let out = rpc(&rust, &q, false);
    assert_eq!(p, out, "Python served the fallback");
    let v: Value = serde_json::from_slice(&out).unwrap();
    assert_eq!(v["ok"], true, "{v}");
    assert_eq!(reasons(&rust), expected(&[("record", Some("inexact"))]));
    let text = fs::read_to_string(record_of(&rust)).unwrap_or_default();
    assert!(
        !text.contains("secret-title") && !text.contains("big"),
        "{text}"
    );
    if record_of(&rust).exists() {
        let mode = fs::metadata(record_of(&rust)).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600);
    }
    assert_eq!(state(&python), state(&rust));
    same_modes(&base, &python, &rust);
}

/// A reader 5 home has delivery lanes (engine/lanes.py), which Rust does not serve yet: every
/// request falls back before any effect, is recorded as such, and Python's answer stands.
#[test]
fn reader_5_homes_are_served_by_python() {
    let dir = Scratch::new("reader5");
    let base = base(&dir.0, None);
    let r = root();
    seed_python(
        &base,
        &[
            "-c",
            "import os, sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); \
             from core import Context; \
             c = Context(Path(os.environ['MW_HOME']).resolve(), 'seed'); \
             c.db.execute('pragma user_version=5'); c.unlock(); c.close()",
            r.join("engine").to_str().unwrap(),
        ],
    );
    let python = twin(&base, "python");
    let rust = twin(&base, "rust");
    for q in [
        json!({"op": "status", "schema": 1, "args": {}, "request": "r5-1"}),
        json!({"op": "list", "schema": 1, "args": {"kind": "project"}, "request": "r5-2"}),
        json!({"op": "record", "schema": 1, "args": {"kind": "system", "id": "instance"}, "request": "r5-3"}),
        json!({"op": "lanes.status", "schema": 1, "args": {"project": "none"}, "request": "r5-4"}),
    ] {
        let (p, out) = (rpc(&python, &q, true), rpc(&rust, &q, false));
        let mask = |b: &[u8]| masked(&String::from_utf8_lossy(b));
        assert_eq!(mask(&p), mask(&out), "{q}");
    }
    let lanes = Some("store_reader_5_delivery_lanes");
    assert_eq!(
        reasons(&rust),
        expected(&[
            ("status", lanes),
            ("list", lanes),
            ("record", lanes),
            ("lanes.status", None)
        ])
    );
    // Python serves both twins on a real clock: a second may pass between their requests.
    assert_eq!(masked(&state(&python)), masked(&state(&rust)));
}

/// What a Rust-served request creates gets Python's modes: the controller's umask 077 applies
/// in-process too, also to the Git commands it runs, when the operator's shell has umask 022.
/// `project.adopt` makes Git mirrors and the intelligence repository in the home.
#[test]
fn created_files_follow_the_controller_umask() {
    let dir = Scratch::new("umask");
    let base = base(&dir.0, None);
    let src = dir.0.join("src");
    fs::create_dir(&src).unwrap();
    fs::write(src.join("a.txt"), "hi\n").unwrap();
    for args in [
        &["init", "-q", "-b", "main"][..],
        &["add", "."],
        &[
            "-c",
            "user.email=a@b",
            "-c",
            "user.name=n",
            "commit",
            "-qm",
            "init",
        ],
    ] {
        assert!(
            Command::new("git")
                .args(args)
                .current_dir(&src)
                .status()
                .unwrap()
                .success()
        );
    }
    let python = twin(&base, "python");
    let rust = twin(&base, "rust");
    for (home, py) in [(&python, true), (&rust, false)] {
        let q = json!({"op": "project.adopt", "schema": 1, "request": "u-1",
                       "args": {"id": "demo", "repos": {"app": src.to_str().unwrap()},
                                "issue_ownership": "factory"}});
        let mut cmd = Command::new("/bin/sh");
        cmd.arg("-c")
            .arg("umask 022; exec \"$0\" rpc")
            .arg(BIN)
            .env("MW_HOME", home)
            .env_remove("MW_ENGINE")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped());
        if py {
            cmd.env("MW_ENGINE", "python");
        }
        let mut child = cmd.spawn().unwrap();
        child
            .stdin
            .take()
            .unwrap()
            .write_all(q.to_string().as_bytes())
            .unwrap();
        let reply: Value =
            serde_json::from_slice(&child.wait_with_output().unwrap().stdout).unwrap();
        assert_eq!(reply["ok"], true, "{reply}");
    }
    // Adoption builds the index in Rust as well, once its stage serves it.
    assert_eq!(reasons(&rust), expected(&[("project.adopt", None)]));
    assert!(
        same_modes(&base, &python, &rust) > 10,
        "the mirror and repository were created"
    );
}

/// `MW_HOME` through a symbolic link: Python's controller resolves it, so stored paths such as a
/// project's mirrors name the real folder. Rust serves the same request with the same paths.
#[test]
fn a_linked_home_stores_resolved_paths() {
    let dir = Scratch::new("linked");
    let base = base(&dir.0, None);
    let src = dir.0.join("src");
    fs::create_dir(&src).unwrap();
    fs::write(src.join("a.txt"), "hi\n").unwrap();
    for args in [
        &["init", "-q", "-b", "main"][..],
        &["add", "."],
        &[
            "-c",
            "user.email=a@b",
            "-c",
            "user.name=n",
            "commit",
            "-qm",
            "init",
        ],
    ] {
        let ok = Command::new("git").args(args).current_dir(&src).status();
        assert!(ok.unwrap().success());
    }
    for (name, py) in [("python", true), ("rust", false)] {
        let home = twin(&base, name);
        let link = dir.0.join(format!("{name}-link"));
        std::os::unix::fs::symlink(&home, &link).unwrap();
        let q = json!({"op": "project.adopt", "schema": 1, "request": "l-1",
                       "args": {"id": "demo", "repos": {"app": src.to_str().unwrap()},
                                "issue_ownership": "factory"}});
        let reply: Value = serde_json::from_slice(&rpc(&link, &q, py)).unwrap();
        assert_eq!(reply["ok"], true, "{reply}");
        let real = fs::canonicalize(&home).unwrap();
        assert_eq!(
            reply["result"]["mirrors"]["app"],
            json!(real.join("repos/demo/app.git").to_str().unwrap()),
            "{name}"
        );
        // The record is kept beside a home that is a real folder: one reached through a link is
        // never recorded (src/engine.rs `try_record`), whatever the stage.
        assert!(fallbacks(&home).is_empty() && !record_of(&link).exists());
    }
}

/// A restricted worker request is Python's: served there with the same answer, and not recorded,
/// because a caller other than the owner must not change the home.
#[test]
fn worker_requests_fall_back_unrecorded() {
    let dir = Scratch::new("worker");
    let base = base(&dir.0, None);
    let python = twin(&base, "python");
    let rust = twin(&base, "rust");
    for q in [
        json!({"op": "status", "schema": 1, "args": {}, "request": "w-1", "restricted": true}),
        json!({"op": "list", "schema": 1, "args": {"kind": "project"}, "token": "not-a-worker"}),
    ] {
        let (p, r) = (rpc(&python, &q, true), rpc(&rust, &q, false));
        let mask = |b: &[u8]| masked(&String::from_utf8_lossy(b));
        assert_eq!(mask(&p), mask(&r), "{q}");
    }
    assert!(!record_of(&rust).exists());
    assert_eq!(state(&python), state(&rust));
}

/// A one-commit Git repository on `main` holding `level`.
fn repo(path: &Path) {
    fs::create_dir(path).unwrap();
    fs::write(path.join("level"), "0\n").unwrap();
    for args in [
        &["init", "-q", "-b", "main"][..],
        &["add", "."],
        &[
            "-c",
            "user.email=a@b",
            "-c",
            "user.name=n",
            "commit",
            "-qm",
            "baseline",
        ],
    ] {
        let ok = Command::new("git")
            .args(args)
            .current_dir(path)
            .status()
            .unwrap()
            .success();
        assert!(ok);
    }
}

/// Adaptive routing between two eligible profiles of one kind: `explain` groups them by the
/// Python tuple `(preference, metered)`. Rust once took that pair for an unhashable list and
/// answered TypeError (test_economy_guardrails test_cost_after_reversion).
#[test]
fn adaptive_routing_explains_like_python() {
    let dir = Scratch::new("adaptive");
    let base = base(&dir.0, None);
    let src = dir.0.join("src");
    repo(&src);
    let expires = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs()
        + 1800;
    let check = json!({"id": "positive", "cwd": "gauge", "argv": ["python3", "-ISc", "print(1)"],
                       "cases": ["positive"]});
    let mut setup = vec![
        json!({"op": "project.adopt", "schema": 1, "args": {"id": "range",
               "repos": {"gauge": src.to_str().unwrap()}, "issue_ownership": "factory",
               "policy": {"checks": [check]}}}),
        json!({"op": "cost.policy", "schema": 1, "args": {"id": "range", "mode": "adaptive",
               "prices": {"scale": {"input": 8, "output": 4, "date": "2026-01-01", "source": "fixture"}}}}),
    ];
    for name in ["short", "steady"] {
        setup.push(json!({"op": "profile.put", "schema": 1, "args": {"id": name,
            "provider": "external", "authorized": true, "model": "scale", "expected_cost": 0.002,
            "image": "python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016",
            "argv": ["python3", "-ISc", "print(1)"], "expires": expires}}));
    }
    setup.push(
        json!({"op": "ticket.submit", "schema": 1, "args": {"project": "range",
        "title": "Level 9", "profiles": ["short", "steady"], "authorized": true,
        "scope": ["gauge/level"], "acceptance": ["positive"]}}),
    );
    let mut ticket = Value::Null;
    for q in &setup {
        let out: Value = serde_json::from_slice(&rpc(&base, q, true)).unwrap();
        assert_eq!(out["ok"], true, "{q} -> {out}");
        ticket = out["result"]["id"].clone();
    }
    let python = twin(&base, "python");
    let rust = twin(&base, "rust");
    let q = json!({"op": "explain", "schema": 1, "args": {"ticket": ticket}, "request": "x-1"});
    let (p, r) = (rpc(&python, &q, true), rpc(&rust, &q, false));
    let reply: Value = serde_json::from_slice(&r).unwrap();
    assert_eq!(reply["ok"], true, "{reply}");
    assert_eq!(reply["result"]["route"]["policy"], "adaptive", "{reply}");
    // One value is masked: `result.route.limits.storage`, the route's storage limit. It is
    // `min(left, free)` with `free = shutil.disk_usage(home).free` (engine/economy.py), read by
    // each twin in turn, so on a busy filesystem the two readings differ. It is the reply's only
    // `storage` number, and the same reply kept for the request ID is the stored state's only
    // one. Everything else is compared byte for byte. It is masked before the clock: with 1.0 to
    // 2.99 GB free, its 10 digits look like a timestamp.
    let free = |text: &str| {
        let masked = number_masked(text, "storage", "<free space>");
        assert_eq!(masked.matches("<free space>").count(), 1, "{text}");
        masked
    };
    let reply_of = |b: &[u8]| {
        let reply: Value = serde_json::from_slice(b).unwrap();
        assert!(
            reply["result"]["route"]["limits"]["storage"].is_u64(),
            "{reply}"
        );
        masked(&free(&String::from_utf8_lossy(b)))
    };
    assert_eq!(reply_of(&p), reply_of(&r));
    assert_eq!(reasons(&rust), expected(&[("explain", None)]));
    assert_eq!(masked(&free(&state(&python))), masked(&free(&state(&rust))));
}

/// `project.migrate` is served in Rust (its migration authority's HTTPS request is ported), with
/// Python's answer and no fallback.
#[test]
fn migrate_is_served_in_process() {
    let dir = Scratch::new("migrate");
    let base = base(&dir.0, None);
    let python = twin(&base, "python");
    let rust = twin(&base, "rust");
    let q = json!({"op": "project.migrate", "schema": 1, "args": {"from": "lisa", "paths": []}, "request": "m-1"});
    let (p, r) = (rpc(&python, &q, true), rpc(&rust, &q, false));
    let reply: Value = serde_json::from_slice(&r).unwrap();
    assert_eq!(reply["target"], "project.migrate");
    assert_eq!(
        masked(&String::from_utf8_lossy(&p)),
        masked(&String::from_utf8_lossy(&r))
    );
    assert_eq!(reasons(&rust), expected(&[("project.migrate", None)]));
    assert_eq!(masked(&state(&python)), masked(&state(&rust)));
}

/// One checkout file's bytes and permission bits, if it exists.
type Checkout = Option<(Vec<u8>, u32)>;

/// The checkout command: Rust's `embedded` module, and `engine/embedded.py` with
/// `MW_ENGINE=python`, give the same answer and leave the same files. Both run on the same path
/// (the plan's token digests it), each on a fresh copy of the checkout.
#[test]
fn embedded_checkout_matches_python() {
    let dir = Scratch::new("embed");
    let repo = dir.0.join("repo");
    let fresh = || {
        let _ = fs::remove_dir_all(&repo);
        fs::create_dir_all(&repo).unwrap();
        let ok = Command::new("git")
            .args(["init", "-q"])
            .current_dir(&repo)
            .status()
            .unwrap()
            .success();
        assert!(ok);
        fs::write(repo.join("AGENTS.md"), "# Local\n\nOwn words.\n").unwrap();
    };
    let run = |python: bool, args: &[&str]| -> Vec<u8> {
        let mut cmd = Command::new(BIN);
        cmd.args(args)
            .current_dir(&repo)
            .env("MW_HOME", dir.0.join("home"))
            .env_remove("MW_ENGINE");
        if python {
            cmd.env("MW_ENGINE", "python");
        }
        cmd.output().unwrap().stdout
    };
    // Contents and modes: checkout writes follow the operator's umask, as embedded.py's do.
    let files = || -> Vec<Checkout> {
        [
            "AGENTS.md",
            "CLAUDE.md",
            ".agents/millwright.json",
            ".claude/skills/millwright/SKILL.md",
        ]
        .iter()
        .map(|f| {
            let path = repo.join(f);
            let mode = fs::metadata(&path).ok()?.permissions().mode() & 0o7777;
            Some((fs::read(&path).ok()?, mode))
        })
        .collect()
    };
    let session = |python: bool| -> (Vec<Vec<u8>>, Vec<Checkout>) {
        fresh();
        let mut out = Vec::new();
        for args in [
            &["embed", "status"][..],
            &["embed", "plan"],
            &["embed", "plan", "--remove"],
            &["embed", "status", "{\"root\": \"missing\"}"],
            &["embed", "context", "--query", "x"],
            &["embed", "nothing"],
            &["embed", "apply", "--expected", "stale"],
        ] {
            out.push(run(python, args));
        }
        let plan: Value = serde_json::from_slice(&run(python, &["embed", "plan"])).unwrap();
        let token = plan["result"]["expected"].as_str().unwrap().to_string();
        out.push(run(python, &["embed", "apply", "--expected", &token]));
        out.push(run(python, &["embed", "status"]));
        (out, files())
    };
    let (p_out, p_files) = session(true);
    let (r_out, r_files) = session(false);
    for (n, (p, r)) in p_out.iter().zip(&r_out).enumerate() {
        assert!(!p.is_empty(), "step {n}");
        assert_eq!(
            String::from_utf8_lossy(p),
            String::from_utf8_lossy(r),
            "step {n}"
        );
    }
    assert!(p_files[2].is_some(), "applied");
    assert_eq!(p_files, r_files);
    assert!(!dir.0.join("home").exists(), "checkout mode leaves no home");
}

/// `millwright serve`: requests through the socket are served in the controller process, and the
/// 5-second service poll (still Python's) is recorded once, not on every tick.
#[test]
fn socket_controller_serves_in_process() {
    let dir = Scratch::new("serve");
    let base = base(&dir.0, None);
    let python = twin(&base, "python");
    let rust = twin(&base, "rust");
    let start = |home: &Path, python: bool| {
        let mut cmd = Command::new(BIN);
        cmd.arg("serve")
            .env("MW_HOME", home)
            .env_remove("MW_ENGINE")
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        if python {
            cmd.env("MW_ENGINE", "python");
        }
        let child = cmd.spawn().unwrap();
        for _ in 0..200 {
            if home.join("mw.sock").exists() {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(25));
        }
        // Stopped also when an assertion below fails, so no controller outlives the test.
        let server = Server(child);
        assert!(home.join("mw.sock").exists());
        server
    };
    let mut servers = [start(&python, true), start(&rust, false)];
    let text = fs::read_to_string(root().join("engine-rs/shadow/core/basics.jsonl")).unwrap();
    let mut exact = 0;
    for line in text.lines().filter(|l| l.contains("\"request\"")) {
        let q: Value = serde_json::from_str(line).unwrap();
        // The client's own MW_ENGINE does not matter: the controller serves.
        let p = rpc(&python, &q, false);
        let r = rpc(&rust, &q, true);
        assert!(!p.is_empty());
        // Each controller's poll writes events at its own moments: the chain head may differ, and
        // so may the chain's length, when one controller has polled before the request and the
        // other has not yet.
        let (p, r) = (String::from_utf8_lossy(&p), String::from_utf8_lossy(&r));
        let events = |text: &str| {
            if q["op"] == "audit.verify" {
                number_masked(text, "\"count\"", "<events>")
            } else {
                text.to_string()
            }
        };
        assert_eq!(events(&masked(&p)), events(&masked(&r)), "{line}");
        exact += 1;
    }
    assert!(exact >= 5);
    // At least two polls.
    std::thread::sleep(std::time::Duration::from_secs(7));
    for s in &mut servers {
        terminate(&mut s.0);
    }
    // In the first stage nothing reaches the engine, and nothing is recorded.
    let poll = if mw_engine::stage::entry("controller") {
        vec![(json!("tick"), json!("timer"))]
    } else {
        vec![]
    };
    assert_eq!(
        reasons(&rust),
        poll,
        "requests served in Rust, one record for the poll"
    );
    assert!(fallbacks(&python).is_empty());
}

/// A controller under test, stopped when dropped.
struct Server(std::process::Child);

impl Drop for Server {
    fn drop(&mut self) {
        if matches!(self.0.try_wait(), Ok(None)) {
            terminate(&mut self.0);
        }
    }
}

/// Stop a controller with SIGTERM, as an operator's service manager does.
fn terminate(child: &mut std::process::Child) {
    let _ = Command::new("kill").arg(child.id().to_string()).status();
    let _ = child.wait();
}

/// `millwright engine` for `home`: its JSON reply.
fn engine(home: &Path, args: &[&str]) -> Value {
    let out = Command::new(BIN)
        .arg("engine")
        .args(args)
        .env("MW_HOME", home)
        .env_remove("MW_ENGINE")
        .output()
        .unwrap();
    serde_json::from_slice(&out.stdout).unwrap()
}

/// A home whose ticket `big` holds an integer Rust cannot represent: `record` falls back.
fn inexact_home(dir: &Path) -> PathBuf {
    let base = base(dir, None);
    let r = root();
    seed_python(
        &base,
        &[
            "-c",
            "import os, sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); \
             from core import Context; \
             c = Context(Path(os.environ['MW_HOME']).resolve(), 'seed'); \
             c.put('ticket', 'big', dict(title='t', size=2**70)); c.unlock(); c.close()",
            r.join("engine").to_str().unwrap(),
        ],
    );
    base
}

/// The operator's persistent choice (docs/engine.md): `millwright engine --set python` sends every
/// request to Python with nothing recorded, until `--set rust`. A setting that is not private, or
/// not one of the two words, also chooses Python, and `millwright engine` says so.
#[test]
fn the_engine_setting_sends_requests_to_python() {
    let dir = Scratch::new("setting");
    let base = inexact_home(&dir.0);
    let python = twin(&base, "python");
    let rust = twin(&base, "rust");
    let q = json!({"op": "record", "schema": 1, "args": {"kind": "ticket", "id": "big"}});
    let first = mw_engine::stage::entry("controller");
    let status = engine(&rust, &[]);
    assert_eq!(status["ok"], true, "{status}");
    assert_eq!(status["result"]["setting"], Value::Null);
    assert_eq!(status["result"]["stage"], mw_engine::stage::name());
    assert_eq!(
        status["result"]["engine"],
        if first { "rust" } else { "python" }
    );
    let set = engine(&rust, &["--set", "python"]);
    assert_eq!(set["result"]["engine"], "python", "{set}");
    assert_eq!(set["result"]["before"], Value::Null);
    assert_eq!(
        set["result"]["why"],
        if first { "setting" } else { "stage" }
    );
    let setting = rust.with_file_name("rust.engine.json");
    assert_eq!(
        fs::read_to_string(&setting).unwrap(),
        "{\"engine\":\"python\"}\n"
    );
    assert_eq!(
        fs::metadata(&setting).unwrap().permissions().mode() & 0o777,
        0o600
    );
    let mask = |b: &[u8]| masked(&String::from_utf8_lossy(b));
    assert_eq!(mask(&rpc(&rust, &q, false)), mask(&rpc(&python, &q, true)));
    assert!(!record_of(&rust).exists(), "Python's, and not recorded");
    // Any other word, or a setting others can change, is read as Python.
    for (text, mode) in [
        ("{\"engine\":\"python\"}", 0o666),
        ("{\"engine\":\"fast\"}", 0o600),
        ("[", 0o600),
    ] {
        fs::write(&setting, text).unwrap();
        fs::set_permissions(&setting, fs::Permissions::from_mode(mode)).unwrap();
        let status = engine(&rust, &[]);
        assert_eq!(status["result"]["setting"], "unreadable", "{text}");
        assert_eq!(status["result"]["engine"], "python", "{text}");
        rpc(&rust, &q, false);
        assert!(!record_of(&rust).exists(), "{text}");
    }
    let usage = engine(&rust, &["--set", "fast"]);
    assert_eq!(usage["reason"], "usage", "{usage}");
    let back = engine(&rust, &["--set", "rust"]);
    assert_eq!(back["result"]["before"], "unreadable", "{back}");
    assert_eq!(back["result"]["setting"], "rust");
    assert_eq!(mask(&rpc(&rust, &q, false)), mask(&rpc(&python, &q, true)));
    assert_eq!(reasons(&rust), expected(&[("record", Some("inexact"))]));
    // The checkout command reads the same setting.
    engine(&rust, &["--set", "python"]);
    let repo = dir.0.join("repo");
    fs::create_dir(&repo).unwrap();
    assert!(
        Command::new("git")
            .args(["init", "-q"])
            .current_dir(&repo)
            .status()
            .unwrap()
            .success()
    );
    let embed = |engine: Option<&str>| {
        let mut cmd = Command::new(BIN);
        cmd.args(["embed", "status"])
            .current_dir(&repo)
            .env("MW_HOME", &rust)
            .env_remove("MW_ENGINE");
        if let Some(e) = engine {
            cmd.env("MW_ENGINE", e);
        }
        cmd.output().unwrap().stdout
    };
    let before = fallbacks(&rust).len();
    assert_eq!(embed(None), embed(Some("python")));
    assert_eq!(fallbacks(&rust).len(), before, "nothing recorded");
}

/// The controller service reads the setting at each request: no restart is needed either way.
#[test]
fn a_running_controller_follows_the_setting() {
    let dir = Scratch::new("serve-setting");
    let home = inexact_home(&dir.0);
    let mut cmd = Command::new(BIN);
    cmd.arg("serve")
        .env("MW_HOME", &home)
        .env_remove("MW_ENGINE")
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    let server = Server(cmd.spawn().unwrap());
    for _ in 0..200 {
        if home.join("mw.sock").exists() {
            break;
        }
        std::thread::sleep(std::time::Duration::from_millis(25));
    }
    assert!(home.join("mw.sock").exists());
    let q = json!({"op": "record", "schema": 1, "args": {"kind": "ticket", "id": "big"}});
    let records = || {
        fallbacks(&home)
            .iter()
            .filter(|l| l["op"] == "record")
            .count()
    };
    engine(&home, &["--set", "python"]);
    let reply: Value = serde_json::from_slice(&rpc(&home, &q, false)).unwrap();
    assert_eq!(reply["ok"], true, "{reply}");
    assert_eq!(records(), 0, "Python's, and not recorded");
    engine(&home, &["--set", "rust"]);
    let reply: Value = serde_json::from_slice(&rpc(&home, &q, false)).unwrap();
    assert_eq!(reply["ok"], true, "{reply}");
    assert_eq!(records(), expected(&[("record", Some("inexact"))]).len());
    drop(server);
}

/// The local commands that the engine replaced run their Python scripts when the operator chooses
/// Python, under the same command name, with the same help. (Their differentials compare the rest:
/// tests/test_*_engines.py.)
#[test]
fn local_commands_follow_the_setting() {
    let dir = Scratch::new("local-setting");
    let home = dir.0.join("home");
    fs::create_dir(&home).unwrap();
    fs::set_permissions(&home, fs::Permissions::from_mode(0o700)).unwrap();
    let run = |args: &[&str], engine: Option<&str>| {
        let mut cmd = Command::new(BIN);
        cmd.args(args)
            .env("MW_HOME", &home)
            .env("COLUMNS", "80")
            .env_remove("MW_ENGINE")
            .current_dir(&dir.0);
        if let Some(e) = engine {
            cmd.env("MW_ENGINE", e);
        }
        let out = cmd.output().unwrap();
        (out.status.code(), out.stdout, out.stderr)
    };
    for args in [
        &["metrics", "page", "--help"][..],
        &["review", "prompt", "--help"],
        &["quality-gate", "--help"],
    ] {
        let rust = run(args, None);
        let python = run(args, Some("python"));
        assert_eq!(rust, python, "{args:?}");
        engine(&home, &["--set", "python"]);
        assert_eq!(run(args, None), python, "{args:?} with the setting");
        engine(&home, &["--set", "rust"]);
    }
    assert!(!record_of(&home).exists());
}
