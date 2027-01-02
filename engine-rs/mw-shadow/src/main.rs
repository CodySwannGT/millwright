//! Shadow comparison for the Rust migration. Copies a disposable home twice, sends the same request
//! sequence to Python (`engine/controller.py`) on one twin and to `mw_engine::invoke` on the other,
//! and compares every response byte for byte (random request IDs aside) and then the stored records,
//! events and receipts of both twins.
//!
//! Usage: mw-shadow --root CHECKOUT --home DISPOSABLE_HOME --requests FILE.jsonl
//! Exit 0 only if every request was served by Rust and nothing differs. Reports name operations and
//! ordinals, never stored values. A request may quote an earlier response with `"<<N:path>>"`.
//!
//! Operations that write outside the factory get the same path on both sides: `"<<OUT:name>>"`
//! names `name` in a scratch folder, and `"<<HOME>>/rest"` a file under the home as given, such as a
//! report the seed wrote. What a request creates at an `<<OUT:...>>` path is moved aside after each
//! side runs and compared (names, permissions, bytes); Python's copy then goes back in place.
//!
//! `--same-path` runs both twins at one path (WORK/home), each moved into place for its own
//! requests, so records that name the home (restore rewrites every path to it) agree. Each
//! `--twin-dir DIR` gives each twin its own copy of an outside directory at the same path, such as
//! a writer-authority directory (`.mw-fences`) that a restore or offboard transfers: the original
//! is set aside, each side's copy is moved to DIR for that side's requests, and the original is put
//! back at the end. The engine under test is unchanged; only this harness moves directories.
use mw_core::canonical;
use rusqlite::{Connection, OpenFlags, types::ValueRef};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode, Stdio};

fn copy(src: &Path, dst: &Path) -> bool {
    Command::new("cp")
        .arg("-R")
        .arg(src)
        .arg(dst)
        .status()
        .is_ok_and(|s| s.success())
}

#[allow(unsafe_code)]
fn reproducible(ordinal: usize) {
    // The fixture's first second (run.sh's MW_SHADOW_BASE), or the usual fixed one.
    let base = std::env::var("MW_SHADOW_BASE")
        .ok()
        .and_then(|b| b.parse::<usize>().ok())
        .unwrap_or(1_767_000_000);
    // SAFETY: this tool is single-threaded; nothing reads the environment concurrently.
    unsafe {
        std::env::set_var("MW_SHADOW_CLOCK", (base + 10 * ordinal).to_string());
        std::env::set_var("MW_SHADOW_SEED", format!("shadow-{ordinal}"));
    }
}

/// One directory both twins see at the same path, each with its own contents.
struct Swap {
    live: PathBuf,
    python: PathBuf,
    rust: PathBuf,
    /// The original contents, set aside while the comparison runs (none for the home).
    original: Option<PathBuf>,
}

impl Swap {
    fn side(&self, rust: bool) -> &Path {
        if rust { &self.rust } else { &self.python }
    }

    fn enter(&self, rust: bool) -> bool {
        std::fs::rename(self.side(rust), &self.live).is_ok()
    }

    fn leave(&self, rust: bool) -> bool {
        std::fs::rename(&self.live, self.side(rust)).is_ok()
    }
}

/// Move every swapped directory of one side into place, run `f`, and move them back.
fn on_side<T>(swaps: &[Swap], rust: bool, f: impl FnOnce() -> T) -> Option<T> {
    for (i, s) in swaps.iter().enumerate() {
        if !s.enter(rust) {
            for s in &swaps[..i] {
                s.leave(rust);
            }
            return None;
        }
    }
    let out = f();
    let mut ok = true;
    for s in swaps {
        ok &= s.leave(rust);
    }
    ok.then_some(out)
}

/// Put every set-aside directory back where the fixture made it.
fn restore_originals(swaps: &[Swap]) {
    for s in swaps {
        if let Some(original) = &s.original
            && original.exists()
        {
            let _ = std::fs::remove_dir_all(&s.live);
            let _ = std::fs::rename(original, &s.live);
        }
    }
}

fn python(root: &Path, home: &Path, q: &Value) -> Option<Value> {
    let mut proc = Command::new("python3")
        .args(["-I", "-B"])
        .arg(
            std::env::var_os("MW_SHADOW_PYTHON_ENTRY")
                .map(PathBuf::from)
                .unwrap_or_else(|| root.join("engine-rs/shadow/python_entry.py")),
        )
        .arg(root.join("engine"))
        .env("MW_HOME", home)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .ok()?;
    proc.stdin
        .take()?
        .write_all(q.to_string().as_bytes())
        .ok()?;
    let out = proc.wait_with_output().ok()?;
    // Only a clean exit with one controller response object counts as Python's answer.
    if !out.status.success() {
        return None;
    }
    let v: Value = serde_json::from_slice(&out.stdout).ok()?;
    let shaped = v.get("schema") == Some(&json!(1))
        && v.get("ok").is_some_and(Value::is_boolean)
        && v.get("reason").is_some_and(Value::is_string);
    shaped.then_some(v)
}

/// Responses compare exactly: both sides use the same seeded IDs and clock.
fn normal(v: Value) -> String {
    canonical(&v).unwrap_or_else(|_| v.to_string())
}

fn typed(v: ValueRef) -> Value {
    match v {
        ValueRef::Null => Value::Null,
        ValueRef::Integer(i) => json!({"int": i}),
        ValueRef::Real(f) => json!({"real": f.to_bits().to_string()}),
        // Exact bytes: invalid UTF-8 must not compare equal to its replacement characters.
        ValueRef::Text(t) => json!({"text": mw_core::sha256_hex(t)}),
        ValueRef::Blob(b) => json!({"blob": mw_core::sha256_hex(b)}),
    }
}

/// One digest per row of every state table, keyed by the row's typed identity. Every column keeps
/// its SQLite type. Any read error or duplicate identity is a failure, never a silent skip.
fn dump(home: &Path) -> Result<BTreeMap<String, String>, String> {
    let mut out = BTreeMap::new();
    let db = Connection::open_with_flags(home.join("state.db"), OpenFlags::SQLITE_OPEN_READ_ONLY)
        .map_err(|e| format!("open: {e}"))?;
    for (table, key, cols) in [
        ("records", "kind, id", "kind, id, data"),
        (
            "events",
            "seq",
            "seq, kind, id, actor, at, data, prev, hash",
        ),
        ("requests", "id", "id, fingerprint, response"),
    ] {
        let nkey = key.split(',').count();
        let query = format!("select {key}, {cols} from {table}");
        let mut stmt = db.prepare(&query).map_err(|e| format!("{table}: {e}"))?;
        let n = stmt.column_count();
        let mut rows = stmt.query([]).map_err(|e| format!("{table}: {e}"))?;
        while let Some(row) = rows.next().map_err(|e| format!("{table}: {e}"))? {
            let mut parts = Vec::with_capacity(n);
            for i in 0..n {
                parts.push(typed(row.get_ref(i).map_err(|e| format!("{table}: {e}"))?));
            }
            let id = format!("{table}:{}", Value::Array(parts[..nkey].to_vec()));
            let body = Value::Array(parts[nkey..].to_vec()).to_string();
            if out
                .insert(id.clone(), mw_core::sha256_hex(body.as_bytes()))
                .is_some()
            {
                return Err(format!("duplicate row identity in {table}"));
            }
        }
    }
    Ok(out)
}

/// Replace every string `<<N:a.b.c>>` in a request with that path of Python's response to request
/// N (0-based, earlier in the same file), such as an approval digest from a preview. `None` if a
/// reference does not resolve.
fn earlier(q: Value, responses: &[Option<Value>]) -> Option<Value> {
    match q {
        Value::String(s) => {
            let Some(inner) = s.strip_prefix("<<").and_then(|r| r.strip_suffix(">>")) else {
                return Some(Value::String(s));
            };
            let (n, path) = inner.split_once(':')?;
            if n == "OUT" {
                return Some(Value::String(s));
            }
            let mut v = responses.get(n.parse::<usize>().ok()?)?.as_ref()?;
            for part in path.split('.') {
                v = match part.parse::<usize>() {
                    Ok(i) if v.is_array() => v.get(i)?,
                    _ => v.get(part)?,
                };
            }
            Some(v.clone())
        }
        Value::Array(items) => items
            .into_iter()
            .map(|x| earlier(x, responses))
            .collect::<Option<Vec<_>>>()
            .map(Value::Array),
        Value::Object(m) => m
            .into_iter()
            .map(|(k, v)| earlier(v, responses).map(|v| (k, v)))
            .collect::<Option<serde_json::Map<_, _>>>()
            .map(Value::Object),
        other => Some(other),
    }
}

/// Resolve `<<OUT:name>>` and `<<HOME>>/...` strings, collecting the output paths.
fn outside(q: Value, out: &Path, home: &Path, outputs: &mut Vec<PathBuf>) -> Value {
    match q {
        Value::String(s) => {
            if let Some(name) = s.strip_prefix("<<OUT:").and_then(|r| r.strip_suffix(">>")) {
                let path = out.join(name);
                outputs.push(path.clone());
                Value::String(path.to_string_lossy().into_owned())
            } else if let Some(rest) = s.strip_prefix("<<HOME>>") {
                Value::String(format!("{}{rest}", home.display()))
            } else {
                Value::String(s)
            }
        }
        Value::Array(items) => Value::Array(
            items
                .into_iter()
                .map(|x| outside(x, out, home, outputs))
                .collect(),
        ),
        Value::Object(m) => Value::Object(
            m.into_iter()
                .map(|(k, v)| (k, outside(v, out, home, outputs)))
                .collect(),
        ),
        other => other,
    }
}

/// Every entry under `path`: relative name, kind, permission bits and contents.
fn tree(path: &Path) -> Vec<(String, String, u32, Vec<u8>)> {
    use std::os::unix::fs::PermissionsExt;
    let mut found = Vec::new();
    let mut stack = vec![PathBuf::new()];
    while let Some(rel) = stack.pop() {
        let full = path.join(&rel);
        let Ok(meta) = std::fs::symlink_metadata(&full) else {
            continue;
        };
        let mode = meta.permissions().mode() & 0o7777;
        let name = rel.to_string_lossy().into_owned();
        if meta.is_dir() {
            found.push((name, "dir".into(), mode, Vec::new()));
            if let Ok(entries) = std::fs::read_dir(&full) {
                for e in entries.flatten() {
                    stack.push(rel.join(e.file_name()));
                }
            }
        } else if meta.file_type().is_symlink() {
            let target = std::fs::read_link(&full).unwrap_or_default();
            found.push((
                name,
                "link".into(),
                mode,
                target.as_os_str().as_encoded_bytes().to_vec(),
            ));
        } else {
            found.push((
                name,
                "file".into(),
                mode,
                std::fs::read(&full).unwrap_or_default(),
            ));
        }
    }
    found.sort();
    found
}

/// Move what a request created at `path` to `aside`, if anything.
fn set_aside(path: &Path, aside: &Path) {
    let _ = std::fs::remove_dir_all(aside);
    let _ = std::fs::remove_file(aside);
    if std::fs::symlink_metadata(path).is_ok() {
        let _ = std::fs::rename(path, aside);
    }
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().collect();
    let get = |flag: &str| {
        args.iter()
            .position(|a| a == flag)
            .and_then(|i| args.get(i + 1))
            .cloned()
    };
    let flag = |name: &str| args.iter().any(|a| a == name);
    // mw-shadow --compare-homes A B: compare two homes' stored rows only (used by negative controls).
    if let Some(i) = args.iter().position(|a| a == "--compare-homes") {
        let (Some(a), Some(b)) = (args.get(i + 1), args.get(i + 2)) else {
            eprintln!("--compare-homes needs two homes");
            return ExitCode::FAILURE;
        };
        return match (dump(Path::new(a)), dump(Path::new(b))) {
            (Ok(x), Ok(y)) if x == y => ExitCode::SUCCESS,
            _ => ExitCode::FAILURE,
        };
    }
    let (Some(root), Some(home), Some(requests)) = (
        get("--root").map(PathBuf::from),
        get("--home").map(PathBuf::from),
        get("--requests"),
    ) else {
        eprintln!(
            "usage: mw-shadow --root CHECKOUT --home DISPOSABLE_HOME --requests FILE.jsonl \
             [--owned MODULE] [--step] [--verbose] [--keep] [--same-path] [--twin-dir DIR]...\n  \
             --owned: fail unless Rust served every request for that module's operations\n  \
             --step: compare stored state after every request and stop at the first difference\n  \
             --verbose: print both responses of a difference (synthetic fixtures only)\n  \
             --same-path: run both twins at one path\n  \
             --twin-dir: give each twin its own copy of DIR at the same path (repeatable)"
        );
        return ExitCode::FAILURE;
    };
    let owned: Vec<&str> = get("--owned")
        .and_then(|m| mw_engine::ops::OWNERS.iter().find(|o| o.module == m))
        .map(|o| o.ops.to_vec())
        .unwrap_or_default();
    if flag("--owned") && owned.is_empty() {
        eprintln!("--owned names no registered module");
        return ExitCode::FAILURE;
    }
    let work = std::env::temp_dir().join(format!("mw-shadow-{}", std::process::id()));
    let (py_home, rs_home) = (work.join("python"), work.join("rust"));
    if std::fs::create_dir_all(&work).is_err() || !copy(&home, &py_home) || !copy(&home, &rs_home) {
        eprintln!("could not copy the home");
        return ExitCode::FAILURE;
    }
    let mut swaps = Vec::new();
    let same_path = flag("--same-path");
    if same_path {
        swaps.push(Swap {
            live: work.join("home"),
            python: py_home.clone(),
            rust: rs_home.clone(),
            original: None,
        });
    }
    let dirs: Vec<PathBuf> = args
        .iter()
        .enumerate()
        .filter(|(_, a)| *a == "--twin-dir")
        .filter_map(|(i, _)| args.get(i + 1).map(PathBuf::from))
        .collect();
    for (n, dir) in dirs.iter().enumerate() {
        let swap = Swap {
            live: dir.clone(),
            python: work.join(format!("twin-{n}.python")),
            rust: work.join(format!("twin-{n}.rust")),
            original: Some(work.join(format!("twin-{n}.original"))),
        };
        let ready = copy(dir, &swap.python)
            && copy(dir, &swap.rust)
            && std::fs::rename(dir, swap.original.as_ref().unwrap()).is_ok();
        swaps.push(swap);
        if !ready {
            eprintln!("could not copy {}", dir.display());
            restore_originals(&swaps);
            return ExitCode::FAILURE;
        }
    }
    let (py_at, rs_at) = if same_path {
        (work.join("home"), work.join("home"))
    } else {
        (py_home.clone(), rs_home.clone())
    };
    let out = work.join("out");
    let (py_aside, rs_aside) = (work.join("aside-python"), work.join("aside-rust"));
    if [&out, &py_aside, &rs_aside]
        .iter()
        .any(|d| std::fs::create_dir_all(d).is_err())
    {
        eprintln!("could not make the output folder");
        return ExitCode::FAILURE;
    }
    let text = std::fs::read_to_string(&requests).unwrap_or_default();
    let (mut served, mut same, mut python_only, mut differ) = (0, 0, 0, Vec::new());
    let mut fell_back: BTreeMap<String, usize> = BTreeMap::new();
    // Requests Rust hands to Python because they reach a routed change (engine-rs/routed.json):
    // counted by module, and allowed, as the binary does the same until the change is ported.
    let mut routed: BTreeMap<String, usize> = BTreeMap::new();
    let mut routed_ops: Vec<String> = Vec::new();
    let mut owned_served = 0usize;
    // Owned requests this stage serves in Rust (`ops::served`), and declines by reason code:
    // before its stage (engine-rs/LANDING.md) an owned operation must go to Python.
    let mut owned_due = 0usize;
    let mut early: Vec<String> = Vec::new();
    let mut declined: BTreeMap<String, usize> = BTreeMap::new();
    let mut state_same = true;
    let mut responses: Vec<Option<Value>> = Vec::new();
    let compare = |differ: &mut Vec<Value>, ordinal: Option<usize>| -> bool {
        let (py_state, rs_state) = match (dump(&py_home), dump(&rs_home)) {
            (Ok(p), Ok(r)) => (p, r),
            (p, r) => {
                differ.push(json!({"problem": "state unreadable", "after": ordinal,
                    "python": p.err(), "rust": r.err()}));
                return false;
            }
        };
        if py_state == rs_state {
            return true;
        }
        let keys: std::collections::BTreeSet<&String> =
            py_state.keys().chain(rs_state.keys()).collect();
        for key in keys
            .into_iter()
            .filter(|k| py_state.get(*k) != rs_state.get(*k))
            .take(20)
        {
            // Row identity only: table and key, never stored values.
            differ.push(json!({"problem": "stored row differs", "row": key, "after": ordinal}));
        }
        false
    };
    for (ordinal, line) in text.lines().filter(|l| !l.trim().is_empty()).enumerate() {
        let mut outputs = Vec::new();
        let Some(q) = serde_json::from_str::<Value>(line)
            .ok()
            .and_then(|q| earlier(q, &responses))
            .map(|q| outside(q, &out, &home, &mut outputs))
        else {
            differ.push(json!({"ordinal": ordinal, "problem": "bad request line"}));
            responses.push(None);
            continue;
        };
        // Only what this request creates is compared; an existing path is left for both sides.
        outputs.retain(|p| std::fs::symlink_metadata(p).is_err());
        let op = q["op"].as_str().unwrap_or("").to_string();
        let due = owned.contains(&op.as_str()) && mw_engine::ops::served(&op);
        if due {
            owned_due += 1;
        }
        // Same clock and IDs on both sides; Python children inherit them.
        reproducible(ordinal);
        let expected = on_side(&swaps, false, || python(&root, &py_at, &q)).flatten();
        responses.push(expected.clone());
        for (i, p) in outputs.iter().enumerate() {
            set_aside(p, &py_aside.join(i.to_string()));
        }
        let Some(actual) = on_side(&swaps, true, || {
            match mw_engine::dispatch(&q, &root, &rs_at, false) {
                Ok(v) => Some(v),
                Err(mw_engine::Decline::Routed(module)) => {
                    *routed.entry(module.to_string()).or_default() += 1;
                    routed_ops.push(op.clone());
                    None
                }
                Err(decline) => {
                    if flag("--verbose") {
                        eprintln!("{ordinal} {op}: {}", decline.code());
                    }
                    *declined.entry(decline.code()).or_default() += 1;
                    None
                }
            }
        }) else {
            differ.push(json!({"ordinal": ordinal, "op": op, "problem": "could not swap twins"}));
            break;
        };
        match (expected, actual) {
            (Some(e), Some(a)) => {
                served += 1;
                if owned.contains(&op.as_str()) {
                    owned_served += 1;
                }
                if owned.contains(&op.as_str()) && !due {
                    early.push(op.clone());
                }
                let (e, a) = (normal(e), normal(a));
                if e == a {
                    same += 1;
                } else {
                    let mut d = json!({"ordinal": ordinal, "op": op, "problem": "response"});
                    if flag("--verbose") {
                        d["python"] = json!(e);
                        d["rust"] = json!(a);
                    }
                    differ.push(d);
                }
            }
            (expected, None) => {
                python_only += 1;
                *fell_back.entry(op.clone()).or_default() += 1;
                // Keep the twins in step: Python serves the Rust twin too, and must answer alike.
                let again = on_side(&swaps, true, || python(&root, &rs_at, &q)).flatten();
                if expected.is_none() || expected.map(normal) != again.map(normal) {
                    differ.push(
                        json!({"ordinal": ordinal, "op": op, "problem": "fallback response"}),
                    );
                }
            }
            (None, Some(_)) => differ
                .push(json!({"ordinal": ordinal, "op": op, "problem": "python gave no response"})),
        }
        for (i, p) in outputs.iter().enumerate() {
            let (py_copy, rs_copy) = (py_aside.join(i.to_string()), rs_aside.join(i.to_string()));
            set_aside(p, &rs_copy);
            if tree(&py_copy) != tree(&rs_copy) {
                differ.push(json!({"ordinal": ordinal, "op": op, "problem": "output differs"}));
            }
            if std::fs::symlink_metadata(&py_copy).is_ok() {
                let _ = std::fs::rename(&py_copy, p);
            }
            let _ = std::fs::remove_dir_all(&rs_copy);
            let _ = std::fs::remove_file(&rs_copy);
        }
        if flag("--step") && !compare(&mut differ, Some(ordinal)) {
            state_same = false;
            break;
        }
        if flag("--step") && !differ.is_empty() {
            break;
        }
    }
    if state_same && !compare(&mut differ, None) {
        state_same = false;
    }
    // An owned operation this stage serves that went to Python anyway: only a routed change may
    // send it there. (One that reaches a later stage's operation partway, `held`, is not served
    // at the start: `ops::served` follows the calls each owner declares.)
    let unserved: Vec<&String> = fell_back
        .keys()
        .filter(|op| {
            owned.contains(&op.as_str()) && mw_engine::ops::served(op) && !routed_ops.contains(op)
        })
        .collect();
    if flag("--owned") && owned_due > 0 && owned_served == 0 && routed.is_empty() {
        differ.push(json!({"problem": "no request for the owned module was served by Rust"}));
    }
    if !early.is_empty() {
        differ.push(json!({"problem": "owned operations served before their stage", "ops": early}));
    }
    if !unserved.is_empty() {
        differ.push(json!({"problem": "owned operations went to Python", "ops": unserved}));
    }
    restore_originals(&swaps);
    if flag("--keep") && !differ.is_empty() {
        eprintln!("kept twins in {}", work.display());
    } else {
        let _ = std::fs::remove_dir_all(&work);
    }
    println!(
        "{}",
        json!({"served_by_rust": served, "identical": same, "python_only": python_only,
               "fell_back": fell_back, "declined": declined, "routed": routed,
               "differences": differ, "state_identical": state_same,
               "stage": mw_engine::stage::name()})
    );
    // A fixture whose every request reaches a routed change compares Python with itself; the
    // routed count says so, and the module's other fixtures still have to be served by Rust.
    // Before the module's stage every request may go to Python: then the twins still agree.
    let held_back = flag("--owned") && owned_due == 0;
    if differ.is_empty() && (served > 0 || !routed.is_empty() || held_back) {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}
