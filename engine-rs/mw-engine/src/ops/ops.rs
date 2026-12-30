//! Port of `engine/ops.py`: private control-plane operations. No inherited project commands run
//! here. Storage-sensitive: the same records, events, receipts, files and file modes as Python.
//!
//! Calls into modules not in Rust yet are `pending`: `ops_lisa.handle` (`project.migrate`,
//! `migration.callback`), `ops_health.monitor` (`schedule.record`, `health*`), and the archive
//! machinery of `backup`, `backup.staged`, `offboard`, `restore` and `restore.checked`
//! (`backup_storage`, `backup_snapshot`, `backup_reader`, `ops_retirement`, `ops_writer`'s fence
//! transfer, `agents`, `delivery`, `workspace_storage`, `work`). Those operations validate their
//! arguments here and hand the request to Python before the first effect outside the database.
//! `capture_workspaces`, `relocate_workspaces`, `seal_snapshot`, `pending_publications` and
//! `invalidate` serve only those paths and stay Python's with them.
//!
//! Python draws invitation codes and worker credentials from `secrets.token_hex(32)`, not
//! `core.uid`, so they are never reproducible; comparison fixtures avoid depending on them.
//! Python's `sys.executable` (the interpreter running the controller) is the `python3` found on
//! PATH, which is the interpreter the `millwright` binary starts the controller with.
//!
//! `credential.use` sends Python only broker URLs that urllib and `ureq` read alike (see
//! `simple_url`). One difference remains: a credential containing control characters other than
//! tab is sent by Python as is, while the HTTP crate refuses it; Rust then reports the broker as
//! unavailable, as a refused connection would.
//!
//! Dependencies: `ureq` and `rustls-native-certs` for the credential broker's GET, as recorded in
//! PORTING.md ("HTTPS client").

use super::Owner;
use super::bitwarden;
use super::ebs;
use super::embedded::{os_error, realpath_with};
use super::execution_firecracker::{uname, uuid_str};
use crate::py;
use crate::pylib::re::Regex;
use mw_core::{canonical, digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, current_uid, now, require, safe, uid};
use serde_json::{Map, Value, json};
use std::fs;
use std::io::{Read, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::LazyLock;
use std::time::{Duration, Instant};

pub const OWNER: Owner = Owner {
    module: "ops",
    ops: &[
        "provision",
        "preflight",
        "invite",
        "join",
        "worker.revoke",
        "credential.grant",
        "credential.revoke",
        "credential.use",
        "schedule.record",
        "health",
        "health.configure",
        "health.refresh",
        "backup.receipt",
        "backup.staged",
        "backup",
        "archive",
        "restore",
        "restore.checked",
        "offboard",
        "update",
        "platform.rollback",
        "platform.status",
        "project.migrate",
        "migration.callback",
    ],
    // Python's `offboard` and `restore` call `audit.verify` only after the archive machinery that
    // is still pending here, so the Rust handler never calls another operation.
    calls: &[],
    handle,
};

static IDENTIFIER: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,99}"));
static REF: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(secret://)?[a-zA-Z0-9_./:-]{1,200}"));
static HASH: LazyLock<Regex> = LazyLock::new(|| Regex::new("[0-9a-f]{64}"));
static RECIPIENT: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"age1[a-z0-9]+"));

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn object(v: Value) -> Map<String, Value> {
    match v {
        Value::Object(m) => m,
        _ => Map::new(),
    }
}

/// `a > b` with Python's ordering; TypeError where Python cannot compare.
fn gt(a: &Value, b: &Value) -> Result<bool, Error> {
    py::cmp(a, b)
        .map(|o| o == std::cmp::Ordering::Greater)
        .ok_or_else(|| Error::raised("TypeError"))
}

fn le(a: &Value, b: &Value) -> Result<bool, Error> {
    gt(a, b).map(|g| !g)
}

fn lt(a: &Value, b: &Value) -> Result<bool, Error> {
    gt(b, a)
}

fn ge(a: &Value, b: &Value) -> Result<bool, Error> {
    gt(b, a).map(|g| !g)
}

/// `type(v) is int`: an integer, never a bool or float.
fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

/// `x in container` for a dict (keys), list (items) or string (substring); TypeError otherwise.
fn contains(container: &Value, item: &Value) -> Result<bool, Error> {
    match container {
        Value::Object(_) => {
            py::value::hashable(item)?;
            Ok(py::contains(container, item))
        }
        Value::Array(_) => Ok(py::contains(container, item)),
        Value::String(_) => match item {
            Value::String(_) => Ok(py::contains(container, item)),
            _ => Err(Error::raised("TypeError")),
        },
        _ => Err(Error::raised("TypeError")),
    }
}

/// `Path(s)` for a JSON value: TypeError unless a string; `""` is `"."`.
fn pypath(v: &Value) -> Result<PathBuf, Error> {
    match v {
        Value::String(s) if s.is_empty() => Ok(PathBuf::from(".")),
        Value::String(s) => Ok(PathBuf::from(s)),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `str(path)`.
fn text(path: &Path) -> String {
    path.to_string_lossy().into_owned()
}

/// `secrets.token_hex(32)`: never `core.uid`, as in Python.
fn token_hex32() -> Result<String, Error> {
    let mut bytes = [0u8; 32];
    fs::File::open("/dev/urandom")
        .and_then(|mut f| f.read_exact(&mut bytes))
        .map_err(|e| os_error(&e, None))?;
    Ok(bytes.iter().map(|b| format!("{b:02x}")).collect())
}

/// `tempfile.NamedTemporaryFile(dir=directory, delete=False)`: a new 0600 file named `tmp` and
/// eight random characters. Names come from the OS, never from `core.uid`.
fn named_temporary(directory: &Path) -> Result<(fs::File, PathBuf), Error> {
    const NAMES: &[u8] = b"abcdefghijklmnopqrstuvwxyz0123456789_";
    let mut random = fs::File::open("/dev/urandom").map_err(|e| os_error(&e, None))?;
    for _ in 0..10000 {
        let mut bytes = [0u8; 8];
        random
            .read_exact(&mut bytes)
            .map_err(|e| os_error(&e, None))?;
        let name: String = bytes
            .iter()
            .map(|b| NAMES[usize::from(*b) % NAMES.len()] as char)
            .collect();
        let path = directory.join(format!("tmp{name}"));
        match fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create_new(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC)
            .open(&path)
        {
            Ok(f) => return Ok((f, path)),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(os_error(&e, Some(&path))),
        }
    }
    Err(Error::raised("FileExistsError"))
}

/// `ops_writer.write(path, data, exclusive)`: stage beside the target, fsync, then replace it, or
/// link it into place when the target must not exist yet.
pub fn write(path: &Path, data: &[u8], exclusive: bool) -> Result<(), Error> {
    let parent = match path.parent() {
        Some(p) if !p.as_os_str().is_empty() => p.to_path_buf(),
        _ => PathBuf::from("."),
    };
    let (mut staged, name) = named_temporary(&parent)?;
    let mut moved = false;
    let result = (|| -> Result<(), Error> {
        staged
            .write_all(data)
            .map_err(|e| os_error(&e, Some(&name)))?;
        staged.sync_all().map_err(|e| os_error(&e, Some(&name)))?;
        if exclusive {
            fs::hard_link(&name, path).map_err(|e| os_error(&e, Some(&name)))?;
        } else {
            fs::rename(&name, path).map_err(|e| os_error(&e, Some(&name)))?;
            moved = true;
        }
        Ok(())
    })();
    drop(staged);
    if !moved {
        let _ = fs::remove_file(&name);
    }
    result
}

/// `ops_writer.private(path)`: a small owner-only regular file with one link, stripped.
pub fn private(path: &Path) -> Result<String, Error> {
    let st = fs::symlink_metadata(path).map_err(|e| os_error(&e, Some(path)))?;
    require(
        st.file_type().is_file()
            && st.uid() == current_uid()
            && st.nlink() == 1
            && st.mode() & 0o077 == 0
            && st.len() <= 65536,
        "UNSAFE_CREDENTIAL",
        "",
    )?;
    let bytes = fs::read(path).map_err(|e| os_error(&e, Some(path)))?;
    let text = py::decode(&bytes)?
        .replace("\r\n", "\n")
        .replace('\r', "\n");
    Ok(py::strip(&text).to_string())
}

/// `identifier(s)`.
fn identifier(s: &Value) -> Result<String, Error> {
    let Value::String(s) = s else {
        return Err(Error::raised("TypeError"));
    };
    require(IDENTIFIER.fullmatch(s).is_some(), "INVALID_ID", "")?;
    Ok(s.clone())
}

/// `enroll(c, op, a)`: `invite`, `join` and `worker.revoke`.
fn enroll(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    if op == "invite" {
        let wid = identifier(py::item(a, "id")?)?;
        require(wid != "local" && wid != "owner", "RESERVED_ID", "")?;
        let code = token_hex32()?;
        let ttl = py::get(a, "ttl", &json!(600))?.clone();
        let slots = py::get(a, "slots", &json!(1))?.clone();
        let ok = lt(&json!(0), &ttl)?
            && le(&ttl, &json!(3600))?
            && le(&json!(1), &slots)?
            && le(&slots, &json!(128))?;
        require(ok, "OUT_OF_RANGE", "")?;
        let old = c.get("worker", &wid)?.unwrap_or_else(|| json!({}));
        require(
            !py::truthy(py::get(&old, "enabled", &Value::Null)?),
            "WORKER_EXISTS",
            "",
        )?;
        let expires = py::add(&json!(now()), &ttl)?;
        let roles = py::get(a, "roles", &json!(["ci"]))?.clone();
        let prior = py::get(&old, "generation", &json!(0))?.clone();
        let i = c.put(
            "invitation",
            &hash(&json!(code))?,
            &object(json!({
                "worker": wid, "expires": expires, "used": false, "roles": roles, "slots": slots,
                "prior": prior,
            })),
            None,
        )?;
        write(
            &pypath(py::item(a, "output")?)?,
            format!("{code}\n").as_bytes(),
            true,
        )?;
        return Ok(i);
    }
    if op == "join" {
        // Invitation tokens (`c.role == "enroll"`) are authenticated by Python's controller.
        if c.role == "enroll" {
            return Err(Error::new(FALLBACK, "enrollment callers are Python's"));
        }
        require(c.role == "owner", "DENIED", "")?;
        let code = hash(&json!(private(&pypath(py::item(a, "file")?)?)?))?;
        let fresh = token_hex32()?;
        let binding = hash(&json!(fresh))?;
        let i = c.need("invitation", &code)?;
        let ok = !py::truthy(py::item(&i, "used")?) && gt(py::item(&i, "expires")?, &json!(now()))?;
        require(ok, "EXPIRED_INVITATION", "")?;
        let wid = py::item(&i, "worker")?.clone();
        // An invitation names its worker by a validated identifier; anything else is Python's.
        let Value::String(wid_text) = wid.clone() else {
            return Err(Error::new(FALLBACK, "invitation worker is not text"));
        };
        let old = c.get("worker", &wid_text)?.unwrap_or_else(|| json!({}));
        let ok = !py::truthy(py::get(&old, "enabled", &Value::Null)?)
            && py::eq(
                py::get(&old, "generation", &json!(0))?,
                py::item(&i, "prior")?,
            );
        require(ok, "STALE_INVITATION", "")?;
        let prior = py::item(&i, "prior")?.clone();
        let reused = c.get("binding", &binding)?.is_some_and(|b| py::truthy(&b));
        require(!reused, "REUSED_CREDENTIAL", "")?;
        write(
            &pypath(py::item(a, "output")?)?,
            format!("{fresh}\n").as_bytes(),
            true,
        )?;
        c.put(
            "invitation",
            &code,
            &object(py::merge(&i, json!({"used": true}))),
            None,
        )?;
        let generation = py::add(&prior, &json!(1))?;
        c.put(
            "binding",
            &binding,
            &object(json!({
                "worker": wid, "generation": generation, "expires": now() + 30 * 86400,
            })),
            None,
        )?;
        let roles = py::item(&i, "roles")?.clone();
        let generation = py::add(&prior, &json!(1))?;
        let slots = py::item(&i, "slots")?.clone();
        return c.put(
            "worker",
            &wid_text,
            &object(json!({
                "enabled": true, "qualified": false, "roles": roles, "generation": generation,
                "slots": slots,
            })),
            None,
        );
    }
    let w = c.need_value("worker", py::item(a, "id")?)?;
    let generation = py::add(py::item(&w, "generation")?, &json!(1))?;
    let id = py::str(py::item(&w, "id")?);
    c.put(
        "worker",
        &id,
        &object(py::merge(
            &w,
            json!({"qualified": false, "enabled": false, "generation": generation}),
        )),
        None,
    )
}

/// `secret(c, ref, action, project, ticket=None, *, broker_get=False)`: a scoped credential value,
/// audited whether or not the scope permits it.
pub fn secret(
    c: &mut Store,
    reference: &Value,
    action: &Value,
    project: &Value,
    ticket: &Value,
    broker_get: bool,
) -> Result<String, Error> {
    let g = c
        .get_value("grant", reference)?
        .unwrap_or_else(|| json!({}));
    let none = Value::Null;
    let ok = gt(py::get(&g, "expires", &json!(0))?, &json!(now()))?
        && py::truthy(py::get(&g, "enabled", &none)?)
        && py::eq(py::item(&g, "project")?, project)
        && py::eq(py::item(&g, "action")?, action)
        && contains(py::item(&g, "actors")?, &json!(c.actor))?
        && py::eq(py::get(&g, "ticket", &none)?, ticket)
        && (!broker_get || (py::truthy(py::get(&g, "url", &none)?) && action == "read"));
    c.event(
        "credential.audit",
        &py::str(reference),
        &json!({
            "actor": c.actor, "project": project, "action": action, "ticket": ticket,
            "permitted": ok, "mode": "broker", "expires": py::get(&g, "expires", &none)?,
        }),
    )?;
    require(ok, "CREDENTIAL_SCOPE", "")?;
    let Value::String(file) = py::item(&g, "file")? else {
        return Err(Error::raised("TypeError"));
    };
    let mut value = private(&c.home.join("keys").join(file))?;
    if py::truthy(py::get(&g, "bitwarden", &none)?) {
        let Value::String(id) = py::item(&g, "bitwarden")? else {
            // `credential.grant` stores only text; anything else is Python's, before any fetch.
            return Err(Error::new(FALLBACK, "vault secret ID is not text"));
        };
        value = bitwarden::fetch(&value, id, py::get(&g, "vault_url", &none)?, None, None)?;
    }
    require(
        !value.is_empty() && !value.contains('\n') && !value.contains('\r'),
        "MALFORMED_CREDENTIAL",
        "",
    )?;
    Ok(value)
}

/// `observe_read(c, grant, outcome, status)`: only after `secret`'s scope check, under the same
/// controller transaction.
fn observe_read(c: &mut Store, grant: &Value, outcome: &str, status: Value) -> Result<(), Error> {
    let ticket = py::get(grant, "ticket", &Value::Null)?;
    if c.role != "owner" || c.actor != "owner" || !ticket.is_null() {
        return Ok(());
    }
    let project = c.get_value("project", py::item(grant, "project")?)?;
    if let Some(project) = project.filter(py::truthy) {
        let pid = py::item(&project, "id")?.clone();
        let id = hash(&json!([pid, py::item(grant, "id")?]))?;
        c.put(
            "broker_read",
            &id,
            &object(json!({
                "project": pid, "project_revision": py::item(&project, "rev")?,
                "grant_revision": py::item(grant, "rev")?, "outcome": outcome, "status": status,
            })),
            None,
        )?;
    }
    Ok(())
}

/// A parsed URL: `urllib.parse.urlparse` and the netloc attributes the grant checks read.
#[derive(Debug, PartialEq)]
struct Url {
    scheme: String,
    netloc: String,
    query: String,
}

impl Url {
    fn userinfo(&self) -> (Option<&str>, Option<&str>) {
        match self.netloc.rsplit_once('@') {
            Some((info, _)) => match info.split_once(':') {
                Some((user, password)) => (Some(user), Some(password)),
                None => (Some(info), None),
            },
            None => (None, None),
        }
    }

    fn username(&self) -> Option<&str> {
        self.userinfo().0
    }

    fn password(&self) -> Option<&str> {
        self.userinfo().1
    }

    fn hostname(&self) -> Option<String> {
        let hostinfo = self
            .netloc
            .rsplit_once('@')
            .map_or(self.netloc.as_str(), |x| x.1);
        let hostname = match hostinfo.split_once('[') {
            Some((_, bracketed)) => bracketed.split_once(']').map_or(bracketed, |x| x.0),
            None => hostinfo.split_once(':').map_or(hostinfo, |x| x.0),
        };
        if hostname.is_empty() {
            return None;
        }
        Some(match hostname.split_once('%') {
            Some((h, zone)) => format!("{}%{zone}", h.to_ascii_lowercase()),
            None => hostname.to_ascii_lowercase(),
        })
    }
}

/// `urllib.parse.urlparse(url)` for an ASCII URL without brackets (callers send others to Python
/// first): AttributeError for anything but a string.
fn urlparse(url: &Value) -> Result<Url, Error> {
    let Value::String(url) = url else {
        return Err(Error::raised("AttributeError"));
    };
    let mut url: String = url
        .trim_start_matches(|c: char| c <= ' ')
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    let mut scheme = String::new();
    if let Some(i) = url.find(':')
        && i > 0
        && url.as_bytes()[0].is_ascii_alphabetic()
        && url[..i]
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'-' | b'.'))
    {
        scheme = url[..i].to_ascii_lowercase();
        url = url[i + 1..].to_string();
    }
    let mut netloc = String::new();
    if url.starts_with("//") {
        let end = url[2..].find(['/', '?', '#']).map_or(url.len(), |i| i + 2);
        netloc = url[2..end].to_string();
        url = url[end..].to_string();
    }
    if let Some(i) = url.find('#') {
        url.truncate(i);
    }
    let query = match url.split_once('?') {
        Some((_, q)) => q.to_string(),
        None => String::new(),
    };
    Ok(Url {
        scheme,
        netloc,
        query,
    })
}

/// Whether `urlparse` here reads `v` exactly as Python does: ASCII text without IPv6 brackets.
fn plain_url(v: &Value) -> bool {
    match v {
        Value::String(s) => s.is_ascii() && !s.contains('[') && !s.contains(']'),
        _ => true,
    }
}

/// Whether urllib and the Rust client read `url` alike: lowercase http(s), a plain host with an
/// optional decimal port, and a path of unreserved and sub-delimiter characters only.
fn simple_url(url: &str) -> bool {
    let Some(rest) = url
        .strip_prefix("https://")
        .or_else(|| url.strip_prefix("http://"))
    else {
        return false;
    };
    let (authority, path) = rest.split_at(rest.find('/').unwrap_or(rest.len()));
    let (host, port) = match authority.split_once(':') {
        Some((h, p)) => (h, Some(p)),
        None => (authority, None),
    };
    !host.is_empty()
        && host
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'.' || b == b'-')
        && port.is_none_or(|p| {
            !p.is_empty()
                && p.len() <= 5
                && p.bytes().all(|b| b.is_ascii_digit())
                && p.parse::<u32>().is_ok_and(|n| n <= 65535)
        })
        && path
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"-._~!$&'()*+,;=:/".contains(&b))
}

/// What `credential.use`'s GET ended in.
enum Fetched {
    Body(u16, Vec<u8>),
    /// `OSError`, `http.client.HTTPException` or `core.Error`: the reason and an HTTP status.
    Failed(&'static str, Value),
    /// `ValueError` or `TypeError` from building or sending the request.
    Invalid,
}

/// `urllib.parse._check_bracketed_host`: an IPvFuture literal or an IPv6 address.
fn bracketed_host(host: &str) -> bool {
    match host.strip_prefix('v') {
        Some(rest) => rest.split_once('.').is_some_and(|(version, tail)| {
            !version.is_empty()
                && version.bytes().all(|b| b.is_ascii_hexdigit())
                && !tail.is_empty()
        }),
        None => {
            let (address, scope) = match host.split_once('%') {
                Some((address, scope)) => (address, Some(scope)),
                None => (host, None),
            };
            address.parse::<std::net::Ipv6Addr>().is_ok()
                && scope.is_none_or(|s| !s.is_empty() && !s.contains('%'))
        }
    }
}

/// What urllib's redirect handler makes of a `Location` (or `URI`) header: whether
/// `urlparse(location).scheme` is one it follows (http, https, ftp or none), or the ValueError
/// `urlsplit` raises for a malformed bracketed host.
fn redirect_allowed(location: &str) -> Result<bool, Error> {
    let url = urlparse(&json!(location))?;
    let invalid = || Error::raised("ValueError");
    let netloc = url.netloc.as_str();
    let (open, close) = (netloc.contains('['), netloc.contains(']'));
    require(open == close, "", "").map_err(|_| invalid())?;
    if open {
        // _check_bracketed_netloc
        let host_port = netloc.rsplit_once('@').map_or(netloc, |x| x.1);
        let host = match host_port.split_once('[') {
            Some((before, bracketed)) => {
                require(before.is_empty(), "", "").map_err(|_| invalid())?;
                let (host, port) = bracketed.split_once(']').unwrap_or((bracketed, ""));
                require(port.is_empty() || port.starts_with(':'), "", "").map_err(|_| invalid())?;
                host
            }
            None => host_port.split_once(':').map_or(host_port, |x| x.0),
        };
        require(bracketed_host(host), "", "").map_err(|_| invalid())?;
    }
    Ok(matches!(url.scheme.as_str(), "http" | "https" | "ftp" | ""))
}

/// The broker's GET as `urllib.request` sends it: no proxy, no redirects, a 10 second socket
/// timeout, and at most the first MiB of the body.
fn fetch(url: &str, token: &str) -> Fetched {
    // http.client encodes header values as Latin-1.
    if token.chars().any(|ch| u32::from(ch) > 0xff) {
        return Fetched::Invalid;
    }
    let mut header = b"Bearer ".to_vec();
    header.extend(token.chars().map(|ch| u32::from(ch) as u8));
    // Python sends control characters too; the HTTP crate refuses them (see the module header).
    let Ok(header) = ureq::http::HeaderValue::from_bytes(&header) else {
        return Fetched::Failed("BROKER_UNAVAILABLE", Value::Null);
    };
    let mut roots = Vec::new();
    for cert in rustls_native_certs::load_native_certs().certs {
        roots.push(ureq::tls::Certificate::from_der(cert.as_ref()).to_owned());
    }
    let tls = ureq::tls::TlsConfig::builder()
        .root_certs(ureq::tls::RootCerts::Specific(std::sync::Arc::new(roots)))
        .build();
    let ten = Some(Duration::from_secs(10));
    let agent: ureq::Agent = ureq::Agent::config_builder()
        .tls_config(tls)
        .proxy(None)
        .max_redirects(0)
        .max_redirects_will_error(false)
        .http_status_as_error(false)
        .user_agent("Python-urllib/3.14")
        .accept("")
        .accept_encoding("identity")
        .timeout_resolve(ten)
        .timeout_connect(ten)
        .timeout_send_request(ten)
        .timeout_recv_response(ten)
        .timeout_recv_body(ten)
        .build()
        .into();
    let sent = agent
        .get(url)
        .header("Authorization", header)
        .header("Connection", "close")
        .call();
    let Ok(mut response) = sent else {
        return Fetched::Failed("BROKER_UNAVAILABLE", Value::Null);
    };
    let status = response.status().as_u16();
    if !(200..300).contains(&status) {
        if matches!(status, 301 | 302 | 303 | 307 | 308) {
            // http.client reads header values as Latin-1.
            let headers = response.headers();
            let location: Option<String> = headers
                .get("location")
                .or_else(|| headers.get("uri"))
                .map(|v| v.as_bytes().iter().map(|&b| char::from(b)).collect());
            if let Some(location) = location {
                match redirect_allowed(&location) {
                    Ok(true) => return Fetched::Failed("REDIRECT_DENIED", Value::Null),
                    Ok(false) => {}
                    Err(_) => return Fetched::Invalid,
                }
            }
        }
        return Fetched::Failed("BROKER_UNAVAILABLE", json!(status));
    }
    let mut body = Vec::new();
    let read = response
        .body_mut()
        .with_config()
        .limit(u64::MAX)
        .reader()
        .take(1_048_576)
        .read_to_end(&mut body);
    match read {
        Ok(_) => Fetched::Body(status, body),
        Err(_) => Fetched::Failed("BROKER_UNAVAILABLE", Value::Null),
    }
}

/// Exceptions `credential.use` catches around `secret`: `core.Error`, OSError, SubprocessError,
/// ValueError, KeyError and TypeError.
fn broker_catches(e: &Error) -> bool {
    py::is_error(e)
        || [
            "OSError",
            "SubprocessError",
            "ValueError",
            "KeyError",
            "TypeError",
        ]
        .iter()
        .any(|cls| py::raised(e, cls))
}

/// `credential(c, op, a)`: `credential.grant`, `credential.revoke` and `credential.use`.
fn credential(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    let reference = py::item(a, "ref")?;
    let Value::String(r) = reference else {
        return Err(Error::raised("TypeError"));
    };
    require(REF.fullmatch(r).is_some(), "INVALID_REF", "")?;
    if op == "credential.grant"
        && !(plain_url(py::get(a, "url", &Value::Null)?)
            && plain_url(py::get(a, "vault_url", &Value::Null)?)
            && py::get(a, "bitwarden", &Value::Null)?
                .as_str()
                .is_none_or(str::is_ascii))
    {
        return Err(Error::new(FALLBACK, "URL outside the parser's exact range"));
    }
    let root = c.home.join("keys");
    mkdir(&root, 0o700)?;
    let old = c.get("grant", r)?;
    if op == "credential.use" {
        let action = py::item(a, "action")?.clone();
        let project = py::item(a, "project")?.clone();
        let ticket = py::get(a, "ticket", &Value::Null)?.clone();
        if let Some(grant) = old.as_ref().filter(|g| py::truthy(g)) {
            let url = py::get(grant, "url", &Value::Null)?;
            if py::truthy(url) && !url.as_str().is_some_and(simple_url) {
                return Err(Error::new(
                    FALLBACK,
                    "broker URL outside the exact HTTP range",
                ));
            }
        }
        let token = match secret(c, reference, &action, &project, &ticket, true) {
            Ok(token) => token,
            Err(e) if broker_catches(&e) => {
                // Denied callers cannot supersede another principal's valid receipt.
                if !(py::is_error(&e) && e.code == "CREDENTIAL_SCOPE") {
                    let grant = old.clone().ok_or_else(|| Error::raised("AttributeError"))?;
                    let outcome = if py::truthy(py::get(&grant, "bitwarden", &Value::Null)?) {
                        "vault"
                    } else {
                        "failed"
                    };
                    observe_read(c, &grant, outcome, Value::Null)?;
                }
                c.checkpoint()?;
                if py::is_error(&e) {
                    return Err(e);
                }
                return Err(Error::new("BROKER_UNAVAILABLE", ""));
            }
            Err(e) => return Err(e),
        };
        let grant = old.unwrap_or_default();
        let fetched = match py::item(&grant, "url")? {
            Value::String(url) => fetch(url, &token),
            _ => return Err(Error::raised("TypeError")),
        };
        let (status, body) = match fetched {
            Fetched::Body(status, body) => (status, body),
            Fetched::Failed(code, status) => {
                let outcome = if code == "REDIRECT_DENIED" {
                    "redirect"
                } else {
                    "failed"
                };
                observe_read(c, &grant, outcome, status)?;
                c.event(
                    "credential.failure",
                    r,
                    &json!({"reason": code, "ticket": py::get(a, "ticket", &Value::Null)?}),
                )?;
                c.checkpoint()?;
                return Err(Error::new(code, ""));
            }
            Fetched::Invalid => {
                observe_read(c, &grant, "failed", Value::Null)?;
                c.checkpoint()?;
                return Err(Error::new("BROKER_UNAVAILABLE", ""));
            }
        };
        let response = json!({"status": status, "digest": sha256_hex(&body)});
        let outcome = if (200..300).contains(&status) {
            "success"
        } else {
            "failed"
        };
        observe_read(c, &grant, outcome, json!(status))?;
        return Ok(response);
    }
    require(c.role == "owner", "DENIED", "")?;
    let result = if op == "credential.grant" {
        let value = private(&pypath(py::item(a, "file")?)?)?;
        let ok = !value.is_empty()
            && !value.contains('\n')
            && !value.contains('\r')
            && is_int(py::item(a, "expires")?)
            && gt(&a["expires"], &json!(now()))?
            && py::item(a, "actors")?.is_array()
            && py::truthy(&a["actors"])
            && a["actors"].as_array().is_some_and(|actors| {
                actors
                    .iter()
                    .all(|x| x.as_str().is_some_and(|s| !s.is_empty()))
            });
        require(ok, "INVALID_GRANT", "")?;
        let url = py::get(a, "url", &Value::Null)?.clone();
        if py::truthy(&url) {
            let p = urlparse(&url)?;
            let host = p.hostname();
            let secure = p.username().is_none_or(str::is_empty)
                && p.password().is_none_or(str::is_empty)
                && p.query.is_empty()
                && (p.scheme == "https"
                    || (p.scheme == "http" && host.as_deref() == Some("127.0.0.1")));
            require(secure, "INSECURE_ENDPOINT", "")?;
        }
        let bws = py::get(a, "bitwarden", &Value::Null)?.clone();
        if py::truthy(&bws) {
            let Value::String(id) = &bws else {
                return Err(Error::raised("AttributeError"));
            };
            require(uuid_str(id, None)? == *id, "INVALID_VAULT_ID", "")?;
        }
        let vault_url = py::get(a, "vault_url", &Value::Null)?.clone();
        if py::truthy(&vault_url) {
            let endpoint = urlparse(&vault_url)?;
            let secure = endpoint.scheme == "https"
                && endpoint.hostname().is_some()
                && endpoint.query.is_empty()
                && endpoint.username().is_none_or(str::is_empty)
                && endpoint.password().is_none_or(str::is_empty);
            require(secure, "INSECURE_ENDPOINT", "")?;
        }
        let file = uid();
        write(&root.join(&file), value.as_bytes(), true)?;
        let grant = json!({
            "enabled": true, "file": file, "url": url, "bitwarden": bws, "vault_url": vault_url,
            "expires": py::item(a, "expires")?, "actors": py::item(a, "actors")?,
            "project": py::item(a, "project")?, "action": py::item(a, "action")?,
            "ticket": py::get(a, "ticket", &Value::Null)?,
        });
        c.put("grant", r, &object(grant), None)?
    } else {
        let Some(old) = old.clone().filter(py::truthy) else {
            return Err(Error::new("UNKNOWN_GRANT", ""));
        };
        c.put(
            "grant",
            r,
            &object(py::merge(&old, json!({"enabled": false}))),
            None,
        )?
    };
    c.checkpoint()?;
    if let Some(old) = old.filter(py::truthy) {
        let Value::String(file) = py::item(&old, "file")? else {
            return Err(Error::raised("TypeError"));
        };
        let path = root.join(file);
        match fs::remove_file(&path) {
            Err(e) if e.kind() != std::io::ErrorKind::NotFound => {
                return Err(os_error(&e, Some(&path)));
            }
            _ => {}
        }
    }
    Ok(result)
}

/// `path.mkdir(mode=mode, exist_ok=True)`.
fn mkdir(path: &Path, mode: u32) -> Result<(), Error> {
    match fs::DirBuilder::new().mode(mode).create(path) {
        Ok(()) => Ok(()),
        Err(_) if path.is_dir() => Ok(()),
        Err(e) => Err(os_error(&e, Some(path))),
    }
}

/// `subprocess.run(command, capture_output=True, timeout=...)`: the exit code and stdout, `None`
/// on a timeout (after killing the child), OSError when it cannot start.
fn run(
    command: &[String],
    timeout: f64,
    stdin_null: bool,
) -> Result<Option<(i32, Vec<u8>)>, Error> {
    let mut cmd = Command::new(&command[0]);
    cmd.args(&command[1..])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    if stdin_null {
        cmd.stdin(Stdio::null());
    }
    let mut child = cmd
        .spawn()
        .map_err(|e| os_error(&e, Some(Path::new(&command[0]))))?;
    let mut out = child.stdout.take().expect("stdout");
    let mut err = child.stderr.take().expect("stderr");
    let reader = std::thread::spawn(move || {
        let mut buf = Vec::new();
        let _ = out.read_to_end(&mut buf);
        buf
    });
    let drain = std::thread::spawn(move || {
        let mut buf = Vec::new();
        let _ = err.read_to_end(&mut buf);
    });
    let deadline = Instant::now() + Duration::from_secs_f64(timeout);
    let status = loop {
        if let Some(status) = child.try_wait().map_err(|e| os_error(&e, None))? {
            break Some(status);
        }
        if Instant::now() >= deadline {
            let _ = child.kill();
            let _ = child.wait();
            break None;
        }
        std::thread::sleep(Duration::from_millis(5));
    };
    let stdout = reader.join().unwrap_or_default();
    let _ = drain.join();
    Ok(status.map(|s| {
        use std::os::unix::process::ExitStatusExt;
        (s.code().unwrap_or_else(|| -s.signal().unwrap_or(0)), stdout)
    }))
}

/// `probe(command)`: stripped stdout of a successful command, `None` otherwise.
fn probe(command: &[&str]) -> Result<Option<String>, Error> {
    let command: Vec<String> = command.iter().map(|s| (*s).to_string()).collect();
    match run(&command, 6.0, false) {
        Ok(Some((0, stdout))) => Ok(Some(py::strip(py::decode(&stdout)?).to_string())),
        Ok(_) => Ok(None),
        Err(e) if py::raised(&e, "OSError") => Ok(None),
        Err(e) => Err(e),
    }
}

/// `int(s)` for decimal text, with Python's surrounding whitespace, sign and underscores.
fn int10(s: &str) -> Result<i64, Error> {
    let t = py::strip(s);
    let (negative, t) = match t.as_bytes().first() {
        Some(b'-') => (true, &t[1..]),
        Some(b'+') => (false, &t[1..]),
        _ => (false, t),
    };
    let ok = !t.is_empty()
        && !t.starts_with('_')
        && !t.ends_with('_')
        && !t.contains("__")
        && t.bytes().all(|b| b.is_ascii_digit() || b == b'_');
    if !ok {
        return Err(Error::raised("ValueError"));
    }
    let n: i64 = t
        .replace('_', "")
        .parse()
        .map_err(|_| Error::new(FALLBACK, "integer outside 64 bits"))?;
    Ok(if negative { -n } else { n })
}

/// `shutil.which(name)`.
pub fn which(name: &str) -> Option<String> {
    let path = match std::env::var("PATH") {
        Ok(p) => p,
        Err(std::env::VarError::NotUnicode(_)) => return None,
        // os.confstr("CS_PATH").
        Err(std::env::VarError::NotPresent) if cfg!(target_os = "macos") => {
            "/usr/bin:/bin:/usr/sbin:/sbin".to_string()
        }
        Err(std::env::VarError::NotPresent) => "/bin:/usr/bin".to_string(),
    };
    if path.is_empty() {
        return None;
    }
    let mut seen: Vec<&str> = Vec::new();
    for dir in path.split(':') {
        if seen.contains(&dir) {
            continue;
        }
        seen.push(dir);
        let candidate = if dir.is_empty() {
            name.to_string()
        } else if dir.ends_with('/') {
            format!("{dir}{name}")
        } else {
            format!("{dir}/{name}")
        };
        let p = Path::new(&candidate);
        if p.exists()
            && super::execution_firecracker::access(p, libc::F_OK | libc::X_OK)
            && !p.is_dir()
        {
            return Some(candidate);
        }
    }
    None
}

/// `shutil.disk_usage(path).free`.
fn disk_free(path: &Path) -> Result<u64, Error> {
    use std::os::unix::ffi::OsStrExt;
    let c = std::ffi::CString::new(path.as_os_str().as_bytes())
        .map_err(|_| Error::raised("ValueError"))?;
    #[allow(unsafe_code)]
    // SAFETY: statvfs fills a zeroed struct it owns from a valid NUL-terminated path.
    unsafe {
        let mut st: libc::statvfs = std::mem::zeroed();
        if libc::statvfs(c.as_ptr(), &mut st) != 0 {
            return Err(os_error(&std::io::Error::last_os_error(), Some(path)));
        }
        Ok(st.f_bavail as u64 * st.f_frsize as u64)
    }
}

/// `os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")`.
fn physical_memory() -> i64 {
    #[allow(unsafe_code)]
    // SAFETY: sysconf has no preconditions.
    unsafe {
        libc::sysconf(libc::_SC_PHYS_PAGES) * libc::sysconf(libc::_SC_PAGESIZE)
    }
}

/// `set(a.get("profiles", []))` for the inputs Rust holds exactly: text items of a list, the
/// characters of a string or the keys of a dict. Anything else goes to Python before any probe.
fn requested_profiles(a: &Value) -> Result<Vec<String>, Error> {
    match py::get(a, "profiles", &json!([]))? {
        Value::Array(items) => items
            .iter()
            .map(|x| {
                x.as_str()
                    .map(str::to_string)
                    .ok_or_else(|| Error::new(FALLBACK, "profile names that are not text"))
            })
            .collect(),
        Value::String(s) => Ok(s.chars().map(|ch| ch.to_string()).collect()),
        Value::Object(m) => Ok(m.keys().cloned().collect()),
        _ => Err(Error::new(FALLBACK, "profiles that are not a collection")),
    }
}

/// `preflight(c, a)`: host compatibility, encryption, pressure and restart prerequisites.
fn preflight(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let named = requested_profiles(a)?;
    let (system, host, _, arch) = uname();
    let home = text(&c.home);
    let (boot, encrypted, ram) = if system == "Darwin" {
        let boot = probe(&["sysctl", "-n", "kern.bootsessionuuid"])?;
        let encrypted =
            json!(probe(&["fdesetup", "status"])?.as_deref() == Some("FileVault is On."));
        let memory = probe(&["sysctl", "-n", "hw.memsize"])?.unwrap_or_default();
        let ram = if memory.is_empty() {
            0
        } else {
            int10(&memory)?
        };
        (boot, encrypted, ram)
    } else {
        let boot = probe(&["cat", "/proc/sys/kernel/random/boot_id"])?;
        let src = probe(&["findmnt", "-no", "SOURCE", "-T", &home])?;
        let mut encrypted = match src.filter(|s| !s.is_empty()) {
            Some(src) => {
                let types = probe(&["lsblk", "-sno", "TYPE", &src])?.unwrap_or_default();
                py::split(&types).contains(&"crypt")
            }
            None => false,
        };
        if !encrypted && system == "Linux" {
            encrypted = ebs::encrypted(&c.home);
        }
        (boot, json!(encrypted), physical_memory())
    };
    // Check existing sign-in proof without triggering an interactive client or provider call.
    let mut profiles: Vec<(String, Value)> = Vec::new();
    for p in c.all("profile")? {
        let provider = py::get(&p, "provider", &Value::Null)?;
        if provider == "codex" || provider == "claude" {
            let id = py::str(py::item(&p, "id")?);
            match profiles.iter_mut().find(|(k, _)| *k == id) {
                Some(entry) => entry.1 = p,
                None => profiles.push((id, p)),
            }
        }
    }
    let mut requested = named;
    for (k, p) in &profiles {
        if py::truthy(py::get(p, "enabled", &Value::Null)?) {
            requested.push(k.clone());
        }
    }
    requested.sort();
    requested.dedup();
    let none = Value::Null;
    let mut login = Map::new();
    for key in requested {
        let p = profiles
            .iter()
            .find(|(k, _)| *k == key)
            .map_or_else(|| json!({}), |(_, p)| p.clone());
        let evidence = c.get("login", &key)?.unwrap_or_else(|| json!({}));
        let ok = py::truthy(py::get(&p, "enabled", &none)?)
            && py::truthy(py::get(&p, "authorized", &none)?)
            && gt(py::get(&p, "expires", &json!(0))?, &json!(now()))?
            && py::eq(py::get(&evidence, "revision", &none)?, py::item(&p, "rev")?)
            && py::truthy(py::get(&evidence, "available", &none)?)
            && {
                let age = py::sub(&json!(now()), py::item(&evidence, "checked")?)?;
                le(&json!(0), &age)? && lt(&age, &json!(3600))?
            };
        login.insert(key, json!(ok));
    }
    let restart: Vec<String> = if system == "Darwin" {
        vec![
            "launchctl".into(),
            "print-disabled".into(),
            format!("gui/{}", current_uid()),
        ]
    } else {
        ["systemctl", "--user", "show", "--property=Version"]
            .map(String::from)
            .to_vec()
    };
    let identity = py::eq(&json!(host), py::get(a, "hostname", &json!(host))?);
    let memory = ge(&json!(ram), py::get(a, "ram", &json!(1i64 << 31))?)?;
    let free = disk_free(&c.home)?;
    let disk = ge(&json!(free), py::get(a, "disk", &json!(1i64 << 30))?)?;
    let mut tools = Map::new();
    for name in ["git", "openssl", "age", "node", "python3", "docker"] {
        tools.insert(name.to_string(), json!(which(name)));
    }
    let container = probe(&["docker", "info", "--format", "{{.ServerVersion}}"])?
        .is_some_and(|s| !s.is_empty());
    let restart_ok = {
        let refs: Vec<&str> = restart.iter().map(String::as_str).collect();
        probe(&refs)?.is_some()
    };
    let native_session = login.values().all(py::truthy);
    let checks = json!({
        "identity": identity,
        "non_root": current_uid() != 0,
        "platform": (system == "Linux" && arch == "x86_64") || (system == "Darwin" && arch == "arm64"),
        "encryption": encrypted,
        "memory": memory,
        "disk": disk,
        "tools": tools,
        "container": container,
        "restart": restart_ok,
        "native_session": native_session,
    });
    let ready = checks
        .as_object()
        .is_some_and(|m| m.values().all(py::truthy))
        && tools.values().all(py::truthy);
    let boot_session = match boot.filter(|b| !b.is_empty()) {
        Some(boot) => json!(hash(&json!([c.instance, boot]))?),
        None => Value::Null,
    };
    Ok(json!({
        "hostname": host, "system": system, "arch": arch, "memory": ram, "checks": checks,
        "native_logins": login, "boot_session": boot_session, "ready": ready,
        "required": "commission worker, verify restart and qualify each native login separately",
    }))
}

/// `archive(c, a)`: copy evidence or reclaim unreferenced bytes.
fn archive(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let h = py::item(a, "hash")?;
    let Value::String(h) = h else {
        return Err(Error::raised("TypeError"));
    };
    require(HASH.fullmatch(h).is_some(), "INVALID_HASH", "")?;
    let root = c.home.join("archive");
    mkdir(&root, 0o777)?;
    let (src, dest) = (c.home.join("artifacts").join(h), root.join(h));
    if py::truthy(py::get(a, "restore", &Value::Null)?) {
        let data = fs::read(&dest).map_err(|e| os_error(&e, Some(&dest)))?;
        require(sha256_hex(&data) == *h, "ARCHIVE_CORRUPT", "")?;
        write(&src, &data, false)?;
        return Ok(json!({"restored": h}));
    }
    write(&dest, &c.read_artifact(h)?, false)?;
    let copied = fs::read(&dest).map_err(|e| os_error(&e, Some(&dest)))?;
    require(sha256_hex(&copied) == *h, "ARCHIVE_CORRUPT", "")?;
    // Reacquire writer and re-read references before removing hot bytes.
    c.checkpoint()?;
    let mut refs = Vec::new();
    for table in ["events", "records", "requests"] {
        let col = if table == "requests" {
            "response"
        } else {
            "data"
        };
        let found: Option<i64> = c
            .db()
            .query_row(
                &format!("select 1 from {table} where instr({col},?) limit 1"),
                [h],
                |row| row.get(0),
            )
            .map(Some)
            .or_else(|e| match e {
                rusqlite::Error::QueryReturnedNoRows => Ok(None),
                e => Err(Error::new("storage", e.to_string())),
            })?;
        if found.is_some() {
            refs.push(table);
        }
    }
    if py::truthy(py::get(a, "apply", &Value::Null)?) && refs.is_empty() {
        fs::remove_file(&src).map_err(|e| os_error(&e, Some(&src)))?;
    }
    Ok(json!({"hash": h, "protected_by": refs, "hot": src.exists()}))
}

/// The directories an export carries.
pub const BACKUP_DIRS: &[&str] = &[
    "artifacts",
    "archive",
    "intelligence",
    "repos",
    "release.pub",
    "migrations",
    "checkpoints",
    "workspaces",
];

/// `Path(p).resolve()`.
fn resolve(v: &Value) -> Result<PathBuf, Error> {
    let path = pypath(v)?;
    realpath_with(&text(&path), false)
}

/// `path.is_relative_to(home)` for resolved paths. Python's `c.home` is resolved already.
fn inside(path: &Path, home: &Path) -> Result<bool, Error> {
    let home = realpath_with(&text(home), false)?;
    Ok(path.starts_with(home))
}

/// `backup_destinations(c, a, retire)`: the export and an optional rehearsal sibling.
fn backup_destinations(
    c: &Store,
    a: &Value,
    retire: bool,
) -> Result<Vec<(PathBuf, String)>, Error> {
    let dest = resolve(py::item(a, "output")?)?;
    require(!inside(&dest, &c.home)?, "USE_OFFSITE_STORAGE", "")?;
    require(!dest.exists(), "EXPORT_OCCUPIED", "")?;
    if retire {
        let sibling = |suffix: &str| PathBuf::from(format!("{}{suffix}", text(&dest)));
        require(
            !sibling(".retirement.json").exists() && !sibling(".removed.json").exists(),
            "EXPORT_OCCUPIED",
            "",
        )?;
    }
    let Value::String(recipient) = py::item(a, "recipient")? else {
        return Err(Error::raised("TypeError"));
    };
    require(
        RECIPIENT.fullmatch(recipient).is_some(),
        "INVALID_RECIPIENT",
        "",
    )?;
    let mut destinations = vec![(dest.clone(), recipient.clone())];
    if let Some(extra) = a.get("rehearsal") {
        let ok = !retire
            && c.role == "owner"
            && extra.as_object().is_some_and(|m| {
                m.len() == 2
                    && m.get("output").is_some_and(Value::is_string)
                    && m.get("recipient").and_then(Value::as_str).is_some_and(|r| {
                        RECIPIENT.fullmatch(r).is_some() && r != recipient.as_str()
                    })
            });
        require(ok, "INVALID_REHEARSAL", "")?;
        let sibling = resolve(&extra["output"])?;
        require(!inside(&sibling, &c.home)?, "USE_OFFSITE_STORAGE", "")?;
        require(sibling != dest && !sibling.exists(), "EXPORT_OCCUPIED", "")?;
        destinations.push((sibling, py::str(&extra["recipient"])));
    }
    Ok(destinations)
}

/// `backup_receipt(c, a)`: resolve an owner export from the ledger without opening files or
/// dispatching another backup.
fn backup_receipt(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let keys_ok = a.as_object().is_some_and(|m| {
        m.len() == 3 && ["op", "request", "args"].iter().all(|k| m.contains_key(*k))
    });
    let ok =
        keys_ok && (a["op"] == "backup" || a["op"] == "backup.staged") && a["args"].is_object();
    require(ok, "INVALID_BACKUP_QUERY", "")?;
    let Value::String(original) = &a["request"] else {
        return Err(Error::new("invalid_id", ""));
    };
    safe(original)?;
    let error = || Error::new("UNCONFIRMED_BACKUP", "");
    let key = format!("{}/{}/{original}", c.role, c.actor);
    let row: Option<(Option<String>, Option<String>)> = c
        .db()
        .query_row(
            "select fingerprint,response from requests where id=?",
            [&key],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .map(Some)
        .or_else(|e| match e {
            rusqlite::Error::QueryReturnedNoRows => Ok(None),
            e => Err(Error::new("storage", e.to_string())),
        })?;
    let fingerprint = hash(&json!([a["op"], a["args"], c.instance, c.role]))?;
    let Some((Some(stored_fp), Some(response))) = row else {
        return Err(error());
    };
    require(
        !response.is_empty() && stored_fp == fingerprint,
        "UNCONFIRMED_BACKUP",
        "",
    )?;
    let reply = match py::json::loads_str(&response) {
        Ok(v) => v,
        Err(py::json::Loads::Invalid(_)) => return Err(error()),
        Err(py::json::Loads::Unrepresentable) => {
            return Err(Error::new(
                FALLBACK,
                "stored reply outside Rust's exact range",
            ));
        }
    };
    let none = Value::Null;
    let ok = reply.is_object()
        && py::get(&reply, "ok", &none)? == &Value::Bool(true)
        && py::eq(py::get(&reply, "request", &none)?, &json!(original))
        && py::eq(py::get(&reply, "instance", &none)?, &json!(c.instance))
        && py::eq(py::get(&reply, "target", &none)?, &a["op"]);
    require(ok, "UNCONFIRMED_BACKUP", "")?;
    let record = py::get(&reply, "result", &none)?.clone();
    let id = match record.get("id") {
        Some(Value::String(id)) if record.is_object() => id.clone(),
        _ => return Err(error()),
    };
    let stored = c.get("backup", &id)?.unwrap_or(Value::Null);
    let same =
        canonical(&stored).map_err(|_| error())? == canonical(&record).map_err(|_| error())?;
    require(same, "UNCONFIRMED_BACKUP", "")?;
    let mut stmt = c
        .db()
        .prepare(
            "select kind,id,actor,at,data,prev,hash from events where kind='backup' and id=? limit 2",
        )
        .map_err(|e| Error::new("storage", e.to_string()))?;
    let mut events: Vec<(Vec<Value>, Value)> = Vec::new();
    let mut rows = stmt
        .query([&id])
        .map_err(|e| Error::new("storage", e.to_string()))?;
    while let Some(r) = rows
        .next()
        .map_err(|e| Error::new("storage", e.to_string()))?
    {
        let mut cols = Vec::new();
        for i in 0..7 {
            cols.push(column(
                r.get_ref(i)
                    .map_err(|e| Error::new("storage", e.to_string()))?,
            )?);
        }
        let h = cols.pop().unwrap_or_default();
        events.push((cols, h));
    }
    let expected =
        json!({"schema": 1, "request": original, "instance": c.instance, "body": record});
    let expected = canonical(&expected).map_err(|_| error())?;
    let ok = events.len() == 1 && {
        let (cols, h) = &events[0];
        cols[2] == json!(c.actor)
            && cols[4] == json!(expected)
            && digest(&Value::Array(cols.clone())).is_ok_and(|d| *h == json!(d))
    };
    require(ok, "UNCONFIRMED_BACKUP", "")?;
    Ok(record)
}

/// A stored column as Python's sqlite3 returns it.
fn column(v: rusqlite::types::ValueRef) -> Result<Value, Error> {
    use rusqlite::types::ValueRef;
    Ok(match v {
        ValueRef::Null => Value::Null,
        ValueRef::Integer(i) => json!(i),
        ValueRef::Real(f) => json!(f),
        ValueRef::Text(t) => match std::str::from_utf8(t) {
            Ok(t) => json!(t),
            Err(_) => return Err(Error::new(FALLBACK, "stored text that is not UTF-8")),
        },
        ValueRef::Blob(_) => return Err(Error::new(FALLBACK, "stored bytes")),
    })
}

/// `backup(c, a, retire, staged)`: a consistent encrypted snapshot. Arguments are checked here;
/// the export itself is Python's until its helper modules are in Rust.
fn backup(c: &mut Store, a: &Value, retire: bool, staged: bool) -> Result<Value, Error> {
    let has = |k: &str| a.get(k).is_some();
    if has("expansion") {
        let e = &a["expansion"];
        let ok = staged
            && has("rehearsal")
            && e.as_object()
                .is_some_and(|m| m.len() == 1 && m.contains_key("limit"))
            && is_int(&e["limit"])
            && e["limit"].as_i64().is_some_and(|n| 0 < n && n < i64::MAX);
        require(ok, "INVALID_EXPANSION", "")?;
    }
    require(staged || !has("material"), "INVALID_MATERIAL", "")?;
    require(
        staged == has("scratch") && !(staged && retire),
        "INVALID_SCRATCH",
        "",
    )?;
    if retire {
        require(
            json!(c.instance) == *py::item(a, "instance")?,
            "INSTANCE_MISMATCH",
            "",
        )?;
        let active = c
            .all("attempt")?
            .iter()
            .any(|r| r.get("state").is_some_and(|s| s == "active"));
        require(!active, "DRAIN_FIRST", "")?;
        return Err(crate::pending("ops_retirement.plan"));
    }
    if staged {
        return Err(crate::pending("backup_storage.check_plan"));
    }
    backup_destinations(c, a, retire)?;
    let auth = private(&c.home.join("writer.json"))?;
    let _auth = match py::json::loads_str(&auth) {
        Ok(v) => v,
        Err(py::json::Loads::Invalid(name)) => return Err(Error::raised(name)),
        Err(py::json::Loads::Unrepresentable) => {
            return Err(Error::new(
                FALLBACK,
                "writer record outside Rust's exact range",
            ));
        }
    };
    // The snapshot, draft capture and sealing (backup_snapshot, backup_storage, ops_writer,
    // agents, delivery, workspace_storage) are not in Rust yet. Nothing outside the database has
    // changed so far.
    Err(crate::pending("backup_snapshot.inventory"))
}

/// `restore(c, a, checked)`: fresh host only. Arguments and the recovery identity are checked
/// here; decryption and import are Python's until their helper modules are in Rust.
fn restore(c: &mut Store, a: &Value, checked: bool) -> Result<Value, Error> {
    let expected = py::get(a, "snapshot_audit", &Value::Null)?;
    if checked || a.get("snapshot_audit").is_some() {
        let ok = expected.as_object().is_some_and(|m| {
            m.len() == 2
                && m.get("count")
                    .is_some_and(|n| is_int(n) && n.as_u64().is_some_and(|n| n > 0))
                && m.get("head")
                    .and_then(Value::as_str)
                    .is_some_and(|h| HASH.fullmatch(h).is_some())
        });
        require(ok, "INVALID_SNAPSHOT_AUDIT", "")?;
    }
    let fresh = c.all("project")?.is_empty()
        && c.all("ticket")?.is_empty()
        && c.all("grant")?.is_empty()
        && c.all("restore")?.is_empty();
    require(fresh, "FRESH_INSTANCE_REQUIRED", "")?;
    let identity = pypath(py::item(a, "identity")?)?;
    private(&identity)?;
    // Decryption (age), the archive reader, expansion, relocation and the writer transfer
    // (backup_reader, backup_snapshot, ops_writer, index_rows.check_restore, agents, delivery,
    // workspace_storage, ops_retirement) are not all in Rust yet. Nothing outside the database
    // has changed so far.
    Err(crate::pending("backup_reader.contents"))
}

/// Python's `sys.executable`: the `python3` the controller runs on.
fn executable() -> String {
    which("python3").unwrap_or_else(|| "python3".into())
}

/// A subprocess argument: TypeError for anything but text, as `subprocess` refuses it.
fn argument(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) if s.contains('\0') => Err(Error::raised("ValueError")),
        Value::String(s) => Ok(s.clone()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `json.loads(stdout)` of a helper program that has already run.
fn loads_output(stdout: &[u8], repeatable: bool) -> Result<Value, Error> {
    match py::json::loads(stdout) {
        Ok(v) => Ok(v),
        Err(py::json::Loads::Invalid(name)) => Err(Error::raised(name)),
        // Python reads values Rust cannot hold exactly. A read-only helper can run again there.
        Err(py::json::Loads::Unrepresentable) if repeatable => Err(Error::new(
            FALLBACK,
            "helper output outside Rust's exact range",
        )),
        Err(py::json::Loads::Unrepresentable) => Err(Error::raised("ValueError")),
    }
}

/// `platform_action(c, op, a)`: `update`, `platform.rollback` and `platform.status` through the
/// installed release helper.
fn platform_action(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    let action = if op == "update" {
        "install".to_string()
    } else {
        op.split('.')
            .nth(1)
            .ok_or_else(|| Error::raised("IndexError"))?
            .to_string()
    };
    let mut cmd = vec![
        executable(),
        text(&c.root.join("scripts/release.py")),
        action,
        "--prefix".into(),
    ];
    let prefix = py::item(a, "prefix")?;
    let mut args = vec![prefix.clone()];
    if op == "update" {
        args.push(json!("--feed"));
        args.push(py::item(a, "feed")?.clone());
        args.push(json!("--channel"));
        args.push(py::get(a, "channel", &json!("stable"))?.clone());
        if py::truthy(py::get(a, "stage_only", &Value::Null)?) {
            args.push(json!("--stage-only"));
        }
    }
    for v in &args {
        cmd.push(argument(v)?);
    }
    let Some((rc, stdout)) = run(&cmd, 180.0, false)? else {
        return Err(Error::raised("TimeoutExpired"));
    };
    require(
        rc == 0,
        "UPDATE_HELD",
        "inspect independent recovery.py status and verify signed feed",
    )?;
    loads_output(&stdout, op == "platform.status")
}

/// `provision`: reconcile the installation through the installed provisioning helper.
fn provision(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let mut cmd = vec![
        executable(),
        text(&c.root.join("scripts/provision.py")),
        "--config".into(),
        argument(py::item(a, "config")?)?,
    ];
    let host = py::get(a, "host", &Value::Null)?;
    if py::truthy(host) {
        cmd.push("--host".into());
        cmd.push(argument(host)?);
    }
    // subprocess.check_output: stdout captured, stderr inherited, 420 second limit.
    let mut child = Command::new(&cmd[0])
        .args(&cmd[1..])
        .stdout(Stdio::piped())
        .spawn()
        .map_err(|e| os_error(&e, Some(Path::new(&cmd[0]))))?;
    let mut out = child.stdout.take().expect("stdout");
    let reader = std::thread::spawn(move || {
        let mut buf = Vec::new();
        let _ = out.read_to_end(&mut buf);
        buf
    });
    let deadline = Instant::now() + Duration::from_secs(420);
    let status = loop {
        if let Some(status) = child.try_wait().map_err(|e| os_error(&e, None))? {
            break status;
        }
        if Instant::now() >= deadline {
            let _ = child.kill();
            let _ = child.wait();
            return Err(Error::raised("TimeoutExpired"));
        }
        std::thread::sleep(Duration::from_millis(20));
    };
    let stdout = reader.join().unwrap_or_default();
    if !status.success() {
        return Err(Error::raised("CalledProcessError"));
    }
    loads_output(&stdout, false)
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    if op == "preflight" {
        return preflight(c, a);
    }
    if op == "credential.use" {
        return credential(c, op, a);
    }
    if op == "join" {
        return enroll(c, op, a);
    }
    require(c.role == "owner", "DENIED", "")?;
    match op {
        "project.migrate" | "migration.callback" => Err(crate::pending("ops_lisa.handle")),
        "invite" | "worker.revoke" => enroll(c, op, a),
        _ if op.starts_with("credential.") => credential(c, op, a),
        "schedule.record" | "health" | "health.configure" | "health.refresh" => {
            Err(crate::pending("ops_health.monitor"))
        }
        "backup.receipt" => backup_receipt(c, a),
        "backup" | "offboard" | "backup.staged" => {
            backup(c, a, op == "offboard", op == "backup.staged")
        }
        "restore" | "restore.checked" => restore(c, a, op == "restore.checked"),
        "archive" => archive(c, a),
        "provision" => provision(c, a),
        _ => platform_action(c, op, a),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{check, vectors};

    #[test]
    fn matches_python_vectors() {
        for case in vectors("ops") {
            let a = &case["args"][0];
            match case["fn"].as_str().unwrap() {
                "urlparse" => check(
                    &case,
                    urlparse(a).map(|p| {
                        json!({
                            "scheme": p.scheme.clone(), "netloc": p.netloc.clone(),
                            "query": p.query.clone(), "username": p.username(),
                            "password": p.password(), "hostname": p.hostname(),
                        })
                    }),
                ),
                "redirect" => check(
                    &case,
                    redirect_allowed(a.as_str().unwrap()).map(Value::from),
                ),
                "uuid" => check(&case, uuid_str(a.as_str().unwrap(), None).map(Value::from)),
                other => panic!("unknown vector {other}"),
            }
        }
    }

    #[test]
    fn simple_urls_are_plain_http() {
        for url in [
            "http://127.0.0.1:48731/ok",
            "https://broker.example/a/b",
            "https://h",
        ] {
            assert!(simple_url(url), "{url}");
        }
        for url in [
            "HTTP://127.0.0.1/ok",
            "https://h/a b",
            "https://h/#f",
            "https://u@h/",
            "https://h:/",
            "https://h:70000/",
            "https://h:8x/",
            "https:///p",
            "https://h/%41",
            "https://[::1]/",
            "https://h/?q",
            " https://h/",
        ] {
            assert!(!simple_url(url), "{url}");
        }
    }
}
