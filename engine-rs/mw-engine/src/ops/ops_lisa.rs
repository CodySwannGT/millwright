//! Port of `engine/ops_lisa.py`: Lisa discovery, conservative file ownership and single-writer
//! transfer. Helper module of `ops` (`project.migrate`, `migration.callback`); it owns no
//! operations in `operations.py`.
//!
//! `knowledge` is routed to Python: `project.migrate` hands an apply, resume or rollback to
//! Python before its first effect, as each adopts or reindexes (`knowledge::index_ready` stays
//! as the guard inside `align`). The migration ticket comes from `work::submit`. `project.adopt` goes through
//! `crate::call`, which hands the request to Python while adoption's own calls are pending.
//!
//! Differences that only a concurrent change can show: Python reads a file of the checkout again
//! each time the quality inventory or the version evidence asks for it (`ProjectInputs`); Rust
//! reads each file once, checks it against the first scan as Python does, and keeps the bytes for
//! the rest of the observation. Rust also reads every scanned file for the inventory, where Python
//! reads only those the inventory opens, so a file that changes during the scan and that Python
//! never reads again gives `PLAN_DRIFT` here.
//!
//! JSON that Rust cannot hold exactly (`NaN`, integers beyond 64 bits, very deep nesting) in
//! `.lisa/records.json`, plugin registrations or the control file goes to Python (FALLBACK);
//! those are read while observing, before any effect of a plan that was observed the same way.
//! `compare` reports `time.monotonic()` durations, which are never reproducible.

use super::delivery_checks::{RUNTIME, tar};
use super::ops_controls::{Authority, initial, supported, swap};
use super::ops_lisa_versions::{GATE_CONFIG, GATE_HOLD, LEVELS, installation, realpath};
use super::ops_writer::{pathlib_str, write};
use super::quality_inventory::inventory;
use crate::py;
use crate::pylib::json::{self as pyjson, J};
use crate::pylib::re::Regex;
use crate::pylib::text;
use mw_core::{canonical, digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, now, require};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::ffi::OsString;
use std::io::{Read, Write};
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::LazyLock;
use std::time::{Duration, Instant};

/// `TEMPLATES`: path, template name in `examples/lisa/templates`, replacement bytes.
pub const TEMPLATES: &[(&str, &str, &[u8])] = &[
    (
        ".husky/pre-push",
        "husky",
        b"#!/bin/sh\nset -eu\nsh .husky/pre-push.local\n",
    ),
    (
        "lefthook.yml",
        "lefthook",
        b"extends:\n  - lefthook-local.yml\n",
    ),
    (
        "package.json",
        "install",
        b"{\"name\":\"portal\",\"scripts\":{},\"devDependencies\":{}}\n",
    ),
    (".github/workflows/lisa.yml", "workflow", b""),
];
pub const NODE: &str =
    "node@sha256:5ec23b7c622b00547753bc6ffd78085dd868a68aeb41c8e0a1418f033e13d96d";
pub const RUBY: &str =
    "ruby@sha256:65680693964528b522a38d85ec5065538c7ab9e75268802aab9770f39ee56de0";

static REGISTRATION: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[@A-Za-z0-9./_+-]{1,120}"));
static ASSIGN: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r#"(\w+)=["']?([a-zA-Z0-9_./-]+)["']?"#));
static VARIABLE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\$\{?(\w+)\}?"));
static DYNAMIC: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\$[a-zA-Z_{(]|`|\beval\b"));
static LISA_CALL: LazyLock<Regex> = LazyLock::new(|| Regex::icase(r"/lisa(?:/|@)"));
static GUIDANCE_DIRS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(
        r"(?:^|/)(?:\.(?:agents|claude|codex|cursor|gemini|opencode)|\.github/(?:agents|instructions|prompts|skills|hooks))/",
    )
});
static TOKEN: LazyLock<Regex> =
    LazyLock::new(|| Regex::bytes(r"(?<![A-Za-z0-9])lisa(?:Managed)?(?![A-Za-z0-9])", true));
/// `(?im)^(filter\.|include|core\.sshcommand|diff\.|merge\.)`: `^` under MULTILINE is the start or
/// the position after a newline.
static DANGEROUS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(r"(?:\A|(?<=\n))(filter\.|include|core\.sshcommand|diff\.|merge\.)")
});
/// `(?m)^\s*(?:-\s*)?uses:\s*['"]?([\w./-]+@[\w./-]+)['"]?(?=\s|$)`: under MULTILINE `^` follows a
/// newline and `$` precedes one, which `\s` already covers.
static USES: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(?:\A|(?<=\n))\s*(?:-\s*)?uses:\s*['"]?([\w./-]+@[\w./-]+)['"]?(?=\s|\Z)"#)
});
static FULL_SHA: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[a-fA-F0-9]{40}"));
static WORD: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[a-zA-Z0-9_./-]+"));
static CALLER: LazyLock<Regex> = LazyLock::new(|| Regex::bytes(r"(?i)\blisa\b", false));

const GUIDANCE_NAMES: &[&str] = &[
    "agents.md",
    "agents.override.md",
    "claude.md",
    "claude.local.md",
    "gemini.md",
    "copilot-instructions.md",
    ".cursorrules",
    "skill.md",
    "opencode.json",
    "opencode.jsonc",
    ".mcp.json",
    ".claude.json",
];

fn template(rel: &str) -> Option<(&'static str, &'static [u8])> {
    TEMPLATES
        .iter()
        .find(|(k, _, _)| *k == rel)
        .map(|(_, name, bytes)| (*name, *bytes))
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn canon(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

fn os(e: std::io::Error) -> Error {
    py::os_error(&e)
}

// ---- pathlib on POSIX -------------------------------------------------------------------------

/// `str(Path(s))`.
fn pstr(s: &str) -> String {
    pathlib_str(s)
}

/// `str(Path(a) / b)`.
fn join(a: &str, b: &str) -> String {
    if b.starts_with('/') {
        return pstr(b);
    }
    let a = pstr(a);
    if a == "." {
        return pstr(b);
    }
    if a.ends_with('/') {
        // `/` and `//`, the only normalized paths that end with a separator.
        pstr(&format!("{a}{b}"))
    } else {
        pstr(&format!("{a}/{b}"))
    }
}

/// `str(Path(s).parent)`.
fn parent(s: &str) -> String {
    let s = pstr(s);
    match s.rfind('/') {
        None => ".".into(),
        Some(0) => "/".into(),
        Some(1) if s.starts_with("//") => "//".into(),
        Some(i) => s[..i].to_string(),
    }
}

/// `Path(s).name`.
fn name(s: &str) -> String {
    let s = pstr(s);
    match s.rfind('/') {
        Some(i) => s[i + 1..].to_string(),
        None if s == "." => String::new(),
        None => s,
    }
}

/// The anchor and parts of a normalized path.
fn parts(s: &str) -> (String, Vec<String>) {
    let s = pstr(s);
    let root = if s.starts_with("//") && !s.starts_with("///") {
        "//"
    } else if s.starts_with('/') {
        "/"
    } else {
        ""
    };
    let rest: Vec<String> = s[root.len()..]
        .split('/')
        .filter(|p| !p.is_empty() && *p != ".")
        .map(str::to_string)
        .collect();
    (root.to_string(), rest)
}

/// `Path(a).is_relative_to(b)`.
fn relative_to(a: &str, b: &str) -> bool {
    let (ra, pa) = parts(a);
    let (rb, pb) = parts(b);
    ra == rb && pa.len() >= pb.len() && pa[..pb.len()] == pb[..]
}

/// `str(Path(a).relative_to(b))` for `a` inside `b`.
fn relative(a: &str, b: &str) -> String {
    let (_, pa) = parts(a);
    let (_, pb) = parts(b);
    let rest = &pa[pb.len().min(pa.len())..];
    if rest.is_empty() {
        ".".into()
    } else {
        rest.join("/")
    }
}

/// `str(Path(s).resolve())`.
fn resolve(s: &str) -> Result<String, Error> {
    py::path_arg(s)?;
    Ok(pstr(&realpath(&pstr(s))?))
}

fn exists(s: &str) -> bool {
    !s.contains('\0') && std::fs::metadata(s).is_ok()
}

fn is_file(s: &str) -> bool {
    !s.contains('\0') && std::fs::metadata(s).is_ok_and(|m| m.is_file())
}

fn is_dir(s: &str) -> bool {
    !s.contains('\0') && std::fs::metadata(s).is_ok_and(|m| m.is_dir())
}

fn is_symlink(s: &str) -> bool {
    !s.contains('\0') && std::fs::symlink_metadata(s).is_ok_and(|m| m.file_type().is_symlink())
}

fn read_bytes(s: &str) -> Result<Vec<u8>, Error> {
    py::path_arg(s)?;
    std::fs::read(s).map_err(os)
}

/// `os.access(path, os.X_OK)`.
fn executable(s: &str) -> bool {
    use std::os::unix::ffi::OsStrExt;
    let Ok(name) = std::ffi::CString::new(Path::new(s).as_os_str().as_bytes()) else {
        return false;
    };
    // SAFETY: `name` is a valid C string for the duration of the call.
    #[allow(unsafe_code)]
    let r = unsafe { libc::access(name.as_ptr(), libc::X_OK) };
    r == 0
}

/// A path value the way `Path(value)` takes it: text only.
fn path_value(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

/// A file name from the file system, which JSON can hold only when it is UTF-8.
fn utf8(name: OsString) -> Result<String, Error> {
    name.into_string()
        .map_err(|_| Error::new(FALLBACK, "file name outside UTF-8"))
}

// ---- processes --------------------------------------------------------------------------------

struct Completed {
    code: i64,
    stdout: Vec<u8>,
    stderr: Vec<u8>,
}

/// `subprocess.run(argv, input=input, env=env, capture_output=capture, timeout=timeout)`. Without
/// input the child inherits standard input; without capture it inherits standard error.
fn run(
    argv: &[OsString],
    input: Option<&[u8]>,
    env: Option<&[(&str, OsString)]>,
    timeout: Option<u64>,
    capture_stderr: bool,
) -> Result<Completed, Error> {
    use std::os::unix::process::ExitStatusExt;
    let mut command = Command::new(&argv[0]);
    command.args(&argv[1..]);
    if let Some(env) = env {
        command.env_clear();
        for (k, v) in env {
            command.env(k, v);
        }
    }
    command.stdin(if input.is_some() {
        Stdio::piped()
    } else {
        Stdio::inherit()
    });
    command.stdout(Stdio::piped());
    command.stderr(if capture_stderr {
        Stdio::piped()
    } else {
        Stdio::inherit()
    });
    let mut child = command.spawn().map_err(os)?;
    let writer = match (input, child.stdin.take()) {
        (Some(data), Some(mut pipe)) => {
            let data = data.to_vec();
            // A child may exit without reading its input; Python ignores the broken pipe too.
            Some(std::thread::spawn(move || {
                let _ = pipe.write_all(&data);
            }))
        }
        _ => None,
    };
    let reader = |pipe: Option<Box<dyn Read + Send>>| {
        std::thread::spawn(move || {
            let mut buf = Vec::new();
            if let Some(mut p) = pipe {
                let _ = p.read_to_end(&mut buf);
            }
            buf
        })
    };
    let out = reader(
        child
            .stdout
            .take()
            .map(|p| Box::new(p) as Box<dyn Read + Send>),
    );
    let err = reader(
        child
            .stderr
            .take()
            .map(|p| Box::new(p) as Box<dyn Read + Send>),
    );
    let deadline = timeout.map(|t| Instant::now() + Duration::from_secs(t));
    let status = loop {
        if let Some(status) = child.try_wait().map_err(os)? {
            break status;
        }
        if deadline.is_some_and(|d| Instant::now() >= d) {
            let _ = child.kill();
            let _ = child.wait();
            if let Some(w) = writer {
                let _ = w.join();
            }
            let _ = out.join();
            let _ = err.join();
            return Err(Error::raised("TimeoutExpired"));
        }
        std::thread::sleep(Duration::from_millis(5));
    };
    if let Some(w) = writer {
        let _ = w.join();
    }
    let stdout = out.join().unwrap_or_default();
    let stderr = err.join().unwrap_or_default();
    let code = match status.code() {
        Some(c) => i64::from(c),
        None => -i64::from(status.signal().unwrap_or(0)),
    };
    Ok(Completed {
        code,
        stdout,
        stderr,
    })
}

fn argv(items: &[&str]) -> Vec<OsString> {
    items.iter().map(OsString::from).collect()
}

/// `subprocess.check_output(argv, input=input)`.
fn check_output(items: &[&str], input: Option<&[u8]>) -> Result<Vec<u8>, Error> {
    let r = run(&argv(items), input, None, None, false)?;
    if r.code != 0 {
        return Err(Error::raised("CalledProcessError"));
    }
    Ok(r.stdout)
}

/// `git(p, *args, data=None, index=None, raw=True)`: the raw standard output.
fn git_raw(
    p: &str,
    args: &[&str],
    data: Option<&[u8]>,
    index: Option<&str>,
) -> Result<Vec<u8>, Error> {
    let path = std::env::var_os("PATH").ok_or_else(|| Error::raised("KeyError"))?;
    let mut env: Vec<(&str, OsString)> = vec![
        ("PATH", path),
        ("HOME", "/dev/null".into()),
        ("GIT_CONFIG_NOSYSTEM", "1".into()),
        ("GIT_OPTIONAL_LOCKS", "0".into()),
        ("GIT_TERMINAL_PROMPT", "0".into()),
        ("GIT_AUTHOR_NAME", "Millwright".into()),
        ("GIT_AUTHOR_EMAIL", "migration@example.invalid".into()),
        ("GIT_COMMITTER_NAME", "Millwright".into()),
        ("GIT_COMMITTER_EMAIL", "migration@example.invalid".into()),
    ];
    if let Some(index) = index.filter(|i| !i.is_empty()) {
        env.push(("GIT_INDEX_FILE", index.into()));
    }
    let mut items: Vec<&str> = vec![
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.untrackedCache=false",
        "-c",
        "core.pager=cat",
        "-c",
        "commit.gpgSign=false",
        "-C",
        p,
    ];
    items.extend_from_slice(args);
    if items.iter().any(|a| a.contains('\0')) {
        return Err(Error::raised("ValueError"));
    }
    let r = run(&argv(&items), data, Some(&env), Some(20), true)?;
    require(
        r.code == 0,
        "GIT_INSPECTION_FAILED",
        args.first().copied().unwrap_or_default(),
    )?;
    Ok(r.stdout)
}

/// `git(p, *args)`: standard output decoded and stripped.
fn git(p: &str, args: &[&str]) -> Result<String, Error> {
    git_data(p, args, None, None)
}

fn git_data(
    p: &str,
    args: &[&str],
    data: Option<&[u8]>,
    index: Option<&str>,
) -> Result<String, Error> {
    let out = git_raw(p, args, data, index)?;
    Ok(py::strip(py::decode(&out)?).to_string())
}

// ---- reading ----------------------------------------------------------------------------------

/// `read(p)`: a small regular JSON file, or `{}`.
fn read(p: &str) -> Result<Value, Error> {
    if exists(p) && !is_symlink(p) && std::fs::metadata(p).map_err(os)?.len() < 1024 * 1024 {
        let data = read_bytes(p)?;
        return match py::json::loads(&data) {
            Ok(v) => Ok(v),
            Err(py::json::Loads::Invalid(_)) => Ok(json!({})),
            Err(py::json::Loads::Unrepresentable) => {
                Err(Error::new(FALLBACK, "JSON outside Rust's exact range"))
            }
        };
    }
    Ok(json!({}))
}

/// `inputs(root, sources)`: only owner-named exports. Never walk the user's home or follow Git
/// includes.
fn inputs(root: &str, sources: &Value) -> Result<Map<String, Value>, Error> {
    const ALLOWED: &[&str] = &["global_git", "plugins", "receipt", "templates"];
    let valid = sources
        .as_object()
        .is_some_and(|m| m.keys().all(|k| ALLOWED.contains(&k.as_str())));
    require(valid, "INVALID_SOURCES", "")?;
    let empty = json!({});
    let templates = sources.get("templates").unwrap_or(&empty);
    let valid = templates
        .as_object()
        .is_some_and(|m| m.keys().all(|k| template(k).is_some()));
    require(valid, "INVALID_TEMPLATE", "")?;
    let mut files: Vec<(String, Value)> = Vec::new();
    for (k, v) in sources.as_object().into_iter().flatten() {
        if k != "templates" {
            files.push((k.clone(), v.clone()));
        }
    }
    for (k, v) in templates.as_object().into_iter().flatten() {
        match files.iter_mut().find(|(n, _)| n == k) {
            Some(slot) => slot.1 = v.clone(),
            None => files.push((k.clone(), v.clone())),
        }
    }
    let mut hashes = Map::new();
    for (name, value) in files {
        let path = pstr(path_value(&value)?);
        let ok = path.starts_with('/')
            && resolve(&path)? == path
            && !relative_to(&path, root)
            && is_file(&path)
            && std::fs::metadata(&path).map_err(os)?.len() < 1024 * 1024;
        require(ok, "INVALID_SOURCE", &name)?;
        hashes.insert(name, json!(sha256_hex(&read_bytes(&path)?)));
    }
    Ok(hashes)
}

fn registrations(path: &str, unknown: &mut Vec<String>) -> Result<Value, Error> {
    let data = read(path)?;
    if let Value::Object(m) = &data
        && !m.is_empty()
        && m.keys().all(|k| k == "scoped" || k == "shared")
    {
        let valid = m.values().all(|v| {
            v.as_array().is_some_and(|items| {
                items.iter().all(|x| {
                    x.as_str()
                        .is_some_and(|s| REGISTRATION.fullmatch(s).is_some())
                })
            })
        });
        if valid {
            if m.get("scoped").is_some_and(py::truthy) {
                unknown.push("active project plugin registration".into());
            }
            return Ok(data);
        }
    }
    unknown.push("unresolved plugin registrations".into());
    Ok(json!({}))
}

/// A historical file requires both independent byte identity and understood behavior. Only
/// annotation drift of the shipped shell and YAML wrappers.
fn compatible(rel: &str, template: &[u8], data: &[u8]) -> bool {
    if rel != ".husky/pre-push" && rel != "lefthook.yml" {
        return false;
    }
    fn body(b: &[u8]) -> Vec<&[u8]> {
        b.split(|c| *c == b'\n')
            .filter(|line| !line.starts_with(b"# "))
            .collect()
    }
    body(template) == body(data)
}

/// `literal_calls(rel, data, unknown)`: follow simple local shell aliases. Hold dynamic commands
/// instead of evaluating them. (Python yields lazily; its caller adds nothing to `unknown` while
/// iterating, and `observe` reports `unknown` sorted, so the eager list is the same.)
fn literal_calls(rel: &str, data: &[u8], unknown: &mut Vec<String>) -> Vec<(usize, String)> {
    let mut variables: HashMap<String, String> = HashMap::new();
    let shell = rel.starts_with(".husky/")
        || rel.ends_with(".sh")
        || rel == "checks/push"
        || data.starts_with(b"#!/bin/sh")
        || data.starts_with(b"#!/usr/bin/env bash");
    let decoded = String::from_utf8_lossy(data);
    let mut out = Vec::new();
    for (i, line) in py::splitlines(&decoded).into_iter().enumerate() {
        let n = i + 1;
        let mut text = py::strip(line).to_string();
        if text.is_empty() || text.starts_with('#') {
            continue;
        }
        if shell {
            if let Some(m) = ASSIGN.fullmatch(&text) {
                variables.insert(m.get(1).to_string(), m.get(2).to_string());
                continue;
            }
            let mut replaced = String::new();
            let mut last = 0;
            for m in VARIABLE.finditer(&text) {
                replaced.push_str(&text[last..m.start()]);
                match variables.get(m.get(1)) {
                    Some(v) => replaced.push_str(v),
                    None => replaced.push_str(m.as_str()),
                }
                last = m.end();
            }
            replaced.push_str(&text[last..]);
            text = replaced;
            if DYNAMIC.is_match(&text) {
                unknown.push(format!("dynamic caller:{rel}:{n}"));
            }
        }
        out.push((n, text));
    }
    out
}

/// `ProjectInputs`: hashes for the whole checkout; inputs are loaded on request, bound to the
/// first scan.
struct Snapshot {
    root: String,
    cache: HashMap<String, Vec<u8>>,
}

impl Snapshot {
    fn get(&mut self, files: &Map<String, Value>, key: &str) -> Result<Vec<u8>, Error> {
        let row = files.get(key).ok_or_else(|| Error::raised("KeyError"))?;
        let expected = py::item(row, "sha256")?.clone();
        if let Some(data) = self.cache.get(key) {
            return Ok(data.clone());
        }
        let path = join(&self.root, key);
        require(resolve(&path)? == path && is_file(&path), "PLAN_DRIFT", key)?;
        let data = read_bytes(&path)?;
        require(json!(sha256_hex(&data)) == expected, "PLAN_DRIFT", key)?;
        self.cache.insert(key.to_string(), data.clone());
        Ok(data)
    }

    /// Every file, in the scan's order.
    fn all(&mut self, files: &Map<String, Value>) -> Result<Vec<(String, Vec<u8>)>, Error> {
        let mut out = Vec::new();
        for key in files.keys() {
            out.push((key.clone(), self.get(files, key)?));
        }
        Ok(out)
    }
}

pub fn lisa_call(r: &str) -> bool {
    LISA_CALL.is_match(r)
}

/// `guidance_lines(rel, snapshot)`: auto-loaded agent instructions can reactivate Lisa without a
/// shell or workflow call. Only locations are reported.
fn guidance_lines(
    rel: &str,
    snapshot: &mut Snapshot,
    files: &Map<String, Value>,
) -> Result<Option<Value>, Error> {
    let lowered = text::lower(&name(rel));
    if !GUIDANCE_NAMES.contains(&lowered.as_str()) && !GUIDANCE_DIRS.is_match(rel) {
        return Ok(None);
    }
    let data = snapshot.get(files, rel)?;
    let (mut count, mut lines) = (0usize, Vec::new());
    for (i, line) in bytes_splitlines(&data).into_iter().enumerate() {
        if TOKEN.search_bytes(line) {
            count += 1;
            if lines.len() < 32 {
                lines.push(i + 1);
            }
        }
    }
    if count > 0 || TOKEN.search_bytes(rel.as_bytes()) {
        return Ok(Some(json!({"count": count, "lines": lines})));
    }
    Ok(None)
}

/// `bytes.splitlines()`: `\n`, `\r` and `\r\n` end lines.
fn bytes_splitlines(b: &[u8]) -> Vec<&[u8]> {
    let mut out = Vec::new();
    let (mut start, mut i) = (0, 0);
    while i < b.len() {
        match b[i] {
            b'\n' => {
                out.push(&b[start..i]);
                i += 1;
                start = i;
            }
            b'\r' => {
                out.push(&b[start..i]);
                i += if b.get(i + 1) == Some(&b'\n') { 2 } else { 1 };
                start = i;
            }
            _ => i += 1,
        }
    }
    if start < b.len() {
        out.push(&b[start..]);
    }
    out
}

/// `hashlib.file_digest(open(path, "rb"), "sha256").hexdigest()`.
fn file_digest(path: &str) -> Result<String, Error> {
    let mut f = std::fs::File::open(path).map_err(os)?;
    let mut h = Sha256::new();
    let mut buf = vec![0u8; 1 << 18];
    loop {
        let n = f.read(&mut buf).map_err(os)?;
        if n == 0 {
            break;
        }
        h.update(&buf[..n]);
    }
    Ok(h.finalize().iter().map(|b| format!("{b:02x}")).collect())
}

/// `observe(p, control, sources=None, *, transferring=())`.
pub fn observe(
    c: &mut Store,
    p: &str,
    mut control: Option<&mut Authority>,
    sources: Option<&Value>,
    transferring: &[String],
) -> Result<Value, Error> {
    let p = pstr(p);
    require(exists(&join(&p, ".git")), "NOT_GIT_ROOT", "")?;
    let common = pstr(&git(
        &p,
        &["rev-parse", "--path-format=absolute", "--git-common-dir"],
    )?);
    let head = git(&p, &["rev-parse", "HEAD"])?;
    let index = git(&p, &["ls-files", "-s", "-z"])?;
    let mut tracked: HashMap<String, String> = HashMap::new();
    for s in index.split('\0') {
        if let Some((_, path)) = s.split_once('\t') {
            let oid = py::split(s)
                .get(1)
                .map(|x| x.to_string())
                .ok_or_else(|| Error::raised("IndexError"))?;
            tracked.insert(path.to_string(), oid);
        }
    }
    let sources = match sources {
        Some(s) if py::truthy(s) => s.clone(),
        _ => json!({}),
    };
    let mut unknown: Vec<String> = Vec::new();
    let source_hashes = inputs(&p, &sources)?;
    let source_map = sources.as_object().cloned().unwrap_or_default();
    let mut plugins = Map::new();
    if let Some(v) = source_map.get("plugins") {
        plugins.insert(
            "global".into(),
            registrations(&pstr(path_value(v)?), &mut unknown)?,
        );
    }
    let mut config = git(&p, &["config", "--local", "--no-includes", "--list"])?;
    if let Some(v) = source_map.get("global_git") {
        let file = path_value(v)?;
        let inherited = git(&p, &["config", "--file", file, "--no-includes", "--list"])?;
        config = format!("{inherited}\n{config}");
    }
    let dangerous = DANGEROUS.is_match(&config);
    let hooks = py::splitlines(&config)
        .into_iter()
        .rev()
        .find(|s| s.starts_with("core.hookspath="))
        .map(|s| {
            s.split_once('=')
                .map(|x| x.1)
                .unwrap_or_default()
                .to_string()
        })
        .unwrap_or_else(|| ".git/hooks".into());
    let mut files: Map<String, Value> = Map::new();
    let mut templates = Map::new();
    if let Some(Value::Object(t)) = source_map.get("templates") {
        for k in t.keys() {
            templates.insert(k.clone(), json!("missing"));
        }
    }
    let mut snapshot = Snapshot {
        root: p.clone(),
        cache: HashMap::new(),
    };
    if dangerous {
        unknown.push("inherited configuration".into());
    }
    let mut calls: Vec<(String, Vec<String>)> = Vec::new();
    let mut workflows = Map::new();
    let mut guidance = Map::new();
    let template_dir = c.root.join("examples/lisa/templates");
    // os.walk(p), top-down, without following linked directories.
    let mut stack: Vec<String> = vec![p.clone()];
    while let Some(top) = stack.pop() {
        let Ok(entries) = std::fs::read_dir(&top) else {
            continue;
        };
        let (mut dirs, mut names) = (Vec::new(), Vec::new());
        let mut failed = false;
        for entry in entries {
            let Ok(entry) = entry else {
                failed = true;
                break;
            };
            let entry_name = utf8(entry.file_name())?;
            let path = join(&top, &entry_name);
            if is_dir(&path) {
                dirs.push(entry_name);
            } else {
                names.push(entry_name);
            }
        }
        if failed {
            continue;
        }
        dirs.retain(|d| !matches!(d.as_str(), ".git" | "node_modules" | "vendor" | ".bundle"));
        for d in &dirs {
            let path = join(&top, d);
            if is_symlink(&path) {
                unknown.push(format!("linked directory:{}", relative(&path, &p)));
            }
        }
        for entry_name in names {
            let f = join(&top, &entry_name);
            let rel = relative(&f, &p);
            if rel == ".git" {
                continue;
            }
            if is_symlink(&f) || !is_file(&f) {
                unknown.push(rel);
                continue;
            }
            let known = template(&rel);
            let mut data: Vec<u8> = Vec::new();
            let d = if known.is_some() || rel.contains("workflow") {
                data = read_bytes(&f)?;
                sha256_hex(&data)
            } else {
                file_digest(&f)?
            };
            let mut cls = "project";
            if let Some((tname, replacement)) = known {
                let tpl = std::fs::read(template_dir.join(tname)).map_err(os)?;
                cls = if tpl == data { "managed" } else { "modified" };
                if templates.contains_key(&rel) {
                    let matched = source_hashes.get(&rel) == Some(&json!(d));
                    templates.insert(
                        rel.clone(),
                        json!(if matched { "exact" } else { "different" }),
                    );
                    if !matched {
                        cls = "modified";
                        if !transferring.contains(&rel) || data != replacement {
                            unknown.push(format!("template mismatch:{rel}"));
                        }
                    } else if tpl == data || compatible(&rel, &tpl, &data) {
                        cls = "managed";
                    } else {
                        cls = "unknown";
                        unknown.push(format!("unsupported template:{rel}"));
                    }
                }
                if cls == "managed" {
                    let dirty = match tracked.get(&rel) {
                        None => true,
                        Some(oid) => {
                            *oid != git(&p, &["hash-object", "--no-filters", &rel])?
                                || py::split(&git(&p, &["ls-tree", "HEAD", "--", &rel])?)
                                    .get(2)
                                    .copied()
                                    != Some(oid.as_str())
                        }
                    };
                    if dirty {
                        unknown.push(format!("dirty:{rel}"));
                    }
                }
                if cls == "modified" && data.to_ascii_lowercase().windows(4).any(|w| w == b"lisa") {
                    unknown.push(format!("edited:{rel}"));
                }
            } else if text::lower(&rel).contains("lisa") {
                cls = "unknown";
            }
            if rel.ends_with(".local") || rel.contains("-local.") {
                cls = "overlay";
            }
            if [
                "hook",
                "husky",
                "workflow",
                "package.json",
                "settings",
                "plugin",
                "schedule",
                "checks/",
            ]
            .iter()
            .any(|x| rel.contains(x))
            {
                match calls.iter_mut().find(|(k, _)| *k == rel) {
                    Some(slot) => slot.1.clear(),
                    None => calls.push((rel.clone(), Vec::new())),
                }
                if rel.contains("workflow") {
                    let decoded = String::from_utf8_lossy(&data);
                    let refs: Vec<String> = USES
                        .findall(&decoded)
                        .into_iter()
                        .map(str::to_string)
                        .collect();
                    for r in &refs {
                        let last = r.rsplit('@').next().unwrap_or_default();
                        if lisa_call(r) && FULL_SHA.fullmatch(last).is_none() {
                            unknown.push(format!("mutable Lisa workflow:{rel}"));
                        }
                    }
                    workflows.insert(rel.clone(), json!(refs));
                }
            }
            let managed = cls == "managed";
            let mode = std::fs::metadata(&f).map_err(os)?.permissions().mode() & 0o777;
            let replacement = match known {
                Some((_, bytes)) if managed => json!(sha256_hex(bytes)),
                _ => Value::Null,
            };
            files.insert(
                rel.clone(),
                json!({
                    "sha256": d,
                    "ownership": cls,
                    "tracked": tracked.contains_key(&rel),
                    "mode": mode,
                    "action": if managed { "replace" } else { "retain" },
                    "replacement": replacement,
                    "inverse": if managed { json!(d) } else { Value::Null },
                }),
            );
            if let Some(evidence) = guidance_lines(&rel, &mut snapshot, &files)? {
                guidance.insert(rel.clone(), evidence);
                unknown.push(format!("Lisa guidance:{rel}"));
            }
        }
        for d in dirs.iter().rev() {
            let path = join(&top, d);
            if !is_symlink(&path) {
                stack.push(path);
            }
        }
    }
    for (path, matched) in &templates {
        let replacement = template(path).map(|t| t.1).unwrap_or_default();
        if matched == "missing" && (!transferring.contains(path) || !replacement.is_empty()) {
            unknown.push(format!("missing template:{path}"));
        }
    }
    // Trace local filenames in execution order across nested scripts. Only report identifiers and
    // line numbers, never arbitrary command text or environment values.
    let mut edges = Vec::new();
    let mut pending: Vec<String> = calls.iter().map(|(k, _)| k.clone()).collect();
    let mut i = 0;
    while i < pending.len() {
        let rel = pending[i].clone();
        i += 1;
        let data = snapshot.get(&files, &rel)?;
        if files[&rel]["ownership"] != json!("managed")
            && rel != ".lisa/plugins.json"
            && CALLER.search_bytes(&data)
        {
            unknown.push(format!("caller:{rel}"));
        }
        for (n, line) in literal_calls(&rel, &data, &mut unknown) {
            for token in WORD.finditer(&line) {
                let token = token.as_str();
                let name = token.strip_prefix("./").unwrap_or(token);
                let local = join(&parent(&rel), name);
                let target = [name, local.as_str()]
                    .into_iter()
                    .find(|k| files.contains_key(*k) && *k != rel)
                    .map(str::to_string);
                let entry = calls
                    .iter()
                    .position(|(k, _)| *k == rel)
                    .expect("traced files have calls");
                if let Some(target) = target {
                    calls[entry].1.push(target.clone());
                    edges.push(json!({"source": rel, "target": target, "line": n}));
                    if !calls.iter().any(|(k, _)| *k == target) {
                        calls.push((target.clone(), Vec::new()));
                        pending.push(target);
                    }
                } else if matches!(name, "lisa" | "postinstall" | "global-lisa" | "push") {
                    calls[entry].1.push(name.to_string());
                }
            }
        }
    }
    let mut controls = json!({});
    if let Some(authority) = control.as_deref_mut() {
        match authority.read(c) {
            Ok(v) => controls = v,
            Err(e) if py::is_error(&e) => unknown.push(e.code.clone()),
            Err(e) => return Err(e),
        }
    }
    if !initial(&controls) {
        unknown.push("unverifiable writer".into());
        if !supported(&controls) {
            controls = json!({});
        }
    }
    let field = |k: &str| controls.get(k).is_some_and(py::truthy);
    if ["leases", "callbacks", "pending_releases"]
        .iter()
        .any(|k| field(k))
    {
        unknown.push("undrained external effects".into());
    }
    let local = control.as_ref().is_none_or(|a| a.local);
    if !git(&p, &["remote"])?.is_empty() && local {
        unknown.push("remote protections require provider fencing".into());
    }
    if local && field("routes") {
        unknown.push("unverified external routes".into());
    }
    let common_hooks = join(&common, "hooks");
    let mut effective = if hooks != ".git/hooks" {
        pstr(&hooks)
    } else {
        common_hooks.clone()
    };
    if !effective.starts_with('/') {
        effective = join(&p, &effective);
    }
    if !relative_to(&resolve(&effective)?, &p) && effective != common_hooks {
        unknown.push("external hooks path".into());
    }
    let mut hook_files = Map::new();
    if is_dir(&effective)
        && !is_symlink(&effective)
        && (effective == common_hooks || relative_to(&resolve(&effective)?, &p))
    {
        let mut entries = Vec::new();
        for entry in std::fs::read_dir(&effective).map_err(os)? {
            entries.push(utf8(entry.map_err(os)?.file_name())?);
        }
        entries.sort();
        for entry_name in entries {
            if entry_name.ends_with(".sample") {
                continue;
            }
            let f = join(&effective, &entry_name);
            if is_symlink(&f) || !is_file(&f) {
                unknown.push(format!("unresolved hook:{entry_name}"));
                continue;
            }
            let x = executable(&f);
            hook_files.insert(
                entry_name.clone(),
                json!({"sha256": sha256_hex(&read_bytes(&f)?), "executable": x}),
            );
            if effective == common_hooks && executable(&f) {
                unknown.push(format!("unmanaged git hook:{entry_name}"));
            }
        }
    }
    if is_symlink(&effective) {
        unknown.push("linked hooks directory".into());
    }
    if files.contains_key(".lisa/plugins.json") {
        plugins.insert(
            "local".into(),
            registrations(&join(&p, ".lisa/plugins.json"), &mut unknown)?,
        );
    }
    let everything = snapshot.all(&files)?;
    let versions = installation(Path::new(&p), &everything, &source_map, &mut unknown)?;
    if !files.contains_key(".husky/pre-push") && !files.contains_key("lefthook.yml") {
        unknown.push("no supported layer".into());
    }
    let mut history = if files.contains_key(".lisa/records.json") {
        read(&join(&p, ".lisa/records.json"))?
    } else {
        json!([])
    };
    if !history.is_array() {
        unknown.push("unreadable history".into());
        history = json!([]);
    }
    let mut records: Vec<Value> = Vec::new();
    for r in history.as_array().into_iter().flatten() {
        if let Value::Object(m) = r {
            let mut row = Map::new();
            for k in ["id", "state", "channel", "links", "date", "type"] {
                if let Some(v) = m.get(k) {
                    row.insert(k.into(), v.clone());
                }
            }
            row.insert("source".into(), json!(".lisa/records.json"));
            row.insert("position".into(), json!(records.len()));
            row.insert("sha256".into(), json!(hash(r)?));
            records.push(Value::Object(row));
        }
    }
    if [".npmrc", "binding.gyp", "npm-shrinkwrap.json"]
        .iter()
        .any(|f| files.contains_key(*f))
    {
        unknown.push("unresolved install configuration".into());
    }
    let quality = inventory(&everything.iter().cloned().collect::<BTreeMap<_, _>>());
    let mut out = Map::new();
    out.insert("root".into(), json!(p));
    out.insert("sources".into(), sources.clone());
    out.insert("source_hashes".into(), Value::Object(source_hashes));
    out.insert("templates".into(), Value::Object(templates));
    out.insert("plugins".into(), Value::Object(plugins));
    out.insert("shared_owner".into(), json!(hash(&json!(common))?));
    out.insert("common".into(), json!(common));
    out.insert("head".into(), json!(head));
    out.insert("files".into(), Value::Object(files));
    out.insert("quality".into(), quality);
    out.insert("index".into(), json!(hash(&json!(index))?));
    out.insert("hooks".into(), json!(hooks));
    out.insert("hook_files".into(), Value::Object(hook_files));
    out.insert("edges".into(), Value::Array(edges));
    if let Value::Object(v) = versions {
        for (k, val) in v {
            out.insert(k, val);
        }
    }
    out.insert("config".into(), json!(hash(&json!(config))?));
    out.insert(
        "calls".into(),
        Value::Object(calls.into_iter().map(|(k, v)| (k, json!(v))).collect()),
    );
    out.insert("workflows".into(), Value::Object(workflows));
    if !guidance.is_empty() {
        out.insert("lisa_guidance".into(), Value::Object(guidance));
    }
    out.insert("records".into(), Value::Array(records));
    let lines = |s: String| -> Value { json!(py::splitlines(&s)) };
    out.insert(
        "worktrees".into(),
        lines(git(&p, &["worktree", "list", "--porcelain"])?),
    );
    out.insert(
        "stashes".into(),
        lines(git(&p, &["stash", "list", "--format=%H"])?),
    );
    out.insert(
        "branches".into(),
        lines(git(&p, &["branch", "--format=%(refname) %(objectname)"])?),
    );
    out.insert(
        "control".into(),
        control.as_ref().map_or(Value::Null, |a| a.spec.clone()),
    );
    out.insert("controls".into(), controls);
    let mut sorted: Vec<String> = unknown;
    sorted.sort();
    sorted.dedup();
    out.insert("unknown".into(), json!(sorted));
    Ok(Value::Object(out))
}

/// Files of a replay: path, mode and bytes in Python's dict order.
type Replay = Vec<(String, i64, Vec<u8>)>;

/// `compare(files)`: replay real local controls in a sealed container, on the original and on
/// each known failure.
fn compare(files: &Replay) -> Result<Value, Error> {
    let find = |k: &str| files.iter().find(|(n, _, _)| n == k).map(|(_, _, d)| d);
    let rails = find("lefthook.yml").is_some();
    let (image, command, failures): (&str, &str, Vec<(&str, &str, &str)>) = if rails {
        let lefthook = find("lefthook.yml").expect("checked");
        let wired = contains(lefthook, b"lefthook-local.yml")
            && contains(
                find("lefthook-local.yml").ok_or_else(|| Error::raised("KeyError"))?,
                b"run: sh checks/push",
            );
        require(wired, "UNWIRED", "")?;
        (
            RUBY,
            "sh checks/push",
            vec![
                ("app.rb", "TEST_PRIVATE=1", "leaked-test-token"),
                ("db/schema.rb", "", "bad-schema"),
                ("app.rb", "def active; false; end", "wrong-state"),
            ],
        )
    } else {
        (
            NODE,
            "sh .husky/pre-push",
            vec![
                ("dist/main.js", "", "missing-asset"),
                ("boot.ts", "throw Error(\"boot-failed\")", "boot-failed"),
            ],
        )
    };
    let mut result = Vec::new();
    let mut cases: Vec<Option<(&str, &str, &str)>> = vec![None];
    cases.extend(failures.into_iter().map(Some));
    for case in cases {
        let mut changed = files.clone();
        if let Some((key, value, _)) = case {
            match changed.iter_mut().find(|(n, _, _)| n == key) {
                Some(slot) => {
                    slot.1 = 0o644;
                    slot.2 = value.as_bytes().to_vec();
                }
                None => changed.push((key.to_string(), 0o644, value.as_bytes().to_vec())),
            }
        }
        let start = Instant::now();
        let script = format!("cd /tmp && tar xf - && {command}");
        let mut items: Vec<&str> = vec!["docker", "run", "--rm", "-i"];
        items.extend_from_slice(RUNTIME);
        items.extend_from_slice(&[image, "sh", "-ec", script.as_str()]);
        let r = run(&argv(&items), Some(&tar(&changed)?), None, Some(45), true)?;
        let mut output = r.stdout.clone();
        output.extend_from_slice(&r.stderr);
        let ok = match case {
            None => r.code == 0,
            Some((_, _, reason)) => {
                !matches!(r.code, 0 | 125 | 126 | 127) && contains(&output, reason.as_bytes())
            }
        };
        require(ok, "CONTROL_LOST", case.map_or("None", |c| c.0))?;
        let elapsed = py::round(start.elapsed().as_secs_f64(), 4);
        result.push(json!({
            "case": case.map_or("good", |c| c.0),
            "expected": case.map(|c| c.2),
            "status": r.code,
            "elapsed": elapsed,
            "output": sha256_hex(&output),
        }));
    }
    Ok(json!({"image": image, "command": command, "cases": result, "external_jobs": 0}))
}

fn contains(haystack: &[u8], needle: &[u8]) -> bool {
    needle.is_empty() || haystack.windows(needle.len()).any(|w| w == needle)
}

/// `json.loads(data)` with Python's types, for package manifests read after effects.
fn loads_j(data: &[u8]) -> Result<J, Error> {
    let decoded = pyjson::decode(data).map_err(|_| Error::raised("UnicodeDecodeError"))?;
    pyjson::loads(&decoded.text, pyjson::Options::default())
        .map_err(|_| Error::raised("JSONDecodeError"))
}

/// `j[key]` for a decoded dict: KeyError when missing, TypeError for other values.
fn j_item<'a>(j: &'a J, key: &str) -> Result<&'a J, Error> {
    match j {
        J::Dict(_) => j.get(key).ok_or_else(|| Error::raised("KeyError")),
        _ => Err(Error::raised("TypeError")),
    }
}

fn j_truthy(j: &J) -> bool {
    match j {
        J::Null => false,
        J::Bool(b) => *b,
        J::Int(n) | J::Float(n) => n.digits != "0",
        // NaN and the infinities.
        J::Const(_) => true,
        J::Str(s) => !s.is_empty(),
        J::List(items) => !items.is_empty(),
        J::Dict(pairs) => !pairs.is_empty(),
    }
}

/// `"postinstall" in value`.
fn j_contains_postinstall(j: &J) -> Result<bool, Error> {
    match j {
        J::Dict(_) => Ok(j.get("postinstall").is_some()),
        J::List(items) => Ok(items.iter().any(|x| x.as_str() == Some("postinstall"))),
        J::Str(s) => Ok(contains(s, b"postinstall")),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `clean_install(p, commit)`: extract the installation inputs from the new commit, never from a
/// developer's worktree, npm configuration or node_modules.
fn clean_install(p: &str, commit: &str) -> Result<Value, Error> {
    let mut files: Replay = Vec::new();
    for path in ["package.json", "package-lock.json", "lisa-install.js"] {
        if !git(p, &["ls-tree", commit, "--", path])?.is_empty() {
            let data = git_raw(p, &["show", &format!("{commit}:{path}")], None, None)?;
            files.push((path.to_string(), 0o644, data));
        }
    }
    let manifest = files
        .iter()
        .find(|(n, _, _)| n == "package.json")
        .ok_or_else(|| Error::raised("KeyError"))?;
    let scripts = loads_j(&manifest.2)?;
    require(
        !j_truthy(j_item(&scripts, "scripts")?),
        "REACTIVATION_RISK",
        "",
    )?;
    let data = tar(&files)?;
    let mut items: Vec<&str> = vec!["docker", "run", "--rm", "-i"];
    items.extend_from_slice(RUNTIME);
    items.extend_from_slice(&[
        NODE,
        "sh",
        "-ec",
        "cd /tmp; mkdir project; cd project; tar xf -; \
         npm install --offline --no-audit --no-fund; test ! -e node_modules/lisa",
    ]);
    let r = run(&argv(&items), Some(&data), None, Some(45), true)?;
    require(r.code == 0, "REINSTALL_FAILED", "")?;
    let mut output = r.stdout;
    output.extend_from_slice(&r.stderr);
    Ok(json!({
        "commit": commit, "image": NODE, "inputs": sha256_hex(&data), "status": r.code,
        "output": sha256_hex(&output),
    }))
}

/// A private scratch directory, removed when dropped (`tempfile.TemporaryDirectory()`).
struct Scratch(String);

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn str_of<'a>(v: &'a Value, key: &str) -> Result<&'a str, Error> {
    py::item(v, key)?
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))
}

/// `Path(c.home) / ...` as text.
fn home(c: &Store, rel: &str) -> String {
    join(&c.home.to_string_lossy(), rel)
}

fn prepare(c: &mut Store, m: &Value) -> Result<Value, Error> {
    let root = pstr(path_value(py::item(m, "root")?)?);
    let mut authority = Authority::new(c, py::item(m, "control")?)?;
    let observed = py::item(m, "observed")?;
    let sources = py::get_opt(observed, "sources")?.cloned();
    let now_seen = observe(c, &root, Some(&mut authority), sources.as_ref(), &[])?;
    require(py::eq(&now_seen, observed), "PLAN_DRIFT", "")?;
    let prior = str_of(observed, "head")?.to_string();
    let entries = py::item(observed, "files")?
        .as_object()
        .ok_or_else(|| Error::raised("AttributeError"))?;
    let mut selected: Vec<(String, Vec<u8>)> = Vec::new();
    for (k, v) in entries {
        if py::eq(py::item(v, "action")?, &json!("replace")) {
            selected.push((k.clone(), read_bytes(&join(&root, k))?));
        }
    }
    let has = |k: &str| selected.iter().any(|(n, _)| n == k);
    require(
        has("package.json") && (has(".husky/pre-push") || has("lefthook.yml")),
        "OWNERSHIP_UNKNOWN",
        "",
    )?;
    // Replay real local controls with only allowed inputs and no egress.
    let mut files: Replay = Vec::new();
    for (k, v) in entries {
        let wanted = ["checks/", "db/", ".husky/", "dist/"]
            .iter()
            .any(|x| k.starts_with(x))
            || matches!(
                k.as_str(),
                "app.rb"
                    | "test.rb"
                    | "lefthook-local.yml"
                    | "lefthook.yml"
                    | "boot.ts"
                    | "package.json"
            );
        if wanted {
            let mode = py::item(v, "mode")?
                .as_i64()
                .ok_or_else(|| Error::new(FALLBACK, "file mode outside Rust's range"))?;
            files.push((k.clone(), mode, read_bytes(&join(&root, k))?));
        }
    }
    for (k, _, _) in &files {
        let same = git(&root, &["hash-object", "--no-filters", k])?
            == git(&root, &["rev-parse", &format!("HEAD:{k}")])?;
        require(same, "UNCOMMITTED_CONTROL", k)?;
    }
    let before = compare(&files)?;
    let mut after = files.clone();
    for (k, _) in &selected {
        if let Some(slot) = after.iter_mut().find(|(n, _, _)| n == k) {
            slot.2 = template(k).map(|t| t.1.to_vec()).unwrap_or_default();
        }
    }
    let target = compare(&after)?;
    let migrations = home(c, "migrations");
    if let Err(e) = std::fs::create_dir(&migrations)
        && !(e.kind() == std::io::ErrorKind::AlreadyExists && is_dir(&migrations))
    {
        return Err(os(e));
    }
    let identity = home(c, "keys/migration.age");
    if !exists(&identity) {
        let r = run(
            &argv(&["age-keygen", "-o", &identity]),
            None,
            None,
            None,
            true,
        )?;
        if r.code != 0 {
            return Err(Error::raised("CalledProcessError"));
        }
    }
    let recipient = check_output(&["age-keygen", "-y", &identity], None)?;
    let recipient = py::strip(py::decode(&recipient)?).to_string();
    let mut texts = Map::new();
    for (k, v) in &selected {
        texts.insert(k.clone(), json!(py::decode(v)?));
    }
    let snapshot = canon(&json!({
        "files": texts, "controls": py::item(observed, "controls")?,
    }))?
    .into_bytes();
    let sealed = check_output(&["age", "-r", &recipient], Some(&snapshot))?;
    let mid = str_of(m, "id")?;
    write(Path::new(&join(&migrations, mid)), &sealed, false)?;
    require(
        check_output(&["age", "-d", "-i", &identity], Some(&sealed))? == snapshot,
        "REHEARSAL_FAILED",
        "",
    )?;
    let commit = {
        let tmp = Scratch(
            super::execution_firecracker::temporary_directory("tmp")?
                .to_string_lossy()
                .into_owned(),
        );
        let idx = join(&tmp.0, "index");
        git_data(&root, &["read-tree", &prior], None, Some(&idx))?;
        for (k, _) in &selected {
            let value = template(k)
                .map(|t| t.1)
                .ok_or_else(|| Error::raised("KeyError"))?;
            if !value.is_empty() {
                let oid = git_data(&root, &["hash-object", "-w", "--stdin"], Some(value), None)?;
                let mode = files
                    .iter()
                    .find(|(n, _, _)| n == k)
                    .ok_or_else(|| Error::raised("KeyError"))?
                    .1;
                let mode = if mode & 0o111 != 0 {
                    "100755"
                } else {
                    "100644"
                };
                git_data(
                    &root,
                    &["update-index", "--add", "--cacheinfo", mode, &oid, k],
                    None,
                    Some(&idx),
                )?;
            } else {
                git_data(
                    &root,
                    &["update-index", "--force-remove", "--", k],
                    None,
                    Some(&idx),
                )?;
            }
        }
        let tree = git_data(&root, &["write-tree"], None, Some(&idx))?;
        let message = format!("{} transfer project checks", str_of(m, "ticket")?);
        git(&root, &["commit-tree", &tree, "-p", &prior, "-m", &message])?
    };
    let reinstall = clean_install(&root, &commit)?;
    let mut controls = Map::new();
    for (k, _, v) in &files {
        if !has(k) {
            controls.insert(k.clone(), json!(sha256_hex(v)));
        }
    }
    let changes: Vec<&String> = selected.iter().map(|(k, _)| k).collect();
    Ok(py::merge(
        m,
        json!({
            "shadow": {"source": before, "replacement": target, "reinstall": reinstall},
            "commit": commit,
            "controls": controls,
            "changes": changes,
            "phase": "prepared",
            "snapshot": sha256_hex(&sealed),
        }),
    ))
}

fn strings(v: &Value) -> Result<Vec<String>, Error> {
    py::iterate(v)?
        .into_iter()
        .map(|x| match x {
            Value::String(s) => Ok(s),
            // Paths and template keys are text; anything else cannot be joined to a path.
            _ => Err(Error::raised("TypeError")),
        })
        .collect()
}

/// `preserve_quality(m, p, control, *, rollback=False)`: recheck all declarations and opaque
/// files, including untracked overlays.
fn preserve_quality(
    c: &mut Store,
    m: &Value,
    p: &str,
    control: &mut Authority,
    rollback: bool,
) -> Result<Value, Error> {
    for (k, h) in py::item(m, "controls")?
        .as_object()
        .ok_or_else(|| Error::raised("AttributeError"))?
    {
        let src = join(p, k);
        let ok = relative_to(&resolve(&src)?, p)
            && is_file(&src)
            && json!(sha256_hex(&read_bytes(&src)?)) == *h;
        require(ok, "CONTROL_DRIFT", k)?;
    }
    let original_scan = py::item(m, "observed")?;
    let original = py::get_opt(original_scan, "quality")?
        .cloned()
        .unwrap_or(Value::Null);
    require(!original.is_null(), "REPLAN_QUALITY", "")?;
    // Only exact known wrappers may change. Their replacements are separately compared on passing
    // and failing controls. Every other byte stays pinned.
    let changes = py::item(m, "changes")?;
    for x in py::iterate(changes)? {
        py::hashable(&x)?;
    }
    let mut changed: Vec<String> = Vec::new();
    for x in py::iterate(changes)? {
        let ok = x.as_str().is_some_and(|s| template(s).is_some());
        require(ok, "UNOWNED_QUALITY_CHANGE", "")?;
        let s = x.as_str().unwrap_or_default().to_string();
        if !changed.contains(&s) {
            changed.push(s);
        }
    }
    // A transferred wrapper may now match the reviewed replacement instead of its historical
    // source.
    let sources = py::get_opt(original_scan, "sources")?.cloned();
    let scan = observe(c, p, Some(&mut *control), sources.as_ref(), &changed)?;
    let empty = json!({});
    require(
        py::eq(
            py::item(&scan, "source_hashes")?,
            py::get_default(original_scan, "source_hashes", &empty)?,
        ),
        "SOURCE_DRIFT",
        "",
    )?;
    // Older in-flight transfers recorded only the installed version and receipts.
    for key in ["installed", "receipts", "installed_files", "apply_receipts"] {
        if let Some(v) = original_scan.get(key) {
            require(py::eq(py::item(&scan, key)?, v), "VERSION_DRIFT", "")?;
        }
    }
    let scan_files = py::item(&scan, "files")?;
    let original_files = py::item(original_scan, "files")?;
    for path in [
        "package-lock.json",
        "bun.lock",
        ".lisa/apply-receipt.json",
        ".lisa/receipt.json",
    ] {
        let a = py::get_opt(scan_files, path)?.unwrap_or(&Value::Null);
        let b = py::get_opt(original_files, path)?.unwrap_or(&Value::Null);
        require(py::eq(a, b), "VERSION_DRIFT", "")?;
    }
    require(
        py::eq(
            py::item(&scan, "config")?,
            py::item(original_scan, "config")?,
        ) && py::eq(py::item(&scan, "hooks")?, py::item(original_scan, "hooks")?),
        "HOOK_CONFIG_DRIFT",
        "",
    )?;
    let mut tolerated: HashSet<String> = HashSet::from(["unverifiable writer".to_string()]);
    // A plan issued by an older controller must still be reversible. Only an unchanged,
    // previously pinned configuration can qualify for rollback.
    if rollback
        && py::item(&original, "files")?
            .as_object()
            .ok_or_else(|| Error::raised("TypeError"))?
            .contains_key(GATE_CONFIG)
        && py::eq(
            py::get_opt(scan_files, GATE_CONFIG)?.unwrap_or(&Value::Null),
            py::get_opt(original_files, GATE_CONFIG)?.unwrap_or(&Value::Null),
        )
    {
        tolerated.insert(GATE_HOLD.into());
    }
    if rollback {
        // A pre-upgrade plan may not have recognized these instructions. Permit the original
        // bytes only when returning control to the previous writer.
        let names = py::get_default(&scan, "lisa_guidance", &empty)?;
        for name in py::iterate(names)? {
            let name = name.as_str().unwrap_or_default();
            let ours = py::item(scan_files, name)?;
            let theirs = py::get_opt(original_files, name)?.unwrap_or(&Value::Null);
            if py::eq(ours, theirs) {
                tolerated.insert(format!("Lisa guidance:{name}"));
            }
        }
    }
    let held = strings(py::item(&scan, "unknown")?)?;
    require(
        held.iter().all(|u| tolerated.contains(u)),
        "CONTROL_DRIFT",
        "",
    )?;
    let wrappers: Vec<String> = changed.iter().map(|n| join(p, n)).collect();
    let retained_hooks = |observation: &Value| -> Result<Map<String, Value>, Error> {
        let hooks = path_value(py::item(observation, "hooks")?)?;
        let mut out = Map::new();
        for (name, row) in py::item(observation, "hook_files")?
            .as_object()
            .ok_or_else(|| Error::raised("AttributeError"))?
        {
            if !wrappers.contains(&join(&join(p, hooks), name)) {
                out.insert(name.clone(), row.clone());
            }
        }
        Ok(out)
    };
    require(
        py::eq(
            &Value::Object(retained_hooks(&scan)?),
            &Value::Object(retained_hooks(original_scan)?),
        ),
        "CONTROL_DRIFT",
        "",
    )?;
    let current = py::item(&scan, "quality")?;
    let keep = |v: &Value| -> Result<Map<String, Value>, Error> {
        Ok(py::item(v, "files")?
            .as_object()
            .ok_or_else(|| Error::raised("AttributeError"))?
            .iter()
            .filter(|(path, _)| !changed.contains(path))
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect())
    };
    let retained = keep(&original)?;
    let actual = keep(current)?;
    require(
        py::eq(&Value::Object(retained.clone()), &Value::Object(actual)),
        "QUALITY_DRIFT",
        "replan changed quality declarations or overrides",
    )?;
    let mut rules = 0i64;
    for row in py::iterate(py::item(&original, "rules")?)? {
        let path = py::item(&row, "path")?;
        py::hashable(path)?;
        if path.as_str().is_some_and(|s| retained.contains_key(s)) {
            rules += 1;
        }
    }
    let mut wrappers_sorted = changed.clone();
    wrappers_sorted.sort();
    let gaps = py::item(current, "gaps")?;
    let gaps = match gaps {
        Value::Array(a) => a.len(),
        Value::Object(m) => m.len(),
        Value::String(s) => py::len(s),
        _ => return Err(Error::raised("TypeError")),
    };
    Ok(json!({
        "retained": retained,
        "wrappers": wrappers_sorted,
        "rules": rules,
        "before": hash(&original)?,
        "after": hash(current)?,
        "gaps": gaps,
    }))
}

fn readback(m: &Value, p: &str, rollback: bool) -> Result<(), Error> {
    let goal = if rollback {
        str_of(py::item(m, "observed")?, "head")?
    } else {
        str_of(m, "commit")?
    };
    require(git(p, &["rev-parse", "HEAD"])? == goal, "HEAD_MOVED", "")?;
    for k in strings(py::item(m, "changes")?)? {
        let path = join(p, &k);
        let info_text = git(p, &["ls-tree", goal, "--", &k])?;
        let info = py::split(&info_text);
        let staged_text = git(p, &["ls-files", "-s", "--", &k])?;
        let staged = py::split(&staged_text);
        require(
            !is_symlink(&path) && relative_to(&resolve(&path)?, p),
            "CONCURRENT_EDIT",
            &k,
        )?;
        if !info.is_empty() {
            let oid = info
                .get(2)
                .copied()
                .ok_or_else(|| Error::raised("IndexError"))?;
            let ok = is_file(&path)
                && git(p, &["hash-object", "--no-filters", &k])? == oid
                && (std::fs::metadata(&path).map_err(os)?.mode() & 0o111 != 0)
                    == (info[0] == "100755");
            require(ok, "CONCURRENT_EDIT", &k)?;
            require(
                staged.iter().take(2).copied().collect::<Vec<_>>() == vec![info[0], oid],
                "CONCURRENT_INDEX",
                &k,
            )?;
        } else {
            require(!exists(&path) && staged.is_empty(), "CONCURRENT_EDIT", &k)?;
        }
    }
    Ok(())
}

// ---- knowledge ---------------------------------------------------------------------------------

fn knowledge_git(path: &str, args: &[&str]) -> Result<String, Error> {
    super::knowledge::git(std::path::Path::new(path), args)
}

fn knowledge_inspect(path: &str, branch: &str) -> Result<Value, Error> {
    super::knowledge::inspect(&json!(path), &json!(branch))
}

fn knowledge_curate(c: &mut Store, kind: &str, obj: &Value) -> Result<(), Error> {
    super::knowledge::curate(c, kind, obj, None).map(|_| ())
}

fn knowledge_index(c: &mut Store, project: &Value) -> Result<(), Error> {
    super::knowledge::index(c, project).map(|_| ())
}

/// `mirror_state(c, m)`: the application checkout and the bare repository used by workers are
/// separate copies.
fn mirror_state(c: &mut Store, m: &Value) -> Result<(Value, String, String, String), Error> {
    let project = c.need_id("project", py::item(m, "project")?)?;
    let id = py::item(&project, "id")?;
    let mirror = home(
        c,
        &format!(
            "repos/{}/app.git",
            id.as_str().ok_or_else(|| Error::raised("TypeError"))?
        ),
    );
    let root = py::item(m, "root")?;
    let ok = py::eq(py::item(&project, "repos")?, &json!({"app": root}))
        && py::eq(py::item(&project, "mirrors")?, &json!({"app": mirror}))
        && resolve(&mirror)? == mirror
        && !py::truthy(py::item(&project, "managed")?);
    require(ok, "MIGRATION_PROJECT", "")?;
    let branch = str_of(&project, "branch")?;
    let reference = format!("refs/heads/{branch}");
    require(
        git(&pstr(path_value(root)?), &["symbolic-ref", "HEAD"])? == reference,
        "MIGRATION_BRANCH",
        "",
    )?;
    let head = knowledge_git(&mirror, &["rev-parse", &reference])?;
    let known = [
        py::item(py::item(m, "observed")?, "head")?,
        py::item(m, "commit")?,
    ];
    require(
        known.iter().any(|h| py::eq(h, &json!(head))),
        "MIRROR_DRIFT",
        "",
    )?;
    for x in c.all("attempt")? {
        if py::eq(py::item(&x, "state")?, &json!("active")) {
            let ticket = c.need_value("ticket", py::item(&x, "ticket")?)?;
            require(
                !py::eq(py::item(&ticket, "project")?, id),
                "DRAIN_WRITERS",
                "",
            )?;
        }
    }
    Ok((project, mirror, reference, head))
}

/// `align(c, m, rollback)`: resume after either ref moved. Never reset unrelated work or fetch a
/// moving branch.
fn align(c: &mut Store, m: &Value, rollback: bool) -> Result<String, Error> {
    let (mut project, mirror, reference, current) = mirror_state(c, m)?;
    let goal = if rollback {
        str_of(py::item(m, "observed")?, "head")?.to_string()
    } else {
        str_of(m, "commit")?.to_string()
    };
    let root = str_of(m, "root")?.to_string();
    // `knowledge.index` below is not all in Rust yet: when this alignment would reach it, hand
    // the request to Python before the fetch, ref update and page commit that precede it.
    let id = str_of(&project, "id")?.to_string();
    let indexed = c
        .get("index", &id)?
        .and_then(|i| i.get("sources").cloned())
        .unwrap_or(Value::Null);
    if !py::eq(&indexed, &json!({"app": goal})) {
        super::knowledge::index_ready(&project)?;
    }
    let view = knowledge_inspect(&root, str_of(&project, "branch")?)?;
    require(
        py::eq(py::item(&view, "head")?, &json!(goal)),
        "HEAD_MOVED",
        "",
    )?;
    if current != goal {
        if !rollback {
            knowledge_git(
                &mirror,
                &[
                    "fetch",
                    "--no-tags",
                    "--no-write-fetch-head",
                    "--no-recurse-submodules",
                    "--",
                    &root,
                    &goal,
                ],
            )?;
        }
        knowledge_git(&mirror, &["update-ref", &reference, &goal, &current])?;
    }
    let inventory = json!({"app": view});
    let mid = py::item(m, "id")?;
    let stale = !py::eq(py::item(&project, "inventory")?, &inventory)
        || !py::eq(project.get("migration").unwrap_or(&Value::Null), mid);
    if stale {
        let id = str_of(&project, "id")?.to_string();
        let rev = py::item(&project, "rev")?.as_i64();
        let data = py::merge(&project, json!({"inventory": inventory, "migration": mid}));
        project = c.put("project", &id, data.as_object().expect("dict"), rev)?;
        knowledge_curate(c, "project", &project)?;
    }
    let id = str_of(&project, "id")?.to_string();
    let sources = c
        .get("index", &id)?
        .and_then(|i| i.get("sources").cloned())
        .unwrap_or(Value::Null);
    if !py::eq(&sources, &json!({"app": goal})) {
        knowledge_index(c, &project)?;
    }
    let indexed = c.need("index", &id)?;
    let ok = py::eq(py::item(&indexed, "sources")?, &json!({"app": goal}))
        && knowledge_git(&mirror, &["rev-parse", &reference])? == goal;
    require(ok, "MIRROR_DRIFT", "")?;
    readback(m, &pstr(&root), rollback)?;
    Ok(goal)
}

/// `source_ready(c, project)`: a rollback returns writer ownership to Lisa. Never offer that source
/// to a new worker.
pub fn source_ready(c: &mut Store, project: &Value) -> Result<bool, Error> {
    let id = py::item(project, "id")?;
    let mut plan = project.get("migration").cloned().unwrap_or(Value::Null);
    if !py::truthy(&plan) {
        // Older handoffs predate the project backlink. Do not infer authority from the project ID.
        let plans: Vec<Value> = c
            .all("migration")?
            .into_iter()
            .filter(|row| py::eq(row.get("project").unwrap_or(&Value::Null), id))
            .collect();
        if plans.is_empty() {
            return Ok(true);
        }
        if plans.len() != 1 {
            return Ok(false);
        }
        plan = py::item(&plans[0], "id")?.clone();
    }
    let m = c
        .get_value("migration", &plan)?
        .unwrap_or_else(|| json!({}));
    let get = |k: &str| m.get(k).unwrap_or(&Value::Null);
    if !py::eq(get("project"), id)
        || !py::eq(get("phase"), &json!("active"))
        || !py::truthy(get("worker_source"))
        || !py::eq(&m["worker_source"], get("commit"))
    {
        return Ok(false);
    }
    let mirror = path_value(py::item(py::item(project, "mirrors")?, "app")?)?;
    let commit = str_of(&m, "commit")?;
    let reference = format!("refs/heads/{}", str_of(project, "branch")?);
    match knowledge_git(mirror, &["merge-base", commit, &reference]) {
        Ok(base) => Ok(base == commit),
        Err(e) if py::is_error(&e) => Ok(false),
        Err(e) => Err(e),
    }
}

fn transfer(
    c: &mut Store,
    m: &Value,
    rollback: bool,
    control: &mut Authority,
    ctrl: &Value,
    nextstate: &Value,
) -> Result<Value, Error> {
    let p = pstr(path_value(py::item(m, "root")?)?);
    let observed = py::item(m, "observed")?;
    let old = str_of(observed, "head")?.to_string();
    let new = str_of(m, "commit")?.to_string();
    let (base, goal) = if rollback {
        (new.clone(), old.clone())
    } else {
        (old.clone(), new.clone())
    };
    require(
        py::eq(ctrl.get("writer").unwrap_or(&Value::Null), &json!("none"))
            && py::eq(py::item(ctrl, "plan")?, py::item(m, "id")?),
        "FENCE_REQUIRED",
        "",
    )?;
    let head = git(&p, &["rev-parse", "HEAD"])?;
    require(head == base || head == goal, "HEAD_MOVED", "")?;
    preserve_quality(c, m, &p, control, rollback)?;
    let mid = str_of(m, "id")?;
    let sealed = read_bytes(&home(c, &format!("migrations/{mid}")))?;
    require(
        py::eq(py::item(m, "snapshot")?, &json!(sha256_hex(&sealed))),
        "SNAPSHOT_CHANGED",
        "",
    )?;
    let identity = home(c, "keys/migration.age");
    let opened = check_output(&["age", "-d", "-i", &identity], Some(&sealed))?;
    let snapshot = loads_j(&opened)?;
    let changes_list = strings(py::item(m, "changes")?)?;
    // (path, data, key, historical bytes, replacement bytes)
    type Change = (String, Vec<u8>, String, Vec<u8>, Vec<u8>);
    let mut changes: Vec<Change> = Vec::new();
    for k in &changes_list {
        let idx_text = git(&p, &["ls-files", "-s", "--", k])?;
        let idx = py::split(&idx_text);
        let state = idx.get(1).map(|s| s.to_string());
        let mut allowed: Vec<Option<String>> = Vec::new();
        for commit in [&old, &new] {
            let info_text = git(&p, &["ls-tree", commit, "--", k])?;
            let info = py::split(&info_text);
            allowed.push(if info.is_empty() {
                None
            } else {
                Some(
                    info.get(2)
                        .ok_or_else(|| Error::raised("IndexError"))?
                        .to_string(),
                )
            });
        }
        require(allowed.contains(&state), "CONCURRENT_INDEX", k)?;
        let path = join(&p, k);
        let a = match j_item(j_item(&snapshot, "files")?, k)? {
            J::Str(s) => s.clone(),
            _ => return Err(Error::raised("AttributeError")),
        };
        let b = template(k)
            .ok_or_else(|| Error::raised("KeyError"))?
            .1
            .to_vec();
        let current = if exists(&path) {
            Some(read_bytes(&path)?)
        } else {
            None
        };
        let ok = relative_to(&resolve(&path)?, &p)
            && !is_symlink(&path)
            && (current.as_ref() == Some(&a)
                || (!b.is_empty() && current.as_ref() == Some(&b))
                || (b.is_empty() && current.is_none()));
        require(ok, "CONCURRENT_EDIT", k)?;
        let data = if rollback { a.clone() } else { b.clone() };
        changes.push((path, data, k.clone(), a, b));
    }
    // Check every wrapper before touching any of them.
    require(py::eq(&control.read(c)?, ctrl), "WRITER_DRIFT", "")?;
    let files = py::item(observed, "files")?;
    for (path, data, k, a, b) in &changes {
        let current = if exists(path) {
            Some(read_bytes(path)?)
        } else {
            None
        };
        let ok = !is_symlink(path)
            && relative_to(&resolve(path)?, &p)
            && (current.as_ref() == Some(a)
                || (!b.is_empty() && current.as_ref() == Some(b))
                || (b.is_empty() && current.is_none()));
        require(ok, "CONCURRENT_EDIT", k)?;
        if !data.is_empty() {
            write(Path::new(path), data, false)?;
            let mode = py::item(py::item(files, k)?, "mode")?
                .as_u64()
                .ok_or_else(|| Error::raised("TypeError"))?;
            std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode as u32))
                .map_err(os)?;
        } else if let Err(e) = std::fs::remove_file(path)
            && e.kind() != std::io::ErrorKind::NotFound
        {
            return Err(os(e));
        }
    }
    if git(&p, &["rev-parse", "HEAD"])? == base {
        git(&p, &["update-ref", "HEAD", &goal, &base])?;
    }
    let mut reset: Vec<&str> = vec!["reset", "-q", &goal, "--"];
    reset.extend(changes_list.iter().map(String::as_str));
    git(&p, &reset)?;
    readback(m, &p, rollback)?;
    if !rollback {
        let manifest = loads_j(git(&p, &["show", "HEAD:package.json"])?.as_bytes())?;
        require(
            !j_contains_postinstall(j_item(&manifest, "scripts")?)?,
            "REACTIVATION_RISK",
            "",
        )?;
    }
    let preservation = preserve_quality(c, m, &p, control, rollback)?;
    let source = align(c, m, rollback)?;
    control.change(c, ctrl, nextstate)?;
    Ok(py::merge(
        m,
        json!({
            "phase": if rollback { "rolled_back" } else { "active" },
            "generation": py::item(nextstate, "generation")?,
            "worker_source": source,
            "quality_preservation": preservation,
        }),
    ))
}

/// `Counter(...)` as a dict in first-seen order.
fn counter<'a>(items: impl IntoIterator<Item = &'a str>) -> Map<String, Value> {
    let mut out = Map::new();
    for x in items {
        let n = out.get(x).and_then(Value::as_i64).unwrap_or(0);
        out.insert(x.to_string(), json!(n + 1));
    }
    out
}

/// `summary(plan)`: a compact view of the same plan. The detailed evidence stays addressable by ID.
pub fn summary(plan: &Value) -> Result<Value, Error> {
    let obs = py::item(plan, "observed")?;
    let reasons = strings(py::item(obs, "unknown")?)?;
    let holds = counter(reasons.iter().map(|reason| {
        if reason.starts_with("dynamic caller:") {
            reason.rsplit_once(':').map_or(reason.as_str(), |x| x.0)
        } else {
            reason.as_str()
        }
    }));
    let mut workflows = Map::new();
    for (path, calls) in py::item(obs, "workflows")?
        .as_object()
        .ok_or_else(|| Error::raised("AttributeError"))?
    {
        for r in py::iterate(calls)? {
            let text = r.as_str().ok_or_else(|| Error::raised("TypeError"))?;
            if lisa_call(text) {
                let entry = workflows.entry(path.clone()).or_insert_with(|| json!([]));
                entry.as_array_mut().expect("list").push(r.clone());
            }
        }
    }
    let records = match py::item(obs, "records")? {
        Value::Array(a) => a.len(),
        Value::Object(m) => m.len(),
        Value::String(s) => py::len(s),
        _ => return Err(Error::raised("TypeError")),
    };
    let mut out = Map::new();
    out.insert("id".into(), py::item(plan, "id")?.clone());
    out.insert("root".into(), py::item(plan, "root")?.clone());
    out.insert("phase".into(), py::item(plan, "phase")?.clone());
    out.insert("head".into(), py::item(obs, "head")?.clone());
    out.insert(
        "worker_source".into(),
        plan.get("worker_source").cloned().unwrap_or(Value::Null),
    );
    out.insert("archived_records".into(), json!(records));
    if let Some(gates) = obs.get("gates") {
        let declarations = py::iterate(py::item(gates, "declarations")?)?;
        let mut levels: Vec<Value> = Vec::new();
        for row in &declarations {
            levels.push(py::item(row, "level")?.clone());
        }
        let mut counts = Map::new();
        for k in LEVELS {
            let n = levels.iter().filter(|l| py::eq(l, &json!(k))).count();
            counts.insert((*k).into(), json!(n));
        }
        let mut defaults = 0i64;
        for row in &declarations {
            let level = py::item(row, "level")?;
            let keys = row
                .as_object()
                .ok_or_else(|| Error::raised("AttributeError"))?;
            if !py::eq(level, &json!("off"))
                && !keys.contains_key("run_sha256")
                && !keys.contains_key("await_sha256")
            {
                defaults += 1;
            }
        }
        counts.insert("registry_defaults".into(), json!(defaults));
        counts.insert("unresolved".into(), py::item(gates, "unresolved")?.clone());
        out.insert("gates".into(), Value::Object(counts));
    }
    out.insert("holds".into(), Value::Object(holds));
    let mut replacements = Vec::new();
    for (k, v) in py::item(obs, "files")?
        .as_object()
        .ok_or_else(|| Error::raised("AttributeError"))?
    {
        if py::eq(py::item(v, "action")?, &json!("replace")) {
            replacements.push(k.clone());
        }
    }
    replacements.sort();
    out.insert("replacements".into(), json!(replacements));
    out.insert("lisa_workflows".into(), Value::Object(workflows));
    out.insert(
        "lisa_guidance".into(),
        obs.get("lisa_guidance")
            .cloned()
            .unwrap_or_else(|| json!({})),
    );
    out.insert(
        "templates".into(),
        obs.get("templates").cloned().unwrap_or_else(|| json!({})),
    );
    for k in [
        "declared",
        "pinned",
        "installed",
        "receipt",
        "apply_receipts",
        "packages",
        "version_gaps",
        "lisa_scripts",
    ] {
        out.insert(k.into(), obs.get(k).cloned().unwrap_or(Value::Null));
    }
    Ok(Value::Object(out))
}

fn put(
    c: &mut Store,
    kind: &str,
    id: &str,
    data: &Value,
    expected: Option<i64>,
) -> Result<Value, Error> {
    let map = data.as_object().ok_or_else(|| Error::raised("TypeError"))?;
    c.put(kind, id, map, expected)
}

/// `d.get(a, d.get(b))` for the per-root option maps of `project.migrate`.
fn per_root(a: &Value, key: &str, resolved: &str, path: &str) -> Result<Value, Error> {
    let empty = json!({});
    let options = py::get_default(a, key, &empty)?;
    let fallback = py::get_opt(options, path)?.cloned().unwrap_or(Value::Null);
    Ok(py::get_opt(options, resolved)?.cloned().unwrap_or(fallback))
}

fn discover(c: &mut Store, a: &Value, summarize: bool) -> Result<Value, Error> {
    let roots = a.get("roots").cloned().unwrap_or(Value::Null);
    let paths = a.get("paths").cloned().unwrap_or(roots);
    require(
        py::eq(a.get("from").unwrap_or(&Value::Null), &json!("lisa")) && py::truthy(&paths),
        "MISSING_ROOTS",
        "",
    )?;
    let ownership = a
        .get("issue_ownership")
        .cloned()
        .unwrap_or_else(|| json!("factory"));
    require(
        py::eq(&ownership, &json!("factory")) || py::eq(&ownership, &json!("shared")),
        "invalid_issue_ownership",
        "",
    )?;
    let mut result: Vec<Value> = Vec::new();
    for path in py::iterate(&paths)? {
        let path = path_value(&path)?.to_string();
        let p = resolve(&path)?;
        let control = per_root(a, "controls", &p, &path)?;
        let spec = match &control {
            Value::Object(_) => {
                let grant = c.need_id("grant", py::item(&control, "ref")?)?;
                let url = grant.get("url").cloned().unwrap_or(Value::Null);
                py::merge(&control, json!({"endpoint": hash(&url)?}))
            }
            v if py::truthy(v) => {
                let file = path_value(v)?;
                let safe = !is_symlink(&pstr(file)) && !relative_to(&resolve(file)?, &p);
                require(safe, "UNSAFE_CONTROL", "")?;
                json!(resolve(file)?)
            }
            _ => Value::Null,
        };
        let sources = per_root(a, "sources", &p, &path)?;
        let mut authority = if py::truthy(&spec) {
            Some(Authority::new(c, &spec)?)
        } else {
            None
        };
        let observed = observe(c, &p, authority.as_mut(), Some(&sources), &[])?;
        let common = py::item(&observed, "common")?;
        let mut seen = false;
        for r in &result {
            if py::eq(py::item(py::item(r, "observed")?, "common")?, common) {
                seen = true;
                break;
            }
        }
        if seen {
            continue;
        }
        // Preserve IDs for existing factory-owned migration plans.
        let instance = json!(c.instance);
        let mid = if py::eq(&ownership, &json!("factory")) {
            hash(&json!([instance, observed]))?
        } else {
            hash(&json!([instance, observed, ownership]))?
        };
        let row = match c.get("migration", &mid)? {
            Some(row) if py::truthy(&row) => row,
            _ => put(
                c,
                "migration",
                &mid,
                &json!({
                    "root": p, "control": py::item(&observed, "control")?, "observed": observed,
                    "phase": "planned", "issue_ownership": ownership,
                }),
                None,
            )?,
        };
        result.push(row);
    }
    if summarize {
        return Ok(Value::Array(
            result.iter().map(summary).collect::<Result<_, _>>()?,
        ));
    }
    Ok(Value::Array(result))
}

fn callback(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let m = c.need_id("migration", py::item(a, "id")?)?;
    let s = Authority::new(c, py::item(&m, "control")?)?.read(c)?;
    let phase = py::item(&m, "phase")?;
    let fresh = supported(&s)
        && py::eq(s.get("plan").unwrap_or(&Value::Null), py::item(&m, "id")?)
        && (py::eq(phase, &json!("active")) || py::eq(phase, &json!("rolled_back")))
        && py::eq(py::item(&s, "generation")?, py::item(&m, "generation")?);
    require(fresh, "STALE_CALLBACK", "")?;
    let current = py::eq(py::item(&s, "generation")?, py::item(a, "generation")?) && {
        let source = py::item(a, "source")?;
        py::eq(py::item(&s, "writer")?, source) && !py::eq(source, &json!("none"))
    };
    require(current, "STALE_CALLBACK", "")?;
    let key = py::item(a, "key")?;
    let valid = key
        .as_str()
        .is_some_and(|k| (1..=256).contains(&py::len(k)));
    require(valid, "INVALID_KEY", "")?;
    let common = py::item(py::item(&m, "observed")?, "common")?;
    let id = hash(&json!(["migration", common, key]))?;
    if let Some(row) = c.get("callback", &id)?
        && py::truthy(&row)
    {
        return Ok(row);
    }
    let data = json!({"source": py::item(a, "source")?, "plan": py::item(&m, "id")?});
    put(c, "callback", &id, &data, None)
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    if op == "migration.callback" {
        return callback(c, a);
    }
    let actions: Vec<&str> = ["status", "apply", "resume", "rollback"]
        .into_iter()
        .filter(|k| a.get(*k).is_some())
        .collect();
    let summarize = a.get("summary").is_some_and(py::truthy);
    if summarize {
        require(
            actions.is_empty() || actions == ["status"],
            "SUMMARY_READ_ONLY",
            "",
        )?;
    }
    if actions.is_empty() {
        return discover(c, a, summarize);
    }
    require(actions.len() == 1, "AMBIGUOUS_ACTION", "")?;
    let action = actions[0];
    let mid_value = py::item(a, action)?;
    let mut m = c.need_id("migration", mid_value)?;
    let mid = mid_value
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))?
        .to_string();
    let ownership = m
        .get("issue_ownership")
        .cloned()
        .unwrap_or_else(|| json!("factory"));
    require(
        py::eq(a.get("issue_ownership").unwrap_or(&ownership), &ownership),
        "ownership_mismatch",
        "",
    )?;
    if summarize {
        return summary(&m);
    }
    if action == "status" {
        return Ok(m);
    }
    let phase = py::item(&m, "phase")?.clone();
    let is = |p: &str| py::eq(&phase, &json!(p));
    if is("rolled_back")
        || (is("active")
            && action != "rollback"
            && (action != "resume" || m.get("worker_source").is_some_and(py::truthy)))
    {
        return Ok(m);
    }
    // Applying adopts the project (`project.adopt` builds the index) and every move of the
    // writer aligns it (`align` rebuilds the index): Python serves both while `knowledge` is
    // routed, so the request goes to Python here, before the first effect.
    super::knowledge::unported()?;
    require(
        !py::truthy(py::item(py::item(&m, "observed")?, "unknown")?),
        "UNRESOLVED_CONTROLS",
        "",
    )?;
    if is("planned") {
        require(action == "apply", "APPLY_FIRST", "")?;
        let project = format!("lisa-{}", py::slice(&mid, None, Some(10)));
        let root = py::item(&m, "root")?.clone();
        if !c.get("project", &project)?.is_some_and(|v| py::truthy(&v)) {
            crate::call(
                c,
                "project.adopt",
                &json!({"id": project, "repos": {"app": root}, "policy": {}, "issue_ownership": ownership}),
            )?;
        }
        let current = c.need("project", &project)?;
        let ok = py::eq(py::item(&current, "repos")?, &json!({"app": root}))
            && py::eq(current.get("migration").unwrap_or(&json!(mid)), &json!(mid));
        require(ok, "MIGRATION_PROJECT", "")?;
        let rev = py::item(&current, "rev")?.as_i64();
        put(
            c,
            "project",
            &project,
            &py::merge(&current, json!({"migration": mid})),
            rev,
        )?;
        for record in py::iterate(py::item(py::item(&m, "observed")?, "records")?)? {
            let key = hash(&json!([mid, record]))?;
            put(
                c,
                "legacy",
                &key,
                &json!({
                    "source": root, "observed": now(), "project": project, "record": record,
                    "visibility": "private", "confidence": "imported", "active": false,
                }),
                None,
            )?;
        }
        let ticket = format!("MIG-{}", py::slice(&mid, None, Some(10)));
        if !c.get("ticket", &ticket)?.is_some_and(|v| py::truthy(&v)) {
            let scope: Vec<&str> = TEMPLATES.iter().map(|(path, _, _)| *path).collect();
            super::work::submit(
                c,
                &json!({
                    "id": ticket, "project": project, "title": "Transfer Lisa writer",
                    "scope": scope, "acceptance": ["Control parity and single writer"],
                    "risk": "high", "dependencies": [], "budget": {"seconds": 600, "cash": 0},
                    "authorized": true, "source": "migration",
                }),
                &super::work::Submit {
                    instrument: json!("migration_readback"),
                    ..Default::default()
                },
            )?;
            let t = c.need("ticket", &ticket)?;
            require(
                py::eq(
                    t.get("instrument").unwrap_or(&Value::Null),
                    &json!("migration_readback"),
                ),
                "migration_ticket",
                "",
            )?;
            put(
                c,
                "ticket",
                &ticket,
                &py::merge(
                    &t,
                    json!({"hold": true, "state": "planning",
                           "cause": format!("managed by plan {mid}")}),
                ),
                None,
            )?;
        } else {
            let cause = c
                .need("ticket", &ticket)?
                .get("cause")
                .cloned()
                .unwrap_or(Value::Null);
            require(
                py::eq(&cause, &json!(format!("managed by plan {mid}"))),
                "migration_ticket",
                "",
            )?;
        }
        m = prepare(
            c,
            &py::merge(&m, json!({"ticket": ticket, "project": project})),
        )?;
        put(c, "migration", &mid, &m, None)?;
        c.checkpoint()?;
    }
    let mut control = Authority::new(c, py::item(&m, "control")?)?;
    let _lock = control.lock()?;
    let stop = a.get("stop_after_fence").is_some_and(py::truthy);
    reconcile(c, m, &mut control, action, stop)
}

fn reconcile(
    c: &mut Store,
    mut m: Value,
    control: &mut Authority,
    action: &str,
    stop: bool,
) -> Result<Value, Error> {
    let mid = str_of(&m, "id")?.to_string();
    let state = control.read(c)?;
    require(supported(&state), "WRITER_DRIFT", "")?;
    let drained = ["leases", "callbacks", "pending_releases"]
        .iter()
        .all(|k| !py::truthy(&state[*k]));
    require(drained, "DRAIN_WRITERS", "")?;
    let phase = |m: &Value| -> Result<Value, Error> { Ok(py::item(m, "phase")?.clone()) };
    let reverse = action == "rollback" || py::eq(&phase(&m)?, &json!("reversing"));
    let original = py::item(py::item(&m, "observed")?, "controls")?.clone();
    require(initial(&original), "CONTROL_COLLISION", "")?;
    let (fence, active) = swap(&original, &json!(mid), &json!("millwright"))?;
    let (mut reverting, mut reverted) = swap(&active, &json!(mid), &json!("lisa"))?;
    // A reversal before activation goes from the forward fence straight back to the original
    // owner. Persist the intended generation before each effect.
    if reverse {
        let early = m.get("reverse_early").is_some_and(py::truthy) || {
            let current = phase(&m)?;
            py::eq(&state, &fence)
                && (py::eq(&current, &json!("prepared")) || py::eq(&current, &json!("fenced")))
        };
        if early {
            (reverting, reverted) = swap(&original, &json!(mid), &json!("lisa"))?;
            m = py::merge(&m, json!({"reverse_early": true}));
        }
    }
    let (before, blocked, goal) = if reverse {
        (active, reverting, reverted)
    } else {
        (original, fence, active)
    };
    require(
        [&before, &blocked, &goal].iter().any(|s| py::eq(&state, s)),
        "WRITER_DRIFT",
        "",
    )?;
    mirror_state(c, &m)?;
    let result = if py::eq(&state, &goal) {
        // A prior write may have succeeded before the journal commit.
        let p = pstr(path_value(py::item(&m, "root")?)?);
        readback(&m, &p, reverse)?;
        let preserved = preserve_quality(c, &m, &p, control, reverse)?;
        let source = align(c, &m, reverse)?;
        py::merge(
            &m,
            json!({
                "phase": if reverse { "rolled_back" } else { "active" },
                "generation": py::item(&goal, "generation")?,
                "quality_preservation": preserved,
                "worker_source": source,
            }),
        )
    } else {
        if py::eq(&state, &before) {
            // Refuse an obsolete transfer before suspending the current writer.
            let p = pstr(path_value(py::item(&m, "root")?)?);
            preserve_quality(c, &m, &p, control, reverse)?;
            if reverse && py::eq(&phase(&m)?, &json!("active")) {
                // An external fence can take effect even if its acknowledgement is lost. Stop
                // admitting workers and make the direction durable first.
                m = put(
                    c,
                    "migration",
                    &mid,
                    &py::merge(&m, json!({"phase": "reversing"})),
                    None,
                )?;
                c.checkpoint()?;
                mirror_state(c, &m)?;
            }
            control.change(c, &before, &blocked)?;
        }
        m = put(
            c,
            "migration",
            &mid,
            &py::merge(
                &m,
                json!({"phase": if reverse { "reversing" } else { "fenced" }}),
            ),
            None,
        )?;
        c.checkpoint()?;
        if stop {
            return Ok(m);
        }
        transfer(c, &m, reverse, control, &blocked, &goal)?
    };
    let ticket_id = str_of(&m, "ticket")?.to_string();
    let t = c.need("ticket", &ticket_id)?;
    let shadow = canon(py::item(&m, "shadow")?)?;
    let mut outcome = Map::new();
    for k in [
        "phase",
        "generation",
        "quality_preservation",
        "worker_source",
    ] {
        outcome.insert(k.into(), py::item(&result, k)?.clone());
    }
    let evidence = vec![
        c.blob(shadow.as_bytes())?,
        c.blob(canon(&Value::Object(outcome))?.as_bytes())?,
    ];
    let result_phase = str_of(&result, "phase")?;
    put(
        c,
        "ticket",
        &ticket_id,
        &py::merge(
            &t,
            json!({
                "hold": false,
                "state": if reverse { "cancelled" } else { "completed" },
                "cause": format!("migration {result_phase}"),
                "instrument": "migration_readback",
                "evidence": evidence,
            }),
        ),
        None,
    )?;
    put(c, "migration", &mid, &result, None)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::twin::{Twin, show};

    /// `mirror_state` against Python on one home: its mirror path names the home, which a shadow
    /// fixture cannot seed for both twins. Cases stop at the project and branch checks, before
    /// `knowledge.git`.
    #[test]
    fn mirror_state_matches_python() {
        let twin = Twin::new();
        let repo = twin.home.join("checkout");
        let git = |args: &[&str]| {
            let ok = std::process::Command::new("git")
                .arg("-C")
                .arg(&repo)
                .args(args)
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .env("GIT_CONFIG_NOSYSTEM", "1")
                .env("GIT_AUTHOR_NAME", "T")
                .env("GIT_AUTHOR_EMAIL", "t@example.invalid")
                .env("GIT_COMMITTER_NAME", "T")
                .env("GIT_COMMITTER_EMAIL", "t@example.invalid")
                .output()
                .expect("git")
                .status
                .success();
            assert!(ok, "git {args:?}");
        };
        std::fs::create_dir_all(&repo).unwrap();
        git(&["init", "-q", "-b", "main"]);
        git(&["commit", "-q", "--allow-empty", "-m", "x"]);
        let root = repo.to_string_lossy().to_string();
        let mirror = |id: &str| {
            let path = twin.home.join("repos").join(id).join("app.git");
            std::fs::create_dir_all(&path).unwrap();
            path.to_string_lossy().to_string()
        };
        let projects = [
            (
                "lisa-branch",
                json!({"repos": {"app": root}, "mirrors": {"app": mirror("lisa-branch")}, "managed": false, "branch": "other"}),
            ),
            (
                "lisa-managed",
                json!({"repos": {"app": root}, "mirrors": {"app": mirror("lisa-managed")}, "managed": true, "branch": "main"}),
            ),
            (
                "lisa-repos",
                json!({"repos": {"app": "/elsewhere"}, "mirrors": {"app": mirror("lisa-repos")}, "managed": false, "branch": "main"}),
            ),
            (
                "lisa-nobranch",
                json!({"repos": {"app": root}, "mirrors": {"app": mirror("lisa-nobranch")}, "managed": false}),
            ),
        ];
        let mut seed = String::from("c = Context(home, 'seed')\n");
        for (id, row) in &projects {
            seed.push_str(&format!(
                "c.put('project', {id:?}, {})\n",
                canonical(row).unwrap()
            ));
        }
        seed.push_str("c.unlock()\nc.close()\nprint('{}')\n");
        let seed = seed.replace("false", "False").replace("true", "True");
        twin.python(&seed);
        let codes = [
            "MIGRATION_BRANCH",
            "MIGRATION_PROJECT",
            "MIGRATION_PROJECT",
            "KeyError",
        ];
        for ((id, _), code) in projects.iter().zip(codes) {
            let m = json!({"project": id, "root": root, "observed": {"head": "0"}, "commit": "1"});
            let text = canonical(&m).unwrap();
            let expected = twin.python(&format!(
                "import ops_lisa, json\nshow(lambda c: list(ops_lisa.mirror_state(c, json.loads({text:?}))), Context(home, 'twin-request'))"
            ));
            let mut c = twin.store();
            let actual = show(mirror_state(&mut c, &m).map(|r| json!([r.0, r.1, r.2, r.3])));
            assert_eq!(expected, vec![actual.clone()], "{id}");
            let shown = actual.get("error").or_else(|| actual.get("exception"));
            assert_eq!(shown, Some(&json!(code)), "{id}");
        }
    }

    #[test]
    fn paths_follow_pathlib() {
        assert_eq!(join("/a", "b"), "/a/b");
        assert_eq!(join("/", "b"), "/b");
        assert_eq!(join(".", "b"), "b");
        assert_eq!(join("a", ""), "a");
        assert_eq!(join("a", "/x//y/"), "/x/y");
        assert_eq!(parent("a/b/c"), "a/b");
        assert_eq!(parent("a"), ".");
        assert_eq!(parent("/a"), "/");
        assert_eq!(name("a/b.md"), "b.md");
        assert!(relative_to("/a/b", "/a"));
        assert!(relative_to("/a", "/a"));
        assert!(!relative_to("/ab", "/a"));
        assert!(!relative_to("a", "/a"));
        assert_eq!(relative("/a/b/c", "/a"), "b/c");
    }

    #[test]
    fn bytes_lines_split_as_python() {
        assert_eq!(
            bytes_splitlines(b"a\r\nb\rc\n\nd"),
            vec![&b"a"[..], b"b", b"c", b"", b"d"]
        );
        assert!(bytes_splitlines(b"").is_empty());
    }

    #[test]
    fn wrappers_match_with_annotation_drift_only() {
        assert!(compatible("lefthook.yml", b"a\n# x\nb", b"a\nb"));
        assert!(!compatible("lefthook.yml", b"a\n#x\nb", b"a\nb"));
        assert!(!compatible("package.json", b"a", b"a"));
    }
}
