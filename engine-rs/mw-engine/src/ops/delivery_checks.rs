//! Port of `engine/delivery_checks.py`: independent executors and the static artifact scan.
//! No Docker socket, host credentials or writable volume in workloads.
//!
//! The module owns no operation; `delivery`, `assurance` and the execution providers call it.
//! `engine/delivery_checks.py` keeps shipping while Python execution providers copy it into
//! guests and hash it (`driver_digest`, `execution_firecracker`).
//!
//! `scan` analyzes Python sources with Python's own `ast` and `compile`, run as a payload with
//! `python3 -I` that returns JSON (PORTING.md, "What stays Python").
//!
//! Dependencies: `libc` (=0.2.192, already locked by mw-store) for `os.access(path, X_OK)`;
//! `regex` (=1.13.1) for Python `re` with the same patterns; `toml` (=0.8.23) for `tomllib`.
//!
//! Known limits, each documented where it matters: JSON documents with NaN/Infinity, integers
//! beyond 64 bits or nesting deeper than 128 levels, TOML integers beyond 64 bits and TOML
//! dates (kept as text here), non-UTF-8 paths and arguments, and Python's `int(str)` for
//! non-ASCII digits.

use super::embedded::{loads, os_error, read_text, realpath, realpath_with};
use super::enroll_inventory::{join, normpath};
use crate::py;
use mw_core::{canonical, digest, sha256_hex};
use mw_store::{Error, current_uid, require, uid};
use regex::Regex;
use regex::bytes::Regex as BytesRegex;
use serde_json::{Map, Value, json};
use std::cmp::Ordering;
use std::fs;
use std::io::{Read, Seek, SeekFrom, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::os::unix::process::ExitStatusExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::{LazyLock, Mutex, OnceLock};
use std::time::{Duration, Instant};

pub const PYTHON: &str =
    "python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016";
pub const RUNTIME: &[&str] = &[
    "--pull=never",
    "--network=none",
    "--cap-drop=ALL",
    "--security-opt=no-new-privileges",
    "--user=65534:65534",
    "--pids-limit=64",
    "--memory=512m",
    "--cpus=1",
    "--read-only",
    "--tmpfs=/tmp:size=196m,mode=1777,nosuid,nodev",
    "--log-driver=none",
    "--init",
    "--env=HOME=/tmp",
    "--env=PORT=8025",
    "--env=HOST=127.0.0.1",
    "--env=PYTHONDONTWRITEBYTECODE=1",
    "--env=PYTHONHASHSEED=0",
];
/// `_WORD`: "sk-" also ends the first half of task-list and desk-setup. Behind another letter it is
/// no key when only ordinary words and numbers follow. The counts are bounds, so that a long row of
/// such words costs little time.
/// The last choice is e2e, b2b, a11y, i18n.
const WORD: &str = r"(?:[A-Z]?[a-z]{1,30}(?:[A-Z][a-z]{1,30}){0,6}[0-9]{0,8}|[A-Z]{1,30}[0-9]{0,8}|[0-9]{1,12}[a-z]{0,3}|[a-zA-Z]{1,2}[0-9]{1,2}[a-zA-Z]{1,2})";

/// `_WORDS` without its closing look-ahead `(?![a-zA-Z0-9_-])`.
fn words() -> String {
    format!(r"{WORD}(?:[-_]{{1,3}}{WORD}){{0,60}}[-_]{{0,3}}")
}

/// `_GLUED`, as Python spells it.
fn glued() -> String {
    format!(r"sk-(?!{}(?![a-zA-Z0-9_-]))[a-zA-Z0-9_-]", words())
}

/// The whole of one run of key characters is ordinary words.
static ORDINARY: LazyLock<BytesRegex> = LazyLock::new(|| {
    regex::bytes::RegexBuilder::new(&format!(r"\A(?:{})\z", words()))
        .size_limit(1 << 28)
        .dfa_size_limit(1 << 26)
        .build()
        .expect("pattern")
});
/// The alternatives of `SECRET` that begin with something other than "sk-".
static PLAIN_SECRET: LazyLock<BytesRegex> = LazyLock::new(|| {
    BytesRegex::new(
        r"-----BEGIN (?:OPENSSH |RSA |EC )?PRIVATE KEY-----|AKIA[A-Z0-9]{16}|ghp_[A-Za-z0-9]{32,}",
    )
    .expect("pattern")
});
static SK: LazyLock<BytesRegex> = LazyLock::new(|| BytesRegex::new("sk-").expect("pattern"));

fn key_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_' || b == b'-'
}

/// At `at`, just after "sk-": how many key characters follow, and whether `(?!_WORDS)` holds.
///
/// `_WORDS` consumes only key characters and must end where none follows, so it matches exactly
/// when the whole run is ordinary words.
fn key_run(data: &[u8], at: usize) -> (usize, impl Fn() -> bool + '_) {
    let run = data[at..].iter().take_while(|b| key_byte(**b)).count();
    (run, move || !ORDINARY.is_match(&data[at..at + run]))
}

/// `SECRET` from engine/delivery_checks.py. Python's pattern looks behind and ahead, which the
/// `regex` crate cannot. Each alternative begins with its own literal, so Python's leftmost match
/// is the earliest of the plain alternatives' match and the first "sk-" that holds a key.
pub struct Secret;

pub static SECRET: Secret = Secret;

impl Secret {
    /// `SECRET.pattern.decode()`.
    pub fn as_str(&self) -> String {
        format!(
            r"-----BEGIN (?:OPENSSH |RSA |EC )?PRIVATE KEY-----|AKIA[A-Z0-9]{{16}}|ghp_[A-Za-z0-9]{{32,}}|(?<![a-zA-Z0-9])sk-[a-zA-Z0-9_-]{{32,}}|{}{{32,}}",
            glued()
        )
    }

    /// `SECRET.search(data, from)` as a byte range.
    fn find_at(&self, data: &[u8], from: usize) -> Option<(usize, usize)> {
        let plain = PLAIN_SECRET
            .find_at(data, from)
            .map(|m| (m.start(), m.end()));
        let limit = plain.map_or(data.len(), |p| p.0);
        let mut at = from;
        while let Some(m) = SK.find_at(data, at) {
            let start = m.start();
            if start >= limit {
                break;
            }
            let (run, unusual) = key_run(data, m.end());
            // `(?<![a-zA-Z0-9])sk-[a-zA-Z0-9_-]{32,}`, then `sk-(?!_WORDS)[a-zA-Z0-9_-]{32,}`:
            // both take the same greedy run.
            let behind = start
                .checked_sub(1)
                .is_some_and(|b| data[b].is_ascii_alphanumeric());
            if run >= 32 && (!behind || unusual()) {
                return Some((start, m.end() + run));
            }
            at = start + 1;
        }
        plain
    }

    /// `[m.start() for m in SECRET.finditer(data)]`.
    pub fn starts(&self, data: &[u8]) -> Vec<usize> {
        let mut out = Vec::new();
        let mut at = 0;
        while let Some((start, end)) = self.find_at(data, at) {
            out.push(start);
            at = end;
        }
        out
    }

    /// `bool(SECRET.search(data))`.
    pub fn is_match(&self, data: &[u8]) -> bool {
        self.find_at(data, 0).is_some()
    }

    /// `SECRET.sub(b"[redacted]", data)`.
    pub fn redact(&self, data: &[u8]) -> Vec<u8> {
        self.sub(b"[redacted]", data)
    }

    /// `SECRET.sub(replacement, data)` for a replacement without group references.
    pub fn sub(&self, replacement: &[u8], data: &[u8]) -> Vec<u8> {
        let mut out = Vec::with_capacity(data.len());
        let mut at = 0;
        while let Some((start, end)) = self.find_at(data, at) {
            out.extend_from_slice(&data[at..start]);
            out.extend_from_slice(replacement);
            at = end;
        }
        out.extend_from_slice(&data[at..]);
        out
    }
}

/// `bool(INSIDE_A_WORD.search(data))`: `sk-(?!_WORDS)[a-zA-Z0-9_-]{20}`.
pub fn inside_a_word(data: &[u8]) -> bool {
    SK.find_iter(data).any(|m| {
        let (run, unusual) = key_run(data, m.end());
        run >= 20 && unusual()
    })
}
/// Python's `$` (end, or before a final newline) is spelled out for Rust's `regex`.
pub static PRIVATE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)(^|/)(\.env(?:\..*)?|\.git|\.npmrc|\.netrc|id_rsa|[^/]+\.(?:pem|p12|key))(\n?\z|/)",
    )
    .expect("pattern")
});
static IMAGE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\A[a-z0-9./:_-]+@sha256:[a-f0-9]{64}\z").expect("pattern"));
static ENVIRONMENT: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\Amw-[a-f0-9]+\z").expect("pattern"));
static DIRECTORY: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\A[a-zA-Z0-9_.-]+\z").expect("pattern"));
static PIN: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\A[a-f0-9]{64}\z").expect("pattern"));

/// The artifact as Python's `{name: (mode, data)}`, in insertion order.
pub type Artifact = [(String, i64, Vec<u8>)];

/// Python's `ROOT`: the `engine` folder of the installed package.
fn engine(package: &Path) -> PathBuf {
    package.join("engine")
}

fn read_bytes(path: &Path) -> Result<Vec<u8>, Error> {
    fs::read(path).map_err(|e| os_error(&e, Some(path)))
}

fn text(path: &Path) -> String {
    path.to_string_lossy().into_owned()
}

/// `iter(v)` for a JSON value: list items, dict keys, string characters; TypeError otherwise.
fn iterate(v: &Value) -> Result<Vec<Value>, Error> {
    match v {
        Value::Array(items) => Ok(items.clone()),
        Value::Object(m) => Ok(m.keys().map(|k| json!(k)).collect()),
        Value::String(s) => Ok(s.chars().map(|c| json!(c.to_string())).collect()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `hash(v)` succeeds: lists and dicts decoded from JSON are unhashable.
fn hashable(v: &Value) -> Result<(), Error> {
    match v {
        Value::Array(_) | Value::Object(_) => Err(Error::raised("TypeError")),
        _ => Ok(()),
    }
}

/// `item in container` with Python's errors: substring for text, keys for dicts.
fn contains(container: &Value, item: &Value) -> Result<bool, Error> {
    match container {
        Value::Object(m) => {
            hashable(item)?;
            Ok(item.as_str().is_some_and(|k| m.contains_key(k)))
        }
        Value::Array(a) => Ok(a.iter().any(|x| py::eq(x, item))),
        Value::String(s) => match item {
            Value::String(sub) => Ok(s.contains(sub.as_str())),
            _ => Err(Error::raised("TypeError")),
        },
        _ => Err(Error::raised("TypeError")),
    }
}

/// `obj[index]` for a JSON value and an integer index.
fn index(v: &Value, i: usize) -> Result<Value, Error> {
    match v {
        Value::Array(items) => items
            .get(i)
            .cloned()
            .ok_or_else(|| Error::raised("IndexError")),
        Value::String(s) => s
            .chars()
            .nth(i)
            .map(|c| json!(c.to_string()))
            .ok_or_else(|| Error::raised("IndexError")),
        Value::Object(_) => Err(Error::raised("KeyError")),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `int(v)`. Text follows Python's literal rules for ASCII digits only.
fn int(v: &Value) -> Result<i128, Error> {
    match v {
        Value::Bool(b) => Ok(i128::from(*b)),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                Ok(i128::from(i))
            } else if let Some(u) = n.as_u64() {
                Ok(i128::from(u))
            } else {
                let f = n.as_f64().unwrap_or(f64::NAN);
                if f.is_nan() {
                    Err(Error::raised("ValueError"))
                } else if f.is_infinite() {
                    Err(Error::raised("OverflowError"))
                } else {
                    // Finite JSON floats beyond i128 are not compared with small counts here.
                    Ok(f.trunc() as i128)
                }
            }
        }
        Value::String(s) => {
            let t = py::strip(s);
            let (negative, digits) = match t.strip_prefix('-') {
                Some(rest) => (true, rest),
                None => (false, t.strip_prefix('+').unwrap_or(t)),
            };
            let ok = !digits.is_empty()
                && digits.chars().all(|c| c.is_ascii_digit() || c == '_')
                && !digits.starts_with('_')
                && !digits.ends_with('_')
                && !digits.contains("__");
            require(ok, "", "").map_err(|_| Error::raised("ValueError"))?;
            let n: i128 = digits
                .replace('_', "")
                .parse()
                .map_err(|_| Error::raised("ValueError"))?;
            Ok(if negative { -n } else { n })
        }
        _ => Err(Error::raised("TypeError")),
    }
}

/// `min(a, b)` / `max(a, b)` keep the first argument unless the second compares beyond it.
fn compare(a: &Value, b: &Value) -> Result<Ordering, Error> {
    py::cmp(a, b).ok_or_else(|| Error::raised("TypeError"))
}

/// Python's `bytes.splitlines()`: `\n`, `\r\n` and `\r` end lines.
fn byte_lines(data: &[u8]) -> Vec<&[u8]> {
    let mut out = Vec::new();
    let mut start = 0;
    let mut i = 0;
    while i < data.len() {
        match data[i] {
            b'\n' => {
                out.push(&data[start..i]);
                i += 1;
                start = i;
            }
            b'\r' => {
                out.push(&data[start..i]);
                i += if data.get(i + 1) == Some(&b'\n') {
                    2
                } else {
                    1
                };
                start = i;
            }
            _ => i += 1,
        }
    }
    if start < data.len() {
        out.push(&data[start..]);
    }
    out
}

/// `bytes.rstrip()`: ASCII whitespace.
fn rstrip_bytes(b: &[u8]) -> &[u8] {
    let end = b
        .iter()
        .rposition(|c| !matches!(c, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c))
        .map_or(0, |i| i + 1);
    &b[..end]
}

/// A random-enough file name for scratch files. Never draws from `uid()`, whose seeded sequence
/// must stay aligned with Python's.
fn scratch_name() -> String {
    use std::sync::atomic::{AtomicU64, Ordering as Atomic};
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let n = NEXT.fetch_add(1, Atomic::Relaxed);
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| d.subsec_nanos());
    format!("tmp{:x}{n:x}{nanos:x}", std::process::id())
}

/// An anonymous temporary file, as `tempfile.TemporaryFile()` gives.
fn temporary() -> Result<fs::File, Error> {
    let dir = gettempdir()?;
    for _ in 0..100 {
        let path = dir.join(scratch_name());
        match fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&path)
        {
            Ok(f) => {
                fs::remove_file(&path).map_err(|e| os_error(&e, Some(&path)))?;
                return Ok(f);
            }
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(os_error(&e, Some(&path))),
        }
    }
    Err(Error::raised("FileExistsError"))
}

/// Wait for `child` until `timeout` seconds pass; `None` when it was killed for the timeout.
fn wait_for(child: &mut Child, timeout: Option<f64>) -> Result<Option<ExitStatus>, Error> {
    let deadline = timeout.map(|t| Instant::now() + Duration::from_secs_f64(t.max(0.0)));
    let mut pause = Duration::from_millis(1);
    loop {
        if let Some(status) = child.try_wait().map_err(|e| os_error(&e, None))? {
            return Ok(Some(status));
        }
        if deadline.is_some_and(|d| Instant::now() >= d) {
            let _ = child.kill();
            let _ = child.wait();
            return Ok(None);
        }
        std::thread::sleep(pause);
        pause = (pause * 2).min(Duration::from_millis(20));
    }
}

fn returncode(status: ExitStatus) -> i64 {
    match status.code() {
        Some(c) => i64::from(c),
        None => -i64::from(status.signal().unwrap_or(0)),
    }
}

/// Python's `subprocess` error class for a failed start.
fn start_error(e: &std::io::Error) -> String {
    os_error(e, None)
        .exception
        .unwrap_or_else(|| "OSError".into())
}

/// `private_docker()`: pin trusted child processes to the controller's local engine.
pub fn private_docker() -> Result<String, Error> {
    let mut child = Command::new("docker")
        .args([
            "context",
            "inspect",
            "--format",
            "{{ .Endpoints.docker.Host }}",
        ])
        .stdout(Stdio::piped())
        .spawn()
        .map_err(|e| Error::raised(&start_error(&e)))?;
    let mut stdout = child.stdout.take().expect("stdout");
    let reader = std::thread::spawn(move || {
        let mut out = Vec::new();
        stdout.read_to_end(&mut out).map(|_| out)
    });
    let status = wait_for(&mut child, Some(10.0))?;
    let out = reader
        .join()
        .expect("reader")
        .map_err(|e| os_error(&e, None))?;
    let status = status.ok_or_else(|| Error::raised("TimeoutExpired"))?;
    if !status.success() {
        return Err(Error::raised("CalledProcessError"));
    }
    let text = py::decode(&out)?.replace("\r\n", "\n").replace('\r', "\n");
    let endpoint = py::strip(&text).to_string();
    require(
        endpoint.starts_with("unix:///"),
        "private_docker_required",
        "",
    )?;
    Ok(endpoint)
}

/// `cmd(*args, stdin=..., timeout=..., env=..., check=..., diagnostics=...)`. Structured trials
/// accept only stdout as an answer; one limit covers both streams.
pub fn cmd(
    args: &[String],
    stdin: &[u8],
    timeout: f64,
    env: Option<&[(String, String)]>,
    check: bool,
    diagnostics: Option<&mut Map<String, Value>>,
) -> Result<(i64, String), Error> {
    let first = args.first().ok_or_else(|| Error::raised("IndexError"))?;
    let log = temporary()?;
    let err = match diagnostics {
        None => None,
        Some(_) => Some(temporary()?),
    };
    let mut command = Command::new(first);
    command.args(&args[1..]).stdin(Stdio::piped());
    command.stdout(log.try_clone().map_err(|e| os_error(&e, None))?);
    let stderr = err.as_ref().unwrap_or(&log);
    command.stderr(stderr.try_clone().map_err(|e| os_error(&e, None))?);
    if let Some(env) = env {
        command.env_clear();
        command.envs(env.iter().map(|(k, v)| (k, v)));
    }
    let unavailable = |kind: &str| Error::new("executor_unavailable", format!("{first} {kind}"));
    let mut child = command.spawn().map_err(|e| unavailable(&start_error(&e)))?;
    let mut pipe = child.stdin.take().expect("stdin");
    let input = stdin.to_vec();
    // A child may exit without reading its input; Python ignores the broken pipe too.
    let writer = std::thread::spawn(move || {
        let _ = pipe.write_all(&input);
    });
    let status = wait_for(&mut child, Some(timeout))?;
    let _ = writer.join();
    let status = status.ok_or_else(|| unavailable("TimeoutExpired"))?;
    let rc = returncode(status);
    let mut log = log;
    let size = log.seek(SeekFrom::End(0)).map_err(|e| os_error(&e, None))?;
    let mut err = err;
    let extra = match err.as_mut() {
        Some(f) => f.seek(SeekFrom::End(0)).map_err(|e| os_error(&e, None))?,
        None => 0,
    };
    require(
        size + extra <= 1024 * 1024,
        "excess_output",
        &(size + extra).to_string(),
    )?;
    if extra > 0
        && let (Some(f), Some(d)) = (err.as_mut(), diagnostics)
    {
        let mut raw = Vec::new();
        f.seek(SeekFrom::Start(0)).map_err(|e| os_error(&e, None))?;
        f.read_to_end(&mut raw).map_err(|e| os_error(&e, None))?;
        d.insert("bytes".into(), json!(extra));
        d.insert("sha256".into(), json!(sha256_hex(&raw)));
    }
    let mut data = Vec::new();
    log.seek(SeekFrom::Start(0))
        .map_err(|e| os_error(&e, None))?;
    log.read_to_end(&mut data).map_err(|e| os_error(&e, None))?;
    let data = SECRET.redact(&data);
    let data = String::from_utf8_lossy(&data).into_owned();
    if check {
        require(
            rc == 0,
            "executor_failed",
            &py::slice(&data, Some(-1200), None),
        )?;
    }
    Ok((rc, data))
}

/// `tarfile.TarInfo._create_header` for the fields a regular file or pax record uses.
fn header(name: &str, mode: i64, size: u64, kind: u8) -> Vec<u8> {
    fn stn(s: &str, length: usize) -> Vec<u8> {
        // `s.encode("ascii", "replace")`, cut or padded to `length`.
        let mut b: Vec<u8> = s
            .chars()
            .map(|c| if c.is_ascii() { c as u8 } else { b'?' })
            .collect();
        b.resize(length, 0);
        b
    }
    fn itn(n: u64, digits: usize) -> Vec<u8> {
        let mut b = format!("{n:0width$o}", width = digits - 1).into_bytes();
        b.push(0);
        b
    }
    let mut buf = Vec::with_capacity(512);
    buf.extend(stn(name, 100));
    buf.extend(itn((mode & 0o7777) as u64, 8));
    buf.extend(itn(0, 8));
    buf.extend(itn(0, 8));
    buf.extend(itn(size, 12));
    buf.extend(itn(0, 12));
    buf.extend(b"        ");
    buf.push(kind);
    buf.extend(stn("", 100));
    buf.extend(b"ustar\x0000");
    buf.extend(stn("", 32));
    buf.extend(stn("", 32));
    buf.extend(stn("", 8));
    buf.extend(stn("", 8));
    buf.extend(stn("", 155));
    buf.resize(512, 0);
    let chksum: u32 = buf.iter().map(|b| u32::from(*b)).sum();
    let field = format!("{chksum:06o}\0");
    buf[148..148 + 7].copy_from_slice(field.as_bytes());
    buf
}

/// `TarInfo.create_pax_header` with `tarfile.PAX_FORMAT` defaults for a regular file.
fn pax_member(name: &str, mode: i64, size: u64) -> Vec<u8> {
    pax_member_of(name, mode, size, b'0')
}

/// `pax_member` for a member of type `kind`.
fn pax_member_of(name: &str, mode: i64, size: u64, kind: u8) -> Vec<u8> {
    let mut records: Vec<(&str, String)> = Vec::new();
    if !name.is_ascii() || name.chars().count() > 100 {
        records.push(("path", name.to_string()));
    }
    let mut stored = size;
    if size >= 8u64.pow(11) {
        stored = 0;
        records.push(("size", size.to_string()));
    }
    let mut out = Vec::new();
    if !records.is_empty() {
        let mut payload = Vec::new();
        for (keyword, value) in &records {
            let l = keyword.len() + value.len() + 3;
            let mut p = 0;
            loop {
                let n = l + p.to_string().len();
                if n == p {
                    break;
                }
                p = n;
            }
            payload.extend(format!("{p} {keyword}={value}\n").into_bytes());
        }
        out.extend(header("././@PaxHeader", 0, payload.len() as u64, b'x'));
        let padded = payload.len().div_ceil(512) * 512;
        payload.resize(padded, 0);
        out.extend(payload);
    }
    out.extend(header(name, mode, stored, kind));
    out
}

/// `tar(files)`: Python's `tarfile` output (pax format, zero owner and time) byte for byte.
pub fn tar(files: &Artifact) -> Result<Vec<u8>, Error> {
    let mut order: Vec<&(String, i64, Vec<u8>)> = files.iter().collect();
    order.sort_by(|a, b| a.0.cmp(&b.0));
    let mut out = Vec::new();
    for (name, mode, data) in order {
        // PurePosixPath(name): relative, without "..", and already in its normal form.
        let parts: Vec<&str> = name
            .split('/')
            .filter(|p| !p.is_empty() && *p != ".")
            .collect();
        let normal = if parts.is_empty() {
            ".".to_string()
        } else {
            parts.join("/")
        };
        require(
            !name.starts_with('/') && !parts.contains(&"..") && normal == *name,
            "artifact_path",
            "",
        )?;
        out.extend(pax_member(name, *mode, data.len() as u64));
        out.extend(data);
        out.resize(out.len().div_ceil(512) * 512, 0);
    }
    out.resize(out.len() + 1024, 0);
    out.resize(out.len().div_ceil(10240) * 10240, 0);
    Ok(out)
}

/// The archive of `reach.job`: every directory and file under `source` in the order
/// `sorted(Path(source).rglob("*"))` gives, each a `TarInfo` with its permission bits and
/// otherwise the defaults (zero owner and time), in pax format. A link or anything but a plain
/// file or directory is `unsafe_file`.
pub fn tar_tree(source: &Path) -> Result<Vec<u8>, Error> {
    fn walk(dir: &Path, parts: &mut Vec<String>, found: &mut Vec<Vec<String>>) {
        // `glob` passes over a directory it cannot read, and never into a link.
        let Ok(entries) = fs::read_dir(dir) else {
            return;
        };
        for entry in entries.flatten() {
            let name = entry.file_name().to_string_lossy().into_owned();
            parts.push(name);
            found.push(parts.clone());
            let real_dir = entry.file_type().is_ok_and(|t| t.is_dir());
            if real_dir {
                walk(&entry.path(), parts, found);
            }
            parts.pop();
        }
    }
    let mut found = Vec::new();
    walk(source, &mut Vec::new(), &mut found);
    found.sort();
    let mut out = Vec::new();
    for parts in found {
        let path = parts.iter().fold(source.to_path_buf(), |p, x| p.join(x));
        let meta = fs::symlink_metadata(&path).map_err(|e| os_error(&e, Some(&path)))?;
        let kind = meta.file_type();
        require(
            !kind.is_symlink() && (kind.is_dir() || kind.is_file()),
            "unsafe_file",
            "",
        )?;
        let name = parts.join("/");
        let mode = i64::from(meta.permissions().mode() & 0o777);
        if kind.is_dir() {
            out.extend(pax_member_of(&format!("{name}/"), mode, 0, b'5'));
            continue;
        }
        let size = meta.len();
        let mut data = fs::read(&path).map_err(|e| os_error(&e, Some(&path)))?;
        if (data.len() as u64) < size {
            return Err(Error::raised("OSError")); // "unexpected end of data"
        }
        data.truncate(size as usize);
        out.extend(pax_member_of(&name, mode, size, b'0'));
        out.extend(data);
        out.resize(out.len().div_ceil(512) * 512, 0);
    }
    out.resize(out.len() + 1024, 0);
    out.resize(out.len().div_ceil(10240) * 10240, 0);
    Ok(out)
}

/// The `ast` half of `scan`, run with `python3 -I`: per file, a syntax problem, or the type
/// problems and imports Python's `ast.walk` finds, or the exception it raised.
const AST: &str = r#"
import ast, base64, json, sys
out = []
for name, raw in json.load(sys.stdin):
    data = base64.b64decode(raw)
    try:
        try:
            tree = ast.parse(data, name)
            compile(tree, name, "exec")
        except (SyntaxError, ValueError, UnicodeError) as e:
            out.append({"syntax": [str(e), getattr(e, "lineno", 1)]})
            continue
        imports, problems = [], []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.extend(a.name for a in node.names)
            if isinstance(node, ast.ImportFrom):
                imports.append(node.module or "")
            if isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Constant):
                annotation = getattr(node.annotation, "id", None)
                if (
                    annotation in ("bool", "str", "int", "float", "bytes")
                    and type(node.value.value).__name__ != annotation
                ):
                    problems.append(["type", "annotated assignment differs from literal", node.lineno])
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                types = {"str": str, "int": int, "bool": bool, "float": float}
                expected = types.get(getattr(node.returns, "id", ""))
                for stmt in node.body:
                    if (
                        expected
                        and isinstance(stmt, ast.Return)
                        and isinstance(stmt.value, ast.Constant)
                        and type(stmt.value.value) is not expected
                    ):
                        problems.append(["type", "literal return contradicts annotation", stmt.lineno])
        out.append({"problems": problems, "imports": imports})
    except Exception as e:
        out.append({"raised": type(e).__name__})
print(json.dumps(out))
"#;

/// Run the `ast` payload over `sources` (name, bytes) and return one result per source.
fn analyze(sources: &[(&str, &[u8])]) -> Result<Vec<Value>, Error> {
    let request: Vec<Value> = sources
        .iter()
        .map(|(name, data)| json!([name, base64_encode(data)]))
        .collect();
    let unavailable = |kind: &str| Error::new("executor_unavailable", format!("python3 {kind}"));
    let mut child = Command::new("python3")
        .args(["-I", "-B", "-c", AST])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| unavailable(&start_error(&e)))?;
    let mut pipe = child.stdin.take().expect("stdin");
    let input = Value::Array(request).to_string().into_bytes();
    let writer = std::thread::spawn(move || {
        let _ = pipe.write_all(&input);
    });
    let out = child
        .wait_with_output()
        .map_err(|e| unavailable(&start_error(&e)))?;
    let _ = writer.join();
    let results: Vec<Value> = serde_json::from_slice(&out.stdout)
        .ok()
        .filter(|_| out.status.success())
        .ok_or_else(|| unavailable("ast"))?;
    require(
        results.len() == sources.len(),
        "executor_unavailable",
        "python3 ast",
    )?;
    Ok(results)
}

/// Standard base64 with padding.
fn base64_encode(data: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(data.len().div_ceil(3) * 4);
    for chunk in data.chunks(3) {
        let b = [
            chunk[0],
            *chunk.get(1).unwrap_or(&0),
            *chunk.get(2).unwrap_or(&0),
        ];
        let n = (u32::from(b[0]) << 16) | (u32::from(b[1]) << 8) | u32::from(b[2]);
        for i in 0..4 {
            if i <= chunk.len() {
                out.push(TABLE[((n >> (18 - 6 * i)) & 63) as usize] as char);
            } else {
                out.push('=');
            }
        }
    }
    out
}

/// `base64.b64decode(s)` (not strict): characters outside the alphabet are skipped and a
/// complete pad ends the input, as `binascii.a2b_base64` does.
pub fn b64decode(s: &str) -> Result<Vec<u8>, Error> {
    let fail = |message: String| {
        let mut e = Error::raised(if message.is_empty() {
            "ValueError"
        } else {
            "Error"
        });
        e.message = message;
        e
    };
    require(s.is_ascii(), "", "").map_err(|_| fail(String::new()))?;
    let mut out = Vec::new();
    let (mut quad, mut left, mut pads) = (0u8, 0u8, 0u8);
    for c in s.bytes() {
        if c == b'=' {
            if quad >= 2 {
                pads += 1;
                if quad + pads >= 4 {
                    return Ok(out);
                }
            }
            continue;
        }
        let v = match c {
            b'A'..=b'Z' => c - b'A',
            b'a'..=b'z' => c - b'a' + 26,
            b'0'..=b'9' => c - b'0' + 52,
            b'+' => 62,
            b'/' => 63,
            _ => continue,
        };
        pads = 0;
        match quad {
            0 => {
                quad = 1;
                left = v;
            }
            1 => {
                quad = 2;
                out.push((left << 2) | (v >> 4));
                left = v & 0x0f;
            }
            2 => {
                quad = 3;
                out.push((left << 4) | (v >> 2));
                left = v & 0x03;
            }
            _ => {
                quad = 0;
                out.push((left << 6) | v);
                left = 0;
            }
        }
    }
    match quad {
        0 => Ok(out),
        1 => Err(fail(format!(
            "Invalid base64-encoded string: number of data characters ({}) cannot be 1 more than a multiple of 4",
            out.len() / 3 * 4 + 1
        ))),
        _ => Err(fail("Incorrect padding".into())),
    }
}

fn finding(name: &str, rule: &str, detail: &str, line: Value) -> Value {
    json!({
        "rule": rule, "severity": "blocking", "path": name, "line": line, "expected": "absent",
        "observed": py::slice(detail, None, Some(140)), "rerun": "check.run",
    })
}

/// A TOML value as Python's `tomllib` gives it, in JSON. Dates and times stay text.
fn toml_json(v: &toml::Value) -> Value {
    match v {
        toml::Value::String(s) => json!(s),
        toml::Value::Integer(i) => json!(i),
        toml::Value::Float(f) => json!(f),
        toml::Value::Boolean(b) => json!(b),
        toml::Value::Datetime(d) => json!(d.to_string()),
        toml::Value::Array(a) => Value::Array(a.iter().map(toml_json).collect()),
        toml::Value::Table(t) => {
            Value::Object(t.iter().map(|(k, v)| (k.clone(), toml_json(v))).collect())
        }
    }
}

/// `x + y` for two Python strings; TypeError for anything else.
fn concat(a: &Value, b: &str) -> Result<String, Error> {
    match a {
        Value::String(s) => Ok(format!("{s}{b}")),
        _ => Err(Error::raised("TypeError")),
    }
}

struct Scan<'a> {
    policy: &'a Value,
    findings: Vec<Value>,
    components: Vec<Value>,
}

impl Scan<'_> {
    fn problem(&mut self, name: &str, rule: &str, detail: &str, line: Value) {
        self.findings.push(finding(name, rule, detail, line));
    }

    fn component(
        &mut self,
        name: &str,
        package: &Value,
        version: &Value,
        license: Value,
        checksum: Value,
    ) -> Result<(), Error> {
        let policy = self.policy;
        let identity = format!("{}@{}", concat(package, "")?, py::str(version));
        let pins = py::get(policy, "dependency_pins", &json!({}))?.clone();
        let expected = py::get(&pins, package.as_str().unwrap_or_default(), &Value::Null)?.clone();
        self.components.push(json!({
            "package": package, "version": version, "license": license, "path": name,
            "checksum": checksum,
        }));
        if contains(py::get(policy, "banned_packages", &json!([]))?, package)?
            || contains(py::get(policy, "advisories", &json!([]))?, &json!(identity))?
        {
            self.problem(name, "dependency", &identity, json!(1));
        }
        if py::truthy(&expected)
            && (!py::eq(version, py::item(&expected, "version")?)
                || !py::eq(py::get(&expected, "checksum", &checksum)?, &checksum))
        {
            self.problem(name, "dependency_pin", &identity, json!(1));
        }
        let allowed = py::get(policy, "allowed_licenses", &Value::Null)?;
        if contains(py::get(policy, "banned_licenses", &json!([]))?, &license)?
            || (py::truthy(allowed) && !contains(py::item(policy, "allowed_licenses")?, &license)?)
        {
            self.problem(name, "license", &identity, json!(1));
        }
        Ok(())
    }

    fn label(&self, key: &str) -> Result<Value, Error> {
        let empty = json!({});
        let inventory = py::get(self.policy, "license_inventory", &empty)?;
        Ok(py::get(inventory, key, &Value::Null)?.clone())
    }

    fn manifest(&mut self, name: &str, data: &[u8]) -> Result<(), Error> {
        if name.ends_with("package-lock.json") {
            let meta = loads(data)?;
            if !contains(&meta, &json!("packages"))? {
                self.problem(name, "manifest", "lockfile v2+ required", json!(1));
            }
            let packages = py::get(&meta, "packages", &json!({}))?.clone();
            let packages = packages
                .as_object()
                .ok_or_else(|| Error::raised("AttributeError"))?;
            for (pkg, info) in packages {
                if pkg.is_empty() {
                    continue;
                }
                let tail = pkg.rsplit("node_modules/").next().unwrap_or_default();
                let package = py::get(info, "name", &json!(tail))?.clone();
                let version = py::item(info, "version")?.clone();
                let license = py::get(info, "license", &Value::Null)?.clone();
                let integrity = py::get(info, "integrity", &Value::Null)?.clone();
                self.component(name, &package, &version, license, integrity)?;
            }
        } else if name.ends_with("Cargo.lock") {
            let source = py::decode(data)?;
            let doc: toml::Table = source
                .parse()
                .map_err(|_| Error::raised("TOMLDecodeError"))?;
            let packages = doc
                .get("package")
                .ok_or_else(|| Error::raised("KeyError"))?;
            let items: Vec<toml::Value> = match packages {
                toml::Value::Array(a) => a.clone(),
                toml::Value::Table(t) => t.keys().map(|k| toml::Value::String(k.clone())).collect(),
                toml::Value::String(s) => {
                    s.chars().map(|c| toml::Value::String(c.into())).collect()
                }
                _ => return Err(Error::raised("TypeError")),
            };
            for item in items {
                let has_source = match &item {
                    toml::Value::Table(t) => t.contains_key("source"),
                    toml::Value::String(s) => s.contains("source"),
                    toml::Value::Array(a) => a
                        .iter()
                        .any(|x| matches!(x, toml::Value::String(s) if s == "source")),
                    _ => return Err(Error::raised("TypeError")),
                };
                if !has_source {
                    continue;
                }
                let toml::Value::Table(t) = &item else {
                    return Err(Error::raised("TypeError"));
                };
                let field = |key: &str| -> Result<Value, Error> {
                    t.get(key)
                        .map(toml_json)
                        .ok_or_else(|| Error::raised("KeyError"))
                };
                let package = field("name")?;
                let head = concat(&package, "@")?;
                let version = field("version")?;
                let key = format!(
                    "{head}{}",
                    version.as_str().ok_or_else(|| Error::raised("TypeError"))?
                );
                let label = self.label(&key)?;
                let checksum = t.get("checksum").map_or(Value::Null, toml_json);
                self.component(name, &package, &version, label, checksum)?;
            }
        } else if name.ends_with("requirements.txt") {
            let source = py::decode(data)?;
            for entry in py::splitlines(source) {
                let item = py::strip(entry.split('#').next().unwrap_or_default());
                if item.is_empty() {
                    continue;
                }
                match item.split_once("==") {
                    Some((package, version)) => {
                        let version = *py::split(version)
                            .first()
                            .ok_or_else(|| Error::raised("IndexError"))?;
                        let label = self.label(&format!("{package}@{version}"))?;
                        self.component(name, &json!(package), &json!(version), label, Value::Null)?;
                    }
                    None => {
                        if py::truthy(py::get(self.policy, "exact_dependencies", &Value::Null)?) {
                            self.problem(name, "dependency_pin", item, json!(1));
                        }
                    }
                }
            }
        }
        Ok(())
    }
}

/// What somebody wrote long ago. Private material, size and what the owner's policy names stop a
/// change however old they are.
pub const OLD: [&str; 5] = ["conflict", "format", "manifest", "syntax", "type"];
/// Nobody can tell what else is wrong in such a file.
pub const UNREAD: [&str; 2] = ["manifest", "syntax"];
/// Such a file cannot do its work. The rest of `OLD` is about how a line is written.
pub const BROKEN: [&str; 3] = ["manifest", "syntax", "conflict"];
const NAMED: [&str; 6] = [
    "advisories",
    "allowed_licenses",
    "banned_licenses",
    "banned_packages",
    "dependency_pins",
    "exact_dependencies",
];

/// `bytes.strip()`.
fn strip_ascii(b: &[u8]) -> &[u8] {
    let ws = |c: &u8| matches!(c, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c);
    let start = b.iter().position(|c| !ws(c)).unwrap_or(b.len());
    let end = b.iter().rposition(|c| !ws(c)).map_or(start, |i| i + 1);
    &b[start..end.max(start)]
}

/// `stops(files, findings, before, known, policy)`: the findings that stop a change. `before` are
/// the files it began with, and `known` is what was found in those.
///
/// What was there already stays visible, but does not count. A line that moved is still the old
/// one. A copy of it is new. A file that could not be read has to be right once somebody changes
/// it.
pub fn stops(
    files: &Artifact,
    findings: &[Value],
    before: &Artifact,
    known: &[Value],
    policy: &Value,
) -> Result<Vec<Value>, Error> {
    let old = stopping(files, findings, before, known, policy)?;
    Ok(findings
        .iter()
        .zip(old)
        .filter(|(_, o)| !o)
        .map(|(f, _)| f.clone())
        .collect())
}

/// A finding as `key` reads it: its path, rule, observed value and the stripped bytes of its line.
type Key = (String, String, String, Vec<u8>);

/// `stops`, as whether each of `findings` was there before (`id(f) in old`).
pub fn stopping(
    files: &Artifact,
    findings: &[Value],
    before: &Artifact,
    known: &[Value],
    policy: &Value,
) -> Result<Vec<bool>, Error> {
    use std::collections::HashMap;
    let now: HashMap<&str, &[u8]> = files
        .iter()
        .map(|(n, _, d)| (n.as_str(), d.as_slice()))
        .collect();
    let then: HashMap<&str, &[u8]> = before
        .iter()
        .map(|(n, _, d)| (n.as_str(), d.as_slice()))
        .collect();
    let lines = |current: bool, path: &str| -> Vec<Vec<u8>> {
        let data = if current { &now } else { &then }
            .get(path)
            .copied()
            .unwrap_or(b"");
        byte_lines(data).into_iter().map(<[u8]>::to_vec).collect()
    };
    let text = |v: &Value| -> Result<String, Error> {
        v.as_str()
            .map(str::to_string)
            .ok_or_else(|| Error::raised("TypeError"))
    };
    let key = |f: &Value, current: bool| -> Result<Key, Error> {
        let path = text(py::item(f, "path")?)?;
        let rows = lines(current, &path);
        let line = py::item(f, "line")?
            .as_i64()
            .ok_or_else(|| Error::raised("TypeError"))?;
        let code = if 0 < line && line <= rows.len() as i64 {
            strip_ascii(&rows[(line - 1) as usize]).to_vec()
        } else {
            Vec::new()
        };
        let observed =
            canonical(py::item(f, "observed")?).map_err(|_| Error::raised("TypeError"))?;
        Ok((path, text(py::item(f, "rule")?)?, observed, code))
    };
    // The last line that changed in this file. What comes after it is still in its place.
    let last = |path: &str| -> usize {
        let (a, b) = (lines(false, path), lines(true, path));
        let shortest = a.len().min(b.len());
        let front = a
            .iter()
            .zip(&b)
            .position(|(x, y)| x != y)
            .unwrap_or(shortest);
        let back = a
            .iter()
            .rev()
            .zip(b.iter().rev())
            .position(|(x, y)| x != y)
            .unwrap_or(shortest);
        b.len() - back.min(shortest - front)
    };
    let empty = json!({});
    let asked = |f: &Value| -> Result<bool, Error> {
        if py::item(f, "rule")? == "manifest" {
            for k in NAMED {
                if py::truthy(py::get(policy, k, &Value::Null)?) {
                    return Ok(true);
                }
            }
            return Ok(false);
        }
        let Value::Object(forbidden) = py::get(policy, "forbidden_imports", &empty)? else {
            return Err(Error::raised("AttributeError"));
        };
        let path = text(py::item(f, "path")?)?;
        Ok(forbidden
            .iter()
            .any(|(prefix, names)| py::truthy(names) && path.starts_with(prefix.as_str())))
    };
    let rule_of = |f: &Value| -> Result<String, Error> { text(py::item(f, "rule")?) };
    let kept = |rule: &str| OLD.contains(&rule) && !UNREAD.contains(&rule);
    let mut left: Vec<(Key, i64)> = Vec::new();
    for f in known {
        if kept(&rule_of(f)?) {
            let k = key(f, false)?;
            match left.iter_mut().find(|(x, _)| *x == k) {
                Some(slot) => slot.1 += 1,
                None => left.push((k, 1)),
            }
        }
    }
    let mut old = vec![false; findings.len()];
    for (i, f) in findings.iter().enumerate() {
        if UNREAD.contains(&rule_of(f)?.as_str()) && !asked(f)? {
            let path = text(py::item(f, "path")?)?;
            let current = now
                .get(path.as_str())
                .ok_or_else(|| Error::raised("KeyError"))?;
            if then.get(path.as_str()).is_some_and(|b| b == current) {
                old[i] = true;
            }
        }
    }
    // A copy can stand above the old line. So the lines that are still in their place are matched
    // first.
    let mut order: Vec<(bool, usize)> = Vec::new();
    for (i, f) in findings.iter().enumerate() {
        if kept(&rule_of(f)?) {
            let line = py::item(f, "line")?
                .as_i64()
                .ok_or_else(|| Error::raised("TypeError"))?;
            order.push((line <= last(&text(py::item(f, "path")?)?) as i64, i));
        }
    }
    order.sort_by_key(|(above, _)| *above);
    for (_, i) in order {
        let k = key(&findings[i], true)?;
        if let Some(slot) = left.iter_mut().find(|(x, _)| *x == k)
            && slot.1 > 0
        {
            slot.1 -= 1;
            old[i] = true;
        }
    }
    Ok(old)
}

/// `scan(files, policy)`: blocking findings, dependency inventory, components and imports.
pub fn scan(files: &Artifact, policy: &Value) -> Result<Value, Error> {
    // The `ast` payload runs once, before the files are visited in order.
    let flagged = |name: &str, data: &[u8]| SECRET.is_match(data) || PRIVATE.is_match(name);
    let sources: Vec<(&str, &[u8])> = files
        .iter()
        .filter(|(name, _, data)| name.ends_with(".py") && !flagged(name, data))
        .map(|(name, _, data)| (name.as_str(), data.as_slice()))
        .collect();
    let mut analyzed = if sources.is_empty() {
        Vec::new()
    } else {
        analyze(&sources)?
    }
    .into_iter();
    let mut s = Scan {
        policy,
        findings: Vec::new(),
        components: Vec::new(),
    };
    let mut inventory = Map::new();
    let mut imports = Map::new();
    for (name, _, data) in files {
        if flagged(name, data) {
            s.problem(name, "credentials", "private material", json!(1));
            continue;
        }
        let limit = py::get(policy, "max_file_bytes", &json!(8 * 1024 * 1024))?.clone();
        if compare(&json!(data.len()), &limit)? == Ordering::Greater {
            s.problem(name, "size", &data.len().to_string(), json!(1));
        }
        if !data.contains(&0) {
            for (i, line) in byte_lines(data).into_iter().enumerate() {
                let n = json!(i + 1);
                if line.starts_with(b"<<<<<<< ") || line.starts_with(b">>>>>>> ") {
                    s.problem(name, "conflict", "unresolved marker", n.clone());
                }
                let code = [".py", ".rs", ".js"].iter().any(|x| name.ends_with(x));
                if code && rstrip_bytes(line) != line {
                    s.problem(name, "format", "trailing whitespace", n);
                }
            }
        }
        if name.ends_with(".py") {
            let result = analyzed.next().expect("analysis");
            if let Some(kind) = result.get("raised").and_then(Value::as_str) {
                return Err(Error::raised(kind));
            }
            if let Some(syntax) = result.get("syntax") {
                let detail = syntax[0].as_str().unwrap_or_default();
                s.problem(name, "syntax", detail, syntax[1].clone());
                continue;
            }
            for p in result["problems"].as_array().into_iter().flatten() {
                s.problem(
                    name,
                    "type",
                    p[1].as_str().unwrap_or_default(),
                    p[2].clone(),
                );
            }
            let found = result["imports"].as_array().cloned().unwrap_or_default();
            imports.insert(name.clone(), Value::Array(found.clone()));
            let rules = py::get(policy, "forbidden_imports", &json!({}))?.clone();
            let rules = rules
                .as_object()
                .ok_or_else(|| Error::raised("AttributeError"))?;
            for (prefix, forbidden) in rules {
                if !name.starts_with(prefix.as_str()) {
                    continue;
                }
                let mut hit = false;
                'search: for x in &found {
                    let x = x.as_str().unwrap_or_default();
                    for rule in iterate(forbidden)? {
                        if py::eq(&json!(x), &rule) || x.starts_with(&concat(&rule, ".")?) {
                            hit = true;
                            break 'search;
                        }
                    }
                }
                if hit {
                    s.problem(name, "architecture", "forbidden dependency", json!(1));
                }
            }
        }
        let manifests = [
            "package-lock.json",
            "package.json",
            "Cargo.lock",
            "requirements.txt",
            "pyproject.toml",
        ];
        if manifests.iter().any(|x| name.ends_with(x)) {
            inventory.insert(name.clone(), json!(sha256_hex(data)));
            if let Err(e) = s.manifest(name, data) {
                let caught = [
                    "ValueError",
                    "AttributeError",
                    "TypeError",
                    "IndexError",
                    "KeyError",
                ]
                .iter()
                .any(|c| py::raised(&e, c));
                if !caught {
                    return Err(e);
                }
                s.problem(name, "manifest", "invalid dependency metadata", json!(1));
            }
        }
    }
    Ok(json!({
        "findings": s.findings, "inventory": inventory, "components": s.components,
        "imports": imports, "files": files.len(),
    }))
}

/// `image(policy)`: a preinstalled image pinned by digest.
pub fn image(policy: &Value) -> Result<String, Error> {
    let default = json!(PYTHON);
    let value = py::get(policy, "image", &default)?;
    let value = value.as_str().ok_or_else(|| Error::raised("TypeError"))?;
    require(
        IMAGE.is_match(value) && !value.starts_with('-'),
        "untrusted_image",
        "pin a preinstalled Docker image digest",
    )?;
    Ok(value.to_string())
}

/// `tempfile.gettempdir()`: the first candidate folder where a file can be created.
pub fn gettempdir() -> Result<PathBuf, Error> {
    static CACHE: OnceLock<PathBuf> = OnceLock::new();
    if let Some(dir) = CACHE.get() {
        return Ok(dir.clone());
    }
    let mut candidates: Vec<String> = ["TMPDIR", "TEMP", "TMP"]
        .iter()
        .filter_map(|k| std::env::var(k).ok().filter(|v| !v.is_empty()))
        .collect();
    candidates.extend(["/tmp", "/var/tmp", "/usr/tmp"].map(String::from));
    let cwd = std::env::current_dir().map_or_else(|_| ".".to_string(), |p| text(&p));
    candidates.push(cwd.clone());
    for dir in candidates {
        let dir = if dir == "." {
            dir
        } else {
            normpath(&join(&[&cwd, &dir]))
        };
        for _ in 0..100 {
            let path = Path::new(&dir).join(scratch_name());
            let opened = fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .custom_flags(libc::O_NOFOLLOW)
                .open(&path);
            match opened {
                Ok(mut f) => {
                    let written = f.write_all(b"blat");
                    drop(f);
                    let _ = fs::remove_file(&path);
                    if written.is_ok() {
                        let found = PathBuf::from(&dir);
                        let _ = CACHE.set(found.clone());
                        return Ok(found);
                    }
                    break;
                }
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(_) => break,
            }
        }
    }
    Err(Error::raised("FileNotFoundError"))
}

/// `input_directory(name)`: the private folder that holds one workload's input copy.
pub fn input_directory(name: &str) -> Result<PathBuf, Error> {
    require(ENVIRONMENT.is_match(name), "invalid_environment", "")?;
    let base = match std::env::var("MW_HOME") {
        Ok(home) if !home.is_empty() => home,
        _ => text(&gettempdir()?),
    };
    Ok(realpath_with(&base, false)?.join(format!(".input-{name}")))
}

pub fn docker_cli(endpoint: Option<&str>) -> Result<Vec<String>, Error> {
    let Some(endpoint) = endpoint else {
        return Ok(vec!["docker".into()]);
    };
    require(
        endpoint.starts_with("unix:///"),
        "private_docker_required",
        "",
    )?;
    Ok(vec!["docker".into(), "--host".into(), endpoint.into()])
}

fn strings(items: &[&str]) -> Vec<String> {
    items.iter().map(|s| (*s).to_string()).collect()
}

/// `container_exists(name)`. Docker filters by substring: compare the returned names exactly and
/// include stopped containers. An unavailable daemon fails the check.
pub fn container_exists(name: &str, endpoint: Option<&str>) -> Result<bool, Error> {
    require(ENVIRONMENT.is_match(name), "invalid_environment", "")?;
    let mut args = docker_cli(endpoint)?;
    args.extend(strings(&["ps", "-a", "--filter"]));
    args.push(format!("name={name}"));
    args.extend(strings(&["--format", "{{.Names}}"]));
    let (_, names) = cmd(&args, b"", 60.0, None, true, None)?;
    Ok(py::splitlines(&names).contains(&name))
}

pub fn remove(name: &str, endpoint: Option<&str>) -> Result<(), Error> {
    if name.is_empty() {
        return Ok(());
    }
    let directory = input_directory(name)?;
    let mut args = docker_cli(endpoint)?;
    args.extend(strings(&["rm", "-f", name]));
    cmd(&args, b"", 60.0, None, false, None)?;
    require(!container_exists(name, endpoint)?, "quarantine", name)?;
    if fs::metadata(&directory).is_ok() {
        let link = fs::symlink_metadata(&directory)
            .map(|m| m.file_type().is_symlink())
            .unwrap_or(false);
        let owner = fs::metadata(&directory)
            .map_err(|e| os_error(&e, Some(&directory)))?
            .uid();
        require(!link && owner == current_uid(), "invalid_environment", "")?;
        let input = directory.join("input.tar");
        match fs::remove_file(&input) {
            Err(e) if e.kind() != std::io::ErrorKind::NotFound => {
                return Err(os_error(&e, Some(&input)));
            }
            _ => {}
        }
        fs::remove_dir(&directory).map_err(|e| os_error(&e, Some(&directory)))?;
    }
    Ok(())
}

/// The keyword arguments of `launch`.
#[derive(Default)]
pub struct Launch<'a> {
    pub persistent: bool,
    pub name: Option<String>,
    pub runtime_id: String,
    pub stdin: Vec<u8>,
    pub endpoint: Option<String>,
    pub deadline: Option<Instant>,
    #[allow(clippy::type_complexity)]
    pub guard: Option<&'a mut dyn FnMut(&str) -> Result<(), Error>>,
    pub diagnostics: Option<&'a mut Map<String, Value>>,
    /// `there`: run the same command on another machine (`reach.check`).
    #[allow(clippy::type_complexity)]
    pub there: Option<&'a dyn Fn(&super::reach::There) -> Result<(i64, bool, Vec<u8>), Error>>,
}

/// `launch(artifact, policy, command, cwd, ...)`: run `command` in a fresh container on a
/// read-only copy of the artifact.
pub fn launch(
    artifact: &Path,
    policy: &Value,
    command: &Value,
    cwd: &Value,
    options: Launch,
) -> Result<(i64, String), Error> {
    let name = match options.name.filter(|n| !n.is_empty()) {
        Some(n) => n,
        None => format!("mw-{}", uid()),
    };
    let cwd = cwd.as_str().ok_or_else(|| Error::raised("TypeError"))?;
    require(
        DIRECTORY.is_match(cwd) && cwd != "..",
        "invalid_directory",
        "",
    )?;
    let words: Vec<String> = command
        .as_array()
        .filter(|a| !a.is_empty() && a.iter().all(Value::is_string))
        .map(|a| {
            a.iter()
                .map(|x| x.as_str().unwrap_or_default().to_string())
                .collect()
        })
        .unwrap_or_default();
    require(!words.is_empty(), "missing_executor", "")?;
    let mut runtime = strings(RUNTIME);
    let limited = !options.persistent && {
        let keys = policy
            .as_object()
            .ok_or_else(|| Error::raised("AttributeError"))?;
        [
            "check_memory_mib",
            "check_scratch_mib",
            "check_scratch_exec",
        ]
        .iter()
        .any(|k| keys.contains_key(*k))
    };
    if limited {
        let (_, memory, scratch) = super::delivery_inputs::limits(policy)?;
        runtime.retain(|a| !a.starts_with("--memory=") && !a.starts_with("--tmpfs=/tmp:"));
        let access = if py::truthy(py::get(policy, "check_scratch_exec", &Value::Null)?) {
            "exec"
        } else {
            "noexec"
        };
        runtime.push(format!("--memory={memory}m"));
        runtime.push(format!("--memory-swap={memory}m"));
        runtime.push(format!(
            "--tmpfs=/tmp:size={scratch}m,mode=1777,nosuid,nodev,{access}"
        ));
    }
    let mut args = docker_cli(options.endpoint.as_deref())?;
    args.extend(strings(&["run", "--name", &name, "--label"]));
    args.push(format!("millwright={}", options.runtime_id));
    args.extend(runtime);
    args.extend(strings(&["--entrypoint", "/bin/sh"]));
    if !options.stdin.is_empty() {
        args.push("-i".into());
    }
    if options.persistent {
        args.push("-d".into());
    }
    // The runtime can emit diagnostics before startup. For JSON observations establish the
    // boundary before exec, then require the entire application stream.
    let marker = if options.stdin.is_empty() {
        String::new()
    } else {
        format!("mw-application-{}", uid())
    };
    let announce = if marker.is_empty() {
        String::new()
    } else {
        format!("echo {marker} && ")
    };
    let mut payload = vec![
        image(policy)?,
        "-ec".into(),
        format!(
            "mkdir /tmp/app && cd /tmp/app && tar xf /input.tar && cd \"$1\" && shift && {announce}exec \"$@\""
        ),
        "millwright".into(),
        cwd.to_string(),
    ];
    payload.extend(words);
    if let Some(there) = options.there {
        require(
            !options.persistent && options.stdin.is_empty(),
            "execution_requirements",
            "",
        )?;
        let (_, memory, scratch) = super::delivery_inputs::limits(policy)?;
        let timeout = py::get(policy, "timeout", &json!(90))?.clone();
        let seconds = if py::lt(&timeout, &json!(300))? {
            timeout
        } else {
            json!(300)
        };
        let executable = py::truthy(py::get(policy, "check_scratch_exec", &Value::Null)?);
        let (rc, late, output) = there(&super::reach::There {
            image: &payload[0],
            command: &payload[1..],
            memory,
            scratch,
            executable,
            swap: !limited,
            seconds,
        })?;
        require(!late, "executor_unavailable", "docker TimeoutExpired")?;
        require(
            output.len() <= 1024 * 1024,
            "excess_output",
            &output.len().to_string(),
        )?;
        let data = SECRET.redact(&output);
        return Ok((rc, String::from_utf8_lossy(&data).into_owned()));
    }
    // Linux preserves host UID and mode across bind mounts. Give the non-root workload a
    // readable copy inside a private directory. Never chmod the store.
    let directory = input_directory(&name)?;
    fs::DirBuilder::new()
        .mode(0o700)
        .create(&directory)
        .map_err(|e| os_error(&e, Some(&directory)))?;
    let mounted = directory.join("input.tar");
    let source = read_bytes(artifact)?;
    fs::write(&mounted, &source).map_err(|e| os_error(&e, Some(&mounted)))?;
    fs::set_permissions(&mounted, fs::Permissions::from_mode(0o444))
        .map_err(|e| os_error(&e, Some(&mounted)))?;
    args.push("--mount".into());
    args.push(format!(
        "type=bind,src={},dst=/input.tar,readonly",
        text(&mounted)
    ));
    if let Some(guard) = options.guard {
        guard(&sha256_hex(&read_bytes(&mounted)?))?;
    }
    let limit = py::get(policy, "timeout", &json!(90))?.clone();
    let mut timeout = if compare(&limit, &json!(300))? == Ordering::Less {
        limit
    } else {
        json!(300)
    };
    if let Some(deadline) = options.deadline {
        let now = Instant::now();
        let remaining = if deadline >= now {
            (deadline - now).as_secs_f64()
        } else {
            -(now - deadline).as_secs_f64()
        };
        if compare(&json!(remaining), &timeout)? == Ordering::Less {
            timeout = json!(remaining);
        }
        require(
            compare(&timeout, &json!(0))? == Ordering::Greater,
            "budget_exhausted",
            "",
        )?;
    }
    let seconds = match &timeout {
        Value::Bool(b) => f64::from(u8::from(*b)),
        v => v.as_f64().unwrap_or(0.0),
    };
    // Detached stdout is a container ID. A request on stdin expects a JSON response. Ordinary
    // test logs keep both streams for skip and failure details.
    let mut local = Map::new();
    let diagnostics = match options.diagnostics {
        Some(d) => Some(d),
        None if options.persistent || !options.stdin.is_empty() => Some(&mut local),
        None => None,
    };
    args.extend(payload);
    let (rc, mut output) = cmd(
        &args,
        &options.stdin,
        seconds,
        None,
        options.persistent,
        diagnostics,
    )?;
    if !marker.is_empty() && rc == 0 {
        let line = format!("{marker}\n");
        require(
            output.matches(marker.as_str()).count() == 1 && output.contains(&line),
            "executor_unavailable",
            "",
        )?;
        output = output
            .split_once(&line)
            .map(|(_, rest)| rest.to_string())
            .unwrap_or_default();
    }
    Ok((rc, output))
}

pub fn driver_digest(package: &Path) -> Result<String, Error> {
    let root = engine(package);
    let mut parts = Vec::new();
    for file in [
        "delivery_checks.py",
        "delivery_inline.py",
        "delivery_unittest.py",
    ] {
        parts.push(json!(sha256_hex(&read_bytes(&root.join(file))?)));
    }
    digest(&Value::Array(parts)).map_err(|_| Error::raised("ValueError"))
}

/// Registered product cases must detect a changed slot or total respectively. The challenge
/// driver uses the same return perturbations for arbitrary helpers.
pub fn product_faults() -> Value {
    json!({
        "test_slot": ["app.booking.appointment", "slot", -1],
        "test_order": ["app.checkout.checkout", null, 2],
    })
}

/// What `observations` returns: delivery credit, controls, every case result and the suite's
/// identity.
#[derive(Debug, Clone, PartialEq)]
pub struct Observed {
    pub passed: Vec<Value>,
    pub controls: Vec<Value>,
    pub results: Map<String, Value>,
    pub identity: Value,
}

impl Observed {
    fn empty() -> Observed {
        Observed {
            passed: Vec::new(),
            controls: Vec::new(),
            results: Map::new(),
            identity: Value::Null,
        }
    }
}

/// `k, v = item`: exactly two members.
fn unpack(item: &Value) -> Result<(Value, Value), Error> {
    let members = iterate(item)?;
    require(members.len() == 2, "", "").map_err(|_| Error::raised("ValueError"))?;
    let mut it = members.into_iter();
    Ok((it.next().expect("key"), it.next().expect("value")))
}

/// `sorted(values)`: TypeError when Python would have to compare unorderable values.
fn sorted(values: &[Value]) -> Result<Vec<Value>, Error> {
    let mut out = values.to_vec();
    let mut failed = false;
    out.sort_by(|a, b| {
        py::cmp(a, b).unwrap_or_else(|| {
            failed = true;
            Ordering::Equal
        })
    });
    require(!failed, "", "").map_err(|_| Error::raised("TypeError"))?;
    Ok(out)
}

fn loads_text(s: &str) -> Result<Value, Error> {
    serde_json::from_str(s).map_err(|_| Error::raised("JSONDecodeError"))
}

/// `observations(mode, payloads, rc)`: separate normal-arm observations from cases earning
/// delivery credit.
pub fn observations(mode: Option<&str>, payloads: &[String], rc: i64) -> Result<Observed, Error> {
    if payloads.is_empty() || !(rc == 0 || rc == 1) {
        return Ok(Observed::empty());
    }
    let first = loads_text(&payloads[0])?;
    let rows = py::item(&first, "rows")?.clone();
    // dict(rows), keeping Python's key equality (1 == 1.0 == True).
    let mut results: Vec<(Value, Value)> = Vec::new();
    let mut count = 0usize;
    match &rows {
        Value::Object(m) => {
            for (k, v) in m {
                results.push((json!(k), v.clone()));
                count += 1;
            }
        }
        other => {
            for element in iterate(other)? {
                let members = match &element {
                    Value::Array(_) | Value::Object(_) | Value::String(_) => iterate(&element)?,
                    _ => return Err(Error::raised("TypeError")),
                };
                require(members.len() == 2, "", "").map_err(|_| Error::raised("ValueError"))?;
                hashable(&members[0])?;
                match results.iter_mut().find(|(k, _)| py::eq(k, &members[0])) {
                    Some(slot) => slot.1 = members[1].clone(),
                    None => results.push((members[0].clone(), members[1].clone())),
                }
                count += 1;
            }
        }
    }
    let lookup = |key: &Value| results.iter().any(|(k, _)| py::eq(k, key));
    let states = ["passed", "failed", "skipped", "error"];
    let invalid = count != results.len()
        || !results
            .iter()
            .all(|(k, _)| k.as_str().is_some_and(|s| !py::strip(s).is_empty()))
        || {
            for (_, v) in &results {
                hashable(v)?;
            }
            !results
                .iter()
                .all(|(_, v)| states.iter().any(|s| py::eq(v, &json!(s))))
        }
        || (rc != 0)
            != results
                .iter()
                .any(|(_, v)| py::eq(v, &json!("failed")) || py::eq(v, &json!("error")));
    if invalid {
        return Ok(Observed::empty());
    }
    let as_map = |pairs: &[(Value, Value)]| -> Map<String, Value> {
        pairs
            .iter()
            .map(|(k, v)| (k.as_str().unwrap_or_default().to_string(), v.clone()))
            .collect()
    };
    let inline = mode == Some("inline") && {
        let replay = int(py::item(&first, "replay")?)?;
        i128::try_from(payloads.len()).ok() == Some(1 + replay)
    };
    if inline {
        let mut passed = py::item(&first, "passed")?.clone();
        if payloads.len() == 2 {
            let trial = loads_text(&payloads[1])?;
            if py::truthy(py::item(&trial, "hits")?) {
                // A command-level assertion cannot stand in for individual named cases.
                if !py::truthy(py::get(&trial, "rejected", &Value::Null)?) {
                    passed = json!([]);
                }
                let failed = iterate(py::get(&trial, "failed", &json!([]))?)?;
                for f in &failed {
                    hashable(f)?;
                }
                if !results
                    .iter()
                    .all(|(k, _)| failed.iter().any(|f| py::eq(k, f)))
                {
                    return Ok(Observed {
                        results: as_map(&results),
                        ..Observed::empty()
                    });
                }
            }
        }
        if let Value::Array(items) = &passed
            && items.iter().all(|k| k.is_string() && !lookup(k))
        {
            let mut credit = items.clone();
            for row in iterate(&rows)? {
                let (k, v) = unpack(&row)?;
                if py::eq(&v, &json!("passed")) {
                    credit.push(k);
                }
            }
            return Ok(Observed {
                passed: credit,
                results: as_map(&results),
                ..Observed::empty()
            });
        }
    }
    if mode == Some("unittest") {
        let identity = py::item(&first, "digest")?.clone();
        let skipped = results.iter().any(|(_, v)| py::eq(v, &json!("skipped")));
        if payloads.len() == 1 && (rc != 0 || skipped) {
            return Ok(Observed {
                results: as_map(&results),
                identity,
                ..Observed::empty()
            });
        }
        let all_passed =
            !results.is_empty() && results.iter().all(|(_, v)| py::eq(v, &json!("passed")));
        if payloads.len() == 2 && rc == 0 && all_passed {
            let reports = loads_text(&payloads[1])?;
            if let Value::Array(reports) = &reports {
                let names: Vec<Value> = results.iter().map(|(k, _)| k.clone()).collect();
                let mut cases = Vec::new();
                for r in reports {
                    cases.push(py::item(r, "case")?.clone());
                }
                let same = {
                    let a = sorted(&names)?;
                    let b = sorted(&cases)?;
                    a.len() == b.len() && a.iter().zip(&b).all(|(x, y)| py::eq(x, y))
                };
                if same {
                    let mut passed = Vec::new();
                    for r in reports {
                        let detected = py::eq(py::item(r, "outcome")?, &json!("detected"));
                        let hits = py::get(r, "hits", &Value::Null)?;
                        let counted = detected
                            && (hits.is_i64() || hits.is_u64())
                            && compare(py::item(r, "hits")?, &json!(0))? == Ordering::Greater;
                        if counted {
                            passed.push(py::item(r, "case")?.clone());
                        }
                    }
                    return Ok(Observed {
                        passed,
                        controls: reports.clone(),
                        results: as_map(&results),
                        identity,
                    });
                }
            }
        }
    }
    Ok(Observed::empty())
}

/// How `test_command` runs a wrapped command without a container: `(command, cwd)`.
pub type Executor<'a> = &'a mut dyn FnMut(&Value, &Value) -> Result<(i64, String), Error>;

/// `test_command(artifact, policy, spec, executor=None)`: run one registered check command and
/// classify what it proved.
/// `adapter(argv)`: how the cases of this command are seen. None when they cannot be.
pub fn adapter(argv: &Value) -> Result<Option<&'static str>, Error> {
    if !py::truthy(argv) {
        return Ok(None);
    }
    let head = index(argv, 0)?;
    if !(head == "python3" || head == "python") {
        return Ok(None);
    }
    let rest: Vec<Value> = argv.as_array().map(|a| a[1..].to_vec()).unwrap_or_default();
    if rest == [json!("-m"), json!("unittest"), json!("-v")]
        || rest == [json!("-m"), json!("unittest")]
    {
        return Ok(Some("unittest"));
    }
    let flag = rest.first().cloned().unwrap_or(Value::Null);
    if rest.len() >= 2
        && ["-c", "-ISc", "-Ic"]
            .iter()
            .any(|f| py::eq(&flag, &json!(f)))
    {
        return Ok(Some("inline"));
    }
    Ok(None)
}

pub fn test_command(
    package: &Path,
    artifact: &Path,
    policy: &Value,
    spec: &Value,
    executor: Option<Executor>,
) -> Result<Value, Error> {
    let start = Instant::now();
    let root = engine(package);
    let name = format!("mw-{}", uid());
    let marker = format!("mw-results-{}:", uid());
    let argv = py::item(spec, "argv")?.clone();
    let mut command = argv.clone();
    let mode = adapter(&argv)?;
    if let Some(found) = mode {
        let program = index(&argv, 0)?;
        let rest: Vec<Value> = argv.as_array().map(|a| a[1..].to_vec()).unwrap_or_default();
        let flag = rest.first().cloned().unwrap_or(Value::Null);
        if found == "unittest" {
            let product = py::truthy(py::get(policy, "product", &Value::Null)?)
                && py::eq(py::item(spec, "id")?, &json!("product"));
            let faults = if product { product_faults() } else { json!({}) };
            command = json!([
                program,
                "-IBc",
                read_text(&root.join("delivery_unittest.py"))?,
                marker,
                canonical(&faults).map_err(|_| Error::raised("ValueError"))?,
                i64::from(contains(spec, &json!("compare_paths"))?).to_string(),
            ]);
        } else {
            let flag = flag.as_str().unwrap_or_default();
            let mut words = vec![
                program,
                json!(if flag.contains('S') { "-ISBc" } else { "-IBc" }),
                json!(read_text(&root.join("delivery_inline.py"))?),
                json!(marker),
                json!(read_text(&root.join("delivery_unittest.py"))?),
                rest[1].clone(),
                json!(i64::from(flag.contains('I')).to_string()),
            ];
            words.extend(rest[2..].iter().cloned());
            command = Value::Array(words);
        }
    }
    let (command, token) = delivery_readiness_wrap(artifact, policy, &command, mode.is_some())?;
    let cwd = py::get(spec, "cwd", &json!("."))?.clone();
    let (rc, text) = match executor {
        Some(run) => run(&command, &cwd)?,
        None => {
            let launched = launch(
                artifact,
                policy,
                &command,
                &cwd,
                Launch {
                    name: Some(name.clone()),
                    ..Launch::default()
                },
            );
            remove(&name, None)?;
            launched?
        }
    };
    let (text, preparation) = delivery_readiness_unwrap(&token, &text)?;
    let expected = py::get(spec, "cases", &json!([]))?.clone();
    let payloads: Vec<String> = py::splitlines(&text)
        .into_iter()
        .filter_map(|line| line.strip_prefix(marker.as_str()).map(str::to_string))
        .collect();
    let observed = match observations(mode, &payloads, rc) {
        Ok(o) => o,
        Err(e)
            if ["ValueError", "KeyError", "TypeError"]
                .iter()
                .any(|c| py::raised(&e, c)) =>
        {
            Observed::empty()
        }
        Err(e) => return Err(e),
    };
    let passed = Value::Array(observed.passed.clone());
    let established = |case: &Value| -> Result<bool, Error> {
        if mode != Some("unittest") {
            return contains(&passed, case);
        }
        let mut matches = Vec::new();
        for r in &observed.controls {
            let named = py::item(r, "case")?;
            let hit = py::eq(named, case) || {
                let named = named
                    .as_str()
                    .ok_or_else(|| Error::raised("AttributeError"))?;
                named.ends_with(&format!(".{}", concat(case, "")?))
            };
            if hit {
                matches.push(named.clone());
            }
        }
        Ok(!matches.is_empty()
            && matches
                .iter()
                .all(|m| observed.passed.iter().any(|p| py::eq(p, m))))
    };
    let mut missing = Vec::new();
    for case in iterate(&expected)? {
        if !established(&case)? {
            missing.push(case);
        }
    }
    let mut distinct: Vec<&Value> = Vec::new();
    for p in &observed.passed {
        hashable(p)?;
        if !distinct.iter().any(|d| py::eq(d, p)) {
            distinct.push(p);
        }
    }
    let actual = distinct.len();
    let enough = (py::truthy(&expected) || py::truthy(py::get(spec, "minimum", &Value::Null)?))
        && {
            let one = json!(1);
            let m = py::get(spec, "minimum", &one)?;
            let floor = if compare(m, &json!(1))? == Ordering::Greater {
                m.clone()
            } else {
                json!(1)
            };
            compare(&json!(actual), &floor)? != Ordering::Less
        };
    let state = if [125, 126, 127].contains(&rc) {
        "unavailable"
    } else if rc != 0 {
        "failed"
    } else if text.contains("skipped=") {
        "skipped"
    } else if !missing.is_empty() || !enough {
        "inconclusive"
    } else {
        "passed"
    };
    let mut out = preparation;
    // Shadow builds pin the elapsed time to 0.0, as engine-rs/shadow/python_entry.py does for
    // this module's `time.monotonic`: it is never reproducible.
    let elapsed = if mw_store::shadow_clock().is_some() {
        0.0
    } else {
        start.elapsed().as_secs_f64()
    };
    let fields = [
        ("rule", py::item(spec, "id")?.clone()),
        ("argv", argv.clone()),
        ("adapter", json!(mode.unwrap_or("unattested"))),
        ("expected", expected.clone()),
        ("observed", json!(actual)),
        ("passed_cases", passed.clone()),
        ("case_results", Value::Object(observed.results.clone())),
        ("test_digest", observed.identity.clone()),
        ("controls", Value::Array(observed.controls.clone())),
        ("missing", Value::Array(missing)),
        ("state", json!(state)),
        ("rc", json!(rc)),
        ("elapsed", json!(elapsed)),
        ("log", json!(text)),
    ];
    for (k, v) in fields {
        // dict(**preparation, rule=...) refuses a repeated keyword.
        require(!out.contains_key(k), "", "").map_err(|_| Error::raised("TypeError"))?;
        out.insert(k.into(), v);
    }
    Ok(Value::Object(out))
}

pub const FETCH: &str = "
import http.client,json,sys,time,base64
def fetch(path):
    for n in range(25):
        c=http.client.HTTPConnection('127.0.0.1',8025,timeout=2)
        try:
            c.request('GET',path)
            r=c.getresponse()
            return {'status':r.status,'content':base64.b64encode(r.read(512*1024)).decode()}
        except OSError:
            if n==24:raise
            time.sleep(.08)
        finally:
            c.close()
";

/// Keep every observation fresh. Starting three separate interpreters per request can leave
/// concurrent readers waiting past the live notes deadline. `FETCH` comes first.
pub const READBACK_TAIL: &str = "
import hashlib,tarfile
from pathlib import Path
def observe(path):
    try:
        return fetch(path)
    except (OSError, http.client.HTTPException):
        return {'status':None}

def installed(expected):
    try:
        archive = Path('/input.tar')
        if hashlib.sha256(archive.read_bytes()).hexdigest() != expected:
            return False
        with tarfile.open(archive) as tf:
            for item in tf:
                p = Path('/tmp/app') / item.name
                if p.resolve() != p or not p.is_file() or p.read_bytes() != tf.extractfile(item).read():
                    return False
    except (OSError, tarfile.TarError, EOFError):
        return False
    return True

result = {'status':observe('/')['status']}
if result['status'] == 200:
    result['installed'] = not sys.argv[1] or installed(sys.argv[1])
    if result['installed'] and sys.argv[2] == 'script':
        result['script'] = observe('/millwright.js')
print(json.dumps(result))
";

pub fn readback_script() -> String {
    format!("{FETCH}{READBACK_TAIL}")
}

/// `response(name, path)`: one GET inside the running container.
pub fn response(name: &str, path: &str) -> Result<Value, Error> {
    require(
        path.starts_with('/') && !path.starts_with("//"),
        "invalid_path",
        "",
    )?;
    let args = vec![
        "docker".into(),
        "exec".into(),
        name.into(),
        "/usr/local/bin/python3".into(),
        "-ISc".into(),
        format!("{FETCH}print(json.dumps(fetch(sys.argv[1])))"),
        path.into(),
    ];
    let (_, value) = cmd(&args, b"", 10.0, None, true, None)?;
    loads_text(&value)
}

/// `readback(name, release, artifact, script=...)`: the inspected instance serves this release
/// from these files.
pub fn readback(
    name: &str,
    release: &Value,
    artifact: Option<&str>,
    script: Option<&str>,
) -> Result<String, Error> {
    let args = strings(&["docker", "inspect", "--type=container", name]);
    let data = index(&loads_text(&cmd(&args, b"", 60.0, None, true, None)?.1)?, 0)?;
    let labels = py::item(py::item(&data, "Config")?, "Labels")?;
    let matches = py::eq(py::get(labels, "millwright", &Value::Null)?, release)
        && py::truthy(py::item(py::item(&data, "State")?, "Running")?)
        && py::eq(
            py::item(py::item(&data, "HostConfig")?, "NetworkMode")?,
            &json!("none"),
        );
    require(matches, "target_mismatch", "")?;
    // Use the inspected instance. Verify the script against the manifest here, independently
    // of the application's reported status and installed files.
    let id = py::item(&data, "Id")?
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))?
        .to_string();
    let args = vec![
        "docker".into(),
        "exec".into(),
        id.clone(),
        "/usr/local/bin/python3".into(),
        "-ISc".into(),
        readback_script(),
        artifact.unwrap_or_default().to_string(),
        if script.is_some() { "script" } else { "" }.to_string(),
    ];
    let (code, raw) = cmd(&args, b"", 10.0, None, false, None)?;
    require(code == 0, "executor_failed", "")?;
    let result = loads_text(&raw)?;
    require(
        py::eq(py::item(&result, "status")?, &json!(200)),
        "unhealthy_target",
        "",
    )?;
    require(
        py::item(&result, "installed")? == &json!(true),
        "target_mismatch",
        "",
    )?;
    if let Some(script) = script {
        let reply = py::item(&result, "script")?;
        require(
            !py::item(reply, "status")?.is_null(),
            "unhealthy_target",
            "",
        )?;
        let served = py::eq(py::item(reply, "status")?, &json!(200)) && {
            let content = py::item(reply, "content")?
                .as_str()
                .ok_or_else(|| Error::raised("TypeError"))?;
            sha256_hex(&b64decode(content)?) == script
        };
        require(served, "serving_version", "")?;
    }
    Ok(id)
}

/// `check_browser_pin()` for the value of `MW_CHECK_CHROME_SHA256`. Only the controller can
/// choose an installed channel. Never accept a path from a ticket.
pub fn browser_pin(value: Option<&str>) -> Result<Option<String>, Error> {
    let ok = match value {
        None => true,
        Some(v) => cfg!(target_os = "linux") && PIN.is_match(v),
    };
    require(ok, "unsupported_check_browser", "")?;
    Ok(value.map(str::to_string))
}

pub fn check_browser_pin() -> Result<Option<String>, Error> {
    match std::env::var_os("MW_CHECK_CHROME_SHA256") {
        None => browser_pin(None),
        Some(v) => match v.to_str() {
            Some(s) => browser_pin(Some(s)),
            None => browser_pin(Some("\u{fffd}")),
        },
    }
}

fn ctime_ns(m: &fs::Metadata) -> i128 {
    i128::from(m.ctime()) * 1_000_000_000 + i128::from(m.ctime_nsec())
}

/// `chrome_digest(path, device, inode, changed)`. The inode and ctime can be identical across
/// two different writes on a coarse filesystem clock. Validate the bytes at every readback.
pub fn chrome_digest(path: &Path, device: u64, inode: u64, changed: i128) -> Result<String, Error> {
    let mut f = fs::File::open(path).map_err(|e| os_error(&e, Some(path)))?;
    let info = f.metadata().map_err(|e| os_error(&e, None))?;
    require(
        (info.dev(), info.ino(), ctime_ns(&info)) == (device, inode, changed),
        "changed_check_browser",
        "",
    )?;
    let mut data = Vec::new();
    f.read_to_end(&mut data).map_err(|e| os_error(&e, None))?;
    Ok(sha256_hex(&data))
}

/// `os.access(path, os.X_OK)`.
fn executable(path: &Path) -> bool {
    use std::os::unix::ffi::OsStrExt;
    let Ok(c) = std::ffi::CString::new(path.as_os_str().as_bytes()) else {
        return false;
    };
    // SAFETY: `c` is a valid NUL-terminated path for the duration of the call.
    #[allow(unsafe_code)]
    unsafe {
        libc::access(c.as_ptr(), libc::X_OK) == 0
    }
}

/// `system_chrome(pin)`: Playwright's Linux stable channel, proved separately from bundled
/// Chromium.
pub fn system_chrome(pin: &str) -> Result<Value, Error> {
    let path = Path::new("/opt/google/chrome/chrome");
    let attempt = || -> Result<Value, Error> {
        require(
            realpath(&text(path))? == path && path.is_file() && executable(path),
            "untrusted_check_browser",
            "",
        )?;
        let before = fs::metadata(path).map_err(|e| os_error(&e, Some(path)))?;
        let value = chrome_digest(path, before.dev(), before.ino(), ctime_ns(&before))?;
        let after = fs::metadata(path).map_err(|e| os_error(&e, Some(path)))?;
        require(
            (before.dev(), before.ino()) == (after.dev(), after.ino())
                && ctime_ns(&before) == ctime_ns(&after),
            "changed_check_browser",
            "",
        )?;
        require(value == pin, "changed_check_browser", "")?;
        let mtime_ns = i128::from(before.mtime()) * 1_000_000_000 + i128::from(before.mtime_nsec());
        Ok(json!({
            "channel": "chrome", "executable": text(path),
            "modified": i64::try_from(mtime_ns.div_euclid(1_000_000)).unwrap_or(i64::MAX),
            "sha256": value,
        }))
    };
    attempt().map_err(|e| {
        if py::raised(&e, "OSError") {
            Error::new("missing_check_browser", "")
        } else {
            e
        }
    })
}

/// Environment variables passed through to a trusted local tool, when set.
fn passed_env(keys: &[&str]) -> Vec<(String, String)> {
    keys.iter()
        .filter_map(|k| std::env::var(k).ok().map(|v| ((*k).to_string(), v)))
        .collect()
}

static PLAYWRIGHT: Mutex<Option<(PathBuf, Value)>> = Mutex::new(None);

const PLAYWRIGHT_SCRIPT: &str = r#"
const path = require("node:path"), fs = require("node:fs");
const here = process.argv[1];
const resolve = module => require.resolve(module, {paths:[here]});
const pw = require(resolve("playwright"));
const chrome = pw.chromium.executablePath();
const inventory = require(path.join(path.dirname(resolve("playwright-core/package.json")), "browsers.json"));
console.log(JSON.stringify({node:process.version, playwright:require(resolve("playwright/package.json")).version,
  revisions:inventory.browsers.filter(r=>r.name.startsWith("chromium")),
  executable:chrome, modified:fs.existsSync(chrome)?fs.statSync(chrome).mtimeMs:null}));
"#;

/// `playwright_identity()`, cached after its first success. Resolve from the installation, never
/// the project or its node_modules.
pub fn playwright_identity(package: &Path) -> Result<Value, Error> {
    let mut cache = PLAYWRIGHT.lock().unwrap_or_else(|e| e.into_inner());
    if let Some((at, value)) = cache.as_ref()
        && at == package
    {
        return Ok(value.clone());
    }
    let env = passed_env(&["PATH", "HOME", "PLAYWRIGHT_BROWSERS_PATH"]);
    let args = vec![
        "node".into(),
        "-e".into(),
        PLAYWRIGHT_SCRIPT.into(),
        text(&engine(package)),
    ];
    let value = loads_text(&cmd(&args, b"", 60.0, Some(&env), true, None)?.1)?;
    *cache = Some((package.to_path_buf(), value.clone()));
    Ok(value)
}

pub fn browser_identity(package: &Path) -> Result<Value, Error> {
    let pin = check_browser_pin()?;
    let overrides = match pin {
        Some(pin) => system_chrome(&pin)?,
        None => json!({}),
    };
    let base = playwright_identity(package)?;
    require(base.is_object(), "", "").map_err(|_| Error::raised("TypeError"))?;
    let ui = sha256_hex(&read_bytes(&engine(package).join("delivery_ui.js"))?);
    let mut out = py::merge(&base, json!({"ui": ui}));
    out = py::merge(&out, overrides);
    Ok(out)
}

/// `browser(name, history, design, expected_script, scenario)`: the served page in Playwright.
pub fn browser(
    package: &Path,
    name: &str,
    history: &Value,
    design: &Value,
    expected_script: &str,
    scenario: &str,
) -> Result<Value, Error> {
    let served = |path: &str| -> Result<String, Error> {
        let reply = response(name, path)?;
        require(
            py::eq(py::item(&reply, "status")?, &json!(200)),
            "missing_asset",
            path,
        )?;
        let content = py::item(&reply, "content")?
            .as_str()
            .ok_or_else(|| Error::raised("TypeError"))?;
        Ok(py::decode(&b64decode(content)?)?.to_string())
    };
    let script = served("/millwright.js")?;
    require(
        sha256_hex(script.as_bytes()) == expected_script,
        "asset_digest",
        "",
    )?;
    let runtime = browser_identity(package)?;
    let payload = json!({
        "html": served("/")?, "script": script, "history": history, "design": design,
        "container": name, "scenario": scenario,
        "channel": py::get(&runtime, "channel", &json!(""))?,
    });
    let mut env = passed_env(&["HOME", "PATH", "PLAYWRIGHT_BROWSERS_PATH", "TMPDIR"]);
    env.push(("DOCKER_HOST".into(), private_docker()?));
    let args = vec!["node".into(), text(&engine(package).join("delivery_ui.js"))];
    let request = canonical(&payload).map_err(|_| Error::raised("ValueError"))?;
    let (_, result) = cmd(&args, request.as_bytes(), 35.0, Some(&env), true, None)?;
    require(
        runtime == browser_identity(package)?,
        "changed_check_browser",
        "",
    )?;
    loads_text(&result)
}

/// `integrated(artifact, policy, ticket, history, expected_script)`: the candidate served on an
/// isolated network, driven through the journey and the browser.
pub fn integrated(
    package: &Path,
    artifact: &Path,
    policy: &Value,
    ticket: &Value,
    history: &Value,
    expected_script: &str,
) -> Result<Value, Error> {
    let name = format!("mw-{}", uid());
    let outcome = (|| -> Result<Value, Error> {
        let (_, instance) = launch(
            artifact,
            policy,
            &json!(["python3", "server.py"]),
            &json!("app"),
            Launch {
                persistent: true,
                name: Some(name.clone()),
                runtime_id: name.clone(),
                ..Launch::default()
            },
        )?;
        let file = artifact
            .file_name()
            .map(|f| f.to_string_lossy().into_owned())
            .unwrap_or_default();
        readback(&name, &json!(name), Some(&file), None)?;
        let preparation =
            delivery_readiness_browser(&name, py::strip(&instance), artifact, policy)?;
        let scenario = py::get(ticket, "scenario", &json!("basic"))?.clone();
        require(
            ["basic", "checkout", "waitlist"]
                .iter()
                .any(|s| py::eq(&scenario, &json!(s))),
            "unknown_scenario",
            "",
        )?;
        let scenario = scenario.as_str().unwrap_or_default().to_string();
        let runner = format!("mw-{}", uid());
        let mut args = strings(&["docker", "run", "-i", "--name", &runner, RUNTIME[0]]);
        args.push(format!("--network=container:{name}"));
        args.extend(strings(&RUNTIME[2..]));
        args.extend(strings(&[
            PYTHON,
            "python3",
            "-IS",
            "-",
            "http://127.0.0.1:8025",
            &scenario,
        ]));
        let verify = read_bytes(&engine(package).join("economy_verify.py"));
        let ran = verify.and_then(|stdin| cmd(&args, &stdin, 60.0, None, false, None));
        remove(&runner, None)?;
        let (rc, log) = ran?;
        let tail = py::slice(&log, Some(-1200), None);
        require(rc == 0, "journey_failed", &tail)?;
        let design = py::get(ticket, "design", &Value::Null)?.clone();
        let ui = browser(package, &name, history, &design, expected_script, &scenario)?;
        Ok(py::merge(
            &preparation,
            json!({"scenario": scenario, "driver": tail, "ui": ui}),
        ))
    })();
    remove(&name, None)?;
    outcome
}

fn delivery_readiness_wrap(
    artifact: &Path,
    policy: &Value,
    command: &Value,
    driver: bool,
) -> Result<(Value, Value), Error> {
    super::delivery_readiness::wrap(artifact, policy, command, driver)
}

fn delivery_readiness_unwrap(
    token: &Value,
    text: &str,
) -> Result<(String, Map<String, Value>), Error> {
    super::delivery_readiness::unwrap(token, text)
}

fn delivery_readiness_browser(
    name: &str,
    instance: &str,
    artifact: &Path,
    policy: &Value,
) -> Result<Value, Error> {
    super::delivery_readiness::browser(name, instance, artifact, policy)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::twin::{Scratch, root, run_python};

    /// Python's `show`: the result, the engine error, or the built-in exception's name.
    fn show<T>(r: Result<T, Error>, ok: impl FnOnce(T) -> Value) -> Value {
        match r {
            Ok(v) => json!({"ok": ok(v)}),
            Err(e) => match e.exception {
                Some(name) => json!({"exception": name}),
                None => json!({"error": e.code, "message": e.text()}),
            },
        }
    }

    fn hex(b: &[u8]) -> String {
        b.iter().map(|x| format!("{x:02x}")).collect()
    }

    /// `SECRET.sub`, `SECRET.search` and `INSIDE_A_WORD.search` against Python's `re` on keys,
    /// ordinary hyphenated words behind "sk-", and generated text around "sk-".
    #[test]
    fn secret_matches_python() {
        let mut cases: Vec<Vec<u8>> = [
            "s\x6b-abcdefghijklmnopqrstuvwxyz0123456789",
            "tas\x6b-listing-and-more-words-than-you-can-count",
            "des\x6b-setupGuideForTheNewOfficeBuildingFloor2",
            "tas\x6b-Abcdefghijklmnopqrstuvwxyz0123456789ABCD",
            "tas\x6b-abcdefghijklmnopqrstuvwxyzabcdefghijklmnop",
            "xs\x6b-proj-QWERTYUIOPasdfghjklZXCVBNM1234567890",
            "ris\x6b-assessment-for-the-quarterly-planning-cycle-v2",
            "tas\x6b-e2e-and-b2b-checks-with-a11y-and-i18n-strings",
            "tas\x6b-e2e-b2b-a11y-i18n-e2e-b2b-a11y-i18n-x9y9z",
            "as\x6b-ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789__--",
            // Split so this source holds no key a secret check would refuse.
            concat!(
                "AKIA",
                "ABCDEFGHIJKLMNOP and ghp_",
                "abcdefghijklmnopqrstuvwxyz0123456789"
            ),
            concat!("-----BEGIN ", "PRIVATE KEY-----\ns\x6b-"),
            "s\x6b-s\x6b-s\x6b-abcdefghijklmnopqrstuvwxyz0123456789abc",
            "tas\x6b-a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6",
            "tas\x6b-123456789012abc-123456789012abc-x",
            "tas\x6b-ABCDEFGHIJKLMNOPQRSTUVWXYZABCDEFG-word",
        ]
        .iter()
        .map(|s| s.as_bytes().to_vec())
        .collect();
        cases.push(b"bis\x6b-\xff\xfeabcdefghijklmnopqrstuvwxyz0123456789".to_vec());
        let long: String = (0..70).map(|i| format!("word{i}-")).collect();
        cases.push(format!("task-{long}").into_bytes());
        cases.push(format!("task-{long}{long}").into_bytes());
        // Generated: a small alphabet around "sk-", so the edges of every rule come up.
        let parts: [&[u8]; 14] = [
            b"sk-",
            b"a",
            b"bc",
            b"Word",
            b"ABC",
            b"12",
            b"x9",
            b"-",
            b"_",
            b"--",
            b" ",
            b"Q",
            b"lowercaseletters",
            b"\xe9",
        ];
        let mut seed: u64 = 0x5eed;
        for _ in 0..3000 {
            let mut text = Vec::new();
            for _ in 0..(seed % 40 + 8) {
                seed = seed
                    .wrapping_mul(6364136223846793005)
                    .wrapping_add(1442695040888963407);
                text.extend_from_slice(parts[(seed >> 33) as usize % parts.len()]);
            }
            cases.push(text);
        }
        let script = "import json, sys\nsys.path.insert(0, sys.argv[1])\nimport delivery_checks as d\n\
            out = []\nfor h in json.load(sys.stdin):\n    b = bytes.fromhex(h)\n    \
            out.append([d.SECRET.sub(b'[redacted]', b).hex(), bool(d.SECRET.search(b)), \
            bool(d.INSIDE_A_WORD.search(b))])\nprint(json.dumps(out))\n";
        let engine = root().join("engine");
        let scratch = Scratch::new("secret-twin");
        let request = json!(cases.iter().map(|c| hex(c)).collect::<Vec<_>>());
        let out = run_python(
            &["-c", script, engine.to_str().expect("path")],
            request.to_string().as_bytes(),
            &scratch.0,
        );
        let want: Vec<Value> = serde_json::from_slice(&out).expect("python output");
        assert_eq!(want.len(), cases.len());
        for (case, want) in cases.iter().zip(&want) {
            let got = json!([
                hex(&SECRET.redact(case)),
                SECRET.is_match(case),
                inside_a_word(case)
            ]);
            assert_eq!(&got, want, "{}", String::from_utf8_lossy(case));
        }
    }

    fn unhex(s: &str) -> Vec<u8> {
        (0..s.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&s[i..i + 2], 16).expect("hex"))
            .collect()
    }

    fn files(v: &Value) -> Vec<(String, i64, Vec<u8>)> {
        v.as_array()
            .expect("files")
            .iter()
            .map(|f| {
                (
                    f[0].as_str().expect("name").to_string(),
                    f[1].as_i64().expect("mode"),
                    unhex(f[2].as_str().expect("data")),
                )
            })
            .collect()
    }

    fn file(name: &str, mode: i64, data: &[u8]) -> Value {
        json!([name, mode, hex(data)])
    }

    const HARNESS: &str = r#"
import base64, json, os, sys
sys.path.insert(0, sys.argv[1])
import delivery_checks as d
from core import Error

def show(f, *a, **k):
    try:
        return {"ok": f(*a, **k)}
    except Error as e:
        return {"error": e.code, "message": str(e)}
    except Exception as e:
        return {"exception": type(e).__name__}

def files(fs):
    return {n: (m, bytes.fromhex(h)) for n, m, h in fs}

def cmd(c):
    diagnostics = {} if c["diagnostics"] else None
    rc, data = d.cmd(*c["args"], stdin=bytes.fromhex(c["stdin"]), timeout=c["timeout"],
                     env=c["env"], check=c["check"], diagnostics=diagnostics)
    return [rc, data, diagnostics]

def pin(v):
    if v is None:
        os.environ.pop("MW_CHECK_CHROME_SHA256", None)
    else:
        os.environ["MW_CHECK_CHROME_SHA256"] = v
    return d.check_browser_pin()

req = json.load(sys.stdin)
out = {
    "constants": [d.PYTHON, d.RUNTIME, d.PRODUCT_FAULTS, d.FETCH, d.READBACK,
                  d.SECRET.pattern.decode(), d.PRIVATE.pattern],
    "tar": [show(lambda fs: d.tar(files(fs)).hex(), c) for c in req["tar"]],
    "scan": [show(lambda c: d.scan(files(c["files"]), c["policy"]), c) for c in req["scan"]],
    "observations": [show(lambda c: list(d.observations(c["mode"], c["payloads"], c["rc"])), c)
                     for c in req["observations"]],
    "image": [show(d.image, p) for p in req["image"]],
    "b64": [show(lambda s: base64.b64decode(s).hex(), s) for s in req["b64"]],
    "cmd": [show(cmd, c) for c in req["cmd"]],
    "input_directory": [show(lambda n: str(d.input_directory(n)), n) for n in req["input_directory"]],
    "docker_cli": [show(d.docker_cli, e) for e in req["docker_cli"]],
    "pin": [show(pin, v) for v in req["pin"]],
    "launch": [show(lambda c: d.launch(d.Path(c["artifact"]), c["policy"], c["command"], c["cwd"],
                                       c["persistent"]), c) for c in req["launch"]],
    "chrome": [show(lambda c: d.chrome_digest(d.Path(c[0]), c[1], c[2], c[3]), c)
               for c in req["chrome"]],
    "system_chrome": show(d.system_chrome, "0" * 64),
    "driver_digest": show(d.driver_digest),
    "response": show(d.response, "mw-abc", "//x"),
    "remove": show(d.remove, ""),
}
print(json.dumps(out))
"#;

    fn tar_cases() -> Vec<Value> {
        let long = "d/".repeat(60) + "f.txt";
        let hundred = "a".repeat(100);
        let over = "a".repeat(101);
        vec![
            json!([]),
            json!([file("a.txt", 0o644, b"hi\n")]),
            json!([
                file("z/b.py", 0o755, &[b'x'; 511]),
                file("a/c", 0o600, &[b'y'; 512]),
                file("m", 0o644, &[b'z'; 513]),
            ]),
            json!([file("big", 0o644, &vec![7u8; 10_000])]),
            json!([file("neg", -1, b"x"), file("type", 0o100644, b"y")]),
            json!([file(&long, 0o644, b"long")]),
            json!([file(&hundred, 0o644, b"100"), file(&over, 0o644, b"101")]),
            json!([
                file("dir/\u{fc}ber.txt", 0o644, b"u"),
                file("\u{1f600}", 0o644, b"")
            ]),
            json!([file(&"\u{e9}".repeat(60), 0o644, b"two-byte")]),
            json!([file(".", 0o644, b"dot")]),
            json!([file("", 0o644, b"")]),
            json!([file("/abs", 0o644, b"")]),
            json!([file("a/../b", 0o644, b"")]),
            json!([file("..", 0o644, b"")]),
            json!([file("a//b", 0o644, b"")]),
            json!([file("./a", 0o644, b"")]),
            json!([file("a/", 0o644, b"")]),
            json!([file("ok", 0o644, b"1"), file("x/./y", 0o644, b"")]),
        ]
    }

    fn scan_cases() -> Vec<Value> {
        let lock = br#"{"lockfileVersion": 3, "packages": {"": {"name": "root"},
            "node_modules/left-pad": {"version": "1.3.0", "license": "MIT", "integrity": "sha512-x"},
            "node_modules/a/node_modules/b": {"name": "bee", "version": "2.0.0", "license": "GPL-3.0"}}}"#;
        let cargo = b"[[package]]\nname = \"serde\"\nversion = \"1.0.0\"\nsource = \"registry+https://example.invalid\"\nchecksum = \"abc\"\n\n[[package]]\nname = \"local\"\nversion = \"0.1.0\"\n";
        let reqs = b"# pinned\nrequests==2.31.0 ; python_version > '3'\nflask\n\nnumpy == 1.26.0  # note\nweird==\n";
        let python = b"import os, sys as system\nfrom app.db import models\nfrom . import sibling\nx: int = 'text'\ny: str = 'ok'\n\ndef f() -> int:\n    return 'no'\n\nasync def g() -> bool:\n    return 1\n";
        let deep = format!("x = {}1\n", "-".repeat(100_000));
        let all = json!([
            file("app/main.py", 0o644, python),
            file("app/bad.py", 0o644, b"def broken(:\n    pass\n"),
            file(
                "app/ws.py",
                0o644,
                b"x = 1   \n<<<<<<< HEAD\ny = 2\n>>>>>>> other\n"
            ),
            file("src/lib.rs", 0o644, b"fn a() {}\t\r\nfn b() {}\r"),
            file("notes.txt", 0o644, b"trailing   \n"),
            file(".env", 0o600, b"A=1\n"),
            // Split so this source holds no secret a delivery check would refuse.
            file(
                "config/keys.txt",
                0o644,
                concat!("AKIA", "ABCDEFGHIJKLMNOP\n").as_bytes()
            ),
            file("bin/blob", 0o644, b"\0<<<<<<< x\n"),
            file("package-lock.json", 0o644, lock),
            file("web/package.json", 0o644, b"{}"),
            file("Cargo.lock", 0o644, cargo),
            file("requirements.txt", 0o644, reqs),
            file("pyproject.toml", 0o644, b"[project]\nname = 'x'\n"),
        ]);
        let policy_full = json!({
            "forbidden_imports": {"app/": ["os.path", "app.db"], "lib/": ["sys"]},
            "banned_packages": ["flask", "bee"],
            "advisories": ["requests@2.31.0"],
            "dependency_pins": {"serde": {"version": "1.0.0", "checksum": "zzz"},
                                "left-pad": {"version": "1.3.0"}},
            "banned_licenses": ["GPL-3.0"],
            "allowed_licenses": ["MIT", "Apache-2.0"],
            "license_inventory": {"serde@1.0.0": "MIT", "requests@2.31.0": "Apache-2.0"},
            "exact_dependencies": true,
            "max_file_bytes": 40,
        });
        vec![
            json!({"files": all, "policy": {}}),
            json!({"files": all, "policy": policy_full}),
            json!({"files": [file("a.py", 0o644, b"x = 1\n")], "policy": {"max_file_bytes": "x"}}),
            json!({"files": [file("a.py", 0o644, b"x = 1\n")], "policy": []}),
            json!({"files": [file("a.txt", 0o644, b"x")], "policy": []}),
            json!({"files": [file("app/a.py", 0o644, b"import os\n")],
                   "policy": {"forbidden_imports": {"app/": [5]}}}),
            json!({"files": [file("app/a.py", 0o644, b"import os\n")],
                   "policy": {"forbidden_imports": {"app/": "os"}}}),
            json!({"files": [file("app/a.py", 0o644, b"x = 1\n")],
                   "policy": {"forbidden_imports": {"app/": 5}}}),
            json!({"files": [file("app/a.py", 0o644, b"import os\n")],
                   "policy": {"forbidden_imports": []}}),
            json!({"files": [
                file("n.py", 0o644, b"x = 1\0\n"),
                file("l.py", 0o644, b"# -*- coding: latin-1 -*-\ns = '\xe9'\n"),
                file("u.py", 0o644, b"s = '\xff'\n"),
                file("e.py", 0o644, b""),
            ], "policy": {}}),
            json!({"files": [file("deep.py", 0o644, deep.as_bytes())], "policy": {}}),
            json!({"files": [
                file("package-lock.json", 0o644, b"{\"lockfileVersion\": 1}"),
                file("a/package-lock.json", 0o644, b"{"),
                file("b/package-lock.json", 0o644, b"[\"packages\"]"),
                file("c/package-lock.json", 0o644, b"5"),
                file("d/package-lock.json", 0o644, b"{\"packages\": {\"x\": {\"name\": \"x\"}}}"),
                file("e/package-lock.json", 0o644, b"{\"packages\": {\"x\": []}}"),
                file("f/package-lock.json", 0o644, b"{\"packages\": {\"x\": {\"name\": 5, \"version\": 1}}}"),
                file("g/package-lock.json", 0o644, b"\xef\xbb\xbf{\"packages\": {}}"),
                file("h/package-lock.json", 0o644, b"\xff\xfe{\0}\0"),
                file("i/package-lock.json", 0o644, b"{\"packages\": \"text\"}"),
                file("j/package-lock.json", 0o644, b"{\"packages\": {\"node_modules/q\": {\"version\": [1, 2], \"license\": [\"MIT\"]}}}"),
            ], "policy": {"dependency_pins": {"q": ["1"]}}}),
            json!({"files": [
                file("Cargo.lock", 0o644, b"[[package]\n"),
                file("a/Cargo.lock", 0o644, b"x = 1\n"),
                file("b/Cargo.lock", 0o644, b"package = 'sourcey'\n"),
                file("c/Cargo.lock", 0o644, b"package = 5\n"),
                file("d/Cargo.lock", 0o644, b"[package]\nsource = 1\nname = 'x'\n"),
                file("e/Cargo.lock", 0o644, b"[[package]]\nsource = 'x'\nname = 5\nversion = '1'\n"),
                file("f/Cargo.lock", 0o644, b"[[package]]\nsource = 'x'\nname = 'n'\n"),
                file("g/Cargo.lock", 0o644, b"package = [['source'], 3]\n"),
                file("h/Cargo.lock", 0o644, b"\xff"),
                file("i/Cargo.lock", 0o644, b"[[package]]\nsource = 'x'\nname = 'n'\nversion = '2'\nchecksum = 7\n"),
            ], "policy": {"dependency_pins": {"n": {"version": "2", "checksum": 7}},
                          "allowed_licenses": "MIT"}}),
            json!({"files": [file("requirements.txt", 0o644, b"a==1\n")],
                   "policy": {"license_inventory": []}}),
            json!({"files": [file("requirements.txt", 0o644, b"a==1\nb==2\n")],
                   "policy": {"banned_packages": "abc", "banned_licenses": {"x": 1},
                              "dependency_pins": {"b": {"version": "3"}}}}),
            json!({"files": [file("requirements.txt", 0o644, b"a==1\n")],
                   "policy": {"license_inventory": {"a@1": ["L"]}, "banned_licenses": {"x": 1}}}),
            json!({"files": [file("requirements.txt", 0o644, b"a==1\n")],
                   "policy": {"license_inventory": {"a@1": 5}, "banned_licenses": "MIT"}}),
            json!({"files": [file("requirements.txt", 0o644, b"a==1\n")],
                   "policy": {"dependency_pins": "x"}}),
            json!({"files": [file("requirements.txt", 0o644, b"\xff")], "policy": {}}),
        ]
    }

    fn payloads(items: &[Value]) -> Value {
        json!(items.iter().map(Value::to_string).collect::<Vec<_>>())
    }

    fn observation_cases() -> Vec<Value> {
        let rows = |r: Value| json!({"rows": r, "replay": 0, "passed": ["c"], "digest": "d1"});
        let two = json!([["a", "passed"], ["b", "passed"]]);
        let case = |mode: Value, p: Value, rc: i64| json!({"mode": mode, "payloads": p, "rc": rc});
        let first = |extra: Value| {
            let mut base = json!({"rows": [["a", "passed"], ["b", "passed"]], "replay": 1,
                                  "passed": ["c"], "digest": "d1"});
            for (k, v) in extra.as_object().expect("extra") {
                base[k] = v.clone();
            }
            base
        };
        let reports = json!([
            {"case": "m.T.a", "outcome": "detected", "hits": 2},
            {"case": "m.T.b", "outcome": "missed", "hits": 0},
        ]);
        let named = json!({"rows": [["m.T.a", "passed"], ["m.T.b", "passed"]], "digest": "d2"});
        vec![
            case(Value::Null, json!([]), 0),
            case(json!("inline"), payloads(&[rows(two.clone())]), 2),
            case(json!("inline"), payloads(&[rows(two.clone())]), 0),
            case(json!("inline"), payloads(&[rows(two.clone())]), 1),
            case(
                json!("inline"),
                payloads(&[rows(json!([["a", "failed"]]))]),
                1,
            ),
            case(
                json!("inline"),
                payloads(&[
                    first(json!({})),
                    json!({"hits": 1, "rejected": true, "failed": ["a", "b", "z"]}),
                ]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[first(json!({})), json!({"hits": 1, "failed": ["a", "b"]})]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[
                    first(json!({})),
                    json!({"hits": 1, "rejected": 1, "failed": ["a"]}),
                ]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[first(json!({})), json!({"hits": 0})]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[first(json!({})), json!({"rejected": true})]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[first(json!({})), json!([1])]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[
                    first(json!({})),
                    json!({"hits": 1, "rejected": true, "failed": "ab"}),
                ]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[
                    first(json!({"rows": [["a", "passed"], ["b", "passed"]]})),
                    json!({"hits": 1, "rejected": true, "failed": 5}),
                ]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[first(json!({"rows": {"ab": "passed"}})), json!({"hits": 0})]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[rows(json!({"ab": "passed", "cd": "passed"}))]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[rows(json!({"abc": "passed"}))]),
                0,
            ),
            case(json!("inline"), payloads(&[rows(json!("ab"))]), 0),
            case(
                json!("inline"),
                payloads(&[rows(json!([["a", "passed", "x"]]))]),
                0,
            ),
            case(json!("inline"), payloads(&[rows(json!([5]))]), 0),
            case(json!("inline"), payloads(&[rows(json!(5))]), 0),
            case(
                json!("inline"),
                payloads(&[rows(json!([["a", "passed"], ["a", "passed"]]))]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[rows(json!([[1, "passed"], [true, "passed"]]))]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[rows(json!([[1, "passed"]]))]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[rows(json!([["\u{2003}", "passed"]]))]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[rows(json!([["a", "weird"]]))]),
                0,
            ),
            case(json!("inline"), payloads(&[rows(json!([["a", ["x"]]]))]), 0),
            case(
                json!("inline"),
                payloads(&[rows(json!([[["k"], "passed"]]))]),
                0,
            ),
            case(json!("inline"), payloads(&[rows(json!([["ab", "cd"]]))]), 0),
            case(
                json!("inline"),
                payloads(&[json!({"rows": two, "replay": "1", "passed": []})]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[json!({"rows": two, "replay": " 0 ", "passed": []})]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[json!({"rows": two, "replay": "x", "passed": []})]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[json!({"rows": two, "replay": null, "passed": []})]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[json!({"rows": two, "replay": 0.9, "passed": []})]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[json!({"rows": two, "replay": false, "passed": []})]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[json!({"rows": two, "replay": "1_0", "passed": []})]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[json!({"rows": two, "passed": []})]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[json!({"rows": two, "replay": 0, "passed": "c"})]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[json!({"rows": two, "replay": 0, "passed": ["a"]})]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[json!({"rows": two, "replay": 0, "passed": [1]})]),
                0,
            ),
            case(
                json!("inline"),
                payloads(&[json!({"rows": two, "replay": 0})]),
                0,
            ),
            case(json!("inline"), json!(["{"]), 0),
            case(json!("inline"), payloads(&[json!([1, 2])]), 0),
            case(json!("inline"), payloads(&[json!("text")]), 0),
            case(
                json!("unittest"),
                payloads(&[json!({"rows": [["a", "failed"]], "digest": "d"})]),
                1,
            ),
            case(
                json!("unittest"),
                payloads(&[json!({"rows": [["a", "skipped"]], "digest": null})]),
                0,
            ),
            case(
                json!("unittest"),
                payloads(&[json!({"rows": [["a", "passed"]], "digest": "d"})]),
                0,
            ),
            case(
                json!("unittest"),
                payloads(&[json!({"rows": [["a", "failed"]]})]),
                1,
            ),
            case(
                json!("unittest"),
                payloads(&[named.clone(), reports.clone()]),
                0,
            ),
            case(
                json!("unittest"),
                payloads(&[
                    named.clone(),
                    json!([{"case": "m.T.a", "outcome": "detected", "hits": true}, {"case": "m.T.b", "outcome": "detected", "hits": 1.0}]),
                ]),
                0,
            ),
            case(
                json!("unittest"),
                payloads(&[
                    named.clone(),
                    json!([{"case": "m.T.a", "outcome": "detected", "hits": 1}]),
                ]),
                0,
            ),
            case(
                json!("unittest"),
                payloads(&[
                    named.clone(),
                    json!([{"case": 1, "outcome": "x"}, {"case": "a", "outcome": "x"}]),
                ]),
                0,
            ),
            case(
                json!("unittest"),
                payloads(&[named.clone(), json!([{"case": "m.T.b"}, {"case": "m.T.a"}])]),
                0,
            ),
            case(
                json!("unittest"),
                payloads(&[named.clone(), json!([["case"]])]),
                0,
            ),
            case(
                json!("unittest"),
                payloads(&[named.clone(), json!({"case": 1})]),
                0,
            ),
            case(
                json!("unittest"),
                payloads(&[
                    named.clone(),
                    json!([{"case": "m.T.b", "outcome": "detected", "hits": 3}, {"case": "m.T.a", "outcome": "detected", "hits": -1}]),
                ]),
                0,
            ),
            case(
                json!("unittest"),
                payloads(&[named.clone(), reports.clone(), reports.clone()]),
                0,
            ),
            case(json!("unittest"), payloads(&[named, reports]), 1),
            case(json!("other"), payloads(&[rows(two)]), 0),
        ]
    }

    fn cmd_cases(dir: &Path) -> Vec<Value> {
        let script = dir.join("plain");
        fs::write(&script, "#!/bin/sh\necho hi\n").expect("write");
        let sh = |code: &str| json!(["/bin/sh", "-c", code]);
        let case =
            |args: Value, stdin: &[u8], timeout: f64, env: Value, check: bool, diag: bool| {
                json!({"args": args, "stdin": hex(stdin), "timeout": timeout, "env": env,
                   "check": check, "diagnostics": diag})
            };
        vec![
            case(
                sh("printf 'hello\\n'; printf 'err\\n' >&2"),
                b"",
                10.0,
                Value::Null,
                true,
                false,
            ),
            case(
                sh("printf 'out'; printf 'err' >&2"),
                b"",
                10.0,
                Value::Null,
                true,
                true,
            ),
            case(sh("printf 'out'"), b"", 10.0, Value::Null, true, true),
            case(
                sh("printf 'x%.0s' $(seq 1 1300); exit 3"),
                b"",
                10.0,
                Value::Null,
                true,
                false,
            ),
            case(
                sh("printf 'tail'; exit 3"),
                b"",
                10.0,
                Value::Null,
                false,
                false,
            ),
            case(sh("kill -9 $$"), b"", 10.0, Value::Null, false, false),
            case(
                sh("head -c 1048577 /dev/zero"),
                b"",
                10.0,
                Value::Null,
                true,
                false,
            ),
            case(
                sh("head -c 1048576 /dev/zero | tr '\\0' a"),
                b"",
                10.0,
                Value::Null,
                false,
                false,
            ),
            case(
                sh("head -c 600000 /dev/zero; head -c 600000 /dev/zero >&2"),
                b"",
                10.0,
                Value::Null,
                true,
                true,
            ),
            case(
                // Split so this source holds no secret a delivery check would refuse.
                sh(concat!(
                    "printf 'key AKIA",
                    "ABCDEFGHIJKLMNOP ghp_",
                    "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa -----BEGIN ",
                    "RSA PRIVATE KEY----- sk-",
                    "proj-abcdefghijklmnopqrstuvwxyz0123456789'",
                )),
                b"",
                10.0,
                Value::Null,
                true,
                false,
            ),
            case(
                sh("printf 'caf\\351 \\377\\376 ok \\342\\202'"),
                b"",
                10.0,
                Value::Null,
                true,
                false,
            ),
            case(
                json!(["/bin/cat"]),
                b"from stdin",
                10.0,
                Value::Null,
                true,
                false,
            ),
            case(
                sh("exit 0"),
                &vec![b'z'; 200_000],
                10.0,
                Value::Null,
                true,
                false,
            ),
            case(
                json!(["/usr/bin/env"]),
                b"",
                10.0,
                json!({"A": "1", "B": "two words"}),
                true,
                false,
            ),
            case(
                json!(["env"]),
                b"",
                10.0,
                json!({"PATH": "/usr/bin:/bin"}),
                true,
                false,
            ),
            case(
                json!(["/nonexistent/tool", "x"]),
                b"",
                10.0,
                Value::Null,
                true,
                false,
            ),
            case(
                json!([script.to_str().expect("path")]),
                b"",
                10.0,
                Value::Null,
                true,
                false,
            ),
            case(
                json!(["/bin/sleep", "5"]),
                b"",
                0.3,
                Value::Null,
                true,
                false,
            ),
        ]
    }

    /// Every pure helper and every local executor path, compared with Python's own functions.
    #[test]
    fn functions_match_python() {
        let scratch = Scratch::new("delivery-checks");
        fs::set_permissions(&scratch.0, fs::Permissions::from_mode(0o700)).expect("chmod");
        let chrome = scratch.0.join("chrome");
        fs::write(&chrome, b"browser bytes").expect("write");
        let meta = fs::metadata(&chrome).expect("meta");
        let chrome_path = chrome.to_str().expect("path");
        let chrome_cases = json!([
            [chrome_path, meta.dev(), meta.ino(), ctime_ns(&meta) as i64],
            [
                chrome_path,
                meta.dev(),
                meta.ino() + 1,
                ctime_ns(&meta) as i64
            ],
            [scratch.0.join("missing").to_str().expect("path"), 0, 0, 0],
        ]);
        let artifact = scratch.0.join("artifact.tar");
        fs::write(&artifact, b"tar").expect("write");
        let a = artifact.to_str().expect("path");
        let launch_case = |policy: Value, command: Value, cwd: Value, persistent: bool| {
            json!({"artifact": a, "policy": policy, "command": command, "cwd": cwd,
                   "persistent": persistent})
        };
        let good = json!(["python3", "-c", "pass"]);
        let launches = vec![
            launch_case(json!({}), good.clone(), json!(".."), false),
            launch_case(json!({}), good.clone(), json!("a/b"), false),
            launch_case(json!({}), good.clone(), json!(""), false),
            launch_case(json!({}), good.clone(), json!(5), false),
            launch_case(json!({}), json!([]), json!("app"), false),
            launch_case(json!({}), json!("python3"), json!("app"), false),
            launch_case(json!({}), json!(["python3", 1]), json!("app"), false),
            launch_case(json!({"image": "bad"}), good.clone(), json!("app"), false),
            launch_case(json!({"image": 5}), good.clone(), json!("app"), true),
            launch_case(json!([]), good.clone(), json!("app"), false),
            launch_case(json!([]), good.clone(), json!("app"), true),
        ];
        let sha = "a".repeat(64);
        let request = json!({
            "tar": tar_cases(),
            "scan": scan_cases(),
            "observations": observation_cases(),
            "image": [
                {}, {"image": format!("python@sha256:{sha}")}, {"image": format!("-x@sha256:{sha}")},
                {"image": format!("Python@sha256:{sha}")}, {"image": format!("x@sha256:{sha}\n")},
                {"image": format!("reg.example:5000/x_y-z@sha256:{sha}")}, {"image": 5}, [],
            ],
            "b64": ["YWJj", "YWJ", "YW==", "YQ", "Y", "Y===", "YQ==YWJj", "Y Q = =", "=YQ==",
                    "YWJj\n", "!YWJj", "YQ=a=", "YWI=YQ", "YWJjY", "", "====", "\u{e9}YQ==",
                    "YWJjZA", "YWJjZA=", "YWJjZA=="],
            "cmd": cmd_cases(&scratch.0),
            "input_directory": ["mw-abc123", "mw-ABC", "x", "mw-ab\n", "mw-"],
            "docker_cli": [null, "unix:///var/run/docker.sock", "tcp://host:2375"],
            "pin": [null, sha, "A".repeat(64), "short", ""],
            "launch": launches,
            "chrome": chrome_cases,
        });
        let engine = root().join("engine");
        let out = run_python(
            &["-c", HARNESS, engine.to_str().expect("path")],
            request.to_string().as_bytes(),
            &scratch.0,
        );
        let want: Value = serde_json::from_slice(&out).expect("python harness output");

        let constants = json!([
            PYTHON,
            RUNTIME,
            product_faults(),
            FETCH,
            readback_script(),
            SECRET.as_str(),
            PRIVATE
                .as_str()
                .trim_start_matches("(?i)")
                .replace(r"(\n?\z|/)", "($|/)"),
        ]);
        assert_eq!(constants, want["constants"], "constants");
        for (i, c) in request["tar"].as_array().expect("tar").iter().enumerate() {
            let got = show(tar(&files(c)), |b| json!(hex(&b)));
            assert_eq!(got, want["tar"][i], "tar {i}");
        }
        for (i, c) in request["scan"].as_array().expect("scan").iter().enumerate() {
            let got = show(scan(&files(&c["files"]), &c["policy"]), |v| v);
            assert_eq!(got, want["scan"][i], "scan {i}");
        }
        for (i, c) in request["observations"]
            .as_array()
            .expect("obs")
            .iter()
            .enumerate()
        {
            let p: Vec<String> = c["payloads"]
                .as_array()
                .expect("payloads")
                .iter()
                .map(|x| x.as_str().expect("payload").to_string())
                .collect();
            let got = show(
                observations(c["mode"].as_str(), &p, c["rc"].as_i64().expect("rc")),
                |o| json!([o.passed, o.controls, o.results, o.identity]),
            );
            assert_eq!(got, want["observations"][i], "observations {i}: {c}");
        }
        for (i, p) in request["image"]
            .as_array()
            .expect("image")
            .iter()
            .enumerate()
        {
            assert_eq!(show(image(p), |v| json!(v)), want["image"][i], "image {i}");
        }
        for (i, s) in request["b64"].as_array().expect("b64").iter().enumerate() {
            let got = show(b64decode(s.as_str().expect("text")), |b| json!(hex(&b)));
            assert_eq!(got, want["b64"][i], "b64 {i} {s}");
        }
        for (i, c) in request["cmd"].as_array().expect("cmd").iter().enumerate() {
            let args: Vec<String> = c["args"]
                .as_array()
                .expect("args")
                .iter()
                .map(|x| x.as_str().expect("arg").to_string())
                .collect();
            let env: Option<Vec<(String, String)>> = c["env"].as_object().map(|m| {
                m.iter()
                    .map(|(k, v)| (k.clone(), v.as_str().expect("env").to_string()))
                    .collect()
            });
            let mut diag = Map::new();
            let got = cmd(
                &args,
                &unhex(c["stdin"].as_str().expect("stdin")),
                c["timeout"].as_f64().expect("timeout"),
                env.as_deref(),
                c["check"].as_bool().expect("check"),
                c["diagnostics"]
                    .as_bool()
                    .expect("diag")
                    .then_some(&mut diag),
            );
            let with_diag = c["diagnostics"] == json!(true);
            let got = show(got, |(rc, data)| {
                json!([
                    rc,
                    data,
                    if with_diag {
                        Value::Object(diag.clone())
                    } else {
                        Value::Null
                    }
                ])
            });
            assert_eq!(got, want["cmd"][i], "cmd {i}: {c}");
        }
        for (i, n) in request["input_directory"]
            .as_array()
            .expect("dirs")
            .iter()
            .enumerate()
        {
            let got = show(input_directory(n.as_str().expect("name")), |p| {
                json!(text(&p))
            });
            assert_eq!(got, want["input_directory"][i], "input_directory {i}");
        }
        for (i, e) in request["docker_cli"]
            .as_array()
            .expect("cli")
            .iter()
            .enumerate()
        {
            assert_eq!(
                show(docker_cli(e.as_str()), |v| json!(v)),
                want["docker_cli"][i]
            );
        }
        for (i, v) in request["pin"].as_array().expect("pin").iter().enumerate() {
            assert_eq!(
                show(browser_pin(v.as_str()), |v| json!(v)),
                want["pin"][i],
                "pin {i}"
            );
        }
        for (i, c) in request["launch"]
            .as_array()
            .expect("launch")
            .iter()
            .enumerate()
        {
            let got = launch(
                Path::new(c["artifact"].as_str().expect("artifact")),
                &c["policy"],
                &c["command"],
                &c["cwd"],
                Launch {
                    persistent: c["persistent"] == json!(true),
                    ..Launch::default()
                },
            );
            assert_eq!(
                show(got, |(rc, out)| json!([rc, out])),
                want["launch"][i],
                "launch {i}"
            );
        }
        for (i, c) in request["chrome"]
            .as_array()
            .expect("chrome")
            .iter()
            .enumerate()
        {
            let got = chrome_digest(
                Path::new(c[0].as_str().expect("path")),
                c[1].as_u64().expect("dev"),
                c[2].as_u64().expect("ino"),
                i128::from(c[3].as_i64().expect("ctime")),
            );
            assert_eq!(show(got, |v| json!(v)), want["chrome"][i], "chrome {i}");
        }
        assert_eq!(
            show(system_chrome(&"0".repeat(64)), |v| v),
            want["system_chrome"]
        );
        assert_eq!(
            show(driver_digest(&root()), |v| json!(v)),
            want["driver_digest"]
        );
        assert_eq!(show(response("mw-abc", "//x"), |v| v), want["response"]);
        assert_eq!(show(remove("", None), |_| Value::Null), want["remove"]);
        // The scan cases reach each kind of finding.
        let rules: Vec<&str> = want["scan"][1]["ok"]["findings"]
            .as_array()
            .expect("findings")
            .iter()
            .filter_map(|f| f["rule"].as_str())
            .collect();
        for rule in [
            "credentials",
            "size",
            "conflict",
            "format",
            "syntax",
            "type",
            "architecture",
            "dependency",
            "dependency_pin",
            "license",
            "manifest",
        ] {
            assert!(rules.contains(&rule), "scan exercises {rule}: {rules:?}");
        }
    }
}
