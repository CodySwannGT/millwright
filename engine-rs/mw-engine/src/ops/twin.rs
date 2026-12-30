//! Test support for helper modules that own no operation: a fresh home made by the Python engine
//! (as `shadow/run.sh` makes one), a Rust `Store` on it, and Python calls on the same home, so a
//! unit test can compare a ported helper with the Python function it replaces.

use mw_store::{Error, Open, Store};
use serde_json::{Value, json};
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
