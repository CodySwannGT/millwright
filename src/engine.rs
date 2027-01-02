//! Serving engine requests: the Rust engine (`engine-rs/mw-engine`) in-process first, the Python
//! controller only when Rust declines before any effect (issue #234).
//!
//! Which engine serves is the operator's choice (docs/engine.md): `millwright engine --set python`
//! writes `HOME_NAME.engine.json` beside the home, and every entry point reads it each time it runs,
//! the controller service at each request. `MW_ENGINE=python` does the same for one process. Either
//! sends everything to Python as before, so an operator can revert a factory without a rollback.
//! The landing stage of this build (`mw_engine::stage`, engine-rs/LANDING.md) decides which entry
//! points can run Rust at all: in the first stage none do, and nothing here is recorded.
//!
//! Each fallback appends one line to `HOME_NAME.engine-fallbacks.jsonl` (0600) beside the home
//! (`~/.millwright.engine-fallbacks.jsonl` for `~/.millwright`): the time, the release, the
//! operation name and a reason code, never arguments or stored values.
//!
//! Not inside the home: the factory owns every file there. Retirement refuses a home holding a
//! file it does not know (`UNOWNED_MATERIAL`, engine/ops_retirement.py), and callers other than the
//! owner must not be able to change a byte of it.
use serde_json::{Value, json};
use std::{
    env, fs,
    io::Write,
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    panic::{AssertUnwindSafe, catch_unwind},
    path::{Path, PathBuf},
    process::Command,
    sync::Once,
    time::{SystemTime, UNIX_EPOCH},
};

type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;

/// The private, append-only record of requests Rust handed to Python: this suffix on the home's
/// own name, in the home's parent folder.
pub const FALLBACKS: &str = ".engine-fallbacks.jsonl";
/// Past this size the record moves to `HOME_NAME.engine-fallbacks.1.jsonl` (one older copy).
const ROTATE: u64 = 1 << 20;

/// The operator's engine setting beside the home: `{"engine": "python"}` or `{"engine": "rust"}`.
pub const SETTING: &str = ".engine.json";

/// The engines an operator can choose. `Rust` is the default: Rust wherever this release serves.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Engine {
    Python,
    Rust,
}

impl Engine {
    fn name(self) -> &'static str {
        match self {
            Engine::Python => "python",
            Engine::Rust => "rust",
        }
    }

    fn parse(word: &str) -> Option<Engine> {
        match word {
            "python" => Some(Engine::Python),
            "rust" => Some(Engine::Rust),
            _ => None,
        }
    }
}

/// The setting for `home`: `Ok(None)` when there is none. A file that is not a private regular
/// file of this user, or that does not hold exactly one known engine, is an error.
pub fn setting(home: &Path) -> Result<Option<Engine>> {
    let path = record_path(home, SETTING).ok_or("home has no name")?;
    let meta = match fs::symlink_metadata(&path) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        other => other?,
    };
    // SAFETY: getuid has no preconditions.
    #[allow(unsafe_code)]
    let uid = unsafe { libc::getuid() };
    if !meta.is_file() || meta.uid() != uid || meta.mode() & 0o022 != 0 || meta.len() > 4096 {
        return Err("setting not private".into());
    }
    let v: Value = serde_json::from_slice(&fs::read(&path)?)?;
    let choice = v
        .as_object()
        .filter(|m| m.len() == 1)
        .and_then(|m| m.get("engine"));
    Ok(Some(
        choice
            .and_then(Value::as_str)
            .and_then(Engine::parse)
            .ok_or("unknown setting")?,
    ))
}

/// Which engine the operator chose for `home`, and where that came from: `MW_ENGINE=python`
/// (`environment`), the setting (`setting`), or neither (`default`). A setting that cannot be
/// read, or that is not private, chooses Python (`setting_unreadable`): it may have said so.
pub fn choice(home: &Path) -> (Engine, &'static str) {
    if env::var_os("MW_ENGINE").is_some_and(|v| v == "python") {
        return (Engine::Python, "environment");
    }
    match setting(home) {
        Ok(None) => (Engine::Rust, "default"),
        Ok(Some(engine)) => (engine, "setting"),
        Err(_) => (Engine::Python, "setting_unreadable"),
    }
}

/// Whether the entry point `entry` (engine-rs/landing.json) runs Rust for `home`: this release's
/// stage switches it on, and the operator has not chosen Python.
pub fn rust(home: &Path, entry: &str) -> bool {
    mw_engine::stage::entry(entry) && choice(home).0 == Engine::Rust
}

/// `millwright engine [--set python|rust]`: the engine that serves `home`, and why; with `--set`,
/// the operator's persistent choice first. Local only: run it on the factory's own machine.
pub fn command(home: &Path, args: &[String]) -> (Value, u8) {
    let usage = |message: &str| {
        (
            json!({"ok": false, "schema": 1, "reason": "usage", "message": message,
                   "next": "millwright engine [--set python|rust]"}),
            2,
        )
    };
    let mut before = None;
    match args {
        [] => {}
        [flag, word] if flag == "--set" => {
            let Some(engine) = Engine::parse(word) else {
                return usage("--set takes python or rust");
            };
            before = Some(
                setting(home)
                    .map(|s| s.map_or(Value::Null, |e| json!(e.name())))
                    .unwrap_or(json!("unreadable")),
            );
            if let Err(e) = write_setting(home, engine) {
                return (
                    json!({"ok": false, "schema": 1, "reason": "setting_unwritable",
                           "message": e.to_string(),
                           "next": "Make the home's parent folder private to this user, then retry."}),
                    1,
                );
            }
        }
        _ => return usage("unknown arguments"),
    }
    let (engine, why) = choice(home);
    let stage = mw_engine::stage::name();
    let on: Vec<&str> = mw_engine::stage::ENTRIES
        .iter()
        .filter(|(_, group)| mw_engine::stage::reached(*group))
        .map(|(name, _)| *name)
        .collect();
    let (serves, why) = if !mw_engine::stage::entry("controller") {
        ("python", "stage")
    } else {
        (engine.name(), why)
    };
    let saved = setting(home)
        .map(|s| s.map_or(Value::Null, |e| json!(e.name())))
        .unwrap_or(json!("unreadable"));
    let mut result = json!({
        "engine": serves, "why": why, "setting": saved,
        "path": record_path(home, SETTING).map(|p| p.to_string_lossy().into_owned()),
        "stage": stage, "groups": mw_engine::stage::groups(), "entries": on,
        "environment": env::var("MW_ENGINE").ok(),
    });
    if let Some(before) = before {
        result["before"] = before;
    }
    (json!({"ok": true, "schema": 1, "result": result}), 0)
}

/// Replace the setting in one step: a private temporary file beside it, renamed over it.
fn write_setting(home: &Path, engine: Engine) -> Result<()> {
    let path = record_path(home, SETTING).ok_or("home has no name")?;
    let parent = path.parent().ok_or("no parent")?;
    let meta = fs::metadata(parent)?;
    // SAFETY: getuid has no preconditions.
    #[allow(unsafe_code)]
    let uid = unsafe { libc::getuid() };
    if meta.uid() != uid || meta.mode() & 0o022 != 0 {
        return Err(format!("{} is writable by others", parent.display()).into());
    }
    let name = path.file_name().and_then(|n| n.to_str()).ok_or("no name")?;
    let temp = parent.join(format!(".{name}.{}", std::process::id()));
    let _ = fs::remove_file(&temp);
    let mut file = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(&temp)?;
    let written = file
        .write_all(format!("{}\n", json!({"engine": engine.name()})).as_bytes())
        .and_then(|()| file.sync_all())
        .and_then(|()| fs::rename(&temp, &path));
    if written.is_err() {
        let _ = fs::remove_file(&temp);
    }
    written.map_err(Into::into)
}

/// Rebuild every object with its keys in sorted order. The binary's own JSON had sorted keys
/// before it linked the engine (whose `preserve_order` feature now applies to every map here), so
/// requests reach either engine, and responses reach the caller, in the same order as before.
pub fn sorted(v: &Value) -> Value {
    match v {
        Value::Object(m) => {
            let mut keys: Vec<&String> = m.keys().collect();
            keys.sort();
            Value::Object(
                keys.into_iter()
                    .map(|k| (k.clone(), sorted(&m[k])))
                    .collect(),
            )
        }
        Value::Array(items) => Value::Array(items.iter().map(sorted).collect()),
        other => other.clone(),
    }
}

/// The JSON a Python process would have printed for `v`: its canonical text, parsed again the way
/// the binary parses Python's stdout. Responses are then identical whichever engine served them.
fn as_printed(v: &Value) -> Result<Value> {
    let text = mw_core::canonical(v).map_err(|e| format!("{e:?}"))?;
    Ok(serde_json::from_str(&text)?)
}

static PREPARED: Once = Once::new();

/// Give this process what `engine/controller.py` gives itself or gets from the binary: umask 077,
/// `MW_HOME` in the environment (some handlers read it, as Python's did), and a standard input at
/// end of file for the commands it runs. Call it before this process starts other threads.
pub fn prepare(home: &Path) {
    PREPARED.call_once(|| {
        // SAFETY: called before the binary starts threads (`serve` prepares before spawning
        // any; the CLI is single-threaded), so nothing reads the environment concurrently.
        #[allow(unsafe_code)]
        unsafe {
            libc::umask(0o077);
            env::set_var("MW_HOME", home);
        }
        quiet_stdin();
    });
}

/// Point standard input at /dev/null: Python read its request to the end, so the commands it ran
/// saw end of file, never the operator's terminal.
fn quiet_stdin() {
    if let Ok(null) = fs::File::open("/dev/null") {
        use std::os::fd::AsRawFd;
        // SAFETY: dup2 onto descriptor 0, which this process no longer reads.
        #[allow(unsafe_code)]
        unsafe {
            libc::dup2(null.as_raw_fd(), 0);
        }
    }
}

/// Serve one controller request: Rust in-process, or Python when Rust declines or the operator
/// chose Python. `timer` is the service poll. `note(home, op, reason)` records a fallback
/// (`record`, or a filter over it).
pub fn serve(
    q: &Value,
    root: &Path,
    home: &Path,
    timer: bool,
    note: &mut dyn FnMut(&Path, &str, &str),
) -> Result<Value> {
    let q = sorted(q);
    // The first stage, and an operator's choice of Python: straight to Python, as the binary did
    // before it linked the engine. Nothing is recorded.
    if !rust(home, "controller") {
        return python(&q, root, home, timer);
    }
    prepare(home);
    let op = q.get("op").and_then(Value::as_str).unwrap_or_default();
    // Only the owner's requests are recorded: a worker or token holder, authenticated or not,
    // must not be able to change a byte of the home (test_ops_boundary `test_two_factories`).
    // Rust serves inspectors and places outside the factory; other restricted callers are
    // Python's by design (`Decline::Restricted`).
    let caller = q.get("token").is_some_and(|t| !t.is_null())
        || q.get("restricted")
            .is_some_and(|r| !matches!(r, Value::Null | Value::Bool(false)));
    let mut note = |home: &Path, op: &str, why: &str| {
        if !caller {
            note(home, op, why)
        }
    };
    match catch_unwind(AssertUnwindSafe(|| {
        mw_engine::dispatch(&q, root, home, timer)
    })) {
        Ok(Ok(v)) => as_printed(&v),
        Ok(Err(why)) => {
            note(home, op, &why.code());
            python(&q, root, home, timer)
        }
        // Like a Python controller that died: the caller cannot know what took effect.
        Err(_) => {
            note(home, op, "panic");
            Err("operation interrupted (engine panic) - reconcile before retry".into())
        }
    }
}

/// The Python controller, exactly as the binary ran it before Rust served requests.
pub fn python(q: &Value, root: &Path, home: &Path, timer: bool) -> Result<Value> {
    let mut cmd = Command::new("python3");
    cmd.args(["-I", "-B"])
        .arg(root.join("engine/controller.py"))
        .env("MW_HOME", home);
    if timer {
        cmd.arg("--service-poll");
    }
    crate::command(cmd, &sorted(q))
}

/// `millwright embed ...` on a local checkout: Rust's `embedded` module, or `engine/embedded.py`
/// when Rust declines. Never touches the controller or the factory's state; a fallback is still
/// counted in `home` when that is a private directory that exists.
pub fn embedded(q: &Value, root: &Path, home: &Path) -> Result<Value> {
    let q = sorted(q);
    if rust(home, "embed") {
        // As `engine/embedded.py` runs: without MW_HOME, and at end of input.
        // SAFETY: the checkout command is single-threaded.
        #[allow(unsafe_code)]
        unsafe {
            env::remove_var("MW_HOME");
        }
        quiet_stdin();
        let input = serde_json::to_vec(&q)?;
        let op = q.get("op").and_then(Value::as_str).unwrap_or_default();
        match catch_unwind(AssertUnwindSafe(|| {
            mw_engine::ops::embedded::serve(&input, root)
        })) {
            Ok(Ok(line)) => return Ok(serde_json::from_str(&line)?),
            Ok(Err(why)) => record(home, op, why),
            Err(_) => {
                record(home, op, "panic");
                return Err("operation interrupted (engine panic) - reconcile before retry".into());
            }
        }
    }
    let mut cmd = Command::new("python3");
    cmd.args(["-I", "-B"])
        .arg(root.join("engine/embedded.py"))
        .env_remove("MW_HOME");
    crate::command(cmd, &q)
}

/// An operation name as written in the interface (`ticket.submit`), or `?` for anything else, so
/// a mistyped or hostile `op` never lands in the record.
fn op_name(op: &str) -> &str {
    let word = |w: &str| {
        w.chars().next().is_some_and(|c| c.is_ascii_lowercase())
            && w.chars()
                .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_')
    };
    if op.len() <= 64 && op.split('.').all(word) {
        op
    } else {
        "?"
    }
}

/// The record's path for `home`, beside it.
pub fn record_path(home: &Path, suffix: &str) -> Option<PathBuf> {
    let name = home.file_name()?.to_str()?;
    let parent = match home.parent() {
        Some(p) if !p.as_os_str().is_empty() => p,
        _ => Path::new("."),
    };
    Some(parent.join(format!("{name}{suffix}")))
}

/// Append one fallback to the record. Recording never fails a request: a home that is missing or
/// not private, a parent folder others can write, or a record file that is not ours, is skipped.
pub fn record(home: &Path, op: &str, reason: &str) {
    let _ = try_record(home, op, reason);
}

fn try_record(home: &Path, op: &str, reason: &str) -> Result<()> {
    let meta = fs::symlink_metadata(home)?;
    // SAFETY: getuid has no preconditions.
    #[allow(unsafe_code)]
    let uid = unsafe { libc::getuid() };
    if !meta.is_dir() || meta.uid() != uid || meta.mode() & 0o077 != 0 {
        return Err("home not private".into());
    }
    let path = record_path(home, FALLBACKS).ok_or("home has no name")?;
    let parent = fs::metadata(path.parent().ok_or("no parent")?)?;
    if parent.uid() != uid || parent.mode() & 0o022 != 0 {
        return Err("parent writable by others".into());
    }
    if fs::symlink_metadata(&path).is_ok_and(|m| m.is_file() && m.len() > ROTATE) {
        let older = record_path(home, ".engine-fallbacks.1.jsonl").ok_or("home has no name")?;
        fs::rename(&path, older)?;
    }
    let mut file = fs::OpenOptions::new()
        .append(true)
        .create(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(&path)?;
    let m = file.metadata()?;
    if !m.is_file() || m.uid() != uid || m.mode() & 0o077 != 0 {
        return Err("record not private".into());
    }
    let at = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.as_secs());
    let line = json!({
        "at": at, "op": op_name(op), "reason": reason, "release": env!("CARGO_PKG_VERSION"),
    });
    // One write of one short line: appends from concurrent requests do not interleave.
    file.write_all(format!("{line}\n").as_bytes())?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sorted_keys_at_every_depth() {
        let v: Value =
            serde_json::from_str(r#"{"b":{"z":1,"a":[{"y":2,"c":3}]},"a":null}"#).unwrap();
        assert_eq!(
            sorted(&v).to_string(),
            r#"{"a":null,"b":{"a":[{"c":3,"y":2}],"z":1}}"#
        );
    }

    #[test]
    fn op_names_only() {
        assert_eq!(op_name("ticket.submit"), "ticket.submit");
        assert_eq!(op_name("metrics.otlp"), "metrics.otlp");
        assert_eq!(op_name("secret value"), "?");
        assert_eq!(op_name("Ticket.submit"), "?");
        assert_eq!(op_name(""), "?");
        assert_eq!(op_name("a..b"), "?");
        assert_eq!(op_name(&"a".repeat(65)), "?");
    }

    #[test]
    fn record_is_private_and_skips_a_shared_home() {
        let base = env::temp_dir().join(format!("mw-fallbacks-{}", std::process::id()));
        let home = base.join("home");
        fs::create_dir_all(&home).unwrap();
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&base, fs::Permissions::from_mode(0o700)).unwrap();
        fs::set_permissions(&home, fs::Permissions::from_mode(0o755)).unwrap();
        let path = base.join("home.engine-fallbacks.jsonl");
        assert_eq!(record_path(&home, FALLBACKS), Some(path.clone()));
        assert_eq!(
            record_path(Path::new("rel"), FALLBACKS),
            Some(PathBuf::from("./rel.engine-fallbacks.jsonl"))
        );
        record(&home, "status", "unported");
        assert!(!path.exists(), "a shared home gets no record");
        fs::set_permissions(&home, fs::Permissions::from_mode(0o700)).unwrap();
        fs::set_permissions(&base, fs::Permissions::from_mode(0o777)).unwrap();
        record(&home, "status", "unported");
        assert!(!path.exists(), "a parent others can write gets no record");
        fs::set_permissions(&base, fs::Permissions::from_mode(0o700)).unwrap();
        record(&home, "status", "unported");
        record(&home, "bad op", "inexact");
        let text = fs::read_to_string(&path).unwrap();
        let lines: Vec<Value> = text
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        assert_eq!(lines.len(), 2);
        assert_eq!(lines[0]["op"], "status");
        assert_eq!(lines[0]["reason"], "unported");
        assert_eq!(lines[1]["op"], "?");
        let keys: Vec<&String> = lines[1].as_object().unwrap().keys().collect();
        assert_eq!(keys, ["at", "op", "reason", "release"]);
        assert_eq!(fs::metadata(&path).unwrap().mode() & 0o777, 0o600);
        assert_eq!(
            fs::read_dir(&home).unwrap().count(),
            0,
            "nothing in the home"
        );
        fs::remove_dir_all(&base).unwrap();
    }
}
