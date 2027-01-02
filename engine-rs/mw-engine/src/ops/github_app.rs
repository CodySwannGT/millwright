//! Port of `engine/github_app.py`: bind one GitHub App installation to an enrolled repository.
//! Owner operations only.
//!
//! Never contacts GitHub without a credential from the gateway. The controller's side of the
//! gateway (`scripts/gateway_host.py`, `gateway_remote.py`, `factory_common.py` and
//! `gateway_github.installation_allows`) is ported here (`operator`, `installation_allows`).
//!
//! `api` sends the request `http.client` sends, over `ureq` and rustls with the platform's roots
//! (PORTING.md "HTTPS client"): the same method, target, headers, body and 20 second timeouts. The
//! header order differs (`http.client` sends Host, Accept-Encoding and Content-Length first). A
//! target the HTTP crate would read differently goes to Python before the credential is requested.

use super::Owner;
use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, Store, now, require, safe};
use serde_json::{Map, Value, json};
use std::collections::HashMap;
use std::io::Read;

pub const OWNER: Owner = Owner {
    module: "github_app",
    ops: &[
        "github.inventory",
        "github.setup",
        "github.status",
        "github.disable",
    ],
    calls: &[],
    handle,
};

pub const ORIGIN: &str = "https://api.github.com";
const ACTIONS: &[&str] = &[
    "sync", "issues", "reports", "fetch", "publish", "checks", "merge", "attempts",
];

fn key_error() -> Error {
    Error::raised("KeyError")
}

/// `d[key]`: KeyError for a missing key, TypeError when `d` is not a dict.
fn item<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    match d {
        Value::Object(m) => m.get(key).ok_or_else(key_error),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `d.get(key, default)` where `d` must be a dict (AttributeError otherwise).
fn get<'a>(d: &'a Value, key: &str, default: &'a Value) -> Result<&'a Value, Error> {
    match d {
        Value::Object(m) => Ok(m.get(key).unwrap_or(default)),
        _ => Err(Error::raised("AttributeError")),
    }
}

/// `key in container` for a dict (keys) or list; strings never match a dict key of another type.
fn has(container: &Value, key: &str) -> Result<bool, Error> {
    match container {
        Value::Object(m) => Ok(m.contains_key(key)),
        Value::Array(a) => Ok(a.iter().any(|x| x == key)),
        Value::String(s) => Ok(s.contains(key)),
        _ => Err(Error::raised("TypeError")),
    }
}

fn safe_value(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => {
            safe(s)?;
            Ok(s.clone())
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

/// `type(v) is int and 0 < v < 2**63`.
fn positive_id(v: &Value) -> bool {
    v.as_i64().is_some_and(|n| n > 0) && is_int(v)
}

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn alnum(b: u8) -> bool {
    b.is_ascii_alphanumeric()
}

/// `re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,38}/[a-zA-Z0-9_.-]{1,100}", name)`.
fn repo_name(name: &str) -> bool {
    let Some((owner, repo)) = name.split_once('/') else {
        return false;
    };
    let (o, r) = (owner.as_bytes(), repo.as_bytes());
    !o.is_empty()
        && o.len() <= 39
        && alnum(o[0])
        && o[1..].iter().all(|&b| alnum(b) || b == b'_' || b == b'-')
        && !r.is_empty()
        && r.len() <= 100
        && r.iter()
            .all(|&b| alnum(b) || b == b'_' || b == b'.' || b == b'-')
}

/// `re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_ .:-]{0,49}", label)`.
fn label_ok(label: &str) -> bool {
    let b = label.as_bytes();
    !b.is_empty()
        && b.len() <= 50
        && alnum(b[0])
        && b[1..]
            .iter()
            .all(|&c| alnum(c) || matches!(c, b'_' | b' ' | b'.' | b':' | b'-'))
}

pub fn permissions(actions: &Value) -> Result<Value, Error> {
    let list: Option<Vec<&str>> = actions
        .as_array()
        .and_then(|a| a.iter().map(Value::as_str).collect());
    let ok = list.as_ref().is_some_and(|names| {
        let mut unique = names.clone();
        unique.sort();
        unique.dedup();
        let has = |x: &str| names.contains(&x);
        !names.is_empty()
            && unique.len() == names.len()
            && names.iter().all(|n| ACTIONS.contains(n))
            && (!(has("issues") || has("reports")) || has("sync"))
            && (!has("publish") || has("fetch"))
            && (!has("merge") || (has("publish") && has("checks")))
    });
    require(ok, "invalid_github_actions", "")?;
    let names = list.unwrap_or_default();
    let has = |x: &str| names.contains(&x);
    let mut result = Map::new();
    let mut set = |k: &str, v: &str| {
        result.insert(k.to_string(), json!(v));
    };
    if has("checks") {
        set("contents", "read");
        set("pull_requests", "read");
        set("checks", "read");
        set("statuses", "read");
    }
    if has("sync") {
        let level = if has("issues") || has("reports") {
            "write"
        } else {
            "read"
        };
        set("issues", level);
    }
    if has("fetch") {
        set("contents", "read");
    }
    if has("attempts") {
        set("contents", "read");
        set("actions", "read");
    }
    if has("publish") {
        set("contents", "write");
        set("pull_requests", "write");
    }
    Ok(Value::Object(result))
}

pub fn repository(p: &Value, repo: &str) -> Result<Value, Error> {
    let empty = json!({});
    let deps = get(p, "dependencies", &empty)?;
    let sources = get(deps, "sources", &empty)?;
    let source = get(sources, repo, &empty)?.clone();
    let name = get(&source, "repo", &Value::Null)?;
    let ok = has(item(p, "mirrors")?, repo)?
        && match name.as_str() {
            Some(n) => {
                repo_name(n)
                    && !n.contains("..")
                    && !n.ends_with("/.")
                    && !n.ends_with(".git")
                    && source.get("url") == Some(&json!(format!("https://github.com/{n}.git")))
                    && py::eq(
                        source.get("branch").unwrap_or(&Value::Null),
                        item(p, "branch")?,
                    )
                    && source
                        .get("id")
                        .is_some_and(|id| is_int(id) && id.as_u64().is_some_and(|u| u > 0))
            }
            None => false,
        };
    require(ok, "enrolled_github_repository_required", "")?;
    Ok(source)
}

/// Only a synchronized issue on this enrolled repository can supply a trailer.
pub fn work_item(c: &mut Store, ticket: &Value, repo: &str) -> Result<String, Error> {
    let none = Value::Null;
    let external = get(ticket, "external", &none)?;
    // The factory's own issue, too.
    let own = py::truthy(get(ticket, "own_issue", &none)?);
    let github = get(ticket, "source", &none)? == "github";
    let (true, Some(external)) = (github || own, external.as_str().map(str::to_string)) else {
        return Ok(String::new());
    };
    let project = item(ticket, "project")?.clone();
    let (ident, number) = match external.split_once('/') {
        Some((i, n)) => (i.to_string(), n.to_string()),
        None => (external.clone(), String::new()),
    };
    let key = dig(&json!([project, external]))?;
    let link = c.get("source", &key)?;
    let linked = match &link {
        Some(link) if py::truthy(link) => {
            (own || py::eq(&json!(key), get(ticket, "dedup", &none)?))
                && py::eq(item(link, "ticket")?, item(ticket, "id")?)
                && item(link, "external")? == &json!(external)
                && item(link, "route")? == &json!(ident)
                && py::eq(
                    item(link, "revision")?,
                    get(ticket, "tracker_revision", &none)?,
                )
                && number_ok(&number)
        }
        _ => false,
    };
    if !linked {
        return Ok(String::new());
    }
    let route = c.get("route", &ident)?.unwrap_or_else(|| json!({}));
    let app = c.get("github_app", &ident)?;
    let bound = match &app {
        Some(app) if py::truthy(app) => {
            get(&route, "github_app", &none)? == &json!(ident)
                && item(&route, "provider")? == "github"
                && py::eq(item(&route, "project")?, item(app, "project")?)
                && py::eq(item(app, "project")?, &project)
                && item(app, "repo")? == &json!(repo)
                && py::eq(item(&route, "target")?, item(app, "repository")?)
                && item(&route, "origin")? == ORIGIN
        }
        _ => false,
    };
    if !bound {
        return Ok(String::new());
    }
    let app = app.unwrap_or_default();
    let project_id = project.as_str().ok_or_else(|| Error::raised("TypeError"))?;
    let source = repository(&c.need("project", project_id)?, repo)?;
    require(
        py::eq(item(&source, "id")?, item(&app, "repository_id")?)
            && py::eq(item(&source, "repo")?, item(&app, "repository")?),
        "github_target_changed",
        "",
    )?;
    Ok(format!(
        "Work-Item: {}#{}",
        py::str(item(&source, "repo")?),
        number
    ))
}

/// `re.fullmatch("[1-9][0-9]*", number)`.
fn number_ok(n: &str) -> bool {
    let b = n.as_bytes();
    !b.is_empty() && (b'1'..=b'9').contains(&b[0]) && b[1..].iter().all(u8::is_ascii_digit)
}

/// `gateway_github.MAXIMUM`: the most a binding may ask of an installation.
const MAXIMUM: &[(&str, &str)] = &[
    ("contents", "write"),
    ("issues", "write"),
    ("pull_requests", "write"),
    ("checks", "read"),
    ("statuses", "read"),
    ("actions", "read"),
];

/// `gateway_github._subset(requested, maximum)`. An omitted permissions object would grant every
/// permission of the installation.
fn subset(requested: &Value, maximum: &dyn Fn(&str) -> Option<Value>) -> bool {
    let Value::Object(m) = requested else {
        return false;
    };
    !m.is_empty()
        && m.iter().all(|(k, v)| match maximum(k) {
            Some(most) => py::eq(v, &json!("read")) || py::eq(v, &most),
            None => false,
        })
}

/// `gateway_github.installation_allows(installation, operations)`.
pub fn installation_allows(installation: &Value, operations: &Value) -> bool {
    let most = |k: &str| {
        MAXIMUM
            .iter()
            .find(|(name, _)| *name == k)
            .map(|(_, level)| json!(level))
    };
    subset(installation, &most) && subset(operations, &|k: &str| installation.get(k).cloned())
}

/// An installation may serve several repositories. The binding grants govern token issuance.
pub fn installation_pin(config: &Value, grants: &Value) -> Result<Map<String, Value>, Error> {
    if !has(config, "installation_permissions")? {
        return Ok(Map::new());
    }
    let pin = item(config, "installation_permissions")?;
    require(
        installation_allows(pin, grants),
        "invalid_github_permissions",
        "",
    )?;
    let mut out = Map::new();
    out.insert("installation_permissions".into(), pin.clone());
    Ok(out)
}

/// `gateway_remote.exchange(path, request)` as `scripts/gateway.py` uses it, for a request already
/// encoded as canonical JSON: the reply line. `FALLBACK` before anything is sent where Python must
/// decide; any other error is Python's `gateway_unavailable`.
pub fn gateway_exchange(path: &str, request: &str) -> Result<Vec<u8>, Error> {
    operator::exchange_raw(path, request)
}

/// `Err(FALLBACK)` when `gateway_exchange(path, ...)` would hand its request to Python.
pub fn gateway_precheck(path: &str) -> Result<(), Error> {
    operator::precheck(path)
}

/// `gateway(path, request=None)`: the operator's gateway identity, or with a request one token
/// from the gateway. The trust anchor and subject belong to the controller operator. No project
/// lookup.
pub fn gateway(path: &str, request: Option<Value>) -> Result<Value, Error> {
    match operator::gateway(path, request) {
        Err(e) if operator::unavailable(&e) => Err(Error::new("github_credential_unavailable", "")),
        other => other,
    }
}

/// The per-Context token cache, `vars(c)["_github_tokens"]`: one RPC long, never stored.
const TOKENS: &str = "_github_tokens";

fn cached(c: &Store, key: &str) -> Option<Value> {
    c.attrs.get(TOKENS).and_then(|m| m.get(key)).cloned()
}

pub fn token(c: &mut Store, app: &Value, wanted: &Value) -> Result<String, Error> {
    require(
        c.role == c.actor && c.actor == "owner" && py::truthy(item(app, "enabled")?),
        "github_denied",
        "",
    )?;
    let project = item(app, "project")?
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))?
        .to_string();
    let repo = item(app, "repo")?
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))?
        .to_string();
    let source = repository(&c.need("project", &project)?, &repo)?;
    require(
        py::eq(item(&source, "repo")?, item(app, "repository")?)
            && py::eq(item(&source, "id")?, item(app, "repository_id")?)
            && py::eq(item(&source, "branch")?, item(app, "branch")?),
        "github_target_changed",
        "",
    )?;
    let granted = item(item(app, "github")?, "permissions")?;
    let ok = py::truthy(wanted)
        && match wanted {
            Value::Object(w) => {
                let mut all = true;
                for (key, value) in w {
                    let level = value.as_str();
                    if !(matches!(level, Some("read" | "write"))
                        && has(granted, key)?
                        && (level == Some("read") || item(granted, key)? == "write"))
                    {
                        all = false;
                        break;
                    }
                }
                all
            }
            _ => return Err(Error::raised("AttributeError")),
        };
    require(ok, "github_permissions", "")?;
    // Context lifetime is one RPC. Do not persist tokens in grants, events, receipts or Git config.
    let key = dig(&json!([app, wanted]))?;
    let entry = cached(c, &key);
    let expires = entry
        .as_ref()
        .and_then(|e| e.get("expires"))
        .cloned()
        .unwrap_or(json!(0));
    if py::cmp(&expires, &json!(now() + 65)) == Some(std::cmp::Ordering::Less) {
        // `Path(app["gateway"])`.
        let path = match item(app, "gateway")? {
            Value::String(p) => pure_path(p),
            _ => return Err(Error::raised("TypeError")),
        };
        let reply = gateway(
            &path,
            Some(json!({
                "op": "github-token", "operation": item(app, "operation")?,
                "github": item(app, "github")?, "permissions": wanted, "project": project,
                "instance": c.instance, "identity": item(app, "identity")?,
            })),
        )?;
        let tokens = c
            .attrs
            .entry(TOKENS)
            .or_insert_with(|| Value::Object(Map::new()));
        if let Value::Object(m) = tokens {
            m.insert(key.clone(), reply.clone());
        }
        c.event(
            "github.access",
            &py::str(item(app, "id")?),
            &json!({"project": project, "repository": item(&source, "id")?,
                    "permissions": wanted, "expires": item(&reply, "expires")?}),
        )?;
        return Ok(py::str(item(&reply, "token")?));
    }
    Ok(py::str(item(&entry.unwrap_or_default(), "token")?))
}

/// One HTTPS request exactly as `api` sends it with `http.client`.
#[derive(Debug, Clone, PartialEq)]
pub struct Request {
    pub host: &'static str,
    pub timeout_seconds: u64,
    pub method: String,
    pub target: String,
    pub headers: Vec<(&'static str, String)>,
    pub body: Option<Vec<u8>>,
}

/// The request line, headers and body `api` sends for `app`, given the credential.
pub fn request(
    app: &Value,
    method: &str,
    path: &str,
    body: Option<&Value>,
    auth: &str,
) -> Result<Request, Error> {
    let data = encoded(body)?;
    let repository = item(app, "repository")?
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))?;
    Ok(built(
        method,
        format!("/repos/{repository}{path}"),
        data,
        auth,
    ))
}

fn encoded(body: Option<&Value>) -> Result<Option<Vec<u8>>, Error> {
    Ok(match body {
        Some(b) => Some(
            canonical(b)
                .map_err(|_| Error::new("github_unavailable", ""))?
                .into_bytes(),
        ),
        None => None,
    })
}

/// `_send(auth, method, path, body)`'s request.
fn built(method: &str, target: String, body: Option<Vec<u8>>, auth: &str) -> Request {
    let headers = vec![
        ("Authorization", format!("Bearer {auth}")),
        ("Accept", "application/vnd.github+json".to_string()),
        ("User-Agent", "Millwright".to_string()),
        ("Content-Type", "application/json".to_string()),
    ];
    Request {
        host: "api.github.com",
        timeout_seconds: 20,
        method: method.to_string(),
        target,
        headers,
        body,
    }
}

/// `graphql(c, app, query, variables, permissions)`: read what would take hundreds of REST
/// requests. The credential is read only and issued for this repository.
pub fn graphql(
    c: &mut Store,
    app: &Value,
    query: &str,
    variables: &Value,
    permissions: &Value,
) -> Result<Value, Error> {
    let reads = match permissions.as_object() {
        Some(m) if !m.is_empty() => m.values().all(|v| v == "read"),
        _ => false,
    };
    require(query.starts_with("query(") && reads, "github_read_only", "")?;
    let auth = token(c, app, permissions)?;
    let body = encoded(Some(&json!({"query": query, "variables": variables})))?;
    send(
        &built("POST", "/graphql".into(), body, &auth),
        &Origin::github(),
    )
}

/// `api`'s path check, before any credential is requested.
pub fn path_allowed(method: &str, path: &str) -> bool {
    matches!(method, "GET" | "POST" | "PUT" | "PATCH" | "DELETE")
        && (path.is_empty() || (path.starts_with('/') && !path.starts_with("//")))
        && !path.contains("..")
        && !path.contains('#')
        && !path.contains('\\')
}

pub fn api(
    c: &mut Store,
    app: &Value,
    method: &str,
    path: &str,
    permissions: &Value,
    body: Option<&Value>,
) -> Result<Value, Error> {
    require(path_allowed(method, path), "github_path", "")?;
    readable(app, path)?;
    let auth = token(c, app, permissions)?;
    let request = request(app, method, path, body, &auth)?;
    send(&request, &Origin::github())
}

/// A request target `http.client` would send but the HTTP crate reads differently goes to Python
/// before the credential is requested, the first effect of `api`.
fn readable(app: &Value, path: &str) -> Result<(), Error> {
    match app.get("repository") {
        Some(Value::String(repository)) => readable_target(&format!("/repos/{repository}{path}")),
        _ => Ok(()), // `request` raises as Python does, after the credential.
    }
}

/// Whether the HTTP crate sends `target` as `http.client` does. A target `http.client` refuses
/// (control characters, spaces, non-ASCII) is refused after the credential in both.
pub fn readable_target(target: &str) -> Result<(), Error> {
    if target
        .chars()
        .any(|ch| ch <= ' ' || ch == '\x7f' || !ch.is_ascii())
    {
        return Ok(());
    }
    let same = ureq::http::Uri::try_from(format!("{ORIGIN}{target}"))
        .ok()
        .and_then(|u| u.path_and_query().map(|p| p.as_str() == target))
        .unwrap_or(false);
    if !same {
        return Err(Error::new(
            mw_store::FALLBACK,
            "a GitHub path the HTTP crate reads differently",
        ));
    }
    Ok(())
}

/// Where `api` connects: `https://api.github.com` with the platform's trust roots, as
/// `http.client.HTTPSConnection("api.github.com", timeout=20)` with Python's default context.
pub struct Origin {
    base: String,
    roots: Vec<ureq::tls::Certificate<'static>>,
}

impl Origin {
    fn github() -> Origin {
        let roots = rustls_native_certs::load_native_certs()
            .certs
            .iter()
            .map(|cert| ureq::tls::Certificate::from_der(cert.as_ref()).to_owned())
            .collect();
        Origin {
            base: ORIGIN.to_string(),
            roots,
        }
    }
}

/// The request `api` sends, its status check and its JSON reply. A reply Python parses into
/// values Rust cannot hold (NaN, integers past 64 bits, lone surrogates) arrives after the
/// credential was issued, so it reads as unavailable.
fn send(request: &Request, origin: &Origin) -> Result<Value, Error> {
    let unavailable = || Error::new("github_unavailable", "");
    // http.client refuses control characters and spaces, and sends the request line as ASCII.
    if request
        .target
        .chars()
        .any(|ch| ch <= ' ' || ch == '\x7f' || !ch.is_ascii())
    {
        return Err(unavailable());
    }
    let tls = ureq::tls::TlsConfig::builder()
        .root_certs(ureq::tls::RootCerts::Specific(std::sync::Arc::new(
            origin.roots.clone(),
        )))
        .build();
    let twenty = Some(std::time::Duration::from_secs(request.timeout_seconds));
    let agent: ureq::Agent = ureq::Agent::config_builder()
        .tls_config(tls)
        .proxy(None)
        .max_redirects(0)
        .max_redirects_will_error(false)
        .http_status_as_error(false)
        .user_agent("")
        .accept("")
        .accept_encoding("identity")
        .timeout_resolve(twenty)
        .timeout_connect(twenty)
        .timeout_send_request(twenty)
        .timeout_send_body(twenty)
        .timeout_recv_response(twenty)
        .timeout_recv_body(twenty)
        .build()
        .into();
    let mut builder = ureq::http::Request::builder()
        .method(request.method.as_str())
        .uri(format!("{}{}", origin.base, request.target));
    for (name, value) in &request.headers {
        let Ok(value) = ureq::http::HeaderValue::from_str(value) else {
            return Err(unavailable());
        };
        builder = builder.header(*name, value);
    }
    // `_get_content_length`: no body is `Content-Length: 0` for the methods that expect one.
    let body = match (&request.body, request.method.as_str()) {
        (Some(data), _) => Some(data.clone()),
        (None, "POST" | "PUT" | "PATCH") => Some(Vec::new()),
        (None, _) => None,
    };
    let sent = match body {
        Some(data) => builder.body(data).map(|r| agent.run(r)),
        None => builder.body(()).map(|r| agent.run(r)),
    };
    let Ok(Ok(mut response)) = sent else {
        return Err(unavailable());
    };
    let status = response.status().as_u16();
    if !(200..300).contains(&status) {
        // GitHub also says 403 when somebody asked too often. That says nothing about what this
        // connection may see.
        let header = |name: &str| {
            response
                .headers()
                .get(name)
                .map(|v| String::from_utf8_lossy(v.as_bytes()).into_owned())
        };
        let often = status == 403
            && (header("retry-after").is_some_and(|v| !v.is_empty())
                || header("x-ratelimit-remaining").as_deref() == Some("0")
                || {
                    let mut start = Vec::new();
                    let read = response
                        .body_mut()
                        .with_config()
                        .limit(u64::MAX)
                        .reader()
                        .take(1 << 16)
                        .read_to_end(&mut start);
                    if read.is_err() {
                        return Err(unavailable());
                    }
                    start
                        .to_ascii_lowercase()
                        .windows(b"rate limit".len())
                        .any(|w| w == b"rate limit")
                });
        let code = if often {
            "http_429".to_string()
        } else {
            format!("http_{status}")
        };
        return Err(Error::new(&code, ""));
    }
    const LIMIT: u64 = 4 << 20;
    let mut raw = Vec::new();
    let read = response
        .body_mut()
        .with_config()
        .limit(u64::MAX)
        .reader()
        .take(LIMIT + 1)
        .read_to_end(&mut raw);
    if read.is_err() {
        return Err(unavailable());
    }
    require(raw.len() as u64 <= LIMIT, "oversize", "")?;
    py::json::loads(&raw).map_err(|_| unavailable())
}

pub fn probe(c: &mut Store, app: &Value) -> Result<Value, Error> {
    let granted = item(item(app, "github")?, "permissions")?
        .as_object()
        .ok_or_else(|| Error::raised("TypeError"))?;
    let mut names: Vec<&String> = granted.keys().collect();
    names.sort();
    let Some(key) = names.first() else {
        return Err(Error::raised("StopIteration"));
    };
    let mut wanted = Map::new();
    wanted.insert(key.to_string(), json!("read"));
    let result = api(c, app, "GET", "", &Value::Object(wanted), None)?;
    let none = Value::Null;
    let field = |k: &str| result.get(k).unwrap_or(&none);
    let ok = result.is_object()
        && py::eq(field("id"), item(app, "repository_id")?)
        && py::eq(field("full_name"), item(app, "repository")?)
        && !py::truthy(field("archived"))
        && !py::truthy(field("disabled"))
        && py::eq(field("default_branch"), item(app, "branch")?)
        && (!has(item(app, "actions")?, "sync")? || field("has_issues") == &json!(true));
    require(ok, "github_target_changed", "")?;
    Ok(
        json!({"available": true, "repository": item(app, "repository")?,
              "repository_id": item(app, "repository_id")?}),
    )
}

/// Resolve the project default once. Upgrades and unrelated edits retain the binding's scope.
pub fn issue_scope(
    project: &Value,
    args: &Value,
    old: &Value,
) -> Result<Map<String, Value>, Error> {
    let syncing = has(item(args, "actions")?, "sync")?;
    let hosted = get(args, "hosted", &Value::Bool(false))?;
    require(
        hosted.is_boolean() && (!py::truthy(hosted) || syncing),
        "invalid_hosted_tracker",
        "",
    )?;
    let previous = get(old, "label", &Value::Null)?.clone();
    if has(args, "label")? {
        let label = &args["label"];
        require(
            syncing && label.as_str().is_some_and(label_ok),
            "invalid_github_label",
            "",
        )?;
    }
    if !syncing {
        require(
            !has(args, "issue_ownership")?,
            "invalid_issue_ownership",
            "",
        )?;
        // Remember the last selection when sync is temporarily turned off.
        if !py::truthy(&previous) && !has(old, "issue_ownership")? {
            return Ok(Map::new());
        }
    }
    let default = if py::truthy(&previous)
        || has(get(old, "actions", &json!([]))?, "sync")?
        || has(old, "issue_ownership")?
    {
        json!(if py::truthy(&previous) {
            "shared"
        } else {
            "factory"
        })
    } else {
        get(project, "issue_ownership", &json!("factory"))?.clone()
    };
    let fallback = if has(args, "label")? {
        json!("shared")
    } else {
        default
    };
    let choice = get(args, "issue_ownership", &fallback)?.clone();
    require(
        (choice == "factory" || choice == "shared") && (choice == "shared" || !has(args, "label")?),
        "invalid_issue_ownership",
        "",
    )?;
    let label = if choice == "shared" {
        let otherwise = if py::truthy(&previous) {
            previous.clone()
        } else {
            json!("millwright")
        };
        get(args, "label", &otherwise)?.clone()
    } else {
        Value::Null
    };
    let mut out = Map::new();
    out.insert("issue_ownership".into(), choice);
    out.insert("label".into(), label);
    Ok(out)
}

pub fn intake(app: &Value) -> Result<Map<String, Value>, Error> {
    let mut out = Map::new();
    if !has(item(app, "actions")?, "sync")? {
        return Ok(out);
    }
    let label = get(app, "label", &Value::Null)?.clone();
    out.insert(
        "issue_ownership".into(),
        json!(if py::truthy(&label) {
            "shared"
        } else {
            "factory"
        }),
    );
    out.insert("label".into(), label);
    Ok(out)
}

/// `len(s)` in code points.
fn chars(s: &str) -> usize {
    s.chars().count()
}

/// An owner can require actual successful check runs from named GitHub Apps.
pub fn required_success(value: &Value) -> Result<Value, Error> {
    let ok = match value {
        Value::Object(m) if m.len() <= 100 => {
            let mut all = true;
            for (name, source) in m {
                // `clean` raises its own error for sensitive text.
                if !(0 < chars(name)
                    && chars(name) <= 255
                    && super::signals::clean(&json!(name), 500)? == *name
                    && positive_id(source))
                {
                    all = false;
                    break;
                }
            }
            all
        }
        _ => false,
    };
    require(ok, "invalid_github_evidence", "")?;
    Ok(value.clone())
}

/// Optional evidence about particular jobs. Keep unrelated checks on Checks read only.
pub fn required_steps(value: &Value, protection: &Value) -> Result<Value, Error> {
    let ok = match (value, protection) {
        (Value::Object(v), Value::Object(p)) => v.keys().all(|k| p.contains_key(k)),
        (Value::Object(_), _) => return Err(Error::raised("AttributeError")),
        _ => false,
    };
    require(ok, "invalid_github_evidence", "")?;
    let map = value.as_object().cloned().unwrap_or_default();
    for steps in map.values() {
        let ok = match steps {
            Value::Array(list) if !list.is_empty() && list.len() <= 24 => {
                let mut all = true;
                for step in list {
                    let fine = match step.as_str() {
                        Some(s) if 0 < chars(s) && chars(s) <= 255 => {
                            super::signals::clean(step, 500)? == s
                        }
                        _ => false,
                    };
                    if !fine {
                        all = false;
                        break;
                    }
                }
                let mut unique: Vec<&Value> = list.iter().collect();
                unique.sort_by(|a, b| a.as_str().cmp(&b.as_str()));
                unique.dedup();
                all && unique.len() == list.len()
            }
            _ => false,
        };
        require(ok, "invalid_github_evidence", "")?;
    }
    let mut names: Vec<&String> = map.keys().collect();
    names.sort();
    let mut out = Map::new();
    for name in names {
        let mut steps: Vec<Value> = map[name.as_str()].as_array().cloned().unwrap_or_default();
        steps.sort_by(|a, b| a.as_str().cmp(&b.as_str()));
        out.insert(name.clone(), Value::Array(steps));
    }
    Ok(Value::Object(out))
}

/// Use the same authorization preview in registration and controller setup.
pub fn evidence_policy(
    config: &Value,
    old: &Value,
    grants: &mut Value,
) -> Result<(Value, Value), Error> {
    let empty = json!({});
    let positive = required_success(get(
        config,
        "required_success",
        get(old, "required_success", &empty)?,
    )?)?;
    let steps = required_steps(
        get(
            config,
            "required_steps",
            get(old, "required_steps", &empty)?,
        )?,
        &positive,
    )?;
    if py::truthy(&steps) && has(item(config, "actions")?, "checks")? {
        grants["actions"] = json!("read");
    }
    Ok((positive, steps))
}

/// `PurePosixPath(s)` as a string: one or exactly two leading slashes, no empty or "." parts.
pub fn pure_path(s: &str) -> String {
    let (root, rel) = if !s.starts_with('/') {
        ("", s)
    } else if s[1..].starts_with('/') && !s[2..].starts_with('/') {
        ("//", &s[2..])
    } else {
        ("/", &s[1..])
    };
    let parts: Vec<&str> = rel
        .split('/')
        .filter(|x| !x.is_empty() && *x != ".")
        .collect();
    let joined = format!("{root}{}", parts.join("/"));
    if joined.is_empty() {
        ".".to_string()
    } else {
        joined
    }
}

/// `os.path.realpath(path, strict=False)` (Python 3.14): resolve symlinks in existing prefixes,
/// keep the missing rest, and stop on a loop.
pub fn realpath(filename: &str) -> Result<String, Error> {
    let mut rest: Vec<Option<String>> = filename
        .split('/')
        .rev()
        .map(|s| Some(s.to_string()))
        .collect();
    let mut part_count = rest.len();
    let mut path = if filename.starts_with('/') {
        "/".to_string()
    } else {
        std::env::current_dir()
            .map_err(|_| Error::raised("FileNotFoundError"))?
            .to_string_lossy()
            .into_owned()
    };
    let mut seen: HashMap<String, Option<String>> = HashMap::new();
    while part_count > 0 {
        let Some(name) = rest.pop() else { break };
        let Some(name) = name else {
            if let Some(Some(link)) = rest.pop() {
                seen.insert(link, Some(path.clone()));
            }
            continue;
        };
        part_count -= 1;
        if name.is_empty() || name == "." {
            continue;
        }
        if name == ".." {
            path = match path.rfind('/') {
                Some(0) | None => "/".to_string(),
                Some(i) => path[..i].to_string(),
            };
            continue;
        }
        let newpath = if path == "/" {
            format!("/{name}")
        } else {
            format!("{path}/{name}")
        };
        if newpath.contains('\0') {
            return Err(Error::raised("ValueError"));
        }
        let Ok(meta) = std::fs::symlink_metadata(&newpath) else {
            path = newpath;
            continue;
        };
        if !meta.file_type().is_symlink() {
            path = newpath;
            continue;
        }
        if let Some(known) = seen.get(&newpath) {
            match known {
                Some(resolved) => path = resolved.clone(),
                None => path = newpath,
            }
            continue;
        }
        let Ok(target) = std::fs::read_link(&newpath) else {
            path = newpath;
            continue;
        };
        let target = target.to_string_lossy().into_owned();
        if target.starts_with('/') {
            path = "/".to_string();
        }
        seen.insert(newpath.clone(), None);
        rest.push(Some(newpath));
        rest.push(None);
        let parts: Vec<Option<String>> = target
            .split('/')
            .rev()
            .map(|s| Some(s.to_string()))
            .collect();
        part_count += parts.len();
        rest.extend(parts);
    }
    Ok(path)
}

/// `PurePosixPath(path).is_relative_to(other)` for two normalized paths.
fn relative_to(path: &str, other: &str) -> bool {
    path == other || other == "/" && path.starts_with('/') || path.starts_with(&format!("{other}/"))
}

fn path_arg(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => Ok(s.clone()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// Returns the binding to save and the proposal the owner approves.
pub fn plan(c: &mut Store, a: &Value) -> Result<(Value, Value), Error> {
    let required = [
        "id",
        "project",
        "repo",
        "app_id",
        "installation_id",
        "gateway",
        "operation",
        "actions",
    ];
    let optional = [
        "approve",
        "label",
        "issue_ownership",
        "hosted",
        "installation_permissions",
        "required_success",
        "required_steps",
    ];
    let args = a.as_object().ok_or_else(|| Error::raised("TypeError"))?;
    require(
        required.iter().all(|k| args.contains_key(*k))
            && args
                .keys()
                .all(|k| required.contains(&k.as_str()) || optional.contains(&k.as_str())),
        "invalid_github_config",
        "",
    )?;
    let p = c.need("project", &safe_value(&a["project"])?)?;
    let repo = safe_value(&a["repo"])?;
    let source = repository(&p, &repo)?;
    for key in ["app_id", "installation_id"] {
        require(positive_id(&a[key]), "invalid_github_id", "")?;
    }
    let mut grants = permissions(&a["actions"])?;
    let raw = path_arg(&a["gateway"])?;
    let path = pure_path(&raw);
    let mut private = raw.starts_with('/') && realpath(&path)? == path;
    if private {
        let mut dirs: Vec<Value> = Vec::new();
        for key in ["repos", "mirrors"] {
            let m = item(&p, key)?
                .as_object()
                .ok_or_else(|| Error::raised("AttributeError"))?;
            dirs.extend(m.values().cloned());
        }
        dirs.push(json!(c.home.join("workspaces").to_string_lossy()));
        for d in dirs {
            if relative_to(&path, &realpath(&pure_path(&path_arg(&d)?))?) {
                private = false;
                break;
            }
        }
    }
    require(private, "private_gateway_path_required", "")?;
    let ident = safe_value(&a["id"])?;
    let old = c.get("github_app", &ident)?.unwrap_or_else(|| json!({}));
    let mut scope = issue_scope(&p, a, &old)?;
    // A token rotation or temporarily disabling checks must not drop a review requirement.
    let empty = json!({});
    let previous = get(&old, "required_success", &empty)?.clone();
    let (protection, steps) = evidence_policy(a, &old, &mut grants)?;
    if py::truthy(&protection) {
        scope.insert("required_success".into(), protection.clone());
    }
    let prior_steps = get(&old, "required_steps", &empty)?.clone();
    if py::truthy(&steps) {
        scope.insert("required_steps".into(), steps.clone());
    }
    let lists = super::trackers::of(&p)?;
    let primary = lists.iter().any(|t| py::eq(t, &json!(ident)));
    let hosted = match args.get("hosted") {
        Some(h) => py::truthy(h),
        None => primary,
    };
    if hosted {
        require(has(&a["actions"], "sync")?, "authority_conflict", "")?;
        let this = json!({"id": ident, "provider": "github", "origin": ORIGIN,
                          "target": item(&source, "repo")?});
        super::trackers::single(c, &p, &this)?;
        scope.insert("hosted".into(), json!(true));
    } else {
        // The only list stays, so that its tickets wait instead of starting unchecked.
        require(!primary || lists.len() > 1, "authority_conflict", "")?;
    }
    let old_truthy = py::truthy(&old);
    if old_truthy {
        require(
            py::eq(item(&p, "id")?, item(&old, "project")?)
                && py::eq(item(&source, "id")?, item(&old, "repository_id")?)
                && py::eq(&json!(repo), item(&old, "repo")?),
            "github_binding_conflict",
            "",
        )?;
    }
    for kind in ["route", "git_remote"] {
        if let Some(record) = c.get(kind, &ident)?.filter(py::truthy) {
            let bound = py::eq(get(&record, "github_app", &Value::Null)?, &json!(ident));
            require(bound && old_truthy, "github_binding_conflict", "")?;
        }
    }
    let mut spec = json!({
        "app_id": a["app_id"], "installation_id": a["installation_id"],
        "repository_id": item(&source, "id")?, "repository": item(&source, "repo")?,
        "permissions": grants,
    });
    for (k, v) in installation_pin(a, &spec["permissions"])? {
        spec[k.as_str()] = v;
    }
    let operation = safe_value(&a["operation"])?;
    let mut actions: Vec<String> = a["actions"]
        .as_array()
        .map(|l| {
            l.iter()
                .filter_map(|x| x.as_str().map(String::from))
                .collect()
        })
        .unwrap_or_default();
    actions.sort();
    let is_file = std::fs::metadata(&path).is_ok_and(|m| m.is_file());
    let identity = if is_file {
        gateway(&path, None)?
    } else {
        Value::Null
    };
    let mut app = json!({
        "id": ident, "project": item(&p, "id")?, "repo": repo, "branch": item(&p, "branch")?,
        "github": spec, "repository": item(&source, "repo")?, "repository_id": item(&source, "id")?,
        "operation": operation, "actions": actions, "gateway": path, "enabled": true,
        "identity": identity,
    });
    for (k, v) in scope {
        app[k.as_str()] = v;
    }
    let mut proposal = py::merge(
        &app,
        json!({"instance": c.instance, "project_revision": item(&p, "rev")?,
               "expected": get(&old, "rev", &json!(0))?}),
    );
    if !py::eq(&protection, &previous) {
        proposal["previous_required_success"] = previous;
    }
    if has(&app["actions"], "reports")? {
        proposal["report_writer"] = super::report_writer::registration(c, &app)?;
    }
    if !py::eq(&steps, &prior_steps) {
        proposal["previous_required_steps"] = prior_steps;
    }
    let hosted_now = py::truthy(app.get("hosted").unwrap_or(&Value::Null));
    if hosted_now && !primary && !lists.is_empty() {
        // It joins these issue lists and replaces none.
        proposal["beside"] = json!(lists);
    }
    if primary && !hosted_now {
        // Its tickets wait. These lists go on.
        let leaves: Vec<&Value> = lists.iter().filter(|k| !py::eq(k, &json!(ident))).collect();
        proposal["leaves"] = json!(leaves);
    }
    if old_truthy {
        let before = intake(&old)?;
        if !py::eq(
            &Value::Object(before.clone()),
            &Value::Object(intake(&app)?),
        ) {
            proposal["previous_intake"] = Value::Object(before);
        }
    }
    let sha = dig(&proposal)?;
    proposal["plan_sha256"] = json!(sha);
    Ok((app, proposal))
}

pub fn bind(c: &mut Store, app: &Value) -> Result<(), Error> {
    let ident = py::str(item(app, "id")?);
    let actions = item(app, "actions")?;
    let enabled_app = py::truthy(item(app, "enabled")?);
    let base = json!({"project": item(app, "project")?, "github_app": ident,
                      "enabled": item(app, "enabled")?});
    let list: Vec<&str> = actions
        .as_array()
        .ok_or_else(|| Error::raised("TypeError"))?
        .iter()
        .filter_map(Value::as_str)
        .collect();
    let mut git: Vec<&str> = Vec::new();
    if enabled_app {
        for name in ["fetch", "publish"] {
            if list.contains(&name) {
                git.push(name);
            }
        }
    }
    if !git.is_empty() || c.get("git_remote", &ident)?.is_some_and(|r| py::truthy(&r)) {
        let url = format!(
            "https://github.com/{}.git",
            item(app, "repository")?
                .as_str()
                .ok_or_else(|| Error::raised("TypeError"))?
        );
        let record = py::merge(
            &base,
            json!({"repo": item(app, "repo")?, "actions": git, "url": url}),
        );
        c.put(
            "git_remote",
            &ident,
            record.as_object().unwrap_or(&Map::new()),
            None,
        )?;
    }
    let mut enabled: Vec<&str> = Vec::new();
    if enabled_app {
        for k in &list {
            match *k {
                "issues" => enabled.push("issue"),
                "publish" => enabled.push("pr"),
                "sync" => enabled.push("sync"),
                _ => {}
            }
        }
        enabled.sort();
    }
    if !enabled.is_empty() || c.get("route", &ident)?.is_some_and(|r| py::truthy(&r)) {
        let hosted = get(app, "hosted", &Value::Bool(false))?.clone();
        let project = c.need_value("project", item(app, "project")?)?;
        let mut changed = project.clone();
        if py::truthy(&hosted) {
            if enabled_app {
                changed = super::trackers::joined(&project, &json!(ident))?;
            }
            // A previous selection or installation cannot attest the new primary queue.
            c.put(
                "sync",
                &ident,
                json!({"complete": false, "reason": "tracker_binding_changed"})
                    .as_object()
                    .unwrap_or(&Map::new()),
                None,
            )?;
        } else if super::trackers::of(&project)?
            .iter()
            .any(|t| py::eq(t, &json!(ident)))
        {
            changed = super::trackers::without(&project, &json!(ident))?;
        }
        require(
            changed == project || super::knowledge::own_page(c, &project)?,
            "unverified_manifest",
            "",
        )?;
        let mut route = py::merge(
            &base,
            json!({"id": ident, "provider": "github", "actions": enabled, "auth": "github-app",
                   "enabled": !enabled.is_empty(), "origin": ORIGIN,
                   "target": item(app, "repository")?}),
        );
        route = py::merge(&route, Value::Object(intake(app)?));
        route = py::merge(
            &route,
            json!({"creator": "tracker", "owned": true, "delay": "manual", "cost": "unknown",
                   "hosted": hosted, "disclosure": "Only approved repository operations"}),
        );
        super::signals::save_route(c, &route, &Value::Null)?;
        super::trackers::save(c, &project, &changed)?;
    }
    Ok(())
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    require(c.role == c.actor && c.actor == "owner", "github_denied", "")?;
    if op == "github.inventory" {
        let project = c.need("project", &safe_value(item(a, "project")?)?)?;
        let project = item(&project, "id")?.clone();
        let mut bindings = Vec::new();
        for app in c.all("github_app")? {
            if !py::eq(item(&app, "project")?, &project) {
                continue;
            }
            let id = item(&app, "id")?;
            let status = match id {
                Value::String(s) => c.get("github_status", s)?,
                _ => None,
            }
            .unwrap_or_else(|| json!({}));
            // Report the stored token ceiling, never the wider installation or a new probe.
            let granted = if py::truthy(item(&app, "enabled")?) {
                item(item(&app, "github")?, "permissions")?.clone()
            } else {
                json!({})
            };
            let none = Value::Null;
            let empty = json!({});
            let updated = get(&status, "updated", &json!(0))?.clone();
            let age = match updated.as_i64() {
                Some(u) if is_int(&updated) => now() - u,
                _ => {
                    return Err(Error::new(
                        mw_store::FALLBACK,
                        "status time outside integers",
                    ));
                }
            };
            let fresh = (0..=3600).contains(&age)
                && py::eq(get(&status, "binding_revision", &none)?, item(&app, "rev")?);
            let mut entry = json!({
                "id": id, "repo": item(&app, "repo")?, "actions": item(&app, "actions")?,
                "enabled": item(&app, "enabled")?, "revision": item(&app, "rev")?,
                "permissions": granted, "hosted": get(&app, "hosted", &Value::Bool(false))?,
                "required_success": get(&app, "required_success", &empty)?,
                "required_steps": get(&app, "required_steps", &empty)?,
                "observed": get(&status, "updated", &none)?,
                "last_probe": get(&status, "available", &none)?,
            });
            for (k, v) in intake(&app)? {
                entry[k.as_str()] = v;
            }
            entry["fresh"] = json!(fresh);
            bindings.push(entry);
        }
        return Ok(json!({"project": project, "bindings": bindings}));
    }
    let ident = safe_value(item(a, "id")?)?;
    let saved;
    let status;
    if op == "github.setup" {
        let (app, proposal) = plan(c, a)?;
        if !has(a, "approve")? {
            return Ok(proposal);
        }
        require(
            py::truthy(&app["identity"]) && py::eq(&a["approve"], &proposal["plan_sha256"]),
            "github_plan_changed",
            "",
        )?;
        status = probe(c, &app)?;
        let expected = proposal["expected"].as_i64();
        saved = c.put(
            "github_app",
            &ident,
            app.as_object().unwrap_or(&Map::new()),
            expected,
        )?;
        bind(c, &saved)?;
        if let Some(plan) = proposal.get("report_writer") {
            super::report_writer::register(c, &saved, plan)?;
        }
    } else {
        let current = c.need("github_app", &ident)?;
        require(
            py::truthy(item(&current, "enabled")?),
            "github_disabled",
            "",
        )?;
        if op == "github.disable" {
            let removal = json!({
                "instance": c.instance, "id": ident, "binding_revision": item(&current, "rev")?,
                "disable": true, "repository": item(&current, "repository")?,
                "actions": item(&current, "actions")?,
            });
            let sha = dig(&removal)?;
            if !has(a, "approve")? {
                return Ok(py::merge(&removal, json!({ "plan_sha256": sha })));
            }
            require(
                py::eq(&a["approve"], &json!(sha)),
                "github_plan_changed",
                "",
            )?;
            let rev = item(&current, "rev")?.as_i64();
            let off = py::merge(&current, json!({"enabled": false}));
            saved = c.put(
                "github_app",
                &ident,
                off.as_object().unwrap_or(&Map::new()),
                rev,
            )?;
            bind(c, &saved)?;
            status = json!({"available": false, "reason": "disabled"});
        } else {
            let only_id = a.as_object().is_some_and(|m| m.len() == 1);
            require(op == "github.status" && only_id, "github_status", "")?;
            saved = current;
            status = match probe(c, &saved) {
                Ok(s) => s,
                Err(e) if e.exception.is_none() && e.code != mw_store::FALLBACK => {
                    json!({"available": false, "reason": e.code})
                }
                Err(e) => return Err(e),
            };
        }
    }
    let mut record = py::merge(
        &status,
        json!({"binding_revision": item(&saved, "rev")?, "actions": item(&saved, "actions")?}),
    );
    for (k, v) in intake(&saved)? {
        record[k.as_str()] = v;
    }
    c.put(
        "github_status",
        &ident,
        record.as_object().unwrap_or(&Map::new()),
        None,
    )
}

/// `urllib.parse.quote(text, safe="")`.
pub fn quote(text: &str) -> String {
    let mut out = String::new();
    for b in text.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-' | b'~') {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

pub fn binding(c: &mut Store, record: &Value) -> Result<Value, Error> {
    let id = item(record, "id")?
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))?
        .to_string();
    let app = c.need("github_app", &id)?;
    require(
        py::eq(item(record, "github_app")?, item(&app, "id")?)
            && py::truthy(item(&app, "enabled")?)
            && py::truthy(item(record, "enabled")?)
            && py::eq(item(record, "project")?, item(&app, "project")?),
        "github_disabled",
        "",
    )?;
    Ok(app)
}

/// A tracker request on a route bound to a GitHub App.
static LABEL_PATH: std::sync::LazyLock<crate::pylib::re::Regex> =
    std::sync::LazyLock::new(|| crate::pylib::re::Regex::new(r"/issues/(\d+)/labels/([^/?#]+)"));
static ISSUE_NUMBER: std::sync::LazyLock<crate::pylib::re::Regex> =
    std::sync::LazyLock::new(|| crate::pylib::re::Regex::new(r"/issues/(\d+)"));
static ONE_PULL: std::sync::LazyLock<crate::pylib::re::Regex> =
    std::sync::LazyLock::new(|| crate::pylib::re::Regex::new(r"/pulls/(\d+)"));
static OWN_MARK: std::sync::LazyLock<crate::pylib::re::Regex> =
    std::sync::LazyLock::new(|| crate::pylib::re::Regex::new(r" mw-([a-f0-9]{64})"));
static ONE_ISSUE: std::sync::LazyLock<crate::pylib::re::Regex> = std::sync::LazyLock::new(|| {
    crate::pylib::re::Regex::new(r"/issues/\d+(/comments\?per_page=100(&page=\d+)?)?")
});
static ISSUE_LABELS: std::sync::LazyLock<crate::pylib::re::Regex> =
    std::sync::LazyLock::new(|| crate::pylib::re::Regex::new(r"/issues/\d+/labels"));

/// `urllib.parse.unquote(text)`: `%XX` escapes as UTF-8, with a replacement character where the
/// bytes are not UTF-8.
fn unquote(text: &str) -> String {
    if !text.contains('%') {
        return text.to_string();
    }
    let b = text.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        let hex = |x: u8| (x as char).to_digit(16);
        if b[i] == b'%'
            && i + 2 < b.len()
            && let (Some(h), Some(l)) = (hex(b[i + 1]), hex(b[i + 2]))
        {
            out.push((h * 16 + l) as u8);
            i += 3;
        } else {
            out.push(b[i]);
            i += 1;
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

pub fn tracker(
    c: &mut Store,
    route: &Value,
    path: &str,
    body: Option<&Value>,
    method: Option<&str>,
) -> Result<Value, Error> {
    let app = binding(c, route)?;
    let repository = item(&app, "repository")?
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))?
        .to_string();
    let base = format!("/repos/{repository}");
    require(
        item(route, "target")? == &json!(repository)
            && item(route, "origin")? == ORIGIN
            && (path == base || path.starts_with(&format!("{base}/"))),
        "github_target_changed",
        "",
    )?;
    let mut suffix = path[base.len()..].to_string();
    let label = get(&app, "label", &Value::Null)?.clone();
    let actions = item(&app, "actions")?;
    if suffix.is_empty() {
        // Whether everybody can read it.
        require(
            body.is_none() && matches!(method, None | Some("GET")) && has(actions, "issues")?,
            "github_denied",
            "",
        )?;
        return api(c, &app, "GET", "", &json!({"issues": "read"}), None);
    }
    if method == Some("DELETE") {
        // A label that the factory put on this issue and wrote down before taking it off. Nothing
        // else can be deleted.
        let one = LABEL_PATH.fullmatch(&suffix);
        require(
            body.is_none() && has(actions, "issues")? && one.is_some(),
            "github_denied",
            "",
        )?;
        let (number, name) = one
            .map(|m| (m.get(1).to_string(), m.get(2).to_string()))
            .unwrap_or_default();
        let Value::String(rid) = item(route, "id")? else {
            return Err(Error::raised("TypeError"));
        };
        let source = dig(&json!([item(route, "project")?, format!("{rid}/{number}")]))?;
        let ticket = match c.get("source", &source)? {
            Some(link) => get(&link, "ticket", &Value::Null)?.clone(),
            None => Value::Null,
        };
        let leaving = if py::truthy(&ticket) {
            py::hashable(&ticket)?;
            let row = c
                .get_value("ticket_voice", &ticket)?
                .unwrap_or_else(|| json!({}));
            let listed = get(&row, "leaving", &Value::Null)?.clone();
            if py::truthy(&listed) {
                py::iterate(&listed)?
            } else {
                Vec::new()
            }
        } else {
            Vec::new()
        };
        let wanted = json!(unquote(&name));
        require(
            py::truthy(&ticket) && leaving.iter().any(|l| py::eq(l, &wanted)),
            "github_denied",
            "",
        )?;
        return api(
            c,
            &app,
            "DELETE",
            &suffix,
            &json!({"issues": "write"}),
            None,
        );
    }
    if let Some(one) = ONE_PULL.fullmatch(&suffix) {
        let number = one.get(1).to_string();
        require(has(actions, "publish")?, "github_denied", "")?;
        let Some(body) = body else {
            require(matches!(method, None | Some("GET")), "github_denied", "")?;
            return api(
                c,
                &app,
                "GET",
                &suffix,
                &json!({"pull_requests": "read"}),
                None,
            );
        };
        // Only a pull request that the factory opened here, and of that only the text.
        let Value::Object(fields) = body else {
            return Err(Error::raised("AttributeError"));
        };
        let text = py::str(fields.get("body").unwrap_or(&Value::Null));
        let own = match OWN_MARK.search(&text) {
            Some(m) => c.get("effect", m.get(1))?.unwrap_or_else(|| json!({})),
            None => json!({}),
        };
        // `int(one[1])`: digits of another script are numbers to Python too.
        let wanted = if number.bytes().all(|b| b.is_ascii_digit()) {
            number.parse::<u64>().ok()
        } else {
            return Err(Error::new(
                mw_store::FALLBACK,
                "a pull request number in other digits",
            ));
        };
        let theirs = get(&own, "number", &Value::Null)?.clone();
        let ok = method == Some("PATCH")
            && fields.len() == 1
            && fields.contains_key("body")
            && get(&own, "action", &Value::Null)? == "pr"
            && py::eq(item(&own, "route")?, item(route, "id")?)
            && item(&own, "state")? == "delivered"
            && wanted.is_some_and(|n| py::eq(&theirs, &json!(n)));
        require(ok, "github_denied", "")?;
        return api(
            c,
            &app,
            "PATCH",
            &suffix,
            &json!({"pull_requests": "write"}),
            Some(body),
        );
    }
    if method == Some("PATCH") {
        // Only an issue that the factory opened, and only once its work is done.
        let one = ISSUE_NUMBER.fullmatch(&suffix);
        require(
            body.is_some_and(|b| py::eq(b, &super::ticket_issue::closed()))
                && has(actions, "issues")?
                && one.is_some(),
            "github_denied",
            "",
        )?;
        let number = one.map(|m| m.get(1).to_string()).unwrap_or_default();
        let Value::String(rid) = item(route, "id")? else {
            return Err(Error::raised("TypeError"));
        };
        let source = dig(&json!([item(route, "project")?, format!("{rid}/{number}")]))?;
        let link = c.get("source", &source)?.unwrap_or_else(|| json!({}));
        let ticket = get(&link, "ticket", &Value::Null)?;
        let ticket = if py::truthy(ticket) {
            ticket.clone()
        } else {
            json!("")
        };
        let t = c.get_value("ticket", &ticket)?.unwrap_or_else(|| json!({}));
        require(
            py::truthy(get(&t, "own_issue", &Value::Null)?) && item(&t, "state")? == "completed",
            "github_denied",
            "",
        )?;
        return api(c, &app, "PATCH", &suffix, &json!({"issues": "write"}), body);
    }
    let Some(body) = body else {
        let one = ONE_ISSUE.fullmatch(&suffix).is_some();
        require(
            matches!(method, None | Some("GET"))
                && has(actions, "sync")?
                && (one || suffix.starts_with("/issues?")),
            "github_denied",
            "",
        )?;
        if one {
            return api(c, &app, "GET", &suffix, &json!({"issues": "read"}), None);
        }
        if py::truthy(&label) {
            let text = label.as_str().ok_or_else(|| Error::raised("TypeError"))?;
            suffix.push_str(&format!("&labels={}", quote(text)));
        }
        return api(c, &app, "GET", &suffix, &json!({"issues": "read"}), None);
    };
    require(matches!(method, None | Some("POST")), "github_denied", "")?;
    if ISSUE_LABELS.fullmatch(&suffix).is_some() && has(actions, "issues")? {
        return api(
            c,
            &app,
            "POST",
            &suffix,
            &json!({"issues": "write"}),
            Some(body),
        );
    }
    if suffix == "/issues" && has(actions, "issues")? {
        let body = if py::truthy(&label) {
            py::merge(body, json!({ "labels": [label] }))
        } else {
            body.clone()
        };
        return api(
            c,
            &app,
            "POST",
            &suffix,
            &json!({"issues": "write"}),
            Some(&body),
        );
    }
    require(
        suffix == "/pulls" && has(actions, "publish")?,
        "github_denied",
        "",
    )?;
    // A separate token pushed the branch. This one needs to resolve both private refs.
    api(
        c,
        &app,
        "POST",
        &suffix,
        &json!({"contents": "read", "pull_requests": "write"}),
        Some(body),
    )
}

/// The controller side of the operator's gateway: `gateway_host.protected`,
/// `factory_common.private` and `unique`, `gateway_remote.endpoint`, `certificate` and `exchange`
/// (scripts/), as `github_app.gateway` uses them.
///
/// The exchange is one TLS 1.3 connection with the operator's client certificate, pinned to the
/// gateway's exact certificate. Python's `ssl` (OpenSSL) trusts the pinned certificate as its own
/// anchor and checks its dates and IP address; rustls is given the same checks: the exact DER,
/// the dates and the IP address in its subject alternative names. Where OpenSSL's key-usage and
/// purpose checks might judge the pinned certificate otherwise, or OpenSSL reads the client key
/// otherwise (encrypted with the empty password, a type ring cannot sign with), `prepare` hands the
/// request to Python (`FALLBACK`) before connecting. Not reproduced: reply values Python parses but
/// Rust cannot hold (NaN, integers past 64 bits, lone surrogates), which read as an unavailable
/// gateway because the token has been issued by then.
mod operator {
    use crate::py;
    use crate::pylib::json::{self as pyjson, Options};
    use crate::pylib::text;
    use mw_core::{canonical, digest, sha256_hex};
    use mw_store::{Error, FALLBACK, current_uid, now, require};
    use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
    use rustls::pki_types::pem::PemObject;
    use rustls::pki_types::{CertificateDer, PrivateKeyDer, ServerName, UnixTime};
    use rustls::{DigitallySignedStruct, SignatureScheme};
    use serde_json::{Value, json};
    use std::io::{Read, Write};
    use std::net::{Ipv4Addr, SocketAddr, TcpStream};
    use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
    use std::sync::Arc;
    use std::time::Duration;

    /// `factory_common.Invalid` and the built-in exceptions `gateway` turns into
    /// `github_credential_unavailable`. Never leaves this module's caller.
    const INVALID: &str = "factory_common.Invalid";

    fn invalid() -> Error {
        Error::new(INVALID, "")
    }

    /// What `gateway`'s `except (OSError, KeyError, TypeError, ValueError, AttributeError,
    /// RecursionError, Invalid)` catches. A `core.Error` raised by `gateway` itself passes.
    pub fn unavailable(e: &Error) -> bool {
        e.code == INVALID || (e.exception.is_some() && e.code != FALLBACK)
    }

    fn os(e: &std::io::Error) -> Error {
        py::os_error(e)
    }

    /// `PurePosixPath(path).parent` for a normalized path.
    fn parent(path: &str) -> String {
        if matches!(path, "/" | "//" | ".") {
            return path.to_string();
        }
        match path.rfind('/') {
            None => ".".to_string(),
            Some(0) => "/".to_string(),
            Some(1) if path.starts_with("//") => "//".to_string(),
            Some(i) => path[..i].to_string(),
        }
    }

    /// `PurePosixPath(directory) / name`.
    fn join(directory: &str, name: &str) -> String {
        match directory {
            "." => name.to_string(),
            d if d.ends_with('/') => format!("{d}{name}"),
            d => format!("{d}/{name}"),
        }
    }

    /// `factory_common.private(path)`: an owner-only directory, not a link.
    fn private(path: &str) -> Result<(), Error> {
        let s = std::fs::symlink_metadata(path).map_err(|e| os(&e))?;
        if !(s.is_dir() && s.uid() == current_uid() && s.mode() & 0o077 == 0) {
            return Err(invalid());
        }
        Ok(())
    }

    /// `gateway_host.protected(path)`: an owner-only regular file with one link, at most 64 KiB.
    fn protected(path: &str) -> Result<Vec<u8>, Error> {
        let stream = std::fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(path)
            .map_err(|e| os(&e))?;
        let info = stream.metadata().map_err(|e| os(&e))?;
        if !(info.file_type().is_file()
            && info.uid() == current_uid()
            && info.nlink() == 1
            && info.mode() & 0o077 == 0
            && info.size() <= 65536)
        {
            return Err(invalid());
        }
        let mut value = Vec::new();
        stream
            .take(65537)
            .read_to_end(&mut value)
            .map_err(|e| os(&e))?;
        if value.is_empty() || value.len() > 65536 {
            return Err(invalid());
        }
        Ok(value)
    }

    /// `json.loads(raw, object_pairs_hook=unique)`. A value Python holds and Rust cannot goes to
    /// Python while nothing has happened yet (`late` false), and reads as invalid after.
    fn loads(raw: &[u8], late: bool) -> Result<Value, Error> {
        let decoded = pyjson::decode(raw).map_err(|_| invalid())?;
        let options = Options {
            unique_keys: true,
            ..Options::default()
        };
        pyjson::loads(&decoded.text, options).map_err(|_| invalid())?;
        let unrepresentable = || {
            if late {
                invalid()
            } else {
                Error::new(FALLBACK, "gateway JSON outside Rust's exact range")
            }
        };
        if decoded.surrogates {
            return Err(unrepresentable());
        }
        match py::json::loads_str(&decoded.text) {
            Ok(v) => Ok(v),
            Err(py::json::Loads::Invalid(_)) => Err(invalid()),
            Err(py::json::Loads::Unrepresentable) => Err(unrepresentable()),
        }
    }

    /// `config[key]`: KeyError (caught) when missing, TypeError when `config` is not a dict.
    fn field<'a>(config: &'a Value, key: &str) -> Result<&'a Value, Error> {
        py::item(config, key)
    }

    fn keys_are(config: &Value, keys: &[&str]) -> bool {
        config
            .as_object()
            .is_some_and(|m| m.len() == keys.len() && keys.iter().all(|k| m.contains_key(*k)))
    }

    /// `gateway_remote.endpoint(config)`: a private IPv4 address and a port.
    fn endpoint(config: &Value) -> Result<SocketAddr, Error> {
        let address = field(config, "address")?;
        let port = field(config, "port")?;
        let Value::String(address) = address else {
            return Err(invalid());
        };
        let port = match port {
            Value::Number(n) if n.is_i64() || n.is_u64() => n.as_i64().unwrap_or(0),
            _ => return Err(invalid()),
        };
        if !(1..=65535).contains(&port) {
            return Err(invalid());
        }
        let ip: Ipv4Addr = address.parse().map_err(|_| Error::raised("ValueError"))?;
        let o = ip.octets();
        let private = o[0] == 127
            || o[0] == 10
            || (o[0] == 172 && (16..32).contains(&o[1]))
            || (o[0] == 192 && o[1] == 168);
        if ip.to_string() != *address || !private {
            return Err(invalid());
        }
        Ok(SocketAddr::from((ip, port as u16)))
    }

    const HEADER: &str = "-----BEGIN CERTIFICATE-----";
    const FOOTER: &str = "-----END CERTIFICATE-----";

    /// `gateway_remote.certificate(pem)`: exactly one certificate in `ssl`'s own PEM form; its DER.
    fn certificate(pem: &Value) -> Result<Vec<u8>, Error> {
        let Value::String(pem) = pem else {
            return Err(invalid());
        };
        if pem.matches("-----BEGIN").count() != 1 || py::len(pem) >= 8192 {
            return Err(invalid());
        }
        // `ssl.PEM_cert_to_DER_cert`, then `DER_cert_to_PEM_cert(der).strip() == pem.strip()`:
        // only `ssl`'s own layout survives the round trip.
        let stripped = text::strip(pem);
        if !pem.starts_with(HEADER)
            || !stripped.ends_with(FOOTER)
            || stripped.len() < HEADER.len() + FOOTER.len()
        {
            return Err(Error::raised("ValueError"));
        }
        let middle: String = stripped[HEADER.len()..stripped.len() - FOOTER.len()]
            .chars()
            .filter(|ch| *ch != '\n')
            .collect();
        let der = super::super::replay_bundle::b64decode_strict(&Value::String(middle))
            .map_err(|_| Error::raised("ValueError"))?;
        let encoded = super::super::replay_bundle::b64encode(&der);
        let mut again = vec![HEADER.to_string()];
        let bytes = encoded.as_bytes();
        for chunk in bytes.chunks(64) {
            again.push(String::from_utf8_lossy(chunk).into_owned());
        }
        again.push(format!("{FOOTER}\n"));
        if text::strip(&again.join("\n")) != stripped {
            return Err(invalid());
        }
        Ok(der)
    }

    /// `github_app.gateway(path, request)` up to the reply checks; `path` is normalized.
    pub fn gateway(path: &str, request: Option<Value>) -> Result<Value, Error> {
        let directory = parent(path);
        private(&directory)?;
        let config = loads(&protected(path)?, false)?;
        let Value::Object(fields) = &config else {
            return Err(Error::raised("AttributeError"));
        };
        let base = ["kind", "address", "port", "certificate", "subject"];
        require(
            fields.get("kind").is_some_and(|k| k == "mtls") && keys_are(&config, &base),
            "dedicated_mtls_client_required",
            "",
        )?;
        endpoint(&config)?;
        let peer = protected(&join(&directory, "client.pem"))?;
        let identity =
            digest(&json!([config, sha256_hex(&peer)])).map_err(|_| Error::raised("ValueError"))?;
        let Some(mut request) = request else {
            return Ok(Value::String(identity));
        };
        let given = match &mut request {
            Value::Object(m) => m
                .shift_remove("identity")
                .ok_or_else(|| Error::raised("KeyError"))?,
            _ => return Err(Error::raised("AttributeError")),
        };
        require(
            py::eq(&json!(identity), &given),
            "gateway_identity_changed",
            "",
        )?;
        let reply = exchange(path, &request)?;
        let expiring = json!({"ok": false, "reason": "gateway_github_policy_expiring"});
        if py::eq(&reply, &expiring) {
            return Err(Error::new("github_policy_expiring", ""));
        }
        let Value::Object(answer) = &reply else {
            return Err(Error::raised("AttributeError"));
        };
        require(
            answer.get("ok") == Some(&Value::Bool(true)),
            "github_credential_unavailable",
            "",
        )?;
        let result = py::item(&reply, "result")?.clone();
        let expires = py::item(&result, "expires")?;
        let at = now();
        let ok = matches!(expires, Value::Number(n) if n.is_i64() || n.is_u64())
            && expires
                .as_i64()
                .is_some_and(|e| at + 5 < e && e <= at + 3700)
            && match py::item(&result, "token")? {
                Value::String(token) => {
                    (1..=8192).contains(&token.chars().count())
                        && token.bytes().all(|b| (b'!'..=b'~').contains(&b))
                }
                _ => false,
            };
        require(ok, "github_credential_unavailable", "")?;
        Ok(result)
    }

    /// `factory_common.read(path)`: a regular file, not a link, at most 1 MiB, as unique JSON.
    fn read(path: &str) -> Result<Value, Error> {
        let followed = std::fs::metadata(path).ok();
        let link = std::fs::symlink_metadata(path).is_ok_and(|m| m.file_type().is_symlink());
        let ok = followed
            .as_ref()
            .is_some_and(|m| m.is_file() && m.len() <= 1024 * 1024)
            && !link;
        if !ok {
            return Err(invalid());
        }
        let raw = std::fs::read(path).map_err(|e| os(&e))?;
        loads(&raw, false)
    }

    /// `gateway_remote.exchange(path, request)` for the controller's mTLS client: one framed
    /// request and one reply line over TLS 1.3, pinned to the configured gateway certificate.
    fn exchange(path: &str, request: &Value) -> Result<Value, Error> {
        let request = canonical(request).map_err(|_| Error::raised("ValueError"))?;
        let reply = exchange_raw(path, &request)?;
        loads(&reply, true)
    }

    /// `exchange` up to the reply line, for a request already encoded as canonical JSON: the line,
    /// ending in a newline. `FALLBACK` before anything is sent where Python's OpenSSL and rustls
    /// might judge the pinned certificate or the client key differently.
    pub fn exchange_raw(path: &str, request: &str) -> Result<Vec<u8>, Error> {
        let prepared = prepare(path, request)?;
        send(prepared)
    }

    /// Whether `exchange_raw(path, ...)` would hand the request to Python before sending it.
    /// `Err(FALLBACK)` when it would: a job client (`kind: "github"`, served by Python's
    /// `job_token`) or a certificate or key Rust cannot judge as OpenSSL does. Any other failure
    /// is Python's too, when the request is made.
    pub fn precheck(path: &str) -> Result<(), Error> {
        if let Ok(config) = read(path)
            && config.get("kind").is_some_and(|k| k == "github")
        {
            return Err(Error::new(FALLBACK, "gateway job client"));
        }
        match prepare(path, "null") {
            Err(e) if e.code == FALLBACK => Err(e),
            _ => Ok(()),
        }
    }

    /// Everything `exchange` does before it connects.
    struct Prepared {
        target: SocketAddr,
        frame: Vec<u8>,
        pin: Vec<u8>,
        tls: rustls::ClientConfig,
    }

    fn prepare(path: &str, request: &str) -> Result<Prepared, Error> {
        let config = read(path)?;
        let base = ["address", "port", "certificate", "subject", "kind"];
        let kind = field(&config, "kind")?;
        require(kind == "mtls", "invalid_remote", "").map_err(|_| invalid())?;
        if !keys_are(&config, &base) {
            return Err(invalid());
        }
        let target = endpoint(&config)?;
        let subject = match field(&config, "subject")? {
            Value::String(s) if mw_store::safe(s).is_ok() => s.clone(),
            _ => return Err(invalid()),
        };
        // `encode(dict(subject=..., request=...))`: sorted keys, so the request comes first.
        let subject = canonical(&json!(subject)).map_err(|_| Error::raised("ValueError"))?;
        let mut frame = format!("{{\"request\":{request},\"subject\":{subject}}}").into_bytes();
        frame.push(b'\n');
        let pin = certificate(field(&config, "certificate")?)?;
        if !reproducible_pin(&pin) {
            return Err(Error::new(
                FALLBACK,
                "gateway certificate outside Rust's checks",
            ));
        }
        // `ctx.load_verify_locations(cadata=...)` reads the same single certificate.
        if !path.starts_with('/') || super::realpath(path)? != path {
            return Err(invalid());
        }
        let directory = parent(path);
        private(&directory)?;
        let key = join(&directory, "client.key");
        let key_pem = protected(&key)?;
        // `ctx.load_cert_chain(client.pem, client.key, password=b"")`.
        let chain_path = join(&directory, "client.pem");
        let chain_pem = std::fs::read(&chain_path).map_err(|e| os(&e))?;
        if labels(&chain_pem).iter().any(|l| l != "CERTIFICATE") {
            return Err(Error::new(
                FALLBACK,
                "client certificate file OpenSSL reads differently",
            ));
        }
        let chain: Vec<CertificateDer<'static>> = CertificateDer::pem_slice_iter(&chain_pem)
            .collect::<Result<_, _>>()
            .map_err(|_| invalid())?;
        if chain.is_empty() {
            return Err(invalid());
        }
        // OpenSSL also reads an encrypted key (with the empty password) and key types ring cannot
        // sign with; Python decides those.
        let key_labels = labels(&key_pem);
        let key = match (
            key_labels.first().map(String::as_str),
            PrivateKeyDer::from_pem_slice(&key_pem),
        ) {
            (Some("PRIVATE KEY" | "RSA PRIVATE KEY" | "EC PRIVATE KEY"), Ok(key))
                if !key_pem.windows(9).any(|w| w == b"ENCRYPTED")
                    && rustls::crypto::ring::sign::any_supported_type(&key).is_ok() =>
            {
                key
            }
            _ => return Err(Error::new(FALLBACK, "client key OpenSSL reads differently")),
        };
        let provider = Arc::new(ring());
        let verifier = Arc::new(Pinned {
            pin: pin.clone(),
            provider: provider.clone(),
        });
        let tls = rustls::ClientConfig::builder_with_provider(provider)
            .with_protocol_versions(&[&rustls::version::TLS13])
            .map_err(|_| invalid())?
            .dangerous()
            .with_custom_certificate_verifier(verifier)
            .with_client_auth_cert(chain, key)
            .map_err(|_| invalid())?;
        Ok(Prepared {
            target,
            frame,
            pin,
            tls,
        })
    }

    fn send(p: Prepared) -> Result<Vec<u8>, Error> {
        let Prepared {
            target,
            frame,
            pin,
            tls,
        } = p;
        let name = ServerName::IpAddress(target.ip().into());
        let mut connection =
            rustls::ClientConnection::new(Arc::new(tls), name).map_err(|_| invalid())?;
        let six = Some(Duration::from_secs(6));
        let mut socket =
            TcpStream::connect_timeout(&target, Duration::from_secs(6)).map_err(|e| os(&e))?;
        socket.set_read_timeout(six).map_err(|e| os(&e))?;
        socket.set_write_timeout(six).map_err(|e| os(&e))?;
        while connection.is_handshaking() {
            connection.complete_io(&mut socket).map_err(|_| invalid())?;
        }
        let peer = connection
            .peer_certificates()
            .and_then(|certs| certs.first())
            .map(|c| c.as_ref().to_vec());
        if peer.as_deref() != Some(pin.as_slice()) {
            return Err(invalid());
        }
        let seventy = Some(Duration::from_secs(70));
        socket.set_read_timeout(seventy).map_err(|e| os(&e))?;
        socket.set_write_timeout(seventy).map_err(|e| os(&e))?;
        let mut stream = rustls::Stream::new(&mut connection, &mut socket);
        stream.write_all(&frame).map_err(|e| os(&e))?;
        stream.flush().map_err(|e| os(&e))?;
        // `stream.readline(65537)`; a peer that closes without close_notify ends the line, as
        // Python's `suppress_ragged_eofs` does.
        let mut reply = Vec::new();
        let mut buffer = [0u8; 4096];
        while reply.len() < 65537 && !reply.contains(&b'\n') {
            match stream.read(&mut buffer) {
                Ok(0) => break,
                Ok(n) => reply.extend_from_slice(&buffer[..n]),
                Err(e) if e.kind() == std::io::ErrorKind::UnexpectedEof => break,
                Err(e) => return Err(os(&e)),
            }
        }
        let end = match reply.iter().position(|b| *b == b'\n') {
            Some(i) if i < 65537 => i + 1,
            _ => reply.len().min(65537),
        };
        reply.truncate(end);
        if !reply.ends_with(b"\n") {
            return Err(invalid());
        }
        Ok(reply)
    }

    /// The labels of the PEM sections in `pem` (`-----BEGIN LABEL-----`), in order.
    fn labels(pem: &[u8]) -> Vec<String> {
        let text = String::from_utf8_lossy(pem);
        text.match_indices("-----BEGIN ")
            .filter_map(|(i, m)| {
                let rest = &text[i + m.len()..];
                rest.find("-----").map(|end| rest[..end].to_string())
            })
            .collect()
    }

    /// Whether Python's OpenSSL and the checks in `Pinned` judge the pinned certificate alike: a
    /// version 3 certificate webpki parses, whose key ring verifies (RSA of 2048 to 8192 bits,
    /// ECDSA P-256 or P-384, Ed25519), with no extension OpenSSL's server-purpose check weighs
    /// that `Pinned` does not (key usage, Netscape type, a CA flag, an extended key usage without
    /// serverAuth) and no other critical extension.
    fn reproducible_pin(der: &[u8]) -> bool {
        (|| -> Option<bool> {
            let cert = CertificateDer::from(der.to_vec());
            rustls::server::ParsedCertificate::try_from(&cert).ok()?;
            let (_, certificate, _) = element(der)?;
            let (_, tbs, _) = element(certificate)?;
            let (tag, version, mut rest) = element(tbs)?;
            if tag != 0xa0 || version != [0x02, 0x01, 0x02] {
                return Some(false);
            }
            for _ in 0..5 {
                rest = element(rest)?.2; // serialNumber, signature, issuer, validity, subject
            }
            let (_, spki, mut rest) = element(rest)?;
            if !supported_key(spki)? {
                return Some(false);
            }
            let mut extensions: &[u8] = &[];
            while !rest.is_empty() {
                let (tag, body, after) = element(rest)?;
                if tag == 0xa3 {
                    extensions = element(body)?.1;
                }
                rest = after;
            }
            let mut seen: Vec<&[u8]> = Vec::new();
            while !extensions.is_empty() {
                let (_, extension, after) = element(extensions)?;
                extensions = after;
                let (_, oid, more) = element(extension)?;
                let (tag, flag, more) = element(more)?;
                let (critical, value) = if tag == 0x01 {
                    (flag == [0xff], element(more)?.1)
                } else {
                    (false, flag)
                };
                if seen.contains(&oid) {
                    return Some(false);
                }
                seen.push(oid);
                match oid {
                    [0x55, 0x1d, 0x0f] => return Some(false), // keyUsage
                    [0x60, 0x86, 0x48, 0x01, 0x86, 0xf8, 0x42, 0x01, 0x01] => return Some(false),
                    [0x55, 0x1d, 0x13] => {
                        // basicConstraints: SEQUENCE { cA BOOLEAN DEFAULT FALSE, ... }
                        let (_, constraints, _) = element(value)?;
                        if let Some((0x01, ca, _)) = element(constraints)
                            && ca != [0x00]
                        {
                            return Some(false);
                        }
                    }
                    [0x55, 0x1d, 0x25] => {
                        let (_, mut purposes, _) = element(value)?;
                        let mut server = false;
                        while !purposes.is_empty() {
                            let (_, purpose, after) = element(purposes)?;
                            purposes = after;
                            server |= purpose == [0x2b, 0x06, 0x01, 0x05, 0x05, 0x07, 0x03, 0x01]
                                || purpose == [0x55, 0x1d, 0x25, 0x00];
                        }
                        if !server {
                            return Some(false);
                        }
                    }
                    [0x55, 0x1d, 0x11] => {}
                    _ if critical => return Some(false),
                    _ => {}
                }
            }
            Some(true)
        })()
        .unwrap_or(false)
    }

    /// A subjectPublicKeyInfo whose key ring verifies a TLS 1.3 handshake signature with.
    fn supported_key(spki: &[u8]) -> Option<bool> {
        let (_, algorithm, rest) = element(spki)?;
        let (_, oid, params) = element(algorithm)?;
        let (_, key, _) = element(rest)?;
        Some(match oid {
            [0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 0x01, 0x01, 0x01] => {
                // RSAPublicKey inside the BIT STRING (after its unused-bits byte).
                let (_, rsa, _) = element(key.get(1..)?)?;
                let (_, modulus, _) = element(rsa)?;
                let modulus = match modulus.split_first() {
                    Some((0, m)) => m,
                    _ => modulus,
                };
                let bits =
                    modulus.len() * 8 - modulus.first().map_or(8, |b| b.leading_zeros() as usize);
                (2048..=8192).contains(&bits)
            }
            [0x2a, 0x86, 0x48, 0xce, 0x3d, 0x02, 0x01] => {
                let (_, curve, _) = element(params)?;
                curve == [0x2a, 0x86, 0x48, 0xce, 0x3d, 0x03, 0x01, 0x07]
                    || curve == [0x2b, 0x81, 0x04, 0x00, 0x22]
            }
            [0x2b, 0x65, 0x70] => true,
            _ => false,
        })
    }

    /// The ring provider ureq builds on. rustls 0.23.48 deprecates it for lacking post-quantum key
    /// exchange; the gateway is a loopback or private-network peer pinned by certificate, and the
    /// same crate already serves every other HTTPS request here.
    #[allow(deprecated)]
    pub(super) fn ring() -> rustls::crypto::CryptoProvider {
        rustls::crypto::ring::default_provider()
    }

    /// The gateway's certificate as Python's client context accepts it: exactly the pinned DER,
    /// within its dates, naming the connected IP address.
    #[derive(Debug)]
    struct Pinned {
        pin: Vec<u8>,
        provider: Arc<rustls::crypto::CryptoProvider>,
    }

    impl ServerCertVerifier for Pinned {
        fn verify_server_cert(
            &self,
            end_entity: &CertificateDer<'_>,
            _intermediates: &[CertificateDer<'_>],
            server_name: &ServerName<'_>,
            _ocsp_response: &[u8],
            now: UnixTime,
        ) -> Result<ServerCertVerified, rustls::Error> {
            let refuse = |why: &str| Err(rustls::Error::General(why.to_string()));
            if end_entity.as_ref() != self.pin.as_slice() {
                return refuse("not the pinned gateway certificate");
            }
            let Some((start, end)) = validity(end_entity.as_ref()) else {
                return refuse("unreadable validity");
            };
            let at = now.as_secs() as i64;
            if at < start || at > end {
                return refuse("outside its validity");
            }
            let parsed = rustls::server::ParsedCertificate::try_from(end_entity)?;
            rustls::client::verify_server_name(&parsed, server_name)?;
            Ok(ServerCertVerified::assertion())
        }

        fn verify_tls12_signature(
            &self,
            message: &[u8],
            cert: &CertificateDer<'_>,
            dss: &DigitallySignedStruct,
        ) -> Result<HandshakeSignatureValid, rustls::Error> {
            rustls::crypto::verify_tls12_signature(
                message,
                cert,
                dss,
                &self.provider.signature_verification_algorithms,
            )
        }

        fn verify_tls13_signature(
            &self,
            message: &[u8],
            cert: &CertificateDer<'_>,
            dss: &DigitallySignedStruct,
        ) -> Result<HandshakeSignatureValid, rustls::Error> {
            rustls::crypto::verify_tls13_signature(
                message,
                cert,
                dss,
                &self.provider.signature_verification_algorithms,
            )
        }

        fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
            self.provider
                .signature_verification_algorithms
                .supported_schemes()
        }
    }

    /// One DER element: its tag, its contents and the rest of the input.
    fn element(der: &[u8]) -> Option<(u8, &[u8], &[u8])> {
        let (&tag, rest) = der.split_first()?;
        let (&first, rest) = rest.split_first()?;
        let (length, rest) = if first < 0x80 {
            (first as usize, rest)
        } else {
            let n = (first & 0x7f) as usize;
            if n == 0 || n > 4 || rest.len() < n {
                return None;
            }
            let length = rest[..n].iter().fold(0usize, |a, b| (a << 8) | *b as usize);
            (length, &rest[n..])
        };
        if rest.len() < length {
            return None;
        }
        Some((tag, &rest[..length], &rest[length..]))
    }

    /// The certificate's notBefore and notAfter as Unix seconds.
    fn validity(der: &[u8]) -> Option<(i64, i64)> {
        let (_, certificate, _) = element(der)?;
        let (_, tbs, _) = element(certificate)?;
        let mut rest = tbs;
        let (tag, _, after) = element(rest)?;
        if tag == 0xa0 {
            rest = after; // version
        }
        for _ in 0..3 {
            rest = element(rest)?.2; // serialNumber, signature, issuer
        }
        let (_, dates, _) = element(rest)?;
        let (t1, start, rest) = element(dates)?;
        let (t2, end, _) = element(rest)?;
        Some((time(t1, start)?, time(t2, end)?))
    }

    /// UTCTime (`YYMMDDHHMMSSZ`) or GeneralizedTime (`YYYYMMDDHHMMSSZ`) as Unix seconds.
    fn time(tag: u8, value: &[u8]) -> Option<i64> {
        let text = std::str::from_utf8(value).ok()?;
        let digits = text.strip_suffix('Z')?;
        if !digits.bytes().all(|b| b.is_ascii_digit()) {
            return None;
        }
        let (year, rest) = match (tag, digits.len()) {
            (0x17, 12) => {
                let y: i64 = digits[..2].parse().ok()?;
                (if y >= 50 { 1900 + y } else { 2000 + y }, &digits[2..])
            }
            (0x18, 14) => (digits[..4].parse().ok()?, &digits[4..]),
            _ => return None,
        };
        let n = |i: usize| rest[i..i + 2].parse::<i64>().ok();
        let (month, day, hour, minute, second) = (n(0)?, n(2)?, n(4)?, n(6)?, n(8)?);
        if !(1..=12).contains(&month) || !(1..=31).contains(&day) || hour > 23 || minute > 59 {
            return None;
        }
        // Days from 1970-01-01 to the civil date (Howard Hinnant's algorithm).
        let y = if month <= 2 { year - 1 } else { year };
        let era = y.div_euclid(400);
        let yoe = y - era * 400;
        let m = if month > 2 { month - 3 } else { month + 9 };
        let doy = (153 * m + 2) / 5 + day - 1;
        let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
        let days = era * 146_097 + doe - 719_468;
        Some(days * 86400 + hour * 3600 + minute * 60 + second)
    }

    #[cfg(test)]
    mod tests {
        use super::*;

        #[test]
        fn parents_follow_pure_paths() {
            assert_eq!(parent("/a/b/c.json"), "/a/b");
            assert_eq!(parent("/c.json"), "/");
            assert_eq!(parent("//c.json"), "//");
            assert_eq!(parent("c.json"), ".");
            assert_eq!(parent("/"), "/");
            assert_eq!(join(".", "client.pem"), "client.pem");
            assert_eq!(join("/", "client.pem"), "/client.pem");
        }

        #[test]
        fn endpoints_are_private_ipv4_addresses() {
            let ok = |a: Value, p: Value| endpoint(&json!({"address": a, "port": p})).is_ok();
            assert!(ok(json!("127.0.0.1"), json!(9443)));
            assert!(ok(json!("172.31.0.9"), json!(1)));
            assert!(ok(json!("192.168.1.1"), json!(65535)));
            assert!(!ok(json!("172.32.0.1"), json!(9443)));
            assert!(!ok(json!("8.8.8.8"), json!(9443)));
            assert!(!ok(json!("127.0.0.01"), json!(9443)));
            assert!(!ok(json!("127.0.0.1"), json!(0)));
            assert!(!ok(json!("127.0.0.1"), json!(true)));
            assert!(!ok(json!("127.0.0.1"), json!(9443.0)));
            assert!(!ok(json!(1), json!(9443)));
        }

        #[test]
        fn times_read_as_unix_seconds() {
            assert_eq!(time(0x17, b"700101000000Z"), Some(0));
            assert_eq!(time(0x17, b"491231235959Z"), Some(2_524_607_999));
            assert_eq!(time(0x18, b"20261231052600Z"), Some(1_798_694_760));
            assert_eq!(time(0x17, b"7001010000Z"), None);
        }

        #[test]
        fn certificates_keep_ssl_layout() {
            let der: Vec<u8> = (0..100u8).collect();
            let body = super::super::super::replay_bundle::b64encode(&der);
            let lines: Vec<&str> = body
                .as_bytes()
                .chunks(64)
                .map(|c| std::str::from_utf8(c).unwrap())
                .collect();
            let pem = format!("{HEADER}\n{}\n{FOOTER}\n", lines.join("\n"));
            assert_eq!(certificate(&json!(pem)).unwrap(), der);
            assert!(certificate(&json!(pem.replace('\n', "\r\n"))).is_err());
            assert!(certificate(&json!(format!(" {pem}"))).is_err());
            assert!(certificate(&json!(format!("{pem}{pem}"))).is_err());
            assert!(certificate(&json!(1)).is_err());
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn requests_match_http_client() {
        let app = json!({"repository": "octo/widgets"});
        let r = request(
            &app,
            "POST",
            "/issues",
            Some(&json!({"title": "é", "b": [1]})),
            "TOKEN",
        )
        .unwrap();
        assert_eq!(r.host, "api.github.com");
        assert_eq!(r.timeout_seconds, 20);
        assert_eq!(r.method, "POST");
        assert_eq!(r.target, "/repos/octo/widgets/issues");
        assert_eq!(
            r.headers,
            vec![
                ("Authorization", "Bearer TOKEN".to_string()),
                ("Accept", "application/vnd.github+json".to_string()),
                ("User-Agent", "Millwright".to_string()),
                ("Content-Type", "application/json".to_string()),
            ]
        );
        // canonical(body).encode(): sorted keys, compact, ASCII escapes.
        assert_eq!(r.body.unwrap(), br#"{"b":[1],"title":"\u00e9"}"#.to_vec());
        let get = request(&app, "GET", "", None, "T").unwrap();
        assert_eq!(get.target, "/repos/octo/widgets");
        assert_eq!(get.body, None);
    }

    #[test]
    fn api_paths() {
        for (m, p, ok) in [
            ("GET", "", true),
            ("GET", "/issues?state=open", true),
            ("DELETE", "/x", true),
            ("HEAD", "/x", false),
            ("GET", "//evil", false),
            ("GET", "x", false),
            ("GET", "/a/../b", false),
            ("GET", "/a#b", false),
            ("GET", "/a\\b", false),
            ("PATCH", "/pulls/1", true),
        ] {
            assert_eq!(path_allowed(m, p), ok, "{m} {p}");
        }
    }

    /// The tracker paths against Python's `re.fullmatch` on the same patterns.
    #[test]
    fn tracker_paths_match_python() {
        for (text, label, one, labels) in [
            ("/issues/12/labels/needs-help", true, false, false),
            ("/issues/12/labels/a/b", false, false, false),
            ("/issues/12/labels/", false, false, false),
            ("/issues/12/labels", false, false, true),
            ("/issues/12", false, true, false),
            ("/issues/", false, false, false),
            ("/issues/12/comments?per_page=100", false, true, false),
            (
                "/issues/12/comments?per_page=100&page=3",
                false,
                true,
                false,
            ),
            (
                "/issues/12/comments?per_page=100&page=",
                false,
                false,
                false,
            ),
            ("/issues/12/comments", false, false, false),
            ("/issues/\u{663}", false, true, false),
            ("/issues/12/labels/x?y", false, false, false),
            ("/issues/12/labels/x#y", false, false, false),
        ] {
            assert_eq!(LABEL_PATH.fullmatch(text).is_some(), label, "{text}");
            assert_eq!(ONE_ISSUE.fullmatch(text).is_some(), one, "{text}");
            assert_eq!(ISSUE_LABELS.fullmatch(text).is_some(), labels, "{text}");
        }
    }

    #[test]
    fn quote_matches_urllib() {
        // urllib.parse.quote(x, safe="") vectors from Python 3.14.
        for (text, want) in [
            ("millwright", "millwright"),
            ("a b:c/d", "a%20b%3Ac%2Fd"),
            ("x.y-z_~", "x.y-z_~"),
            ("é&=?", "%C3%A9%26%3D%3F"),
        ] {
            assert_eq!(quote(text), want);
        }
    }

    #[test]
    fn permissions_match_python() {
        // github_app.permissions(...) vectors from Python 3.14.
        let cases = [
            (
                json!(["checks"]),
                json!({"contents": "read", "pull_requests": "read", "checks": "read", "statuses": "read"}),
            ),
            (
                json!(["sync", "issues", "fetch", "publish"]),
                json!({"issues": "write", "contents": "write", "pull_requests": "write"}),
            ),
            (
                json!(["attempts", "sync"]),
                json!({"issues": "read", "contents": "read", "actions": "read"}),
            ),
            (
                json!(["merge", "publish", "fetch", "checks"]),
                json!({"contents": "write", "pull_requests": "write", "checks": "read", "statuses": "read"}),
            ),
        ];
        for (actions, want) in cases {
            let got = permissions(&actions).unwrap();
            assert_eq!(
                serde_json::to_string(&got).unwrap(),
                serde_json::to_string(&want).unwrap(),
                "{actions}"
            );
        }
        for bad in [
            json!([]),
            json!(["issues"]),
            json!(["publish"]),
            json!(["merge", "publish", "fetch"]),
            json!(["sync", "sync"]),
            json!(["bogus"]),
            json!("sync"),
            json!([1]),
        ] {
            assert_eq!(
                permissions(&bad).unwrap_err().code,
                "invalid_github_actions"
            );
        }
    }

    #[test]
    fn paths_match_pathlib() {
        // str(PurePosixPath(x)) vectors from Python 3.14.
        for (raw, want) in [
            ("/a/b/", "/a/b"),
            ("//a//b", "//a/b"),
            ("///a", "/a"),
            ("/a/./b/../c", "/a/b/../c"),
            ("", "."),
            ("a//b/.", "a/b"),
            ("/", "/"),
            ("//", "//"),
        ] {
            assert_eq!(pure_path(raw), want, "{raw}");
        }
        assert!(relative_to("/a/b", "/a"));
        assert!(relative_to("/a", "/a"));
        assert!(relative_to("/a", "/"));
        assert!(!relative_to("/ab", "/a"));
        let dir = std::env::temp_dir().join(format!("mw-realpath-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(dir.join("real")).unwrap();
        std::os::unix::fs::symlink(dir.join("real"), dir.join("link")).unwrap();
        std::os::unix::fs::symlink("loop", dir.join("loop")).unwrap();
        let base = realpath(&dir.to_string_lossy()).unwrap();
        assert_eq!(
            realpath(&format!("{base}/link/x/../y")).unwrap(),
            format!("{base}/real/y")
        );
        assert_eq!(
            realpath(&format!("{base}/loop/z")).unwrap(),
            format!("{base}/loop/z")
        );
        assert_eq!(realpath("/nonexistent-mw/a/..").unwrap(), "/nonexistent-mw");
        assert_eq!(realpath("/a\0b").unwrap_err().message, "ValueError");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn issue_scope_matches_python() {
        // github_app.issue_scope(project, args, old) vectors from Python 3.14.
        let p = json!({"issue_ownership": "shared"});
        let cases = [
            (
                json!({"actions": ["sync"]}),
                json!({}),
                json!({"issue_ownership": "shared", "label": "millwright"}),
            ),
            (
                json!({"actions": ["sync"], "label": "Bug x"}),
                json!({}),
                json!({"issue_ownership": "shared", "label": "Bug x"}),
            ),
            (
                json!({"actions": ["sync"]}),
                json!({"actions": ["sync"]}),
                json!({"issue_ownership": "factory", "label": null}),
            ),
            (json!({"actions": ["fetch"]}), json!({}), json!({})),
            (
                json!({"actions": ["fetch"]}),
                json!({"label": "L"}),
                json!({"issue_ownership": "shared", "label": "L"}),
            ),
        ];
        for (args, old, want) in cases {
            let got = Value::Object(issue_scope(&p, &args, &old).unwrap());
            assert_eq!(got, want, "{args} {old}");
        }
        for (args, code) in [
            (
                json!({"actions": ["fetch"], "hosted": true}),
                "invalid_hosted_tracker",
            ),
            (
                json!({"actions": ["sync"], "hosted": 1}),
                "invalid_hosted_tracker",
            ),
            (
                json!({"actions": ["fetch"], "label": "x"}),
                "invalid_github_label",
            ),
            (
                json!({"actions": ["sync"], "label": "-x"}),
                "invalid_github_label",
            ),
            (
                json!({"actions": ["fetch"], "issue_ownership": "factory"}),
                "invalid_issue_ownership",
            ),
            (
                json!({"actions": ["sync"], "issue_ownership": "factory", "label": "x"}),
                "invalid_issue_ownership",
            ),
            (
                json!({"actions": ["sync"], "issue_ownership": "mine"}),
                "invalid_issue_ownership",
            ),
        ] {
            assert_eq!(
                issue_scope(&p, &args, &json!({})).unwrap_err().code,
                code,
                "{args}"
            );
        }
    }
}

/// The HTTPS transport and the gateway exchange against loopback TLS servers with certificates
/// from the local `openssl` (skipped where there is none). No network.
#[cfg(test)]
mod transport_tests {
    use super::*;
    use rustls::pki_types::pem::PemObject;
    use rustls::pki_types::{CertificateDer, PrivateKeyDer};
    use std::io::Write;
    use std::net::TcpListener;
    use std::os::unix::fs::PermissionsExt;
    use std::path::{Path, PathBuf};
    use std::sync::Arc;
    use std::sync::atomic::{AtomicU64, Ordering};

    fn scratch() -> PathBuf {
        static N: AtomicU64 = AtomicU64::new(0);
        let dir = std::env::temp_dir().join(format!(
            "mw-github-app-{}-{}",
            std::process::id(),
            N.fetch_add(1, Ordering::SeqCst)
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700)).unwrap();
        dir.canonicalize().unwrap()
    }

    /// A self-signed P-256 certificate for 127.0.0.1, or None without `openssl`.
    fn certificate(dir: &Path, name: &str, extra: &[&str]) -> Option<()> {
        let key = dir.join(format!("{name}.key"));
        let pem = dir.join(format!("{name}.pem"));
        let mut args = vec![
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-sha256",
            "-subj",
            "/CN=millwright-test",
            "-addext",
            "basicConstraints=critical,CA:FALSE",
        ];
        args.extend_from_slice(extra);
        let ok = std::process::Command::new("openssl")
            .args(&args)
            .arg("-keyout")
            .arg(&key)
            .arg("-out")
            .arg(&pem)
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status()
            .is_ok_and(|s| s.success());
        if !ok {
            eprintln!("skipped: no openssl");
            return None;
        }
        for path in [&key, &pem] {
            std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600)).unwrap();
        }
        Some(())
    }

    fn der(dir: &Path, name: &str) -> CertificateDer<'static> {
        CertificateDer::from_pem_file(dir.join(format!("{name}.pem"))).unwrap()
    }

    /// Serve one TLS connection: read until the request ends, answer `reply`, and return what
    /// arrived.
    fn serve(
        dir: &Path,
        name: &str,
        reply: Vec<u8>,
        http: bool,
    ) -> (u16, std::thread::JoinHandle<Vec<u8>>) {
        let chain = vec![der(dir, name)];
        let key = PrivateKeyDer::from_pem_file(dir.join(format!("{name}.key"))).unwrap();
        let provider = Arc::new(operator::ring());
        let config = rustls::ServerConfig::builder_with_provider(provider)
            .with_safe_default_protocol_versions()
            .unwrap()
            .with_no_client_auth()
            .with_single_cert(chain, key)
            .unwrap();
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = std::thread::spawn(move || {
            let (mut socket, _) = listener.accept().unwrap();
            socket
                .set_read_timeout(Some(std::time::Duration::from_secs(10)))
                .unwrap();
            let mut connection = rustls::ServerConnection::new(Arc::new(config)).unwrap();
            let mut stream = rustls::Stream::new(&mut connection, &mut socket);
            let mut got = Vec::new();
            let mut buffer = [0u8; 4096];
            loop {
                let done = if http {
                    got.windows(4)
                        .position(|w| w == b"\r\n\r\n")
                        .is_some_and(|end| {
                            let head = String::from_utf8_lossy(&got[..end]).to_lowercase();
                            let length = head
                                .lines()
                                .find_map(|l| l.strip_prefix("content-length: "))
                                .map_or(0, |n| n.trim().parse::<usize>().unwrap());
                            got.len() >= end + 4 + length
                        })
                } else {
                    got.contains(&b'\n')
                };
                if done {
                    break;
                }
                match stream.read(&mut buffer) {
                    Ok(0) | Err(_) => break,
                    Ok(n) => got.extend_from_slice(&buffer[..n]),
                }
            }
            let _ = stream.write_all(&reply);
            let _ = stream.flush();
            stream.conn.send_close_notify();
            let _ = stream.conn.complete_io(stream.sock);
            got
        });
        (port, handle)
    }

    fn http(status: &str, body: &[u8]) -> Vec<u8> {
        let mut out = format!(
            "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n",
            body.len()
        )
        .into_bytes();
        out.extend_from_slice(body);
        out
    }

    fn origin(dir: &Path, port: u16) -> Origin {
        Origin {
            base: format!("https://127.0.0.1:{port}"),
            roots: vec![ureq::tls::Certificate::from_der(der(dir, "server").as_ref()).to_owned()],
        }
    }

    #[test]
    fn api_sends_the_http_client_request() {
        let dir = scratch();
        if certificate(
            &dir,
            "server",
            &["-days", "2", "-addext", "subjectAltName=IP:127.0.0.1"],
        )
        .is_none()
        {
            return;
        }
        let app = json!({"repository": "octo/widgets"});
        let body = json!({"title": "é"});
        let r = request(&app, "POST", "/issues", Some(&body), "TOKEN").unwrap();
        let (port, server) = serve(&dir, "server", http("201 Created", b"{\"id\": 5}"), true);
        assert_eq!(send(&r, &origin(&dir, port)).unwrap(), json!({"id": 5}));
        let got = String::from_utf8(server.join().unwrap()).unwrap();
        let (head, sent) = got.split_once("\r\n\r\n").unwrap();
        let mut lines = head.lines();
        assert_eq!(
            lines.next(),
            Some("POST /repos/octo/widgets/issues HTTP/1.1")
        );
        let mut headers: Vec<String> = lines.map(str::to_lowercase).collect();
        headers.sort();
        assert_eq!(
            headers,
            [
                "accept-encoding: identity",
                "accept: application/vnd.github+json",
                "authorization: bearer token",
                "content-length: 18",
                "content-type: application/json",
                format!("host: 127.0.0.1:{port}").as_str(),
                "user-agent: millwright",
            ]
        );
        assert_eq!(sent, "{\"title\":\"\\u00e9\"}");
    }

    #[test]
    fn api_reports_status_size_and_parse_failures() {
        let dir = scratch();
        if certificate(
            &dir,
            "server",
            &["-days", "2", "-addext", "subjectAltName=IP:127.0.0.1"],
        )
        .is_none()
        {
            return;
        }
        let app = json!({"repository": "octo/widgets"});
        let r = request(&app, "GET", "", None, "TOKEN").unwrap();
        for (reply, code) in [
            (http("404 Not Found", b"{}"), "http_404"),
            (http("200 OK", b""), "github_unavailable"),
            (http("200 OK", b"NaN"), "github_unavailable"),
            (http("200 OK", &vec![b' '; (4 << 20) + 1]), "oversize"),
        ] {
            let (port, server) = serve(&dir, "server", reply, true);
            assert_eq!(send(&r, &origin(&dir, port)).unwrap_err().code, code);
            let got = server.join().unwrap();
            assert!(got.starts_with(b"GET /repos/octo/widgets HTTP/1.1\r\n"));
            assert!(
                !String::from_utf8_lossy(&got)
                    .to_lowercase()
                    .contains("content-length")
            );
        }
        // A certificate the platform does not trust: refused before any request.
        let (port, server) = serve(&dir, "server", http("200 OK", b"{}"), true);
        let untrusted = Origin {
            base: format!("https://127.0.0.1:{port}"),
            roots: Vec::new(),
        };
        assert_eq!(send(&r, &untrusted).unwrap_err().code, "github_unavailable");
        assert!(server.join().unwrap().is_empty());
        // http.client refuses spaces and non-ASCII targets before connecting.
        let bad = request(&app, "GET", "/a b", None, "TOKEN").unwrap();
        assert_eq!(
            send(&bad, &origin(&dir, 9)).unwrap_err().code,
            "github_unavailable"
        );
    }

    #[test]
    fn readable_targets_go_to_python_when_read_differently() {
        assert!(readable_target("/repos/octo/widgets/issues?state=all&page=2").is_ok());
        assert!(readable_target("/repos/octo/widgets/a b").is_ok()); // refused by both later
        assert_eq!(
            readable_target("/repos/octo/widgets/a#b").unwrap_err().code,
            mw_store::FALLBACK
        );
    }

    /// An operator directory as `gateway_remote.identity` and the operator leave it.
    fn operator_dir(dir: &Path, port: u16, pin: &str) -> String {
        let operator = dir.join("operator");
        std::fs::create_dir(&operator).unwrap();
        std::fs::set_permissions(&operator, std::fs::Permissions::from_mode(0o700)).unwrap();
        let config = json!({
            "kind": "mtls", "address": "127.0.0.1", "port": port,
            "certificate": std::fs::read_to_string(dir.join(format!("{pin}.pem"))).unwrap(),
            "subject": "controller-1",
        });
        let write = |name: &str, data: &[u8]| {
            let path = operator.join(name);
            std::fs::write(&path, data).unwrap();
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600)).unwrap();
        };
        write("gateway.json", config.to_string().as_bytes());
        write(
            "client.pem",
            &std::fs::read(dir.join("client.pem")).unwrap(),
        );
        write(
            "client.key",
            &std::fs::read(dir.join("client.key")).unwrap(),
        );
        operator.join("gateway.json").to_string_lossy().into_owned()
    }

    #[test]
    fn gateway_exchanges_one_pinned_frame() {
        let dir = scratch();
        let ip = ["-days", "2", "-addext", "subjectAltName=IP:127.0.0.1"];
        if certificate(&dir, "server", &ip).is_none() {
            return;
        }
        certificate(&dir, "client", &["-days", "2"]).unwrap();
        certificate(&dir, "other", &ip).unwrap();
        let expires = now() + 3600;
        let answer = format!(
            "{{\"ok\": true, \"result\": {{\"token\": \"ghs_abc\", \"expires\": {expires}, \"x\": 1}}}}\n"
        );
        let (port, server) = serve(&dir, "server", answer.into_bytes(), false);
        let path = operator_dir(&dir, port, "server");
        let identity = gateway(&path, None).unwrap();
        assert_eq!(identity.as_str().map(str::len), Some(64));
        let request = json!({"op": "github-token", "operation": "op1", "github": {"a": 1},
                             "permissions": {"issues": "read"}, "project": "demo",
                             "instance": "i-1", "identity": identity});
        let result = gateway(&path, Some(request.clone())).unwrap();
        assert_eq!(
            result,
            json!({"token": "ghs_abc", "expires": expires, "x": 1})
        );
        let frame = server.join().unwrap();
        assert_eq!(
            String::from_utf8(frame).unwrap(),
            "{\"request\":{\"github\":{\"a\":1},\"instance\":\"i-1\",\"op\":\"github-token\",\
             \"operation\":\"op1\",\"permissions\":{\"issues\":\"read\"},\"project\":\"demo\"},\
             \"subject\":\"controller-1\"}\n"
        );
        // A changed identity is refused before any connection.
        let changed = py::merge(&request, json!({"identity": "0".repeat(64)}));
        assert_eq!(
            gateway(&path, Some(changed)).unwrap_err().code,
            "gateway_identity_changed"
        );
        // The policy-expiring reply, and replies that are not a usable credential.
        for (reply, code) in [
            (
                "{\"ok\": false, \"reason\": \"gateway_github_policy_expiring\"}\n".to_string(),
                "github_policy_expiring",
            ),
            (
                format!(
                    "{{\"ok\": 1, \"result\": {{\"token\": \"t\", \"expires\": {expires}}}}}\n"
                ),
                "github_credential_unavailable",
            ),
            (
                format!(
                    "{{\"ok\": true, \"result\": {{\"token\": \"t\", \"expires\": {}}}}}\n",
                    now()
                ),
                "github_credential_unavailable",
            ),
            (
                format!(
                    "{{\"ok\": true, \"result\": {{\"token\": \"a b\", \"expires\": {expires}}}}}\n"
                ),
                "github_credential_unavailable",
            ),
            (
                "{\"ok\": false, \"ok\": false}\n".to_string(),
                "github_credential_unavailable",
            ),
            (
                "{\"ok\": false}".to_string(),
                "github_credential_unavailable",
            ),
            (
                "{\"ok\": NaN}\n".to_string(),
                "github_credential_unavailable",
            ),
        ] {
            let (port, server) = serve(&dir, "server", reply.into_bytes(), false);
            let config = Path::new(&path);
            let mut data: Value = serde_json::from_slice(&std::fs::read(config).unwrap()).unwrap();
            data["port"] = json!(port);
            std::fs::write(config, data.to_string()).unwrap();
            let identity = gateway(&path, None).unwrap();
            let request = py::merge(&request, json!({"identity": identity}));
            assert_eq!(gateway(&path, Some(request)).unwrap_err().code, code);
            server.join().unwrap();
        }
        // A gateway presenting another certificate than the pinned one.
        std::fs::remove_dir_all(dir.join("operator")).unwrap();
        let (port, server) = serve(&dir, "server", b"{}\n".to_vec(), false);
        let path = operator_dir(&dir, port, "other");
        let identity = gateway(&path, None).unwrap();
        let request = py::merge(&request, json!({"identity": identity}));
        assert_eq!(
            gateway(&path, Some(request)).unwrap_err().code,
            "github_credential_unavailable"
        );
        assert!(server.join().unwrap().is_empty());
        // An operator directory others can read.
        std::fs::set_permissions(dir.join("operator"), std::fs::Permissions::from_mode(0o750))
            .unwrap();
        assert_eq!(
            gateway(&path, None).unwrap_err().code,
            "github_credential_unavailable"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }
}
