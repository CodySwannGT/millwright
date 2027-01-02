//! Test support for helper modules that own no operation: a fresh home made by the Python engine
//! (as `shadow/run.sh` makes one), a Rust `Store` on it, and Python calls on the same home, so a
//! unit test can compare a ported helper with the Python function it replaces.

use mw_store::{Error, Open, Store};
use serde_json::{Map, Value, json};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};

pub struct Twin {
    dir: PathBuf,
    pub home: PathBuf,
    pub root: PathBuf,
}

static NEXT: AtomicU64 = AtomicU64::new(0);

/// Python prints `{"ok": value}`, `{"error": code, "message": text}` or `{"exception": name}`.
const PRELUDE: &str = r#"
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from core import Context, Error, canonical
home = Path(sys.argv[2])

def show(f, *args, **kwargs):
    try:
        print(canonical({"ok": f(*args, **kwargs)}))
    except Error as e:
        print(canonical({"error": e.code, "message": str(e)}))
    except Exception as e:
        print(canonical({"exception": type(e).__name__}))
    finally:
        for arg in args:
            if isinstance(arg, Context):
                arg.close()
"#;

pub fn root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .expect("repository root")
}

/// The same shape as `PRELUDE`'s `show` for a Rust result.
pub fn show(r: Result<Value, Error>) -> Value {
    match r {
        Ok(v) => json!({"ok": v}),
        Err(e) => match e.exception {
            Some(name) => json!({"exception": name}),
            None => json!({"error": e.code, "message": e.text()}),
        },
    }
}

impl Default for Twin {
    fn default() -> Twin {
        Twin::new()
    }
}

impl Twin {
    pub fn new() -> Twin {
        use std::os::unix::fs::PermissionsExt;
        let n = NEXT.fetch_add(1, Ordering::SeqCst);
        let dir = std::env::temp_dir().join(format!("mw-twin-{}-{n}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let home = dir.join("home");
        std::fs::create_dir_all(&home).expect("home");
        for d in [&dir, &home] {
            std::fs::set_permissions(d, std::fs::Permissions::from_mode(0o700)).expect("chmod");
        }
        let twin = Twin {
            dir,
            home: home.canonicalize().expect("home"),
            root: root(),
        };
        for q in [
            r#"{"op":"setup","schema":1,"args":{}}"#,
            r#"{"op":"health","schema":1,"args":{},"request":"fresh-home"}"#,
        ] {
            let out = twin
                .command("python3")
                .args(["-I", "-B"])
                .arg(twin.root.join("engine-rs/shadow/python_entry.py"))
                .arg(twin.root.join("engine"))
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::null())
                .spawn()
                .and_then(|mut child| {
                    use std::io::Write;
                    child.stdin.take().expect("stdin").write_all(q.as_bytes())?;
                    child.wait()
                })
                .expect("python3 controller");
            assert!(out.success(), "setup failed");
        }
        twin
    }

    pub fn command(&self, program: &str) -> Command {
        let mut cmd = Command::new(program);
        cmd.env("MW_HOME", &self.home)
            .env("MW_SHADOW_CLOCK", "1767000000")
            .env("MW_SHADOW_SEED", "twin");
        cmd
    }

    /// One request's `Store`, as Python's `Context(home, request)`.
    pub fn store(&self) -> Box<Store> {
        match Store::open(&self.home, &self.root, "twin-request", false) {
            Open::Ready(s) => s,
            other => panic!("store: {other:?}"),
        }
    }

    /// Run Python after `PRELUDE` and parse each printed line.
    pub fn python(&self, code: &str) -> Vec<Value> {
        self.python_at(code, 1_767_000_000)
    }

    /// `python` with Python's clock (`MW_SHADOW_CLOCK`) set to `clock`.
    pub fn python_at(&self, code: &str, clock: i64) -> Vec<Value> {
        let out = self
            .command("python3")
            .env("MW_SHADOW_CLOCK", clock.to_string())
            .args(["-I", "-B"])
            .arg(self.root.join("engine-rs/shadow/python_entry.py"))
            .arg(self.root.join("engine"))
            .args(["-c", &format!("{PRELUDE}\n{code}")])
            .arg(self.root.join("engine"))
            .arg(&self.home)
            .output()
            .expect("python3");
        assert!(
            out.status.success(),
            "python failed: {}",
            String::from_utf8_lossy(&out.stderr)
        );
        String::from_utf8(out.stdout)
            .expect("utf-8")
            .lines()
            .map(|l| serde_json::from_str(l).expect("json line"))
            .collect()
    }
}

impl Drop for Twin {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

/// A record without its write time, which the two engines stamp with different clocks here.
pub fn timeless(mut v: Value) -> Value {
    if let Some(m) = v.as_object_mut() {
        m.shift_remove("updated");
        m.shift_remove("recorded");
    }
    v
}

/// A private scratch directory, removed on drop.
pub struct Scratch(pub PathBuf);

impl Scratch {
    pub fn new(tag: &str) -> Scratch {
        let n = NEXT.fetch_add(1, Ordering::SeqCst);
        let dir = std::env::temp_dir().join(format!("mw-{tag}-{}-{n}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).expect("scratch");
        Scratch(dir.canonicalize().expect("scratch"))
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

/// Run `python3 -I -B` with `args` and `stdin` in `cwd`; its standard output.
pub fn run_python(args: &[&str], stdin: &[u8], cwd: &Path) -> Vec<u8> {
    use std::io::Write;
    let mut child = Command::new("python3")
        .args(["-I", "-B"])
        .args(args)
        .current_dir(cwd)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::null())
        .spawn()
        .expect("python3");
    child
        .stdin
        .take()
        .expect("stdin")
        .write_all(stdin)
        .expect("stdin");
    child.wait_with_output().expect("python3").stdout
}

/// Run the Python test module `tests` with `engine-rs/shadow/record.py` recording each call of
/// `functions` (after an optional `--skip FOLDERS`); the directory of the cases. Panics unless the
/// module passes and records a case.
pub fn record(tests: &str, functions: &[&str]) -> Scratch {
    let scratch = Scratch::new("record");
    let root = root();
    let out = Command::new("python3")
        .args(["-I", "-B"])
        .arg(root.join("engine-rs/shadow/record.py"))
        .arg(&root)
        .arg(&scratch.0)
        .arg(tests)
        .args(functions)
        .env_remove("MW_HOME")
        .output()
        .expect("python3");
    let said = String::from_utf8_lossy(&out.stderr);
    let tail: String = said
        .lines()
        .rev()
        .take(60)
        .collect::<Vec<_>>()
        .into_iter()
        .rev()
        .collect::<Vec<_>>()
        .join("\n");
    assert!(out.status.success(), "recording failed:\n{tail}");
    scratch
}

/// One recorded call, as `replay` passes it: the function's name and its JSON arguments.
pub type Call<'a> = (&'a str, &'a [Value]);

/// Each record and event as a connection sees it, in the shape `record.py` writes.
pub fn rows(c: &Store) -> Value {
    let parse = |s: String| serde_json::from_str::<Value>(&s).expect("stored JSON");
    let mut records = Vec::new();
    let mut q = c
        .db()
        .prepare("SELECT kind,id,data FROM records ORDER BY kind,id")
        .expect("records");
    let found = q
        .query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
            ))
        })
        .expect("records");
    for row in found {
        let (kind, id, data) = row.expect("record");
        records.push(json!([kind, id, parse(data)]));
    }
    let mut events = Vec::new();
    let mut q = c
        .db()
        .prepare("SELECT seq,kind,id,actor,at,data,prev,hash FROM events ORDER BY seq")
        .expect("events");
    let found = q
        .query_map([], |r| {
            Ok(json!([
                r.get::<_, i64>(0)?,
                r.get::<_, Option<String>>(1)?,
                r.get::<_, Option<String>>(2)?,
                r.get::<_, Option<String>>(3)?,
                r.get::<_, Option<i64>>(4)?,
                r.get::<_, Option<String>>(5)?,
                r.get::<_, Option<String>>(6)?,
                r.get::<_, Option<String>>(7)?,
            ]))
        })
        .expect("events");
    for row in found {
        let mut e = row.expect("event");
        if let Some(data) = e[5].as_str().filter(|s| !s.is_empty()) {
            e[5] = parse(data.to_string());
        } else {
            e[5] = Value::Null;
        }
        events.push(e);
    }
    json!({"records": records, "events": events})
}

/// What a scenario runs before its Python: the engine on the path, and `home`.
const SCENARIO: &str = "import sys\nsys.path.insert(0, sys.argv[1])\nfrom pathlib import Path\nfrom core import Context, Error, canonical\nhome = Path(sys.argv[2])\n";

/// Run `code` with Python's engine on `twin`'s home, with the comparison clock and the IDs of
/// `seed` (engine-rs/shadow/python_entry.py), and return what it printed.
pub fn python(twin: &Twin, code: &str, clock: i64, seed: &str) -> Vec<u8> {
    let out = twin
        .command("python3")
        .env("MW_SHADOW_CLOCK", clock.to_string())
        .env("MW_SHADOW_SEED", seed)
        .args(["-I", "-B"])
        .arg(twin.root.join("engine-rs/shadow/python_entry.py"))
        .arg(twin.root.join("engine"))
        .args(["-c", &format!("{SCENARIO}{code}")])
        .arg(twin.root.join("engine"))
        .arg(&twin.home)
        .output()
        .expect("python3");
    assert!(
        out.status.success(),
        "python failed: {}",
        String::from_utf8_lossy(&out.stderr)
    );
    out.stdout
}

/// Each line a scenario printed, as JSON, with `<HOME>` in place of this home's path.
pub fn views(out: &[u8], home: &Path) -> Vec<Value> {
    let text = String::from_utf8(out.to_vec()).expect("utf-8");
    let text = text.replace(&*home.to_string_lossy(), "<HOME>");
    text.lines()
        .map(|l| serde_json::from_str(l).expect("json line"))
        .collect()
}

/// The first place where `a` and `b` differ, as a path and both values.
pub fn first_difference(a: &Value, b: &Value, at: &str) -> Option<String> {
    match (a, b) {
        (Value::Object(x), Value::Object(y)) => {
            for k in x.keys().chain(y.keys()) {
                let here = format!("{at}.{k}");
                match (x.get(k), y.get(k)) {
                    (Some(p), Some(q)) => {
                        if let Some(d) = first_difference(p, q, &here) {
                            return Some(d);
                        }
                    }
                    (p, q) => return Some(format!("{here}: {p:?} != {q:?}")),
                }
            }
            None
        }
        (Value::Array(x), Value::Array(y)) if x.len() == y.len() => x
            .iter()
            .zip(y)
            .enumerate()
            .find_map(|(i, (p, q))| first_difference(p, q, &format!("{at}[{i}]"))),
        (Value::Array(x), Value::Array(y)) => {
            let same = x.iter().zip(y).take_while(|(p, q)| p == q).count();
            Some(format!(
                "{at}: {} items != {}, first different at {same}: {:?} != {:?}",
                x.len(),
                y.len(),
                x.get(same),
                y.get(same)
            ))
        }
        _ if a == b => None,
        _ => Some(format!("{at}: {a} != {b}")),
    }
}

/// Make each call `record` recorded, in this process, with the clock and IDs Python had, the
/// tracker's answers it heard and the home it started from; what differs, one line per case.
///
/// Set only in a child process that runs one test on one thread: it sets the comparison clock.
pub fn replay(
    dir: &Path,
    mut call: impl FnMut(&mut Store, Call) -> Result<Value, Error>,
) -> Vec<String> {
    use std::cell::RefCell;
    use std::collections::VecDeque;
    use std::rc::Rc;
    let text = std::fs::read_to_string(dir.join("cases.jsonl")).expect("cases");
    let mut failed = Vec::new();
    for line in text.lines() {
        let case: Value = serde_json::from_str(line).expect("case");
        let n = case["n"].as_i64().expect("n");
        // SAFETY: this child process runs one test on one thread.
        unsafe {
            std::env::set_var("MW_SHADOW_CLOCK", case["clock"].to_string());
            std::env::set_var("MW_SHADOW_SEED", case["seed"].as_str().expect("seed"));
        }
        mw_store::reset_test_ids();
        let heard: Rc<RefCell<VecDeque<Value>>> = Rc::new(RefCell::new(
            case["http"]
                .as_array()
                .expect("http")
                .iter()
                .cloned()
                .collect(),
        ));
        let wrong: Rc<RefCell<Option<String>>> = Rc::default();
        let (queue, odd) = (heard.clone(), wrong.clone());
        super::signals::fake::HTTP.with(|h| {
            *h.borrow_mut() = Some(Box::new(
                move |path: &str, body: Option<&Value>, method: Option<&str>| {
                    let asked = json!({"path": path, "body": body, "method": method});
                    let Some(next) = queue.borrow_mut().pop_front() else {
                        *odd.borrow_mut() = Some(format!("a request Python did not make: {asked}"));
                        return Err(Error::new(mw_store::FALLBACK, "unexpected request"));
                    };
                    let want = json!({"path": next["path"], "body": next["body"], "method": next["method"]});
                    if let Some(d) = first_difference(&asked, &want, "request") {
                        odd.borrow_mut().get_or_insert(d);
                        return Err(Error::new(mw_store::FALLBACK, "another request"));
                    }
                    if let Some(code) = next.get("error") {
                        return Err(Error::new(code.as_str().expect("code"), ""));
                    }
                    if let Some(name) = next.get("raised") {
                        return Err(Error::raised(name.as_str().expect("name")));
                    }
                    Ok(next["ok"].clone())
                },
            ))
        });
        let home = dir.join(n.to_string()).join("home");
        let request = case["request"].as_str().expect("request");
        let mut c = match Store::open(&home, &root(), request, false) {
            Open::Ready(s) => s,
            other => panic!("case {n}: store: {other:?}"),
        };
        c.lock().expect("lock");
        let name = case["function"].as_str().expect("function");
        let args = case["args"].as_array().cloned().unwrap_or_default();
        let got = match call(&mut c, (name, &args)) {
            Ok(v) => json!({"ok": v}),
            Err(e) if e.code == mw_store::FALLBACK => json!({"fallback": e.text()}),
            Err(e) => match e.exception {
                Some(name) => json!({"raised": name}),
                None => json!({"error": e.code}),
            },
        };
        let mut want = Map::new();
        for k in ["ok", "error", "raised"] {
            if let Some(v) = case.get(k) {
                want.insert(k.into(), v.clone());
            }
        }
        let problem = wrong
            .borrow_mut()
            .take()
            .or_else(|| first_difference(&got, &Value::Object(want), "result"))
            .or_else(|| first_difference(&rows(&c), &case["after"], "after"))
            .or_else(|| {
                let left = heard.borrow().len();
                (left > 0).then(|| format!("{left} requests Python made were not made"))
            });
        if let Some(p) = problem {
            failed.push(format!("case {n} ({name}): {p}"));
        }
        c.rollback();
    }
    super::signals::fake::HTTP.with(|h| *h.borrow_mut() = None);
    failed
}
