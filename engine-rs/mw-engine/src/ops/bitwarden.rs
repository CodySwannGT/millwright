//! `engine/bitwarden.py`: Bitwarden Secrets Manager adapter shared by the local broker and isolated
//! gateway. Helper only.

use crate::py;
use crate::py::json::loads;
use crate::py::value::{getitem, hashable};
use mw_store::{Error, require};
use serde_json::{Value, json};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

/// `UUID`, the pattern every secret, organization and project ID must match in full.
pub fn uuid(s: &str) -> bool {
    let b = s.as_bytes();
    b.len() == 36
        && b.iter().enumerate().all(|(i, c)| match i {
            8 | 13 | 18 | 23 => *c == b'-',
            _ => c.is_ascii_digit() || (b'a'..=b'f').contains(c),
        })
}

/// `set(provider)` compared with the allowed key sets.
fn keys(v: &Value) -> Result<Vec<String>, Error> {
    let items: Vec<Value> = match v {
        Value::Object(m) => m.keys().map(|k| json!(k)).collect(),
        Value::Array(a) => {
            for x in a {
                hashable(x)?;
            }
            a.clone()
        }
        Value::String(s) => s.chars().map(|c| json!(c.to_string())).collect(),
        _ => return Err(Error::raised("TypeError")),
    };
    let mut out: Vec<String> = Vec::new();
    for i in items {
        // Only strings can equal the allowed names; anything else makes the sets differ.
        let k = match i {
            Value::String(s) => s,
            other => format!("\u{0}{other}"),
        };
        if !out.contains(&k) {
            out.push(k);
        }
    }
    out.sort();
    Ok(out)
}

/// `validate(provider, secret)`.
pub fn validate(provider: &Value, secret: &Value) -> Result<(), Error> {
    let k = keys(provider)?;
    let base = ["kind", "organization", "project"];
    let with_server = ["kind", "organization", "project", "server"];
    let ok = k == base || k == with_server;
    require(ok, "invalid_provider", "")?;
    let ids = [
        secret,
        getitem(provider, "organization")?,
        getitem(provider, "project")?,
    ];
    require(
        ids.iter().all(|v| v.as_str().is_some_and(uuid)),
        "invalid_bitwarden_id",
        "",
    )
}

/// A private directory for the CLI's home, removed when dropped (`tempfile.TemporaryDirectory`).
struct TempHome(PathBuf);

impl TempHome {
    fn new() -> std::io::Result<TempHome> {
        use std::os::unix::fs::DirBuilderExt;
        let base = std::env::temp_dir();
        for _ in 0..100 {
            let path = base.join(format!("tmp{}", &mw_store::uid()[..8]));
            match std::fs::DirBuilder::new().mode(0o700).create(&path) {
                Ok(()) => return Ok(TempHome(path)),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(e) => return Err(e),
            }
        }
        Err(std::io::Error::from(std::io::ErrorKind::AlreadyExists))
    }
}

impl Drop for TempHome {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

/// `subprocess.run(argv, env=..., stdin=DEVNULL, capture_output=True, timeout=30, cwd=home)`:
/// the exit code and standard output, or `None` where Python raises OSError or TimeoutExpired.
fn run(argv: &[String], path: &str, token: &str, home: &Path) -> Option<(i32, Vec<u8>)> {
    let mut child = Command::new(&argv[0])
        .args(&argv[1..])
        .env_clear()
        .env("PATH", path)
        .env("HOME", home)
        .env("BWS_ACCESS_TOKEN", token)
        .current_dir(home)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .ok()?;
    let mut out = child.stdout.take()?;
    let mut err = child.stderr.take()?;
    let reader = std::thread::spawn(move || {
        let mut b = Vec::new();
        let _ = out.read_to_end(&mut b);
        b
    });
    let drain = std::thread::spawn(move || {
        let mut b = Vec::new();
        let _ = err.read_to_end(&mut b);
    });
    let deadline = Instant::now() + Duration::from_secs(30);
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(10)),
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                break None;
            }
        }
    };
    let stdout = reader.join().unwrap_or_default();
    let _ = drain.join();
    let status = status?;
    // A signal death is a negative return code in Python.
    use std::os::unix::process::ExitStatusExt;
    let code = status
        .code()
        .unwrap_or_else(|| -status.signal().unwrap_or(1));
    Some((code, stdout))
}

/// `fetch(token, secret, server, organization=..., project=...)`: use only the official CLI in a
/// clean home. Never forward command output or include the token in argv.
pub fn fetch(
    token: &str,
    secret: &str,
    server: &Value,
    organization: Option<&Value>,
    project: Option<&Value>,
) -> Result<String, Error> {
    fetch_with(
        token,
        secret,
        server,
        organization,
        project,
        std::env::var("PATH").ok(),
    )
}

fn fetch_with(
    token: &str,
    secret: &str,
    server: &Value,
    organization: Option<&Value>,
    project: Option<&Value>,
    path: Option<String>,
) -> Result<String, Error> {
    let unavailable = || Error::new("VAULT_UNAVAILABLE", "");
    let mut argv: Vec<String> = ["bws", "secret", "get", secret, "--output", "json"]
        .iter()
        .map(|s| s.to_string())
        .collect();
    let mut text_args = true;
    if py::truthy(server) {
        argv.push("--server-url".into());
        match server {
            Value::String(s) => argv.push(s.clone()),
            _ => text_args = false,
        }
    }
    let home = TempHome::new().map_err(|_| unavailable())?;
    let path = path.ok_or_else(|| Error::raised("KeyError"))?;
    // subprocess refuses a non-string argument before starting anything.
    if !text_args {
        return Err(Error::raised("TypeError"));
    }
    let (code, stdout) = run(&argv, &path, token, &home.0).ok_or_else(unavailable)?;
    drop(home);
    require(code == 0, "VAULT_UNAVAILABLE", "")?;
    // Output Python parses but Rust cannot hold exactly is unusable here: the CLI already ran.
    let item = loads(&stdout).map_err(|_| unavailable())?;
    let field = |k: &str| item.get(k).cloned().unwrap_or(Value::Null);
    let matches = item.is_object()
        && py::eq(&field("id"), &json!(secret))
        && organization.is_none_or(|o| py::eq(&field("organizationId"), o))
        && project.is_none_or(|p| py::eq(&field("projectId"), p));
    require(matches, "VAULT_MISMATCH", "")?;
    match field("value") {
        Value::String(v) if !v.is_empty() && !v.contains('\n') && !v.contains('\r') => Ok(v),
        _ => Err(Error::new("MALFORMED_CREDENTIAL", "")),
    }
}

/// `resolve(provider, secret, token)`.
pub fn resolve(provider: &Value, secret: &str, token: &str) -> Result<String, Error> {
    let server = provider.get("server").cloned().unwrap_or(Value::Null);
    if !provider.is_object() {
        return Err(Error::raised("AttributeError"));
    }
    let organization = getitem(provider, "organization")?;
    let project = getitem(provider, "project")?;
    fetch(token, secret, &server, Some(organization), Some(project))
}
