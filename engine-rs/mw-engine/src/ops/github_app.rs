//! Port of `engine/github_app.py`: bind one GitHub App installation to an enrolled repository.
//! Owner operations only.
//!
//! Never contacts GitHub without a credential from the gateway. The gateway exchange
//! (`scripts/gateway_host.py`, `gateway_remote.py`, `factory_common.py`) and `knowledge` are not
//! in Rust yet, so every path that reaches them is `pending`. The HTTPS
//! transport of `api` is also pending: Python uses `http.client` with the system trust store, and a
//! Rust TLS client is a separate decision. `request` builds the exact request Python sends.

use super::Owner;
use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, Store, now, require, safe};
use serde_json::{Map, Value, json};
use std::collections::HashMap;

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
    let (Some("github"), Some(external)) = (
        get(ticket, "source", &none)?.as_str(),
        external.as_str().map(str::to_string),
    ) else {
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
            py::eq(&json!(key), get(ticket, "dedup", &none)?)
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

/// An installation may serve several repositories. The binding grants govern token issuance.
pub fn installation_pin(config: &Value, _grants: &Value) -> Result<Map<String, Value>, Error> {
    if !has(config, "installation_permissions")? {
        return Ok(Map::new());
    }
    Err(crate::pending("gateway_github.installation_allows"))
}

/// The trust anchor and subject belong to the controller operator. No project lookup.
pub fn gateway(_path: &str, _request: Option<Value>) -> Result<Value, Error> {
    Err(crate::pending("factory_common.private"))
}

/// The per-Context token cache, `vars(c)["_github_tokens"]`. Only `gateway` fills it, and gateway is
/// pending, so every Rust request starts and stays with an empty cache, as a fresh Python Context.
/// When gateway lands, this becomes a field of the request's Store.
fn cached(_c: &Store, _key: &str) -> Option<Value> {
    None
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
        let reply = gateway(
            item(app, "gateway")?.as_str().unwrap_or_default(),
            Some(json!({
                "op": "github-token", "operation": item(app, "operation")?,
                "github": item(app, "github")?, "permissions": wanted, "project": project,
                "instance": c.instance, "identity": item(app, "identity")?,
            })),
        )?;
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
    let headers = vec![
        ("Authorization", format!("Bearer {auth}")),
        ("Accept", "application/vnd.github+json".to_string()),
        ("User-Agent", "Millwright".to_string()),
        ("Content-Type", "application/json".to_string()),
    ];
    let data = match body {
        Some(b) => Some(
            canonical(b)
                .map_err(|_| Error::new("github_unavailable", ""))?
                .into_bytes(),
        ),
        None => None,
    };
    let repository = item(app, "repository")?
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))?;
    Ok(Request {
        host: "api.github.com",
        timeout_seconds: 20,
        method: method.to_string(),
        target: format!("/repos/{repository}{path}"),
        headers,
        body: data,
    })
}

/// `api`'s path check, before any credential is requested.
pub fn path_allowed(method: &str, path: &str) -> bool {
    matches!(method, "GET" | "POST" | "PUT" | "PATCH")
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
    let auth = token(c, app, permissions)?;
    let _request = request(app, method, path, body, &auth)?;
    Err(crate::pending("github_app.api HTTPS transport"))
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
    let primary = py::eq(get(&p, "tracker", &Value::Null)?, &json!(ident));
    let hosted = match args.get("hosted") {
        Some(h) => py::truthy(h),
        None => primary,
    };
    let syncing = has(&a["actions"], "sync")?;
    if hosted {
        require(
            (primary || !py::truthy(get(&p, "tracker", &Value::Null)?)) && syncing,
            "authority_conflict",
            "",
        )?;
        scope.insert("hosted".into(), json!(true));
    } else {
        require(!primary, "authority_conflict", "")?;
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
        let mut updated = None;
        if py::truthy(&hosted) {
            let project = c.need_value("project", item(app, "project")?)?;
            let tracker = get(&project, "tracker", &Value::Null)?.clone();
            if !py::eq(&tracker, &json!(ident)) {
                require(!py::truthy(&tracker), "authority_conflict", "")?;
                let Value::String(pid) = item(&project, "id")? else {
                    return Err(Error::raised("TypeError"));
                };
                let root = c.home.join("intelligence");
                let rel = format!("{pid}/project/{pid}.md");
                let page = root.join(&rel);
                let verified = !page.is_symlink()
                    && page.is_file()
                    && page_read_text(&page)? == super::knowledge::page_text("project", &project)?
                    && super::knowledge::git(
                        &root,
                        &["status", "--porcelain", "--", rel.as_str()],
                    )?
                    .is_empty();
                require(verified, "unverified_manifest", "")?;
                let rev = item(&project, "rev")?.as_i64().ok_or_else(|| {
                    Error::new(mw_store::FALLBACK, "non-integer project revision")
                })?;
                let data = py::merge(&project, json!({"tracker": ident}));
                let data = data.as_object().cloned().unwrap_or_default();
                updated = Some(c.put("project", pid, &data, Some(rev))?);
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
        }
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
        if let Some(updated) = updated.filter(py::truthy) {
            super::knowledge::curate(c, "project", &updated, None)?;
        }
    }
    Ok(())
}

/// `Path.read_text()`: UTF-8 with universal newlines.
fn page_read_text(page: &std::path::Path) -> Result<String, Error> {
    let raw = std::fs::read(page).map_err(|e| py::os_error(&e))?;
    let text = String::from_utf8(raw).map_err(|_| Error::raised("UnicodeDecodeError"))?;
    Ok(text.replace("\r\n", "\n").replace('\r', "\n"))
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
            && path.starts_with(&format!("{base}/")),
        "github_target_changed",
        "",
    )?;
    let mut suffix = path[base.len()..].to_string();
    let label = get(&app, "label", &Value::Null)?.clone();
    let actions = item(&app, "actions")?;
    let Some(body) = body else {
        require(
            matches!(method, None | Some("GET"))
                && has(actions, "sync")?
                && suffix.starts_with("/issues?"),
            "github_denied",
            "",
        )?;
        if py::truthy(&label) {
            let text = label.as_str().ok_or_else(|| Error::raised("TypeError"))?;
            suffix.push_str(&format!("&labels={}", quote(text)));
        }
        return api(c, &app, "GET", &suffix, &json!({"issues": "read"}), None);
    };
    require(matches!(method, None | Some("POST")), "github_denied", "")?;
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
            ("DELETE", "/x", false),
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
