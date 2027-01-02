//! Port of `engine/ops.py`: private control-plane operations. No inherited project commands run
//! here. Storage-sensitive: the same records, events, receipts, files and file modes as Python.
//!
//! `project.migrate` and `migration.callback` go to `ops_lisa`, whose own pending calls are listed
//! there. `ops_health.monitor` serves `schedule.record` and `health*`, and `ops_retirement.plan`
//! checks an `offboard` request before its export falls back.
//!
//! `backup`, `backup.staged` and `offboard` export as Python does: the SQLite online backup of
//! `state.db` (the online backup API, as `sqlite3.Connection.backup`), the drafts
//! (`capture_workspaces`), the manifest, then one tar (`pylib::tarfile_write`, Python's
//! `tarfile` PAX writer: member order, pax records, modes, owners and float mtimes alike),
//! compressed once with the system zlib that Python's `gzip` links (`pylib::gzip`, level 1) and
//! piped to one `age -r RECIPIENT` per destination, with the same arguments and inherited
//! environment as Python's `subprocess.Popen`. Restore decrypts with `age -d -i IDENTITY`,
//! reads the archive with `backup_reader`, imports the three tables, relocates, invalidates
//! and transfers the writer fence in Python's order.
//!
//! What cannot match byte for byte: age ciphertext (fresh keys and nonces on every run, in
//! both); the gzip header's `int(time.time())`, which both read from the wall clock; the copied
//! `state.db`, whose header records the writing SQLite library (Python links its own, Rust the
//! bundled one), and the mtimes of the two files each export writes itself (`restore.json`,
//! `state.db`).
//!
//! Falling back to Python: an export or restore goes to Python only while Python could redo it
//! from scratch. A backup may fall back until it commits its request (`c.unlock()`); an offboard
//! until it publishes its archive; a restore until it moves the staged directories into this
//! home (decryption and extraction happen in a temporary directory removed on exit, the import
//! in a transaction rolled back, and the fence is only read until then). Past those points an
//! input Rust cannot hold exactly (`settled`) ends the request with ValueError instead. File
//! names that are not UTF-8 under an exported directory send an export to Python before its
//! first effect.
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
use super::backup_snapshot::Frozen;
use super::backup_storage::Material;
use super::bitwarden;
use super::ebs;
use super::embedded::{os_error, realpath_with};
use super::execution_firecracker::{uname, uuid_str};
use super::ops_health::python_home;
use super::ops_writer::{private, write};
use crate::py;
use crate::pylib::re::Regex;
use crate::pylib::tarfile_write::TarWriter;
use mw_core::{canonical, digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, current_uid, now, require, safe, uid};
use serde_json::{Map, Value, json};
use std::fs;
use std::io::Read;
use std::os::unix::fs::{DirBuilderExt, MetadataExt};
use std::os::unix::io::AsRawFd;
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
        "worker.reach",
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
    // `offboard` and `restore` call `audit.verify`. `project.migrate` reaches `project.adopt`
    // through `crate::call`, which hands the request to Python, before any effect, while
    // `knowledge` is not in Rust; listing it here would keep every operation of this owner with
    // Python.
    calls: &["audit.verify"],
    handle,
};

static IDENTIFIER: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,99}"));
static REF: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(secret://)?[a-zA-Z0-9_./:-]{1,200}"));
static HASH: LazyLock<Regex> = LazyLock::new(|| Regex::new("[0-9a-f]{64}"));
static RECIPIENT: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"age1[a-z0-9]+"));
static FILE32: LazyLock<Regex> = LazyLock::new(|| Regex::new("[a-f0-9]{32}"));
static PRIVATE_EXPORT: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(^|/)(\.env(?:\..*)?|\.netrc|\.npmrc|id_rsa|.*\.pem)$"));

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
pub(crate) fn simple_url(url: &str) -> bool {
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
pub(crate) fn redirect_allowed(location: &str) -> Result<bool, Error> {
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

/// A client sending what `urllib.request` sends through `ProxyHandler({})` and a handler that
/// refuses redirects: no proxy, a redirect returned rather than followed, every status returned,
/// urllib's User-Agent, no Accept unless the request sets one, identity encoding, the platform's
/// roots, and `timeout` for each socket step.
pub(crate) fn urllib_agent(timeout: Duration) -> ureq::Agent {
    let mut roots = Vec::new();
    for cert in rustls_native_certs::load_native_certs().certs {
        roots.push(ureq::tls::Certificate::from_der(cert.as_ref()).to_owned());
    }
    let tls = ureq::tls::TlsConfig::builder()
        .root_certs(ureq::tls::RootCerts::Specific(std::sync::Arc::new(roots)))
        .build();
    let step = Some(timeout);
    ureq::Agent::config_builder()
        .tls_config(tls)
        .proxy(None)
        .max_redirects(0)
        .max_redirects_will_error(false)
        .http_status_as_error(false)
        .user_agent("Python-urllib/3.14")
        .accept("")
        .accept_encoding("identity")
        .timeout_resolve(step)
        .timeout_connect(step)
        .timeout_send_request(step)
        .timeout_recv_response(step)
        .timeout_recv_body(step)
        .build()
        .into()
}

/// A header value as http.client sends it, encoded as Latin-1: `Err(true)` where Python raises
/// ValueError (a character past U+00FF, or CR or LF not starting a continuation line), `Err(false)`
/// where Python sends a control character the HTTP crate refuses (see the module header).
pub(crate) fn latin1_header(value: &str) -> Result<ureq::http::HeaderValue, bool> {
    if value.chars().any(|ch| u32::from(ch) > 0xff) {
        return Err(true);
    }
    let bytes: Vec<u8> = value.chars().map(|ch| u32::from(ch) as u8).collect();
    // http.client's `_is_illegal_header_value`: rb'\n(?![ \t])|\r(?![ \t\n])'.
    let illegal = bytes.iter().enumerate().any(|(i, &b)| {
        let next = bytes.get(i + 1).copied();
        (b == b'\n' && !matches!(next, Some(b' ' | b'\t')))
            || (b == b'\r' && !matches!(next, Some(b' ' | b'\t' | b'\n')))
    });
    if illegal {
        return Err(true);
    }
    ureq::http::HeaderValue::from_bytes(&bytes).map_err(|_| false)
}

/// The broker's GET as `urllib.request` sends it: no proxy, no redirects, a 10 second socket
/// timeout, and at most the first MiB of the body.
fn fetch(url: &str, token: &str) -> Fetched {
    let header = match latin1_header(&format!("Bearer {token}")) {
        Ok(header) => header,
        // http.client cannot encode it (UnicodeEncodeError, a ValueError).
        Err(true) if token.chars().any(|ch| u32::from(ch) > 0xff) => return Fetched::Invalid,
        // Python sends control characters too; the HTTP crate refuses them (see the module header).
        Err(_) => return Fetched::Failed("BROKER_UNAVAILABLE", Value::Null),
    };
    let agent = urllib_agent(Duration::from_secs(10));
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

/// `Path(text)` as `str()` shows it: `pathlib` normalization of a Python string.
fn pathlib(s: &str) -> PathBuf {
    PathBuf::from(super::ops_writer::pathlib_str(s))
}

/// The components of a normalized POSIX path, with `/` as the first for an absolute one.
fn path_parts(p: &Path) -> Vec<String> {
    let s = super::ops_writer::pathlib_str(&text(p));
    let mut out = Vec::new();
    let rest = if let Some(r) = s.strip_prefix("//").filter(|r| !r.starts_with('/')) {
        out.push("//".to_string());
        r.to_string()
    } else if let Some(r) = s.strip_prefix('/') {
        out.push("/".to_string());
        r.to_string()
    } else {
        s
    };
    out.extend(
        rest.split('/')
            .filter(|x| !x.is_empty() && *x != ".")
            .map(str::to_string),
    );
    out
}

/// `a.is_relative_to(b)` for pathlib paths: `b`'s parts are a prefix of `a`'s.
fn relative_to(a: &Path, b: &Path) -> Option<PathBuf> {
    let (pa, pb) = (path_parts(a), path_parts(b));
    if pb.len() > pa.len() || pa[..pb.len()] != pb[..] {
        return None;
    }
    let rest = &pa[pb.len()..];
    Some(PathBuf::from(if rest.is_empty() {
        ".".to_string()
    } else {
        rest.join("/")
    }))
}

/// `a / b` for pathlib paths: an absolute `b` replaces `a`.
fn join(a: &Path, b: &str) -> PathBuf {
    pathlib(&text(&a.join(b)))
}

/// `os.path.exists(p)`: false on any error.
fn exists(p: &Path) -> bool {
    fs::metadata(p).is_ok()
}

/// `digest(data)` of bytes.
fn digest_bytes(data: &[u8]) -> String {
    sha256_hex(data)
}

/// A string argument, as `str` values reach `Path(...)`: TypeError otherwise.
fn string(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

/// After the first effect Python could not repeat, no request may go to Python: an input Rust
/// cannot hold exactly ends the request instead (see the module header).
fn settled(e: Error) -> Error {
    if e.code == FALLBACK {
        Error::raised("ValueError")
    } else {
        e
    }
}

/// `tempfile.mkdtemp(dir=parent)`: `tmpXXXXXXXX`, mode 0700, removed with its contents on drop
/// (`TemporaryDirectory`).
struct TempDir(Option<PathBuf>);

impl TempDir {
    fn new(parent: &Path) -> Result<TempDir, Error> {
        let mut random = fs::File::open("/dev/urandom").map_err(|e| os_error(&e, None))?;
        const NAME_CHARS: &[u8] = b"abcdefghijklmnopqrstuvwxyz0123456789_";
        for _ in 0..10000 {
            let mut bytes = [0u8; 8];
            random
                .read_exact(&mut bytes)
                .map_err(|e| os_error(&e, None))?;
            let name: String = bytes
                .iter()
                .map(|b| NAME_CHARS[usize::from(*b) % NAME_CHARS.len()] as char)
                .collect();
            let path = parent.join(format!("tmp{name}"));
            match fs::DirBuilder::new().mode(0o700).create(&path) {
                Ok(()) => return Ok(TempDir(Some(path))),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(e) => return Err(os_error(&e, Some(&path))),
            }
        }
        Err(Error::raised("FileExistsError"))
    }

    fn path(&self) -> &Path {
        self.0.as_deref().expect("open temporary directory")
    }

    /// `TemporaryDirectory.cleanup()`.
    fn close(&mut self) -> Result<(), Error> {
        if let Some(p) = self.0.take() {
            fs::remove_dir_all(&p).map_err(|e| os_error(&e, Some(&p)))?;
        }
        Ok(())
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        if let Some(p) = self.0.take() {
            let _ = fs::remove_dir_all(p);
        }
    }
}

/// `path.mkdir(parents=True, exist_ok=True)` under the controller's umask 077.
fn mkdirs(path: &Path) -> Result<(), Error> {
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(path)
        .map_err(|e| os_error(&e, Some(path)))
}

/// `path.write_bytes(data)` under the controller's umask 077 (a new file is 0600).
fn write_bytes(path: &Path, data: &[u8]) -> Result<(), Error> {
    use std::io::Write as _;
    use std::os::unix::fs::OpenOptionsExt;
    let mut f = fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(path)
        .map_err(|e| os_error(&e, Some(path)))?;
    f.write_all(data).map_err(|e| os_error(&e, Some(path)))
}

fn chmod(path: &Path, mode: u32) -> Result<(), Error> {
    use std::os::unix::fs::PermissionsExt;
    fs::set_permissions(path, fs::Permissions::from_mode(mode))
        .map_err(|e| os_error(&e, Some(path)))
}

/// File names Rust handles only as text: any name under an exported directory that is not UTF-8
/// sends the request to Python before the first effect.
fn utf8_names(root: &Path) -> bool {
    use std::os::unix::ffi::OsStrExt;
    let Ok(read) = fs::read_dir(root) else {
        return true;
    };
    for entry in read.flatten() {
        if std::str::from_utf8(entry.file_name().as_bytes()).is_err() {
            return false;
        }
        if entry.file_type().is_ok_and(|t| t.is_dir()) && !utf8_names(&entry.path()) {
            return false;
        }
    }
    true
}

/// `capture_workspaces(c, staging, workspaces, copies, material)`: copy permitted drafts,
/// preserving the Git index under repos and validating each link.
fn capture_workspaces(
    c: &Store,
    home: &Path,
    staging: &Path,
    workspaces: &[Value],
    mut copies: Option<&mut Vec<(String, String)>>,
    material: &mut Option<Material>,
) -> Result<Map<String, Value>, Error> {
    let mut hashes = Map::new();
    let mut seen: Vec<(Value, String)> = Vec::new();
    for w in workspaces {
        if py::truthy(py::get(w, "removed", &Value::Null)?) {
            continue;
        }
        let mut saved: Option<super::workspace_recovery::Source> = None;
        let files = if py::truthy(py::get(w, "storage", &Value::Null)?) {
            let (files, data) = super::workspace_storage::archive(c, w)?;
            saved = Some(data);
            files
        } else {
            super::delivery::validate(w, None)?;
            super::agents::workspace_tree(w, None)?
        };
        let wid = string(py::item(w, "id")?)?.to_string();
        let paths = py::item(w, "paths")?;
        let Value::Object(path_map) = paths else {
            return Err(Error::raised("AttributeError"));
        };
        for (repo, path) in path_map {
            let src = pathlib(string(path)?);
            let want = join(&join(&home.join("workspaces"), &wid), repo);
            require(
                realpath_with(&text(&src), false)? == want,
                "UNSAFE_WORKSPACE",
                "",
            )?;
            let ignored = super::delivery::git_bytes(
                &text(&src),
                &[
                    "ls-files",
                    "-z",
                    "--others",
                    "--ignored",
                    "--exclude-standard",
                ],
                None,
            )?;
            require(
                ignored.is_empty(),
                "PRIVATE_FILES_REQUIRE_SEPARATE_CUSTODY",
                "",
            )?;
            let copy = join(&join(&staging.join("workspaces"), &wid), repo);
            let gitfile = fs::read(src.join(".git")).map_err(|e| os_error(&e, None))?;
            if let Some(m) = material.as_mut() {
                m.charge(&copy.join(".git"), gitfile.len() as u64)?;
            }
            mkdirs(&copy)?;
            write_bytes(&copy.join(".git"), &gitfile)?;
        }
        let Value::Object(file_map) = &files else {
            return Err(Error::raised("AttributeError"));
        };
        for (name, pair) in file_map {
            let (expected, executable) = match pair {
                Value::Array(p) if p.len() == 2 => (&p[0], &p[1]),
                Value::Array(_) => return Err(Error::raised("ValueError")),
                _ => return Err(Error::raised("TypeError")),
            };
            let Some((repo, rel)) = name.split_once('/') else {
                return Err(Error::raised("ValueError"));
            };
            let base = string(py::value::getitem(paths, repo)?)?;
            let src = join(&pathlib(base), rel);
            let dest = join(&join(&join(&staging.join("workspaces"), &wid), repo), rel);
            if let Some(copies) = copies.as_deref_mut() {
                let content = json!([expected, executable]);
                let relpath =
                    text(&relative_to(&dest, staging).ok_or_else(|| Error::raised("ValueError"))?);
                if let Some((_, first)) = seen.iter().find(|(k, _)| py::eq(k, &content)) {
                    copies.push((relpath, first.clone()));
                    continue;
                }
                seen.push((content, relpath));
            }
            let data = match &saved {
                Some(source) => source
                    .iter()
                    .find(|(n, _, _)| n == name)
                    .map(|(_, _, b)| b.clone())
                    .ok_or_else(|| Error::raised("KeyError"))?,
                None => fs::read(&src).map_err(|e| os_error(&e, None))?,
            };
            require(
                py::eq(&json!(digest_bytes(&data)), expected),
                "WORKSPACE_DRIFT",
                "",
            )?;
            if let Some(m) = material.as_mut() {
                m.charge(&dest, data.len() as u64)?;
            }
            mkdirs(&super::backup_storage::parent_of(&dest))?;
            write_bytes(&dest, &data)?;
            chmod(&dest, if py::truthy(executable) { 0o700 } else { 0o600 })?;
        }
        match &saved {
            None => require(
                py::eq(&super::agents::workspace_tree(w, None)?, &files),
                "WORKSPACE_DRIFT",
                "",
            )?,
            Some(source) => {
                super::workspace_storage::inspect(c, w, &files, source)?;
            }
        }
        hashes.insert(wid, json!(hash(&files)?));
    }
    Ok(hashes)
}

/// `relocate_workspaces(c, meta)`: rebind each restored checkout's Git link to this home.
fn relocate_workspaces(c: &mut Store, home: &Path, meta: &Value) -> Result<(), Error> {
    let old = pathlib(string(py::item(meta, "home")?)?);
    for w in c.all("workspace")? {
        if py::truthy(py::get(&w, "removed", &Value::Null)?) {
            continue;
        }
        let wid = string(py::item(&w, "id")?)?.to_string();
        let mut checksums = Map::new();
        let Value::Object(paths) = py::item(&w, "paths")? else {
            return Err(Error::raised("AttributeError"));
        };
        for (repo, path) in paths {
            let root = pathlib(string(path)?);
            let gitfile = root.join(".git");
            let want = join(&join(&home.join("workspaces"), &wid), repo);
            let same = realpath_with(&text(&root), false)? == want && {
                let data = fs::read(&gitfile).map_err(|e| os_error(&e, None))?;
                let recorded = py::value::getitem(py::item(&w, "metadata")?, repo)?;
                py::eq(&json!(digest_bytes(&data)), recorded)
            };
            require(same, "WORKSPACE_DRIFT", "")?;
            let link_text =
                py::decode(&fs::read(&gitfile).map_err(|e| os_error(&e, None))?)?.to_string();
            let stripped = py::strip(&link_text);
            let old_dir = pathlib(stripped.strip_prefix("gitdir: ").unwrap_or(stripped));
            let rel = relative_to(&old_dir, &old).ok_or_else(|| Error::raised("ValueError"))?;
            let new_dir = join(home, &text(&rel));
            let resolved = realpath_with(&text(&new_dir), false)?;
            let parent_name = path_parts(&super::backup_storage::parent_of(&new_dir))
                .last()
                .cloned()
                .unwrap_or_default();
            require(
                relative_to(&resolved, &home.join("repos")).is_some() && parent_name == "worktrees",
                "UNSAFE_WORKSPACE",
                "",
            )?;
            let link = new_dir.join("gitdir");
            let recorded =
                py::decode(&fs::read(&link).map_err(|e| os_error(&e, None))?)?.to_string();
            let inner = relative_to(&gitfile, home).ok_or_else(|| Error::raised("ValueError"))?;
            require(
                py::strip(&recorded) == text(&join(&old, &text(&inner))),
                "UNSAFE_WORKSPACE",
                "",
            )?;
            write(
                &gitfile,
                format!("gitdir: {}\n", text(&new_dir)).as_bytes(),
                false,
            )?;
            write(&link, format!("{}\n", text(&gitfile)).as_bytes(), false)?;
            let data = fs::read(&gitfile).map_err(|e| os_error(&e, None))?;
            checksums.insert(repo.clone(), json!(digest_bytes(&data)));
        }
        let mut w = py::merge(&w, json!({"metadata": checksums}));
        let recorded = || -> Result<Value, Error> {
            Ok(py::value::getitem(py::item(meta, "workspaces")?, &wid)?.clone())
        };
        if py::truthy(py::get(&w, "storage", &Value::Null)?) {
            w = super::workspace_storage::relocated(c, &w, &recorded()?)?;
        }
        let w = c.put("workspace", &wid, &object(w), None)?;
        if !py::truthy(py::get(&w, "storage", &Value::Null)?) {
            super::delivery::validate(&w, None)?;
        }
        let tree = super::agents::workspace_tree(&w, None)?;
        require(
            py::eq(&json!(hash(&tree)?), &recorded()?),
            "WORKSPACE_DRIFT",
            "",
        )?;
    }
    Ok(())
}

/// `invalidate(c)`: a restored or retired registry keeps no live authority.
fn invalidate(c: &mut Store) -> Result<(), Error> {
    let old = c.need("system", "instance")?;
    c.put(
        "system",
        "instance",
        &object(py::merge(
            &old,
            json!({"paused": true, "autonomous": false}),
        )),
        None,
    )?;
    let id = |r: &Value| -> Result<String, Error> { Ok(string(py::item(r, "id")?)?.to_string()) };
    for kind in ["binding", "invitation", "access"] {
        for r in c.all(kind)? {
            c.delete(kind, &id(&r)?)?;
        }
    }
    for g in c.all("grant")? {
        c.put(
            "grant",
            &id(&g)?,
            &object(py::merge(&g, json!({"enabled": false}))),
            None,
        )?;
    }
    for route in c.all("route")? {
        c.put(
            "route",
            &id(&route)?,
            &object(py::merge(&route, json!({"enabled": false}))),
            None,
        )?;
    }
    // Restored gateway paths and Git URLs identify past targets. Reconnect
    // explicitly before asking the replacement to use them.
    for app in c.all("github_app")? {
        if py::truthy(py::item(&app, "enabled")?) {
            c.put(
                "github_app",
                &id(&app)?,
                &object(py::merge(&app, json!({"enabled": false}))),
                None,
            )?;
        }
    }
    for remote in c.all("git_remote")? {
        if py::truthy(py::get(&remote, "enabled", &Value::Bool(true))?)
            || py::truthy(py::item(&remote, "actions")?)
        {
            c.put(
                "git_remote",
                &id(&remote)?,
                &object(py::merge(&remote, json!({"enabled": false, "actions": []}))),
                None,
            )?;
        }
    }
    for login in c.all("login")? {
        c.delete("login", &id(&login)?)?;
    }
    for profile in c.all("profile")? {
        if !py::eq(
            py::get(&profile, "provider", &Value::Null)?,
            &json!("offline"),
        ) {
            c.put(
                "profile",
                &id(&profile)?,
                &object(py::merge(
                    &profile,
                    json!({"enabled": false, "authorized": false}),
                )),
                None,
            )?;
        }
    }
    for w in c.all("worker")? {
        // `w["generation"] + 1`, as Python adds an int, a bool or a float.
        let next = match py::item(&w, "generation")? {
            Value::Bool(b) => json!(i64::from(*b) + 1),
            Value::Number(n) if n.is_f64() => json!(n.as_f64().unwrap_or(0.0) + 1.0),
            Value::Number(n) => match n.as_i64().and_then(|g| g.checked_add(1)) {
                Some(g) => json!(g),
                None => return Err(Error::new(FALLBACK, "worker generation beyond 64 bits")),
            },
            _ => return Err(Error::raised("TypeError")),
        };
        let local = py::eq(py::item(&w, "id")?, &json!("local"));
        c.put(
            "worker",
            &id(&w)?,
            &object(py::merge(
                &w,
                json!({"generation": next, "qualified": false, "enabled": local}),
            )),
            None,
        )?;
    }
    for r in c.all("attempt")? {
        if py::eq(py::get(&r, "state", &Value::Null)?, &json!("active")) {
            let t = c.need_value("ticket", py::item(&r, "ticket")?)?;
            let mut cp = py::get(&t, "checkpoint", &Value::Null)?.clone();
            let w = c.get_id("workspace", py::item(&r, "id")?)?;
            if let Some(w) = w
                && !py::truthy(py::get(&w, "removed", &Value::Null)?)
            {
                cp = json!(super::agents::snapshot(c, &t, &r)?);
            }
            super::work::finish(
                c,
                &r,
                "suspended",
                &json!("restore requires reconciliation"),
                json!({"hold": true, "checkpoint": cp}),
            )?;
        }
    }
    for r in c.all("ticket")? {
        if !py::truthy(py::get(&r, "attempt", &Value::Null)?) {
            continue;
        }
        let state = py::item(&r, "state")?;
        let finished = ["closed", "completed", "cancelled", "done"]
            .iter()
            .any(|s| py::eq(state, &json!(s)));
        if !finished {
            c.put(
                "ticket",
                &id(&r)?,
                &object(py::merge(
                    &r,
                    json!({"state": "suspended", "attempt": null,
                           "hold": "restore requires reconciliation"}),
                )),
                None,
            )?;
        }
    }
    Ok(())
}

/// The standard input of one `age -r` encryptor, buffered as Popen's `stdin` (an
/// `io.BufferedWriter` of `io.DEFAULT_BUFFER_SIZE`).
struct Encryptor {
    child: std::process::Child,
    stdin: Option<std::io::BufWriter<std::process::ChildStdin>>,
}

/// `Stream.write`: every encryptor sees the same bytes, in order; the first failure ends it.
struct Fanout<'a>(&'a mut [Encryptor]);

impl std::io::Write for Fanout<'_> {
    fn write(&mut self, data: &[u8]) -> std::io::Result<usize> {
        for e in self.0.iter_mut() {
            match e.stdin.as_mut() {
                Some(stdin) => stdin.write_all(data)?,
                // A write to a closed file: Python's ValueError, never reached here.
                None => return Err(std::io::Error::other("write to closed file")),
            }
        }
        Ok(data.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

/// An output staged beside its destination: `tempfile.NamedTemporaryFile(dir=path.parent)`,
/// removed when dropped (the published archive keeps its own link).
struct Staged {
    file: fs::File,
    name: PathBuf,
}

impl Drop for Staged {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.name);
    }
}

/// `int(time.time())` for the gzip header, which Python reads from the wall clock even in
/// comparisons.
fn wall_clock() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

/// `seal_snapshot(snapshot, destinations)`: compress once. Each encryptor sees the same bytes and
/// only its own recipient.
fn seal_snapshot(
    snapshot: &mut dyn Frozen,
    destinations: &[(PathBuf, String)],
) -> Result<Value, Error> {
    use std::io::{Seek, SeekFrom, Write as _};
    let mut outputs: Vec<Staged> = Vec::new();
    for (path, _) in destinations {
        let directory = super::backup_storage::parent_of(path);
        let (file, name) = super::ops_writer::named_temporary(&directory, "tmp")?;
        outputs.push(Staged { file, name });
    }
    let mut encryptors: Vec<Encryptor> = Vec::new();
    let sealed = (|| -> Result<(), Error> {
        for ((_, recipient), out) in destinations.iter().zip(&outputs) {
            let stdout = out.file.try_clone().map_err(|e| os_error(&e, None))?;
            let mut child = Command::new("age")
                .args(["-r", recipient])
                .stdin(Stdio::piped())
                .stdout(Stdio::from(stdout))
                .spawn()
                .map_err(|e| os_error(&e, Some(Path::new("age"))))?;
            let stdin = child.stdin.take().map(|s| {
                std::io::BufWriter::with_capacity(crate::pylib::gzip::DEFAULT_BUFFER_SIZE, s)
            });
            encryptors.push(Encryptor { child, stdin });
        }
        {
            let mut fanout = Fanout(&mut encryptors);
            let mut gz = crate::pylib::gzip::GzipWriter::new(&mut fanout, 1, wall_clock())
                .map_err(|e| crate::py::os_error(&e))?;
            // `with GzipFile(...)`: its exit writes the trailer even when draining failed; an
            // error there replaces the one in flight.
            let drained = snapshot.drain(&mut gz);
            let closed = gz.close().map_err(|e| crate::py::os_error(&e));
            match (drained, closed) {
                (_, Err(e)) | (Err(e), Ok(())) => return Err(e),
                (Ok(()), Ok(())) => {}
            }
        }
        for e in encryptors.iter_mut() {
            if let Some(mut stdin) = e.stdin.take() {
                stdin.flush().map_err(|e| crate::py::os_error(&e))?;
            }
        }
        let mut ok = true;
        for e in encryptors.iter_mut() {
            let status = e.child.wait().map_err(|e| os_error(&e, None))?;
            if !status.success() {
                ok = false;
                break;
            }
        }
        require(ok, "ENCRYPTION_FAILED", "")
    })();
    // Popen.__exit__ for each encryptor, last first: close its input (a failed flush replaces
    // the error in flight), then wait.
    let mut sealed = sealed;
    for e in encryptors.iter_mut().rev() {
        if let Some(mut stdin) = e.stdin.take()
            && let Err(err) = stdin.flush()
        {
            sealed = Err(crate::py::os_error(&err));
        }
        let _ = e.child.wait();
    }
    sealed?;
    let mut receipts: Vec<Value> = Vec::new();
    for ((path, recipient), out) in destinations.iter().zip(outputs.iter_mut()) {
        out.file.sync_all().map_err(|e| os_error(&e, None))?;
        let size = out.file.metadata().map_err(|e| os_error(&e, None))?.len();
        out.file
            .seek(SeekFrom::Start(0))
            .map_err(|e| os_error(&e, None))?;
        let mut head = Vec::new();
        (&mut out.file)
            .take(22)
            .read_to_end(&mut head)
            .map_err(|e| os_error(&e, None))?;
        require(head == b"age-encryption.org/v1\n", "ENCRYPTION_FAILED", "")?;
        out.file
            .seek(SeekFrom::Start(0))
            .map_err(|e| os_error(&e, None))?;
        let checksum = file_digest(&mut out.file)?;
        receipts.push(json!({
            "output": text(path), "bytes": size, "sha256": checksum, "recipient": recipient,
        }));
    }
    // Publish the retained file last. Never replace an existing archive.
    for (receipt, out) in receipts.iter().zip(&outputs).rev() {
        let target = string(&receipt["output"])?;
        fs::hard_link(&out.name, target).map_err(|e| os_error(&e, None))?;
    }
    if receipts.len() == 2 {
        let rehearsal = json!({"bytes": receipts[1]["bytes"], "sha256": receipts[1]["sha256"]});
        receipts[0]["rehearsal"] = rehearsal;
    }
    Ok(receipts.swap_remove(0))
}

/// `hashlib.file_digest(f, "sha256").hexdigest()` from the current position.
fn file_digest(f: &mut fs::File) -> Result<String, Error> {
    use sha2::{Digest, Sha256};
    let mut h = Sha256::new();
    let mut buf = vec![0u8; 1 << 18];
    loop {
        let n = match f.read(&mut buf) {
            Ok(n) => n,
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(os_error(&e, None)),
        };
        if n == 0 {
            break;
        }
        h.update(&buf[..n]);
    }
    Ok(h.finalize().iter().map(|b| format!("{b:02x}")).collect())
}

/// `sqlite3.connect(src).backup(sqlite3.connect(dst))` and the reads Python makes on the copy.
fn copy_database(src: &Path, dst: &Path) -> Result<rusqlite::Connection, Error> {
    let sql = |e: rusqlite::Error| py::sql_error(e);
    // `sqlite3.connect` creates the copy under the controller's umask 077.
    write_bytes(dst, b"")?;
    let from = rusqlite::Connection::open(src).map_err(sql)?;
    let _ = from.busy_timeout(Duration::from_secs(5));
    let mut to = rusqlite::Connection::open(dst).map_err(sql)?;
    let _ = to.busy_timeout(Duration::from_secs(5));
    {
        let backup = rusqlite::backup::Backup::new(&from, &mut to).map_err(sql)?;
        // Python's `Connection.backup(pages=-1)`: every page in one step, waiting 250 ms while
        // the source is busy or locked.
        loop {
            match backup.step(-1).map_err(sql)? {
                rusqlite::backup::StepResult::Done => break,
                rusqlite::backup::StepResult::More => {}
                _ => std::thread::sleep(Duration::from_millis(250)),
            }
        }
    }
    Ok(to)
}

/// `backup(c, a, retire, staged)`: a consistent encrypted snapshot.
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
    let home = python_home(c);
    let mut policy = Value::Null;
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
        policy = super::ops_retirement::plan(c, a)?;
    }
    // Names Rust cannot carry as text go to Python before any effect (see the module header).
    if !BACKUP_DIRS.iter().all(|n| utf8_names(&home.join(n))) {
        return Err(Error::new(
            FALLBACK,
            "a file name under an export root is not UTF-8",
        ));
    }
    if retire {
        let lock = c
            .writer_lock()
            .ok_or_else(|| Error::raised("AttributeError"))?;
        super::ops_writer::exclusive(lock)?;
    }
    let mut destinations = Vec::new();
    if staged {
        super::backup_storage::check_plan(&c.home, py::item(a, "scratch")?)?;
    } else {
        destinations = backup_destinations(c, a, retire)?;
    }
    let auth = private(&c.home.join("writer.json"))?;
    let auth = match py::json::loads_str(&auth) {
        Ok(v) => v,
        Err(py::json::Loads::Invalid(name)) => return Err(Error::raised(name)),
        Err(py::json::Loads::Unrepresentable) => {
            return Err(Error::new(
                FALLBACK,
                "writer record outside Rust's exact range",
            ));
        }
    };
    let mut staging = TempDir::new(&c.home)?;
    let p = staging.path().to_path_buf();
    let mut material = match a.get("material") {
        Some(plan) => Some(Material::new(&p, plan)?),
        None => None,
    };
    let sql = |e: rusqlite::Error| py::sql_error(e);
    let src_path = c.home.join("state.db");
    let mut size = 0u64;
    if let Some(m) = material.as_mut() {
        let src = rusqlite::Connection::open(&src_path).map_err(sql)?;
        let pages: i64 = src
            .query_row("pragma page_count", [], |r| r.get(0))
            .map_err(sql)?;
        let page_size: i64 = src
            .query_row("pragma page_size", [], |r| r.get(0))
            .map_err(sql)?;
        size = (pages * page_size) as u64;
        m.charge(&p.join("state.db"), size)?;
    }
    let dst = copy_database(&src_path, &p.join("state.db"))?;
    if material.is_some() {
        let copied = fs::metadata(p.join("state.db"))
            .map_err(|e| os_error(&e, None))?
            .len();
        require(copied == size, "MATERIAL_CHANGED", "")?;
    }
    let reader: i64 = dst
        .query_row("pragma user_version", [], |r| r.get(0))
        .map_err(sql)?;
    let fenced = reader >= 2;
    let workspaces = c.all("workspace")?;
    let mut generations = None;
    if !retire {
        // The shared writer fence still excludes restore and retirement. Keep scheduler
        // ticks and health probes live during secret scanning, draft copy and archiving.
        generations = Some(super::backup_snapshot::inventory(&c.home, BACKUP_DIRS)?);
        c.unlock()?;
    }
    // From here on Python's retry would find a committed request (or, when retiring, an
    // export under way): every failure is final.
    let result = (|| -> Result<(Value, Map<String, Value>), Error> {
        let check: String = dst
            .query_row("pragma integrity_check", [], |r| r.get(0))
            .map_err(sql)?;
        require(check == "ok", "DB_INTEGRITY", "")?;
        let mut boundary = Value::Null;
        if !retire {
            // The live log can advance after unlock. Use the frozen copy.
            let count: i64 = dst
                .query_row("select count(*) from events", [], |r| r.get(0))
                .map_err(sql)?;
            let head: Option<String> = dst
                .query_row(
                    "select hash from events order by seq desc limit 1",
                    [],
                    |r| r.get(0),
                )
                .map(Some)
                .or_else(|e| match e {
                    rusqlite::Error::QueryReturnedNoRows => Ok(None),
                    e => Err(sql(e)),
                })?;
            require(count != 0 && head.is_some(), "audit_corrupt", "")?;
            boundary = json!({"count": count, "head": head});
        }
        drop(dst);
        if staged {
            // Even opening a second filesystem can block. Keep every access after unlock.
            let destinations = backup_destinations(c, a, retire)?;
            let scratch = py::item(a, "scratch")?;
            super::backup_storage::stage(&c.home, scratch, |snapshot| {
                snapshot.reserve()?;
                let block = super::backup_storage::fstatvfs(snapshot.stream.as_raw_fd())?.0;
                export(
                    c,
                    a,
                    &home,
                    &auth,
                    &policy,
                    retire,
                    &mut staging,
                    &workspaces,
                    &mut material,
                    reader,
                    fenced,
                    generations.as_ref(),
                    boundary,
                    snapshot,
                    Some(block),
                    &destinations,
                )
            })
        } else {
            let mut snapshot = super::backup_snapshot::FrozenTar::new(&c.home);
            export(
                c,
                a,
                &home,
                &auth,
                &policy,
                retire,
                &mut staging,
                &workspaces,
                &mut material,
                reader,
                fenced,
                generations.as_ref(),
                boundary,
                &mut snapshot,
                None,
                &destinations,
            )
        }
    })();
    drop(staging);
    // A backup has committed its request; an offboard has published nothing before sealing
    // (`export` settles its own errors from there), so Python may still serve it from scratch.
    let (receipt, exported) = result.map_err(|e| if retire { e } else { settled(e) })?;
    let after = (|| -> Result<Value, Error> {
        c.lock()?;
        let rec = c.put("backup", &uid(), &object(receipt), None)?;
        if !retire {
            return Ok(rec);
        }
        retire_writer(c, &home, &rec, &auth, &policy, &Value::Object(exported))
    })();
    after.map_err(settled)
}

/// The rest of an offboard once its export is published: retire the registry, then hand the
/// writer fence to the retirement record and remove the credentials.
fn retire_writer(
    c: &mut Store,
    home: &Path,
    rec: &Value,
    auth: &Value,
    policy: &Value,
    exported: &Value,
) -> Result<Value, Error> {
    let sha = string(py::item(rec, "sha256")?)?.to_string();
    invalidate(c)?;
    let pid = string(py::item(policy, "id")?)?.to_string();
    c.put(
        "retirement",
        &pid,
        &object(py::merge(policy, json!({"archive": sha}))),
        None,
    )?;
    crate::call(c, "audit.verify", &json!({}))?;
    let grants = c.all("grant")?;
    let auth_path = pathlib(string(py::item(auth, "path")?)?);
    let owner = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(&auth_path)
        .map_err(|e| os_error(&e, Some(&auth_path)))?;
    let prior = hash(py::item(auth, "token")?)?;
    let same = {
        let lock = c
            .writer_lock()
            .ok_or_else(|| Error::raised("AttributeError"))?;
        let (a, b) = (
            lock.metadata().map_err(|e| os_error(&e, None))?,
            owner.metadata().map_err(|e| os_error(&e, None))?,
        );
        a.dev() == b.dev() && a.ino() == b.ino()
    };
    require(
        same && super::ops_writer::current(&owner, &auth_path)? == prior.as_bytes(),
        "WRITER_FENCED",
        "",
    )?;
    let store: &Store = c;
    let mut commit = || store.unlock();
    super::ops_writer::transfer(
        &owner,
        &auth_path,
        prior.as_bytes(),
        &format!("retired:{prior}"),
        &sha,
        Some(&mut commit),
        || {
            let directory = home.join("keys");
            require(
                realpath_with(&text(&directory), false)? == directory,
                "UNSAFE_CREDENTIAL",
                "",
            )?;
            for g in &grants {
                let file = string(py::item(g, "file")?)?;
                require(FILE32.fullmatch(file).is_some(), "UNSAFE_CREDENTIAL", "")?;
                match fs::remove_file(directory.join(file)) {
                    Ok(()) => {}
                    Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
                    Err(e) => return Err(os_error(&e, None)),
                }
            }
            super::ops_retirement::seal(store, rec, auth, policy, exported)
        },
    )
}

/// The export itself, inside the staging directory and the frozen stream: drafts, manifest,
/// tar, the snapshot check and encryption. Returns the receipt, or `[receipt, exported]` when
/// retiring.
#[allow(clippy::too_many_arguments)]
fn export(
    c: &Store,
    a: &Value,
    home: &Path,
    auth: &Value,
    policy: &Value,
    retire: bool,
    staging: &mut TempDir,
    workspaces: &[Value],
    material: &mut Option<Material>,
    reader: i64,
    fenced: bool,
    generations: Option<&std::collections::BTreeMap<PathBuf, super::backup_snapshot::Generation>>,
    boundary: Value,
    snapshot: &mut dyn Frozen,
    block: Option<u64>,
    destinations: &[(PathBuf, String)],
) -> Result<(Value, Map<String, Value>), Error> {
    let p = staging.path().to_path_buf();
    let mut copies: Vec<(String, String)> = Vec::new();
    let hashes = capture_workspaces(
        c,
        home,
        &p,
        workspaces,
        if retire { None } else { Some(&mut copies) },
        material,
    )?;
    let schema = if fenced {
        reader + 1
    } else if !copies.is_empty() {
        2
    } else {
        1
    };
    let mut manifest = json!({
        "schema": schema, "instance": c.instance, "workspaces": hashes,
        "home": text(home), "authority": py::item(auth, "path")?,
        "retirement": policy, "fence": hash(py::item(auth, "token")?)?,
    });
    if !copies.is_empty() || fenced {
        let mut m = Map::new();
        for (dest, source) in &copies {
            m.insert(dest.clone(), json!(source));
        }
        manifest["copies"] = Value::Object(m);
    }
    let manifest = canonical(&manifest).map_err(|_| Error::raised("ValueError"))?;
    if let Some(m) = material.as_mut() {
        m.charge(&p.join("restore.json"), manifest.len() as u64)?;
    }
    write_bytes(&p.join("restore.json"), manifest.as_bytes())?;
    if let Some(m) = material.as_ref() {
        m.check(0)?;
    }
    let mut exported = Map::new();
    let mut sink = |data: &[u8]| -> Result<(), Error> { snapshot.write(data).map(|_| ()) };
    let mut tf = TarWriter::new(&mut sink);
    let members = (|| -> Result<Vec<super::backup_storage::Member>, Error> {
        for n in ["restore.json", "state.db"] {
            tf.add(&p.join(n), n.as_bytes(), true)?;
        }
        for n in BACKUP_DIRS {
            let origin = if *n == "workspaces" { &p } else { home };
            let base = origin.join(n);
            if !exists(&base) {
                continue;
            }
            // `[base, *base.rglob("*")]`: the whole listing first, then the files.
            let mut found: Vec<(PathBuf, Vec<u8>)> = vec![(base.clone(), n.as_bytes().to_vec())];
            super::ops_retirement::rglob(&base, &mut |path, rel| {
                let mut name = n.as_bytes().to_vec();
                for part in rel {
                    name.push(b'/');
                    name.extend_from_slice(part);
                }
                found.push((path.to_path_buf(), name));
                Ok(())
            })?;
            for (f, rel) in found {
                let regular = fs::metadata(&f).is_ok_and(|m| m.is_file())
                    && !fs::symlink_metadata(&f).is_ok_and(|m| m.file_type().is_symlink());
                if !regular {
                    continue;
                }
                let name = String::from_utf8_lossy(&rel).into_owned();
                require(
                    PRIVATE_EXPORT.search(&name).is_none(),
                    "PRIVATE_FILES_REQUIRE_SEPARATE_CUSTODY",
                    "",
                )?;
                if retire {
                    exported.insert(name.clone(), json!(super::ops_retirement::sha(&f)?));
                }
                tf.add(&f, &rel, false)?;
            }
        }
        tf.close()?;
        Ok(tf
            .members
            .iter()
            .map(|m| super::backup_storage::Member {
                name: String::from_utf8_lossy(&m.name).into_owned(),
                size: m.size,
                isfile: m.isfile(),
            })
            .collect())
    })();
    drop(tf);
    let members = members?;
    let mut expanded = None;
    if let Some(expansion) = a.get("expansion") {
        // Only a staged export, whose scratch stream gave `block`, accepts an expansion plan.
        let block = block.ok_or_else(|| Error::raised("AttributeError"))?;
        expanded = Some(super::backup_storage::expansion(
            &members,
            &copies,
            block,
            py::item(expansion, "limit")?,
        )?);
    }
    // The database and the files must describe a single point in time. Never publish
    // an export spanning a change. Writes after this check belong to the next export.
    if let Some(before) = generations {
        require(
            *before == super::backup_snapshot::inventory(&c.home, BACKUP_DIRS)?,
            "SNAPSHOT_CHANGED",
            "",
        )?;
    }
    if let Some(m) = material.as_ref() {
        m.check(0)?;
    }
    staging.close()?;
    // Publishing the archive cannot be repeated by Python.
    let mut receipt = seal_snapshot(snapshot, destinations).map_err(settled)?;
    if !retire {
        receipt["snapshot_audit"] = boundary;
    }
    if let Some(m) = material.as_ref() {
        receipt["material"] = json!({
            "plan": hash(py::item(a, "material")?)?,
            "bytes": u64::try_from(m.used).map_err(|_| Error::raised("OverflowError"))?,
        });
    }
    if let Some(bytes) = expanded {
        receipt["expansion"] = json!({
            "plan": hash(py::item(a, "expansion")?)?,
            "bytes": u64::try_from(bytes).map_err(|_| Error::raised("OverflowError"))?,
        });
    }
    if let Some(scratch) = a.get("scratch") {
        receipt["scratch"] = json!({"plan": hash(scratch)?, "bytes": snapshot.tell()});
    }
    Ok((receipt, exported))
}

/// `ops.elsewhere(reply)`: a restore reply that belongs to another writer keeps what it produced,
/// never as a success.
fn elsewhere(mut reply: Value) -> Value {
    reply["ok"] = json!(false);
    reply["reason"] = json!("RESTORED_ELSEWHERE");
    reply["next"] = json!("Inspect this home's restore records.");
    reply["message"] =
        json!("This request restored an earlier writer. Its result names that archive and fence.");
    reply
}

/// `ops.readback(c, reply)`: a stored restore success counts only while this home holds the writer
/// fence it produced. Readers up to 1.40.49 copy an archived success verbatim, so the live writer
/// decides at replay. The reply never covers a retirement custody receipt.
pub fn readback(c: &Store, reply: Value) -> Result<Value, Error> {
    if reply.get("ok") != Some(&Value::Bool(true)) {
        return Ok(reply);
    }
    let writer = match py::json::loads_str(&private(&c.home.join("writer.json"))?) {
        Ok(v) => v,
        Err(py::json::Loads::Invalid(name)) => return Err(Error::raised(name)),
        Err(py::json::Loads::Unrepresentable) => return Err(Error::raised("ValueError")),
    };
    let live = hash(py::item(&writer, "token")?)?;
    let result = reply.get("result");
    if result.is_some_and(Value::is_object)
        && result.and_then(|r| r.get("fence")) == Some(&json!(live))
    {
        return Ok(reply);
    }
    Ok(elsewhere(reply))
}

/// `restore(c, a, checked)`: fresh host only.
fn restore(c: &mut Store, a: &Value, checked: bool) -> Result<Value, Error> {
    let expected = py::get(a, "snapshot_audit", &Value::Null)?.clone();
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
    // Only the owner reaches this handler, so the controller keyed its request row like this.
    let ledger = format!("{}/{}/{}", c.role, c.actor, c.request);
    let identity = pathlib(&text(&pypath(py::item(a, "identity")?)?));
    private(&identity)?;
    let home = python_home(c);
    let mut tmp = TempDir::new(&c.home)?;
    let p = tmp.path().to_path_buf();
    let result = restore_from(c, a, checked, &ledger, &expected, &identity, &home, &p);
    let cleanup = tmp.close();
    let value = result?;
    cleanup?;
    Ok(value)
}

/// The body of `restore` inside its temporary directory.
#[allow(clippy::too_many_arguments)]
fn restore_from(
    c: &mut Store,
    a: &Value,
    checked: bool,
    ledger: &str,
    expected: &Value,
    identity: &Path,
    home: &Path,
    p: &Path,
) -> Result<Value, Error> {
    use std::io::{Seek, SeekFrom};
    use std::os::unix::fs::OpenOptionsExt;
    // Hash and decrypt through the same descriptor without retaining the archive in RAM.
    let file = pathlib(&text(&pypath(py::item(a, "file")?)?));
    let mut data = fs::File::open(&file).map_err(|e| os_error(&e, Some(&file)))?;
    let out = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(p.join("backup.tgz"))
        .map_err(|e| os_error(&e, None))?;
    let changed = {
        let m = data.metadata().map_err(|e| os_error(&e, None))?;
        (m.ctime(), m.ctime_nsec())
    };
    let sha = file_digest(&mut data)?;
    require(
        py::eq(&json!(sha), py::item(a, "sha256")?),
        "BACKUP_MISMATCH",
        "",
    )?;
    data.seek(SeekFrom::Start(0))
        .map_err(|e| os_error(&e, None))?;
    let status = Command::new("age")
        .arg("-d")
        .arg("-i")
        .arg(identity)
        .stdin(Stdio::from(
            data.try_clone().map_err(|e| os_error(&e, None))?,
        ))
        .stdout(Stdio::from(out))
        .stderr(Stdio::null())
        .status()
        .map_err(|e| os_error(&e, Some(Path::new("age"))))?;
    if !status.success() {
        return Err(Error::new(
            "BACKUP_DECRYPTION_FAILED",
            "Verify the archive and recovery identity.",
        ));
    }
    let now_changed = {
        let m = data.metadata().map_err(|e| os_error(&e, None))?;
        (m.ctime(), m.ctime_nsec())
    };
    require(now_changed == changed, "BACKUP_MISMATCH", "")?;
    drop(data);
    super::backup_reader::contents(&p.join("backup.tgz"), |tf| {
        use std::os::unix::ffi::OsStrExt;
        while let Some(ent) = tf.next()? {
            let parts = crate::pylib::tarfile::parts(&ent.name);
            let Some(first) = parts.first() else {
                return Err(Error::raised("IndexError"));
            };
            let allowed = BACKUP_DIRS.iter().any(|d| d.as_bytes() == *first)
                || *first == b"state.db"
                || *first == b"restore.json";
            require(
                allowed && !parts.contains(&&b".."[..]) && ent.isfile() && !ent.issparse(),
                "INVALID_BACKUP",
                "",
            )?;
            let joined: Vec<u8> = parts.join(&b'/');
            let target = p.join(std::ffi::OsStr::from_bytes(&joined));
            mkdirs(&super::backup_storage::parent_of(&target))?;
            let mut out = fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o666)
                .open(&target)
                .map_err(|e| os_error(&e, Some(&target)))?;
            tf.extract(&ent, &mut out)?;
            drop(out);
            chmod(&target, if ent.mode & 0o100 != 0 { 0o700 } else { 0o600 })?;
        }
        Ok(())
    })?;
    let raw = fs::read(p.join("restore.json")).map_err(|e| os_error(&e, None))?;
    let meta = match py::json::loads(&raw) {
        Ok(v) => v,
        Err(py::json::Loads::Invalid(name)) => return Err(Error::raised(name)),
        Err(py::json::Loads::Unrepresentable) => {
            return Err(Error::new(
                FALLBACK,
                "restore manifest outside Rust's exact range",
            ));
        }
    };
    super::backup_snapshot::expand(p, &meta)?;
    let auth = pathlib(string(py::item(&meta, "authority")?)?);
    require(exists(&auth), "WRITER_AUTHORITY_OFFLINE", "")?;
    let auth_name = path_parts(&auth).last().cloned().unwrap_or_default();
    let parent_name = path_parts(&super::backup_storage::parent_of(&auth))
        .last()
        .cloned()
        .unwrap_or_default();
    let safe_auth = realpath_with(&text(&auth), false)? == auth
        && parent_name == ".mw-fences"
        && fs::metadata(&auth).map_err(|e| os_error(&e, None))?.nlink() == 1
        && relative_to(&auth, home).is_none()
        && FILE32.fullmatch(&auth_name).is_some();
    require(safe_auth, "UNSAFE_AUTHORITY", "")?;
    let owner = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(&auth)
        .map_err(|e| os_error(&e, Some(&auth)))?;
    super::ops_writer::exclusive(&owner)?;
    let archive = string(py::item(a, "sha256")?)?.to_string();
    let actual = super::ops_writer::verify_transfer(&owner, &auth, &meta, &archive)?;
    let version = import_database(c, p, &meta, ledger)?;
    // `c.instance = meta["instance"]`; Store keeps the instance as text.
    let instance = py::item(&meta, "instance")?;
    let Some(instance) = instance.as_str() else {
        return Err(Error::new(FALLBACK, "archive instance that is not text"));
    };
    c.instance = instance.to_string();
    let system = c.need("system", "instance")?;
    require(
        py::eq(py::item(&system, "uuid")?, &json!(instance)),
        "INSTANCE_MISMATCH",
        "",
    )?;
    // Capture the verified prefix before relocation and access reset append events.
    let boundary = crate::call(c, "audit.verify", &json!({}))?;
    if !expected.is_null() {
        require(py::eq(&boundary, expected), "SNAPSHOT_AUDIT_MISMATCH", "")?;
    }
    let projects = c.all("project")?;
    let mut preserved = false;
    for row in &projects {
        if py::truthy(py::get(row, "preserved_assets", &Value::Null)?) {
            preserved = true;
            break;
        }
    }
    require(version >= 2 || !preserved, "INCOMPATIBLE", "")?;
    if version < 3 {
        let mut ok = c.get("execution", "local")?.is_none();
        if ok {
            for project in &projects {
                if py::within(py::item(project, "policy")?, &json!("execution"))? {
                    ok = false;
                    break;
                }
            }
        }
        if ok {
            for t in c.all("ticket")? {
                if py::within(&t, &json!("execution"))? {
                    ok = false;
                    break;
                }
            }
        }
        require(ok, "INCOMPATIBLE", "")?;
    }
    // `lanes.check_restore(c, version, projects)`: below reader 5 an archive holds no delivery lanes.
    // Reader 5 archives were handed to Python in `import_database`.
    let mut lanes = !c.all("lane")?.is_empty()
        || !c.all("lane_link")?.is_empty()
        || !c.all("lane_landing")?.is_empty();
    for project in &projects {
        lanes = lanes
            || py::within(project, &json!("lane_review"))?
            || py::within(project, &json!("delivery_lane"))?;
    }
    lanes = lanes
        || c.db()
            .prepare("select 1 from events where kind='lane' limit 1")
            .and_then(|mut s| s.exists([]))
            .map_err(py::sql_error)?;
    for t in c.all("ticket")? {
        lanes = lanes
            || py::within(&t, &json!("lane_grant"))?
            || py::within(&t, &json!("lane_source"))?;
    }
    require(!lanes, "INCOMPATIBLE", "")?;
    super::index_rows::check_restore(c, p, version)?;
    let old_home = string(py::item(&meta, "home")?)?.to_string();
    let from = format!("{old_home}/");
    let to = format!("{}/", text(home));
    let rows: Vec<(Value, Value, String)> = {
        let mut stmt = c
            .db()
            .prepare("select * from records")
            .map_err(py::sql_error)?;
        let mut rows = stmt.query([]).map_err(py::sql_error)?;
        let mut out = Vec::new();
        while let Some(r) = rows.next().map_err(py::sql_error)? {
            let kind = column(r.get_ref(0).map_err(py::sql_error)?)?;
            let id = column(r.get_ref(1).map_err(py::sql_error)?)?;
            let data = match column(r.get_ref(2).map_err(py::sql_error)?)? {
                Value::String(s) => s,
                _ => return Err(Error::raised("TypeError")),
            };
            out.push((kind, id, data));
        }
        out
    };
    for (kind, id, data) in rows {
        if data.contains(&from) {
            let value = match py::json::loads_str(&data.replace(&from, &to)) {
                Ok(v) => v,
                Err(py::json::Loads::Invalid(name)) => return Err(Error::raised(name)),
                Err(py::json::Loads::Unrepresentable) => {
                    return Err(Error::new(FALLBACK, "record outside Rust's exact range"));
                }
            };
            let Value::Object(value) = value else {
                return Err(Error::raised("TypeError"));
            };
            let (Value::String(kind), Value::String(id)) = (&kind, &id) else {
                return Err(Error::new(FALLBACK, "record key that is not text"));
            };
            c.put(kind, id, &value, None)?;
        }
    }
    let conflicts = super::backup_snapshot::relocate_projects(c, p, &old_home, &projects)?;
    // The staged directories replace this home's: nothing after this may go to Python.
    let finished = (|| -> Result<Value, Error> {
        for name in BACKUP_DIRS {
            let staged = p.join(name);
            if exists(&staged) {
                let dest = c.home.join(name);
                if exists(&dest) {
                    let aside = c.home.join(format!("pre-restore-{name}-{}", uid()));
                    fs::rename(&dest, &aside).map_err(|e| os_error(&e, None))?;
                }
                fs::rename(&staged, &dest).map_err(|e| os_error(&e, None))?;
            }
        }
        relocate_workspaces(c, home, &meta)?;
        invalidate(c)?;
        // A container name on the previous machine is not a grant to
        // inspect or manipulate a same-named resource on the new host.
        let mut detached = Vec::new();
        for env in c.all("environment")? {
            if !py::eq(py::get(&env, "state", &Value::Null)?, &json!("stopped")) {
                let id = string(py::item(&env, "id")?)?.to_string();
                detached.push(json!(id));
                c.put("detached_environment", &id, &object(env.clone()), None)?;
                c.delete("environment", &id)?;
            }
        }
        let writer = c.home.join("writer.json");
        let mut new = match py::json::loads_str(&private(&writer)?) {
            Ok(v) => v,
            Err(py::json::Loads::Invalid(name)) => return Err(Error::raised(name)),
            Err(py::json::Loads::Unrepresentable) => return Err(Error::raised("ValueError")),
        };
        // Keep a single authority file over repeated recoveries. All older
        // writer records will fail the comparison when their lock is granted.
        if !new.is_object() {
            return Err(Error::raised("TypeError"));
        }
        new["path"] = json!(text(&auth));
        let encoded = canonical(&new).map_err(|_| Error::raised("ValueError"))?;
        write(&writer, encoded.as_bytes(), false)?;
        let mut uncertain = Vec::new();
        for e in c.all("effect")? {
            if py::eq(py::get(&e, "state", &Value::Null)?, &json!("uncertain")) {
                uncertain.push(py::item(&e, "id")?.clone());
            }
        }
        let token = hash(py::item(&new, "token")?)?;
        // The authority holds exactly this value once this request has transferred it.
        let mut body = json!({
            "source": archive, "snapshot_audit": boundary, "instance": c.instance,
            "fence": token, "detached": detached,
        });
        if !conflicts.is_empty() {
            body["reference_conflicts"] = json!(conflicts);
        }
        body["uncertain"] = json!(uncertain);
        body["publications"] = json!(pending_publications(c)?);
        body["next"] = json!(
            "reconnect repositories, investigate pending effects, re-enroll and recommission"
        );
        let record = c.put("restore", &uid(), &object(body), None)?;
        // Keep this request's reply in the restored ledger, keyed and fingerprinted as a retry
        // will find it: the restored instance replaces the fresh one. Only a context that holds
        // the new fence can read it, so a stop before the transfer below gets no credit.
        let target = if checked {
            "restore.checked"
        } else {
            "restore"
        };
        let reply = json!({
            "schema": 1, "request": c.request, "target": target, "ok": true, "reason": "ok",
            "next": null, "evidence": record.get("evidence").cloned().unwrap_or(json!([])),
            "revision": record.get("rev").cloned().unwrap_or(json!(0)), "instance": c.instance,
            "result": record.clone(),
        });
        let fingerprint = hash(&json!([target, a, c.instance, c.role]))?;
        let text = canonical(&reply).map_err(|_| Error::raised("ValueError"))?;
        c.db()
            .execute(
                "insert into requests values(?,?,?)",
                rusqlite::params![ledger, fingerprint, text],
            )
            .map_err(py::sql_error)?;
        c.checkpoint()?;
        super::ops_writer::transfer(&owner, &auth, &actual, &token, &archive, None, || {
            if py::truthy(py::get(&meta, "retirement", &Value::Null)?) {
                super::ops_retirement::custody(&auth, &meta, &json!(archive), &new)?;
            }
            Ok(record)
        })
    })();
    finished.map_err(settled)
}

/// Replace this home's records, events and requests with the archive's, in one transaction.
fn import_database(c: &mut Store, p: &Path, meta: &Value, ledger: &str) -> Result<i64, Error> {
    let sql = |e: rusqlite::Error| py::sql_error(e);
    let src = rusqlite::Connection::open(p.join("state.db")).map_err(sql)?;
    let check: String = src
        .query_row("pragma integrity_check", [], |r| r.get(0))
        .map_err(sql)?;
    require(check == "ok", "DB_INTEGRITY", "")?;
    let version: i64 = src
        .query_row("pragma user_version", [], |r| r.get(0))
        .map_err(sql)?;
    // `type(meta["schema"]) is int`: a float, bool or text schema is no archive format.
    let integer = matches!(py::item(meta, "schema")?, Value::Number(n) if n.is_i64() || n.is_u64());
    let compatible = integer && (1..=5).contains(&version) && {
        let schema = py::item(meta, "schema")?;
        if version == 1 {
            py::eq(schema, &json!(1)) || py::eq(schema, &json!(2))
        } else {
            py::eq(schema, &json!(version + 1))
        }
    };
    require(compatible, "INCOMPATIBLE", "")?;
    // A reader 5 archive carries delivery lanes, whose obligations `lanes.check_restore` verifies:
    // still Python's. This transaction rolls back and nothing outside the database has changed.
    if version == 5 {
        return Err(Error::new(FALLBACK, "archive with delivery lanes"));
    }
    if (2..=4).contains(&version) {
        c.db()
            .execute_batch(&format!("pragma user_version={version}"))
            .map_err(sql)?;
    }
    // The archive's ledger replaces this one, and this request's row must survive it
    // for readback. Never overwrite an archived request under the same key.
    let archived = src
        .prepare("select 1 from requests where id=?")
        .and_then(|mut s| s.exists([ledger]))
        .map_err(sql)?;
    require(
        !archived,
        "REQUEST_ID_IN_ARCHIVE",
        "The archive already holds this request ID. Use a new one.",
    )?;
    for (tbl, n) in [("records", 3), ("events", 8), ("requests", 3)] {
        c.db()
            .execute_batch(&format!("delete from {tbl}"))
            .map_err(sql)?;
        let marks = vec!["?"; n].join(",");
        let mut insert = c
            .db()
            .prepare(&format!("insert into {tbl} values ({marks})"))
            .map_err(sql)?;
        let mut select = src.prepare(&format!("select * from {tbl}")).map_err(sql)?;
        let width = select.column_count();
        let mut rows = select.query([]).map_err(sql)?;
        while let Some(r) = rows.next().map_err(sql)? {
            let mut values: Vec<rusqlite::types::Value> = Vec::with_capacity(width);
            for i in 0..width {
                let v = match r.get_ref(i).map_err(sql)? {
                    rusqlite::types::ValueRef::Text(t) => match std::str::from_utf8(t) {
                        Ok(t) => rusqlite::types::Value::Text(t.to_string()),
                        // Python's sqlite3 cannot read this row back as text.
                        Err(_) => {
                            return Err(Error::new(FALLBACK, "stored text that is not UTF-8"));
                        }
                    },
                    rusqlite::types::ValueRef::Null => rusqlite::types::Value::Null,
                    rusqlite::types::ValueRef::Integer(i) => rusqlite::types::Value::Integer(i),
                    rusqlite::types::ValueRef::Real(f) => rusqlite::types::Value::Real(f),
                    rusqlite::types::ValueRef::Blob(b) => rusqlite::types::Value::Blob(b.to_vec()),
                };
                values.push(v);
            }
            if values.len() != n {
                return Err(Error::raised("ProgrammingError"));
            }
            insert
                .execute(rusqlite::params_from_iter(values))
                .map_err(sql)?;
        }
    }
    // An archived restore reply describes the writer that request produced, not this
    // one. Keep it readable, naming that archive and fence, but never as a success here.
    let rows: Vec<(String, String)> = {
        let mut stmt = c
            .db()
            .prepare("select id,response from requests where response like ? order by rowid")
            .map_err(sql)?;
        stmt.query_map(["%\"target\":\"restore%"], |r| Ok((r.get(0)?, r.get(1)?)))
            .map_err(sql)?
            .collect::<Result<_, _>>()
            .map_err(sql)?
    };
    for (key, text) in rows {
        let reply = match py::json::loads_str(&text) {
            Ok(v) => v,
            Err(py::json::Loads::Invalid(name)) => return Err(Error::raised(name)),
            Err(py::json::Loads::Unrepresentable) => {
                return Err(Error::new(
                    FALLBACK,
                    "stored reply outside Rust's exact range",
                ));
            }
        };
        let restored = matches!(
            reply.get("target").and_then(Value::as_str),
            Some("restore" | "restore.checked")
        ) && reply.get("ok") == Some(&Value::Bool(true));
        if reply.is_object() && restored {
            let text = canonical(&elsewhere(reply)).map_err(|_| Error::raised("ValueError"))?;
            c.db()
                .execute(
                    "update requests set response=? where id=?",
                    rusqlite::params![text, key],
                )
                .map_err(sql)?;
        }
    }
    Ok(version)
}

/// `ops.pending_publications(c)`: unresolved git and GitHub effects, kept in the original effect
/// namespace beside publication-specific receipts.
pub fn pending_publications(c: &Store) -> Result<Vec<Value>, Error> {
    let mut out = Vec::new();
    for (kind, state) in [("git_effect", "pending"), ("github_effect", "uncertain")] {
        for r in c.all(kind)? {
            if r.get("state").and_then(Value::as_str) == Some(state) {
                let id = r
                    .get("id")
                    .cloned()
                    .ok_or_else(|| Error::raised("KeyError"))?;
                out.push(json!({"kind": kind, "id": id}));
            }
        }
    }
    Ok(out)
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
    // Longer than release.py can take for its repeated full checks.
    let Some((rc, stdout)) = run(&cmd, 360.0, false)? else {
        return Err(
            Error::new("UPDATE_HELD", "installer_cut_off: no answer in 360 seconds")
                .with_next("Run recovery.py recover, then read platform status."),
        );
    };
    if rc == 0 {
        return loads_output(&stdout, op == "platform.status");
    }
    Err(held(&stdout).unwrap_or_else(|| {
        Error::new(
            "UPDATE_HELD",
            "unexpected: the installer ended without a reason",
        )
        .with_next("Read platform status, then run recovery.py install to see its own message.")
    }))
}

/// Why the installer held an update: `json.loads(stdout)["held"]`, and its cause, detail and
/// next step. `None` where Python meets KeyError, TypeError or ValueError, and so the same
/// `unexpected` answer; and for output Rust cannot hold exactly (PORTING.md).
fn held(stdout: &[u8]) -> Option<Error> {
    let answer = py::json::loads(stdout).ok()?;
    let why = answer.as_object()?.get("held")?.as_object()?;
    let (Value::String(cause), Value::String(detail)) = (why.get("cause")?, why.get("detail")?)
    else {
        return None;
    };
    let e = Error::new("UPDATE_HELD", format!("{cause}: {detail}"));
    // The answer says `e.next or` its own default: an empty next is no next.
    Some(match why.get("next")? {
        Value::String(next) if !next.is_empty() => e.with_next(next.as_str()),
        Value::String(_) | Value::Null | Value::Bool(false) => e,
        Value::Number(n) if n.as_f64() == Some(0.0) => e,
        Value::Array(v) if v.is_empty() => e,
        Value::Object(m) if m.is_empty() => e,
        // A next that is not text: Rust's Error holds text only (PORTING.md).
        other => e.with_next(other.to_string()),
    })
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
    // It asks this very factory, which could not answer while this request holds the database.
    c.unlock()?;
    let done = run_provision(&cmd);
    c.lock()?;
    let (code, stdout, stderr) = done?;
    // subprocess.run(..., text=True) reads both as text: what is not UTF-8 stops it.
    let stderr = String::from_utf8(stderr).map_err(|_| Error::raised("UnicodeDecodeError"))?;
    std::str::from_utf8(&stdout).map_err(|_| Error::raised("UnicodeDecodeError"))?;
    if code != 0 {
        let stderr = stderr.replace("\r\n", "\n").replace('\r', "\n");
        let last = py::splitlines(py::strip(&stderr))
            .last()
            .map_or("no answer".to_string(), |line| line.to_string());
        let chars: Vec<char> = last.chars().collect();
        let tail: String = chars[chars.len().saturating_sub(300)..].iter().collect();
        return Err(Error::new("provision_failed", tail));
    }
    loads_output(&stdout, false)
}

/// `subprocess.run(cmd, capture_output=True, timeout=420)`: the exit status, stdout and stderr.
fn run_provision(cmd: &[String]) -> Result<(i32, Vec<u8>, Vec<u8>), Error> {
    let mut child = Command::new(&cmd[0])
        .args(&cmd[1..])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| os_error(&e, Some(Path::new(&cmd[0]))))?;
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
    let stderr = drain.join().unwrap_or_default();
    use std::os::unix::process::ExitStatusExt;
    let code = status
        .code()
        .unwrap_or_else(|| -status.signal().unwrap_or(1));
    Ok((code, stdout, stderr))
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
        "project.migrate" | "migration.callback" => super::ops_lisa::handle(c, op, a),
        "invite" | "worker.revoke" => enroll(c, op, a),
        "worker.reach" => super::reach::configure(c, a),
        _ if op.starts_with("credential.") => credential(c, op, a),
        "schedule.record" | "health" | "health.configure" | "health.refresh" => {
            super::ops_health::monitor(c, op, a)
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

    /// test_mac_service.py's test_what_it_starts_can_ask_the_factory_that_was_asked:
    /// `millwright provision` runs inside a request, and the program it starts asks the same
    /// factory.
    #[test]
    fn what_provision_starts_can_ask_the_factory_that_was_asked() {
        let (_home, mut c) = crate::ops::testkit::store(&json!([]), &json!([]), &json!([]), 4);
        let dir = super::super::work::TempDir::new().unwrap();
        let program = dir.0.canonicalize().unwrap();
        let script = program.join("scripts/provision.py");
        fs::create_dir_all(script.parent().unwrap()).unwrap();
        fs::write(
            &script,
            format!(
                "import json, sqlite3, sys\ndb = sqlite3.connect({:?}, timeout=1, isolation_level=None)\ndb.execute(\"BEGIN IMMEDIATE\")\nif sys.argv[2] == \"bad\": raise SystemExit(\"resolve this first\")\nprint(json.dumps(dict(config=sys.argv[2])))\n",
                c.home.join("state.db").to_str().unwrap()
            ),
        )
        .unwrap();
        c.root = program;
        c.lock().unwrap();
        assert_eq!(
            provision(&mut c, &json!({"config": "good"})).unwrap(),
            json!({"config": "good"})
        );
        assert!(c.in_transaction(), "the request goes on as before");
        let e = provision(&mut c, &json!({"config": "bad"})).unwrap_err();
        assert_eq!(
            (e.code.as_str(), e.message.as_str()),
            ("provision_failed", "resolve this first")
        );
        assert!(c.in_transaction());
    }

    /// Why an update was held, as Python 3.14 answers each installer output (computed with the
    /// 1.40.67 `platform_action`): the message and next step, or `None` for its `unexpected`.
    #[test]
    fn a_held_update_says_why() {
        type Case = (&'static [u8], Option<(&'static str, Option<&'static str>)>);
        let cases: [Case; 12] = [
            (
                br#"{"held":{"cause":"c","detail":"d","next":"n"}}"#,
                Some(("c: d", Some("n"))),
            ),
            (
                br#"{"held":{"cause":"c","detail":"d","next":""}}"#,
                Some(("c: d", None)),
            ),
            (
                br#"{"held":{"cause":"c","detail":"d","next":null}}"#,
                Some(("c: d", None)),
            ),
            (
                br#"{"held":{"cause":"c","detail":"d","next":0}}"#,
                Some(("c: d", None)),
            ),
            (br#"{"held":{"cause":"c","detail":"d"}}"#, None),
            (br#"{"held":{"cause":1,"detail":"d","next":"n"}}"#, None),
            (b"[1]", None),
            (br#""x""#, None),
            (b"not json", None),
            (br#"{"held":"x"}"#, None),
            (b"{}", None),
            (b"\xff", None),
        ];
        for (stdout, want) in cases {
            let got =
                held(stdout).map(|e| (e.message.clone(), e.next.as_deref().map(str::to_string)));
            let want = want.map(|(m, n)| (m.to_string(), n.map(str::to_string)));
            assert_eq!(got, want, "{}", String::from_utf8_lossy(stdout));
        }
    }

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
