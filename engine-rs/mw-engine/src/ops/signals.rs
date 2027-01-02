//! Port of `engine/signals.py`: narrow provider transports, tracker reconciliation and durable
//! signal disposition.
//!
//! Every function it calls in another module is in Rust. Operations reached through `c.call`
//! (`ticket.submit`, `decision.answer`, `ontology.search`, `release.rollback`) run through
//! `crate::call`, which hands the request to Python while their owners are not ported. Where such a
//! call could follow a network request (`sync`, `relay`, `chat.receive`, `signals.accept`), the path
//! first checks that the call is served (`needs`), so a fallback never follows an external effect.
//! `send` likewise hands the request to Python before it commits the effect reservation whenever
//! the provider request could not be made here (`http_ready`).
//!
//! `http` follows `urllib.request` with no proxy and no redirects over `ureq` and rustls, as
//! `ops.rs` does for the credential broker (PORTING.md "HTTPS client"). Known differences, which
//! show only once the request is under way and so cannot go to Python: a credential with Latin-1 letters or control
//! characters other than tab (Python sends it in the Authorization header, the HTTP crate refuses
//! it: unavailable without a request), a response body Python parses into values Rust
//! cannot hold (NaN, integers past 64 bits, lone surrogates, UTF-16 or UTF-32: unavailable), a
//! `Retry-After` past 2^62 seconds (held at 2^62), and one with trailing spaces (the HTTP parser
//! trims them, so seconds are read where Python waits 60). A URL the two clients would read differently
//! (an unusual port, host or path character) goes to Python before any request (`http_ready`).

use super::Owner;
use super::embedded_context::casefold;
use super::{github_app, publisher_recovery, ticket_investigation};
use crate::py;
use crate::pylib::re::Regex;
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Store, now, require, safe};
use serde_json::{Map, Value, json};
use std::cmp::Ordering;
use std::sync::LazyLock;

pub const OWNER: Owner = Owner {
    module: "signals",
    ops: &[
        "integrations.plan",
        "integrations.configure",
        "integrations.status",
        "integrations.discover",
        "integrations.remove",
        "integrations.sync",
        "integrations.handoff",
        "integrations.test",
        "integrations.send",
        "effects.reconcile",
        "signals.accept",
        "signals.local",
        "signals.batch",
        "chat.receive",
        "chat.notify",
    ],
    // `ticket.submit`, `decision.answer`, `ontology.search` and `release.rollback` are reached with
    // `crate::call`; each path that could reach one after a network request checks `needs` first
    // (see the module header), so listing them here would only keep every operation with Python.
    calls: &[],
    handle,
};

pub const CHAT: &[&str] = &["slack", "telegram", "teams"];
pub const TRACKERS: &[&str] = &["github", "linear", "jira"];
pub const OBS: &[&str] = &[
    "cloudwatch",
    "datadog",
    "dynatrace",
    "newrelic",
    "posthog",
    "sentry",
    "generic",
];
pub const ACTIONS: &[&str] = &[
    "read",
    "intake",
    "sync",
    "chat",
    "evidence",
    "notify",
    "issue",
    "pr",
    "check",
    "review",
    "deployment",
    "actions",
    "contain",
    "relay",
];

static NONE: Value = Value::Null;
static SENSITIVE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)(bearer |password[=:]|secret://|ghp_|(?<![a-z0-9])sk-|@everyone|<!)")
});
static REPOSITORY: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\w.-]+/[\w.-]+"));
static MARKER: LazyLock<Regex> = LazyLock::new(|| Regex::new("mw-([a-f0-9]{64})"));
static ADVISORY: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"CVE-[0-9]{4}-[0-9]{4,91}"));

/// A failure of `http`, with the `retry` attribute Python attaches to a rate-limit error.
#[derive(Debug, Clone)]
pub struct Failed {
    pub error: Error,
    pub retry: i64,
}

impl From<Error> for Failed {
    fn from(error: Error) -> Self {
        Failed { error, retry: 0 }
    }
}

// ---- Python value helpers -------------------------------------------------------------------

fn at<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::at(d, key)
}

/// `d.get(key)`.
fn get<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::get(d, key, &NONE)
}

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn canon(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

/// A string operand of `+`: TypeError for anything else.
fn text(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

/// `safe(v)` for any value.
fn safe_v(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => {
            safe(s)?;
            Ok(s.clone())
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

/// A record ID taken from stored data: Python binds it as is; only text IDs occur here.
fn key_of(v: &Value) -> Result<&str, Error> {
    v.as_str()
        .ok_or_else(|| Error::new(FALLBACK, "record id is not text"))
}

fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

/// `x in ("a", "b")` for a tuple of strings: equality, never hashing.
fn one_of(v: &Value, options: &[&str]) -> bool {
    v.as_str().is_some_and(|s| options.contains(&s))
}

/// `x in {"a", "b"}` for a set of strings: unhashable values raise TypeError.
fn in_set(v: &Value, options: &[&str]) -> Result<bool, Error> {
    py::hashable(v)?;
    Ok(one_of(v, options))
}

/// `dict(base, **updates)`.
fn with(base: &Value, updates: Value) -> Value {
    py::merge(base, updates)
}

/// `c.get(kind, id, default)` for an ID value.
fn record(c: &Store, kind: &str, id: &Value) -> Result<Option<Value>, Error> {
    c.get_value(kind, id)
}

fn record_or(c: &Store, kind: &str, id: &Value, default: Value) -> Result<Value, Error> {
    Ok(c.get_value(kind, id)?.unwrap_or(default))
}

/// `c.put(kind, id, data, expected)`.
fn put(
    c: &Store,
    kind: &str,
    id: &str,
    data: &Value,
    expected: Option<i64>,
) -> Result<Value, Error> {
    let empty = Map::new();
    c.put(kind, id, data.as_object().unwrap_or(&empty), expected)
}

/// `c.put(kind, id, data, expected)` with any `expected` value: Python compares it with `==`.
fn put_expected(
    c: &Store,
    kind: &str,
    id: &str,
    data: &Value,
    expected: &Value,
) -> Result<Value, Error> {
    if expected.is_null() {
        return put(c, kind, id, data, None);
    }
    let rev = c
        .get(kind, id)?
        .and_then(|v| v["rev"].as_i64())
        .unwrap_or(0);
    let want = if py::eq(&json!(rev), expected) {
        rev
    } else {
        rev + 1
    };
    put(c, kind, id, data, Some(want))
}

/// `int(x)` for a JSON value.
fn py_int(v: &Value) -> Result<i64, Error> {
    match v {
        Value::Bool(b) => Ok(i64::from(*b)),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                Ok(i)
            } else if n.is_u64() {
                Err(Error::new(FALLBACK, "integer outside 64 bits"))
            } else {
                let f = n.as_f64().unwrap_or(f64::NAN);
                if f.is_nan() {
                    Err(Error::raised("ValueError"))
                } else if f.is_infinite() {
                    Err(Error::raised("OverflowError"))
                } else if f.trunc().abs() < 9.2e18 {
                    Ok(f.trunc() as i64)
                } else {
                    Err(Error::new(FALLBACK, "integer outside 64 bits"))
                }
            }
        }
        Value::String(s) => int_text(s),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `int(s)` for a string: surrounding whitespace, a sign, and decimal digits with single
/// underscores between them.
fn int_text(s: &str) -> Result<i64, Error> {
    let s = py::strip(s);
    let (negative, body) = match s.chars().next() {
        Some('-') => (true, &s[1..]),
        Some('+') => (false, &s[1..]),
        _ => (false, s),
    };
    let mut value: i128 = 0;
    let mut previous_digit = false;
    let mut any = false;
    for ch in body.chars() {
        if ch == '_' {
            if !previous_digit {
                return Err(Error::raised("ValueError"));
            }
            previous_digit = false;
            continue;
        }
        let Some(d) = crate::pylib::text::digit(ch) else {
            return Err(Error::raised("ValueError"));
        };
        value = value * 10 + i128::from(d);
        if value > i128::from(i64::MAX) + 1 {
            return Err(Error::new(FALLBACK, "integer outside 64 bits"));
        }
        previous_digit = true;
        any = true;
    }
    if !any || !previous_digit {
        return Err(Error::raised("ValueError"));
    }
    let value = if negative { -value } else { value };
    i64::try_from(value).map_err(|_| Error::new(FALLBACK, "integer outside 64 bits"))
}

/// `a > b` with Python's ordering.
fn gt(a: &Value, b: &Value) -> Result<bool, Error> {
    Ok(py::ordering(a, b)? == Ordering::Greater)
}

/// `set(items)` as a list of distinct values (hash equality), TypeError for unhashable items.
fn distinct(items: Vec<Value>) -> Result<Vec<Value>, Error> {
    let mut out: Vec<Value> = Vec::new();
    for item in items {
        py::hashable(&item)?;
        if !out.iter().any(|x| py::eq(x, &item)) {
            out.push(item);
        }
    }
    Ok(out)
}

/// `item in some_set` for a list of distinct hashable values.
fn member(items: &[Value], item: &Value) -> Result<bool, Error> {
    py::hashable(item)?;
    Ok(items.iter().any(|x| py::eq(x, item)))
}

/// `a.split("/", 1)[1]` for a value Python expects to be a string.
fn after_slash(v: &Value) -> Result<String, Error> {
    let s = v.as_str().ok_or_else(|| Error::raised("AttributeError"))?;
    match s.split_once('/') {
        Some((_, rest)) => Ok(rest.to_string()),
        None => Err(Error::raised("IndexError")),
    }
}

/// `except (Error, KeyError, ValueError, TypeError[, AttributeError])`: anything but a fallback
/// to Python and the exception classes the handler does not name.
fn caught(e: &Error, attribute: bool) -> bool {
    if e.code == FALLBACK {
        return false;
    }
    e.exception.is_none()
        || py::raised(e, "KeyError")
        || py::raised(e, "ValueError")
        || py::raised(e, "TypeError")
        || (attribute && py::raised(e, "AttributeError"))
}

/// `getattr(e, "code", default)`.
fn code_of(e: &Error, default: &str) -> String {
    if e.exception.is_some() {
        default.to_string()
    } else {
        e.code.clone()
    }
}

/// Every operation a path may reach through `c.call` must be served here before it makes a
/// network request; otherwise the whole request goes to Python first.
fn needs(ops: &[&str]) -> Result<(), Error> {
    for op in ops {
        if !super::served(op) {
            return Err(crate::unserved(op));
        }
    }
    Ok(())
}

// ---- URLs ------------------------------------------------------------------------------------

/// `urllib.parse.quote(str(x), safe="")`.
pub fn quote(x: &Value) -> String {
    github_app::quote(&py::str(x))
}

/// The parts of `urllib.parse.urlsplit(url)` the module reads.
#[derive(Debug, Clone, PartialEq)]
pub struct Split {
    pub scheme: String,
    pub netloc: String,
    pub path: String,
    pub query: String,
    pub fragment: String,
}

impl Split {
    fn userinfo(&self) -> (Option<&str>, Option<&str>) {
        match self.netloc.rsplit_once('@') {
            Some((info, _)) => match info.split_once(':') {
                Some((user, password)) => (Some(user), Some(password)),
                None => (Some(info), None),
            },
            None => (None, None),
        }
    }

    pub fn username(&self) -> Option<&str> {
        self.userinfo().0
    }

    pub fn password(&self) -> Option<&str> {
        self.userinfo().1
    }

    /// `.port`: None without one, ValueError when it is no number from 0 to 65535.
    pub fn port(&self) -> Result<Option<u16>, Error> {
        let hostinfo = self
            .netloc
            .rsplit_once('@')
            .map_or(self.netloc.as_str(), |x| x.1);
        let port = match hostinfo.split_once('[') {
            Some((_, bracketed)) => bracketed.split_once(']').map_or("", |x| x.1),
            None => hostinfo,
        };
        let Some((_, port)) = port.split_once(':') else {
            return Ok(None);
        };
        if port.is_empty() {
            return Ok(None);
        }
        // `int(port)` accepts ASCII digits only here: Python 3.14 checks `port.isascii()` and
        // `port.isdigit()` first.
        if !port.bytes().all(|b| b.is_ascii_digit()) {
            return Err(Error::raised("ValueError"));
        }
        // Digits beyond u64 are past 65535 as well.
        port.parse::<u64>()
            .ok()
            .and_then(|n| u16::try_from(n).ok())
            .map(Some)
            .ok_or_else(|| Error::raised("ValueError"))
    }

    /// `.hostname`.
    pub fn hostname(&self) -> Option<String> {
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
            Some((host, zone)) => format!("{}%{zone}", crate::pylib::text::lower(host)),
            None => crate::pylib::text::lower(hostname),
        })
    }
}

/// `urllib.parse.urlsplit(url)` (Python 3.14). A netloc with brackets or non-ASCII characters
/// needs checks Rust does not reproduce (IP address and NFKC validation): FALLBACK, which callers
/// reach only before any effect, or for stored origins that Python already accepted (`lenient`).
pub fn urlsplit(url: &str, lenient: bool) -> Result<Split, Error> {
    let url = url.trim_start_matches(|c: char| c <= ' ');
    let mut url: String = url
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    let mut scheme = String::new();
    if let Some(i) = url.find(':') {
        let first = url.chars().next().unwrap_or(' ');
        if i > 0
            && first.is_ascii_alphabetic()
            && url[..i]
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.'))
        {
            scheme = url[..i].to_ascii_lowercase();
            url = url[i + 1..].to_string();
        }
    }
    let mut netloc = String::new();
    if url.starts_with("//") {
        let rest = &url[2..];
        let end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
        netloc = rest[..end].to_string();
        url = rest[end..].to_string();
        let (open, close) = (netloc.contains('['), netloc.contains(']'));
        if open != close {
            return Err(Error::raised("ValueError"));
        }
        if open && !lenient {
            return Err(Error::new(FALLBACK, "bracketed host"));
        }
    }
    let mut fragment = String::new();
    if let Some((before, after)) = url.split_once('#') {
        fragment = after.to_string();
        url = before.to_string();
    }
    let mut query = String::new();
    let mut path = url.clone();
    if let Some((before, after)) = url.split_once('?') {
        query = after.to_string();
        path = before.to_string();
    }
    if !netloc.is_ascii() && !lenient {
        return Err(Error::new(FALLBACK, "non-ASCII host"));
    }
    Ok(Split {
        scheme,
        netloc,
        path,
        query,
        fragment,
    })
}

// ---- Routes ----------------------------------------------------------------------------------

/// `set(actions) <= ACTIONS`.
fn actions_allowed(actions: &Value) -> Result<bool, Error> {
    let items = py::iterate(actions)?;
    for item in &items {
        py::hashable(item)?;
    }
    Ok(items.iter().all(|x| one_of(x, ACTIONS)))
}

const ROUTE_KEYS: &[&str] = &[
    "project",
    "provider",
    "credential",
    "signing",
    "target",
    "channel",
    "members",
    "actions",
    "creator",
    "hosted",
    "interval",
    "auth",
    "preference",
    "nonproduction",
    "source",
    "cost",
    "audience",
    "service",
    "ticket",
    "thread",
    "repo",
];

pub fn plan(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let p = c.need_value("project", at(a, "project")?)?;
    let id = safe_v(at(a, "id")?)?;
    let provider = at(a, "provider")?.clone();
    let known = in_set(&provider, CHAT)? || in_set(&provider, TRACKERS)? || in_set(&provider, OBS)?;
    require(known && actions_allowed(at(a, "actions")?)?, "provider", "")?;
    let provider = provider.as_str().unwrap_or_default().to_string();
    let origin = match get(a, "origin")? {
        Value::Null if !a.as_object().is_some_and(|m| m.contains_key("origin")) => String::new(),
        Value::String(s) => s.trim_end_matches('/').to_string(),
        _ => return Err(Error::raised("AttributeError")),
    };
    if !origin.is_empty() {
        let u = urlsplit(&origin, false)?;
        let hostname = u.hostname();
        require(
            !(u.username().is_some_and(|s| !s.is_empty())
                || u.password().is_some_and(|s| !s.is_empty())
                || !u.query.is_empty()
                || !u.fragment.is_empty())
                && hostname.is_some()
                && (u.scheme == "https"
                    || (hostname.as_deref() == Some("127.0.0.1") && u.scheme == "http")),
            "insecure_origin",
            "",
        )?;
    }
    let empty = json!("");
    let target = py::get(a, "target", &empty)?.clone();
    if provider == "github" {
        let s = target.as_str().ok_or_else(|| Error::raised("TypeError"))?;
        require(
            REPOSITORY.fullmatch(s).is_some() && !s.contains(".."),
            "repository",
            "",
        )?;
    }
    let auth = get(a, "auth")?.clone();
    require(
        auth != "github-app" && c.get("github_app", &id)?.is_none_or(|g| !py::truthy(&g)),
        "github_binding_conflict",
        "",
    )?;
    if auth == "public" {
        require(
            provider == "github"
                && origin == "https://api.github.com"
                && py::eq(at(a, "actions")?, &json!(["sync"]))
                && !py::truthy(get(a, "credential")?),
            "public_read_only",
            "",
        )?;
    }
    if provider == "linear" || provider == "jira" {
        safe_v(&target)?;
    }
    if CHAT.contains(&provider.as_str()) {
        require(
            py::truthy(&target) && py::truthy(get(a, "members")?) && py::truthy(get(a, "channel")?),
            "chat_scope",
            "",
        )?;
        let decisions = json!("decisions");
        require(
            one_of(
                py::get(a, "preference", &decisions)?,
                &["decisions", "digest", "off"],
            ),
            "preference",
            "",
        )?;
    }
    if py::truthy(get(a, "hosted")?) {
        let ok =
            TRACKERS.contains(&provider.as_str()) && py::within(at(a, "actions")?, &json!("sync"))?;
        require(ok, "authority_conflict", "")?;
        let this = json!({"id": id, "provider": provider, "origin": origin, "target": target});
        super::trackers::single(c, &p, &this)?;
    }
    if let Some(repo) = a.as_object().and_then(|m| m.get("repo")) {
        let ok = TRACKERS.contains(&provider.as_str()) && py::within(at(&p, "mirrors")?, repo)?;
        require(
            ok,
            "route_repository",
            "repo names the repository of this project that the issue list belongs to.",
        )?;
    }
    let mut route = Map::new();
    for k in ROUTE_KEYS {
        if let Some(v) = a.as_object().and_then(|m| m.get(*k)) {
            route.insert((*k).to_string(), v.clone());
        }
    }
    let local = json!("local");
    let manual = json!("manual");
    let unknown = json!("unknown");
    route.insert("id".into(), json!(id));
    route.insert("origin".into(), json!(origin));
    route.insert("enabled".into(), json!(get(a, "consent")? == &json!(true)));
    route.insert("creator".into(), py::get(a, "creator", &local)?.clone());
    route.insert("owned".into(), json!(true));
    route.insert(
        "disclosure".into(),
        json!("minimized event metadata and explicit actions only"),
    );
    route.insert("delay".into(), py::get(a, "interval", &manual)?.clone());
    route.insert("cost".into(), py::get(a, "cost", &unknown)?.clone());
    let old = c.get("route", &id)?;
    require(
        old.as_ref()
            .is_none_or(|o| !py::truthy(py::get_or(o, "replaced_by", &NONE))),
        "route_retired",
        "",
    )?;
    if provider == "github" {
        let previous = old.clone().unwrap_or_else(|| json!({}));
        for (k, v) in github_app::issue_scope(&p, a, &previous)? {
            route.insert(k, v);
        }
    } else {
        let m = a.as_object();
        require(
            !m.is_some_and(|m| m.contains_key("issue_ownership") || m.contains_key("label")),
            "github_issues_only",
            "",
        )?;
    }
    let route = Value::Object(route);
    if let Some(old) = &old {
        let same = [
            "project", "provider", "origin", "target", "source", "channel", "hosted",
        ]
        .iter()
        .all(|k| py::eq(py::get_or(old, k, &NONE), py::get_or(&route, k, &NONE)));
        require(
            same,
            "route_identity",
            "Choose a fresh ID for a different destination or authority.",
        )?;
    }
    require(
        one_of(&route["creator"], &["local", "tracker", "evidence"]),
        "creator",
        "",
    )?;
    if py::truthy(get(a, "source")?) {
        let source = at(a, "source")?;
        for other in c.all("route")? {
            if !py::eq(at(&other, "id")?, &json!(id))
                && py::truthy(at(&other, "enabled")?)
                && py::eq(at(&other, "project")?, at(&p, "id")?)
                && py::eq(get(&other, "source")?, source)
            {
                require(
                    at(&other, "creator")? == "evidence" || route["creator"] == "evidence",
                    "duplicate_creator",
                    "",
                )?;
            }
        }
    }
    if py::truthy(get(a, "interval")?) {
        let interval = at(a, "interval")?;
        require(
            py::ordering(interval, &json!(10))? != Ordering::Less,
            "rate",
            "",
        )?;
    }
    Ok(route)
}

pub fn save_route(c: &mut Store, route: &Value, expected: &Value) -> Result<Value, Error> {
    let ident = key_of(at(route, "id")?)?.to_string();
    let old = c.get("route", &ident)?;
    let saved = put_expected(c, "route", &ident, route, expected)?;
    if let Some(old) = old.filter(py::truthy) {
        let sync = json!("sync");
        if at(&old, "provider")? == "github"
            && py::within(at(&old, "actions")?, &sync)?
            && (!py::within(at(route, "actions")?, &sync)?
                || !py::eq(get(&old, "label")?, get(route, "label")?))
        {
            // Keep stable source IDs. No prior snapshot can prove membership in the new selection.
            put(
                c,
                "sync",
                &ident,
                &json!({"complete": false, "reason": "issue_scope_changed"}),
                None,
            )?;
            for link in c.all("source")? {
                if at(&link, "route")? == &json!(ident) {
                    let ticket = c.need_value("ticket", at(&link, "ticket")?)?;
                    let id = key_of(at(&ticket, "id")?)?.to_string();
                    put(
                        c,
                        "ticket",
                        &id,
                        &with(&ticket, json!({"dispute": true})),
                        None,
                    )?;
                }
            }
        }
    }
    Ok(saved)
}

// ---- Provider requests -----------------------------------------------------------------------

/// `ops.secret(c, ref, action, project)`.
fn secret(
    c: &mut Store,
    reference: &Value,
    action: &str,
    project: &Value,
) -> Result<String, Error> {
    super::ops::secret(c, reference, &json!(action), project, &Value::Null, false)
}

/// Whether `http` can make this route's request for `path` here; `send` asks before it commits
/// its reservation, so a request that cannot be made in Rust goes to Python first.
fn http_ready(r: &Value, path: &str) -> Result<(), Error> {
    if !(py::truthy(at(r, "enabled")?) && py::truthy(at(r, "origin")?)) {
        // `http` refuses the route before any request.
        return Ok(());
    }
    if py::truthy(get(r, "github_app")?) {
        return github_app::readable_target(path);
    }
    let url = format!("{}{}", py::str(at(r, "origin")?), path);
    match transport::prepare(&url) {
        Err(e) if e.code == FALLBACK => Err(e),
        _ => Ok(()),
    }
}

pub fn http(
    c: &mut Store,
    r: &Value,
    path: &str,
    body: Option<&Value>,
    key: Option<&str>,
    method: Option<&str>,
) -> Result<Value, Failed> {
    #[cfg(test)]
    if let Some(answer) = fake::reply(path, body, method) {
        return answer.map_err(Failed::from);
    }
    require(
        py::truthy(at(r, "enabled")?) && py::truthy(at(r, "origin")?) && path.starts_with('/'),
        "disabled",
        "",
    )?;
    let mut headers: Vec<(String, String)> = vec![
        ("Accept".into(), "application/json".into()),
        ("Content-Type".into(), "application/json".into()),
        ("User-Agent".into(), "Millwright/1".into()),
    ];
    if py::truthy(get(r, "github_app")?) {
        return Ok(github_app::tracker(c, r, path, body, method)?);
    }
    let mut path = path.to_string();
    if get(r, "auth")? == "public" {
        let readable = at(r, "provider")? == "github"
            && at(r, "origin")? == "https://api.github.com"
            && body.is_none()
            && matches!(method, None | Some("GET"))
            && crate::pylib::re::Regex::new(&format!(
                r"/repos/{}/issues(\?.*|/\d+(/comments\?per_page=100(&page=\d+)?)?)",
                super::delivery::re_escape(text(at(r, "target")?)?)
            ))
            .fullmatch(&path)
            .is_some();
        require(readable, "public_read_only", "")?;
        headers[0].1 = "application/vnd.github+json".into();
    } else {
        let reference = at(r, "credential")?.clone();
        let action = format!("integration:{}", text(at(r, "id")?)?);
        let project = at(r, "project")?.clone();
        let token = secret(c, &reference, &action, &project)?;
        if at(r, "provider")? == "telegram" && path.starts_with("/bot/") {
            path = format!("/bot{}{}", github_app::quote(&token), &path[4..]);
        } else {
            let auth = get(r, "auth")?;
            py::hashable(auth)?;
            let scheme = match auth.as_str() {
                Some("raw") => "",
                Some("basic") => "Basic ",
                _ => "Bearer ",
            };
            headers.push(("Authorization".into(), format!("{scheme}{token}")));
        }
    }
    if let Some(key) = key.filter(|k| !k.is_empty()) {
        headers.push(("Idempotency-Key".into(), key.to_string()));
    }
    let url = format!("{}{}", text(at(r, "origin")?)?, path);
    let data = match body {
        Some(b) => Some(canon(b)?.into_bytes()),
        None => None,
    };
    let method = method
        .map(str::to_string)
        .unwrap_or_else(|| if data.is_some() { "POST" } else { "GET" }.to_string());
    transport::send(&transport::Request {
        url,
        method,
        headers,
        data,
    })
}

/// One tracker row: `(key, revision, title, closed, priority, body, *fact)`. With facts, also its
/// status or labels and whether somebody outside the team opened it.
#[derive(Debug, Clone)]
pub struct Row {
    pub key: Value,
    pub revision: Value,
    pub title: Value,
    pub closed: bool,
    pub priority: Value,
    pub body: Value,
    pub fact: Option<Value>,
}

impl Row {
    fn value(&self) -> Value {
        let mut row = vec![
            self.key.clone(),
            self.revision.clone(),
            self.title.clone(),
            json!(self.closed),
            self.priority.clone(),
            self.body.clone(),
        ];
        row.extend(self.fact.clone());
        Value::Array(row)
    }
}

fn rows_value(rows: &[Row]) -> Value {
    Value::Array(rows.iter().map(Row::value).collect())
}

/// `x.get(k) or default`.
fn get_or_default(x: &Value, key: &str, default: Value) -> Result<Value, Error> {
    let v = get(x, key)?;
    Ok(if py::truthy(v) { v.clone() } else { default })
}

/// `FIXED`: the words for an issue that was done.
const FIXED: [&str; 9] = [
    "done",
    "fixed",
    "complete",
    "completed",
    "resolved",
    "closed",
    "released",
    "deployed",
    "shipped",
];

/// `.casefold()` of a value that has to be text.
fn text_of(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("AttributeError"))
}

/// `tracked(c, r, facts=False)`: every issue. With facts, also its status or labels, whether
/// somebody outside opened it, and whether it was done.
pub fn tracked(c: &mut Store, r: &Value, facts: bool) -> Result<Vec<Row>, Failed> {
    let provider = at(r, "provider")?.clone();
    let target = at(r, "target")?.clone();
    let mut cursor = Value::Null;
    let mut rows: Vec<Row> = Vec::new();
    let mut seen: Vec<Value> = Vec::new();
    for page in 1..101 {
        if provider == "github" {
            let mut path = format!(
                "/repos/{}/issues?state=all&sort=created&direction=asc&per_page=100&page={page}",
                py::str(&target)
            );
            let label = get(r, "label")?.clone();
            if py::truthy(&label) && !py::truthy(get(r, "github_app")?) {
                path.push_str(&format!("&labels={}", quote(&label)));
            }
            let data = http(c, r, &path, None, None, None)?;
            let Value::Array(items) = &data else {
                return Err(Error::new("invalid_page", "").into());
            };
            for x in items {
                require(x.is_object(), "invalid_page", "")?;
                if x.as_object()
                    .is_some_and(|m| m.contains_key("pull_request"))
                {
                    continue;
                }
                require(
                    one_of(at(x, "state")?, &["open", "closed"]),
                    "invalid_page",
                    "",
                )?;
                if py::truthy(&label) {
                    let mut any = false;
                    for item in py::iterate(at(x, "labels")?)? {
                        if let Some(Value::String(name)) =
                            item.as_object().and_then(|m| m.get("name"))
                        {
                            let wanted = label
                                .as_str()
                                .ok_or_else(|| Error::raised("AttributeError"))?;
                            if casefold(name) == casefold(wanted) {
                                any = true;
                                break;
                            }
                        }
                    }
                    if !any {
                        continue;
                    }
                }
                let key = json!(py::str(at(x, "number")?));
                let revision = at(x, "updated_at")?.clone();
                let title = at(x, "title")?.clone();
                let closed = at(x, "state")? == "closed";
                let body = get_or_default(x, "body", json!(""))?;
                let fact = if facts {
                    let finished =
                        closed && !one_of(get(x, "state_reason")?, &["not_planned", "duplicate"]);
                    let mut marks = Vec::new();
                    for item in py::iterate(at(x, "labels")?)? {
                        marks.push(at(&item, "name")?.clone());
                    }
                    let user = get_or_default(x, "user", json!({}))?;
                    let author = get(&user, "login")?.clone();
                    let association = get(x, "author_association")?;
                    let outside = !one_of(association, &["OWNER", "MEMBER", "COLLABORATOR"]);
                    Some(
                        json!({"finished": finished, "marks": marks, "author": author,
                                "default": false, "outside": outside}),
                    )
                } else {
                    None
                };
                rows.push(Row {
                    key,
                    revision,
                    title,
                    closed,
                    priority: json!(0),
                    body,
                    fact,
                });
            }
            if items.len() < 100 {
                return Ok(rows);
            }
        } else if provider == "linear" {
            let query = format!(
                "query($id:String!,$after:String){{team(id:$id){{{}issues(first:100,after:$after){{nodes{{id title description updatedAt priority {}}} pageInfo{{hasNextPage endCursor}}}}}}}}",
                if facts {
                    "defaultIssueState{name} "
                } else {
                    ""
                },
                if facts {
                    "state{name type} externalUserCreator{id}"
                } else {
                    "state{type}"
                },
            );
            let body = json!({"query": query, "variables": {"id": target, "after": cursor}});
            let answer = http(c, r, "/graphql", Some(&body), None, None)?;
            let team = at(at(&answer, "data")?, "team")?.clone();
            let default = get(
                &get_or_default(&team, "defaultIssueState", json!({}))?,
                "name",
            )?
            .clone();
            let data = at(&team, "issues")?.clone();
            let info = at(&data, "pageInfo")?.clone();
            require(
                at(&data, "nodes")?.is_array() && at(&info, "hasNextPage")?.is_boolean(),
                "invalid_page",
                "",
            )?;
            for x in py::iterate(at(&data, "nodes")?)? {
                let state = at(at(&x, "state")?, "type")?.clone();
                require(
                    one_of(
                        &state,
                        &[
                            "triage",
                            "backlog",
                            "unstarted",
                            "started",
                            "completed",
                            "canceled",
                        ],
                    ),
                    "unsupported_tracker_state",
                    "",
                )?;
                let key = at(&x, "id")?.clone();
                let revision = at(&x, "updatedAt")?.clone();
                let title = at(&x, "title")?.clone();
                let closed = one_of(&state, &["completed", "canceled"]);
                let priority = py::sub(&json!(5), &get_or_default(&x, "priority", json!(5))?)?;
                let body = get_or_default(&x, "description", json!(""))?;
                let fact = if facts {
                    let name = at(at(&x, "state")?, "name")?.clone();
                    let outside = py::truthy(get(&x, "externalUserCreator")?);
                    let default = py::eq(&name, &default);
                    Some(json!({"finished": state == "completed", "marks": [name],
                                "author": null, "outside": outside, "default": default,
                                "triage": state == "triage"}))
                } else {
                    None
                };
                rows.push(Row {
                    key,
                    revision,
                    title,
                    closed,
                    priority,
                    body,
                    fact,
                });
            }
            if !py::truthy(at(&info, "hasNextPage")?) {
                return Ok(rows);
            }
            cursor = at(&info, "endCursor")?.clone();
        } else {
            let mut query = json!({
                "jql": format!("project = \"{}\" ORDER BY created ASC", py::str(&target)),
                "fields": if facts {
                    json!(["summary", "updated", "status", "priority", "description", "creator", "reporter", "resolution"])
                } else {
                    json!(["summary", "updated", "status", "priority", "description"])
                },
                "maxResults": 100,
            });
            if py::truthy(&cursor) {
                query["nextPageToken"] = cursor.clone();
            }
            let data = http(c, r, "/rest/api/3/search/jql", Some(&query), None, None)?;
            let last = py::get(&data, "isLast", &json!(false))?.clone();
            require(
                at(&data, "issues")?.is_array() && last.is_boolean(),
                "invalid_page",
                "",
            )?;
            for x in py::iterate(at(&data, "issues")?)? {
                let f = at(&x, "fields")?.clone();
                let state = at(at(at(&f, "status")?, "statusCategory")?, "key")?.clone();
                require(
                    one_of(&state, &["new", "indeterminate", "done"]),
                    "unsupported_tracker_state",
                    "",
                )?;
                let priority = get_or_default(&f, "priority", json!({}))?;
                require(priority.is_object(), "invalid_page", "")?;
                let key = at(&x, "key")?.clone();
                let revision = at(&f, "updated")?.clone();
                let title = at(&f, "summary")?.clone();
                let closed = state == "done";
                let level = py_int(py::get(&priority, "id", &json!(0))?)?;
                let priority = json!(
                    level
                        .checked_neg()
                        .ok_or_else(|| Error::new(FALLBACK, "integer outside 64 bits"))?
                );
                let body = json!(canon(get(&f, "description")?)?);
                let fact = if facts {
                    // "Won't Do" or "Canceled" says that somebody decided against it. Projects
                    // have names of their own, so an unknown one counts as that too. Either of
                    // the two may be the only one that says it.
                    let finished = closed && {
                        let status = text_of(at(at(&f, "status")?, "name")?)?;
                        let resolution = get_or_default(&f, "resolution", json!({}))?;
                        let said = get_or_default(&resolution, "name", json!("Done"))?;
                        let said = text_of(&said)?;
                        [casefold(status), casefold(said)]
                            .iter()
                            .all(|w| FIXED.contains(&w.as_str()))
                    };
                    let name = at(at(&f, "status")?, "name")?.clone();
                    let mut outside = false;
                    for who in ["creator", "reporter"] {
                        let person = get_or_default(&f, who, json!({}))?;
                        if py::eq(get(&person, "accountType")?, &json!("customer")) {
                            outside = true;
                            break;
                        }
                    }
                    Some(
                        json!({"finished": finished, "marks": [name], "author": null,
                                "default": null, "outside": outside}),
                    )
                } else {
                    None
                };
                rows.push(Row {
                    key,
                    revision,
                    title,
                    closed,
                    priority,
                    body,
                    fact,
                });
            }
            if get(&data, "isLast")? == &json!(true) {
                return Ok(rows);
            }
            cursor = get(&data, "nextPageToken")?.clone();
        }
        if provider != "github" {
            let ok = match &cursor {
                Value::String(s) => !py::strip(s).is_empty() && !member(&seen, &cursor)?,
                _ => false,
            };
            require(ok, "pagination_gap", "")?;
            seen.push(cursor.clone());
        }
    }
    Err(Error::new("page_budget", "").into())
}

/// `reword(c, r, sent, b)`: bring the factory's own part of a pull request's text up to date. What
/// people wrote around it stays.
///
/// It reads before it writes, and the same text twice changes nothing. So a lost answer needs only
/// another try.
pub fn reword(c: &mut Store, r: &Value, sent: &Value, b: &Value) -> Result<Value, Error> {
    if at(sent, "state")? != "delivered" {
        return Ok(sent.clone()); // Nobody knows yet whether it was opened.
    }
    c.checkpoint()?; // The push is settled, whatever becomes of the text.
    let outcome = (|| -> Result<Value, Error> {
        let number = get(sent, "number")?.clone();
        require(number.is_i64() || number.is_u64(), "number_unknown", "")?;
        let path = format!("/repos/{}/pulls/{number}", text(at(r, "target")?)?);
        let live = http(c, r, &path, None, None, None).map_err(|f| f.error)?;
        let body = at(&live, "body")?;
        let body = if py::truthy(body) {
            body.clone()
        } else {
            json!("")
        };
        require(
            py::eq(at(&live, "number")?, &number) && body.is_string(),
            "invalid_response",
            "",
        )?;
        let page = text(&body)?;
        let mark = format!(" mw-{}", text(at(sent, "id")?)?);
        // `str.find` and `str.rfind` give -1 for nothing; `text[-1:end]` is then empty.
        let end = page.find(&mark);
        let start = end.and_then(|e| page[..e].rfind("{\"claims\":"));
        let (Some(start), Some(end)) = (start, end) else {
            return Err(Error::new("changed_by_hand", ""));
        };
        if matches!(
            py::json::loads_str(&page[start..end]),
            Err(py::json::Loads::Invalid(_))
        ) {
            return Err(Error::new("changed_by_hand", ""));
        }
        let wanted = format!(
            "{}{}{}",
            &page[..start],
            clean(at(b, "body")?, 5000)?,
            &page[end..]
        );
        if wanted != page {
            http(
                c,
                r,
                &path,
                Some(&json!({"body": wanted})),
                None,
                Some("PATCH"),
            )
            .map_err(|f| f.error)?;
        }
        let mut kept = Map::new();
        for (k, v) in sent.as_object().into_iter().flatten() {
            if k != "reason" {
                kept.insert(k.clone(), v.clone());
            }
        }
        Ok(with(
            &Value::Object(kept),
            json!({"text": "current", "fingerprint": dig(b)?}),
        ))
    })();
    let result = match outcome {
        Ok(v) => v,
        Err(e) if py::is_error(&e) || py::raised(&e, "KeyError") || py::raised(&e, "TypeError") => {
            let code = if py::is_error(&e) {
                e.code
            } else {
                "invalid_response".into()
            };
            with(sent, json!({"text": "outdated", "reason": code}))
        }
        Err(e) => return Err(e),
    };
    if py::eq(&result, sent) {
        return Ok(sent.clone());
    }
    put(
        c,
        "effect",
        text(at(sent, "id")?)?,
        &result,
        at(sent, "rev")?.as_i64(),
    )
}

pub fn clean(text: &Value, limit: usize) -> Result<String, Error> {
    let ok = match text {
        Value::String(s) => {
            py::len(s) < 5000
                && !SENSITIVE.is_match(s)
                && !super::delivery_checks::inside_a_word(s.as_bytes())
        }
        _ => false,
    };
    require(ok, "sensitive", "")?;
    let joined = py::split(text.as_str().unwrap_or_default()).join(" ");
    Ok(py::slice(&joined, None, Some(limit as i64)))
}

const LEFT_OUT: &str = "[title left out, it seems to hold a credential ";
pub(crate) const NO_TITLE: &str = "[no title]";

/// `heading(title)`: the title of one ticket. One that is blank or seems to hold a credential gets
/// a note, and stops no other ticket.
pub(crate) fn heading(title: &Value) -> Result<String, Error> {
    let Value::String(raw) = title else {
        return Err(Error::new("invalid_page", ""));
    };
    match clean(title, 500) {
        Ok(t) if t.is_empty() => Ok(NO_TITLE.to_string()),
        Ok(t) => Ok(t),
        // `except Error`: core errors only, never a fallback to Python.
        Err(e) if e.exception.is_none() && e.code != mw_store::FALLBACK => {
            Ok(format!("{LEFT_OUT}{}]", &dig(&json!(raw))?[..12]))
        }
        Err(e) => Err(e),
    }
}

/// `same_title(kept, title)`: whether an unchanged issue explains the title kept here. Which
/// titles get a note depends on the rules of each version. `kept` is already `kept or NO_TITLE`.
fn same_title(kept: &Value, title: &Value) -> Result<bool, Error> {
    let shown = heading(title)?;
    let note = format!("{LEFT_OUT}{}]", &dig(title)?[..12]);
    let Value::String(raw) = title else {
        return Err(Error::raised("AttributeError"));
    };
    let joined: String = py::split(raw).join(" ").chars().take(500).collect();
    let none = json!(NO_TITLE);
    let kept = if py::truthy(kept) { kept } else { &none };
    Ok([shown, note, joined]
        .iter()
        .any(|t| py::eq(kept, &json!(t))))
}

/// `stands_in(title)`: whether this is exactly such a note. A real title may begin with the same
/// words.
pub(crate) fn stands_in(title: &Value) -> bool {
    let Some(t) = title.as_str() else {
        return false;
    };
    t == NO_TITLE
        || t.strip_prefix(LEFT_OUT)
            .and_then(|rest| rest.strip_suffix(']'))
            .is_some_and(|h| {
                h.len() == 12
                    && h.bytes()
                        .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
            })
}

/// `t["title"] or NO_TITLE`.
fn titled(t: &Value) -> Result<Value, Error> {
    let title = at(t, "title")?;
    Ok(if py::truthy(title) {
        title.clone()
    } else {
        json!(NO_TITLE)
    })
}

/// Detect overlapping issue numbers, including a bridge to the same named repository.
///
/// A match is a reason to stop, never permission to trust another connector.
pub fn github_links(c: &Store, route: &Value) -> Result<Vec<Value>, Error> {
    let mut routes: Vec<Value> = Vec::new();
    let host = |x: &Value| -> Result<Option<String>, Error> {
        Ok(urlsplit(text(at(x, "origin")?)?, true)?.hostname())
    };
    for r in c.all("route")? {
        if !(at(&r, "provider")? == "github" && py::eq(at(&r, "project")?, at(route, "project")?)) {
            continue;
        }
        let fold = |x: &Value| -> Result<String, Error> {
            Ok(casefold(
                at(x, "target")?
                    .as_str()
                    .ok_or_else(|| Error::raised("AttributeError"))?,
            ))
        };
        if fold(&r)? != fold(route)? {
            continue;
        }
        let bridged = py::eq(at(&r, "origin")?, at(route, "origin")?)
            || host(route)?.as_deref() == Some("127.0.0.1")
            || host(&r)?.as_deref() == Some("127.0.0.1");
        if bridged {
            let id = at(&r, "id")?.clone();
            py::hashable(&id)?;
            if !routes.iter().any(|x| py::eq(x, &id)) {
                routes.push(id);
            }
        }
    }
    let mut out = Vec::new();
    for s in c.all("source")? {
        if member(&routes, at(&s, "route")?)? {
            out.push(s);
        }
    }
    Ok(out)
}

/// Retire a dedicated reader without granting authority or importing unrelated issues.
pub fn handoff(c: &mut Store, r: &Value, a: &Value) -> Result<Value, Error> {
    let keys_ok = a.as_object().is_some_and(|m| {
        m.keys()
            .all(|k| matches!(k.as_str(), "from_route" | "id" | "approve"))
    });
    require(
        c.actor == c.role && c.role == "owner" && keys_ok,
        "denied",
        "",
    )?;
    let prior = c.need("route", &safe_v(at(a, "from_route")?)?)?;
    let compatible = (|| -> Result<bool, Error> {
        Ok(!py::eq(at(&prior, "id")?, at(r, "id")?)
            && at(&prior, "provider")? == "github"
            && at(r, "provider")? == "github"
            && py::eq(at(&prior, "project")?, at(r, "project")?)
            && casefold(text_attr(at(&prior, "target")?)?)
                == casefold(text_attr(at(r, "target")?)?)
            && py::truthy(get(&prior, "owned")?)
            && !py::truthy(get(&prior, "github_app")?)
            && !py::truthy(get(&prior, "hosted")?)
            && !py::truthy(get(&prior, "replaced_by")?)
            && py::eq(at(&prior, "actions")?, &json!(["sync"]))
            && py::truthy(at(r, "enabled")?)
            && py::within(at(r, "actions")?, &json!("sync"))?
            && !py::within(at(r, "actions")?, &json!("relay"))?
            && (py::eq(at(&prior, "origin")?, at(r, "origin")?)
                || (urlsplit(text(at(&prior, "origin")?)?, true)?
                    .hostname()
                    .as_deref()
                    == Some("127.0.0.1")
                    && py::truthy(get(r, "github_app")?))))
    })()?;
    require(compatible, "incompatible_handoff", "")?;
    let links = github_links(c, r)?;
    let prior_id = at(&prior, "id")?.clone();
    let moving: Vec<Value> = links
        .iter()
        .filter(|s| s.get("route").is_some_and(|x| py::eq(x, &prior_id)))
        .cloned()
        .collect();
    for s in &links {
        at(s, "route")?;
    }
    let mut occupied: Vec<Value> = Vec::new();
    for s in &links {
        if !py::eq(at(s, "route")?, &prior_id) {
            occupied.push(json!(after_slash(at(s, "external")?)?));
        }
    }
    require(!moving.is_empty(), "no_issue_links", "")?;
    let rows = tracked(c, r, false).map_err(|f| f.error)?;
    let mut current: Vec<(Value, Row)> = Vec::new();
    for row in &rows {
        py::hashable(&row.key)?;
        match current.iter_mut().find(|(k, _)| py::eq(k, &row.key)) {
            Some(entry) => entry.1 = row.clone(),
            None => current.push((row.key.clone(), row.clone())),
        }
    }
    require(current.len() == rows.len(), "overlap", "")?;
    let mut changes: Vec<Value> = Vec::new();
    let project = at(r, "project")?.clone();
    let mut ordered = moving.clone();
    for s in &ordered {
        at(s, "external")?;
    }
    sort_values(&mut ordered, |s| s["external"].clone())?;
    for link in &ordered {
        let number = json!(after_slash(at(link, "external")?)?);
        let found = current
            .iter()
            .find(|(k, _)| py::eq(k, &number))
            .map(|x| x.1.clone());
        require(
            found.is_some() && !member(&occupied, &number)?,
            "handoff_membership",
            "",
        )?;
        let row = found.unwrap_or_else(|| unreachable!());
        let ticket = c.need_value("ticket", at(link, "ticket")?)?;
        let external = at(link, "external")?;
        let matches = (|| -> Result<bool, Error> {
            let dedup = dig(&json!([project, external]))?;
            Ok(!py::truthy(get(&ticket, "attempt")?)
                && py::eq(at(&ticket, "project")?, &project)
                && py::eq(at(link, "id")?, &json!(dedup))
                && py::eq(&json!(dedup), at(&ticket, "dedup")?)
                && py::eq(at(&ticket, "external")?, external)
                && py::eq(
                    external,
                    &json!(format!(
                        "{}/{}",
                        text(&prior_id)?,
                        number.as_str().unwrap_or_default()
                    )),
                )
                && py::eq(&row.revision, at(link, "revision")?)
                && py::eq(at(link, "revision")?, at(&ticket, "tracker_revision")?)
                && same_title(&titled(&ticket)?, &row.title)?
                && py::eq(&json!(row.closed), at(&ticket, "external_closed")?)
                && py::eq(&row.priority, at(&ticket, "priority")?)
                && py::eq(&json!(dig(&row.body)?), get(link, "body_hash")?))
        })()?;
        require(matches, "handoff_mismatch", "")?;
        changes.push(json!({
            "number": number, "ticket": at(&ticket, "id")?, "ticket_rev": at(&ticket, "rev")?,
            "source": at(link, "id")?, "source_rev": at(link, "rev")?, "revision": row.revision,
        }));
    }
    let proposal = json!({
        "instance": c.instance, "project": project, "repository": at(r, "target")?,
        "from_route": prior_id, "from_rev": at(&prior, "rev")?, "destination": at(r, "id")?,
        "destination_rev": at(r, "rev")?, "transfers": changes,
        "effect": "Retire the previous reader, preserve tickets and require a fresh sync.",
    });
    let approval = dig(&proposal)?;
    if !a.as_object().is_some_and(|m| m.contains_key("approve")) {
        return Ok(with(&proposal, json!({"plan_sha256": approval})));
    }
    require(
        at(a, "approve")? == &json!(approval),
        "handoff_plan_changed",
        "",
    )?;
    let rid = text(at(r, "id")?)?.to_string();
    for item in &changes {
        let link = c.need_value("source", at(item, "source")?)?;
        let ticket = c.need_value("ticket", at(item, "ticket")?)?;
        let external = format!("{rid}/{}", text(at(item, "number")?)?);
        let key = dig(&json!([project, external]))?;
        put(
            c,
            "source",
            &key,
            &with(&link, json!({"route": rid, "external": external})),
            Some(0),
        )?;
        let ticket_rev = at(item, "ticket_rev")?;
        put_expected(
            c,
            "ticket",
            key_of(at(&ticket, "id")?)?,
            &with(&ticket, json!({"external": external, "dedup": key})),
            ticket_rev,
        )?;
        // Signed alerts may still carry the historic external ID.
        let link_id = key_of(at(&link, "id")?)?.to_string();
        put(
            c,
            "source_alias",
            &link_id,
            &json!({"ticket": at(&ticket, "id")?, "replacement": external}),
            Some(0),
        )?;
        c.delete("source", &link_id)?;
    }
    let prior_key = key_of(&prior_id)?.to_string();
    put_expected(
        c,
        "route",
        &prior_key,
        &with(&prior, json!({"enabled": false, "replaced_by": rid})),
        at(&prior, "rev")?,
    )?;
    put(
        c,
        "sync",
        &prior_key,
        &json!({"complete": false, "reason": "route_retired"}),
        None,
    )?;
    put(
        c,
        "sync",
        &rid,
        &json!({"complete": false, "reason": "sync_required"}),
        None,
    )?;
    put(c, "tracker_handoff", &approval, &proposal, Some(0))
}

/// A string attribute receiver (`x.casefold()`): AttributeError for anything else.
fn text_attr(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("AttributeError"))
}

/// `sorted(items, key=key)` raising TypeError where Python cannot order two keys.
fn sort_values(items: &mut [Value], key: impl Fn(&Value) -> Value) -> Result<(), Error> {
    for i in 1..items.len() {
        py::ordering(&key(&items[i - 1]), &key(&items[i]))?;
    }
    py::sort_by_key(items, key);
    Ok(())
}

pub fn sync(c: &mut Store, r: &Value, open_only: bool) -> Result<Value, Error> {
    require(
        py::within(at(r, "actions")?, &json!("sync"))? && py::truthy(at(r, "enabled")?),
        "denied",
        "",
    )?;
    // `ticket.submit` may follow the provider's pages.
    needs(&["ticket.submit"])?;
    let rid = key_of(at(r, "id")?)?.to_string();
    let mut snapshot = false;
    let rule = super::ticket_start::watched(c, at(r, "project")?)?;
    let outcome = sync_pages(c, r, &rid, open_only, &mut snapshot, rule.as_ref());
    let (e, retry) = match outcome {
        Ok(v) => return Ok(v),
        Err(f) => (f.error, f.retry),
    };
    if !caught(&e, false) {
        return Err(e);
    }
    if snapshot {
        execute(c, "ROLLBACK TO tracker_snapshot")?;
        execute(c, "RELEASE tracker_snapshot")?;
    }
    let previous = record_or(c, "sync", &json!(rid), json!({}))?;
    let failures = py::add(py::get(&previous, "failures", &json!(0))?, &json!(1))?;
    let n = py_int(&failures)?;
    let backoff = 3600i64.min(1i64 << n.clamp(0, 11));
    let mut record = Map::new();
    record.insert("complete".into(), json!(false));
    if open_only {
        record.insert("open_only".into(), json!(true));
    }
    record.insert("reason".into(), json!(code_of(&e, "invalid_page")));
    record.insert("failures".into(), failures);
    record.insert("retry".into(), json!(now() + retry.max(backoff)));
    put(c, "sync", &rid, &Value::Object(record), None)
}

fn execute(c: &Store, sql: &str) -> Result<(), Error> {
    c.db().execute_batch(sql).map_err(py::sql_error)
}

fn sync_pages(
    c: &mut Store,
    r: &Value,
    rid: &str,
    open_only: bool,
    snapshot: &mut bool,
    rule: Option<&Value>,
) -> Result<Value, Failed> {
    let mut rows = tracked(c, r, rule.is_some())?;
    execute(c, "SAVEPOINT tracker_snapshot")?;
    *snapshot = true;
    let keys = distinct(rows.iter().map(|x| x.key.clone()).collect())?;
    require(rows.len() == keys.len(), "overlap", "")?;
    let mut options = Map::new();
    if open_only {
        // Keep closing and reopening known issues. Filtering on the server loses closure evidence.
        let mut known = Vec::new();
        for s in c.all("source")? {
            if at(&s, "route")? == &json!(rid) {
                known.push(at(&s, "external")?.clone());
            }
        }
        let known = distinct(known)?;
        let count = rows.len();
        let mut kept = Vec::new();
        for x in rows {
            if !x.closed || member(&known, &json!(format!("{rid}/{}", text(&x.key)?)))? {
                kept.push(x);
            }
        }
        rows = kept;
        options.insert("open_only".into(), json!(true));
        options.insert("excluded_closed".into(), json!(count - rows.len()));
    }
    let project = at(r, "project")?.clone();
    if at(r, "provider")? == "github" {
        let mut taken = Vec::new();
        for s in github_links(c, r)? {
            if at(&s, "route")? != &json!(rid) {
                taken.push(json!(after_slash(at(&s, "external")?)?));
            }
        }
        let taken = distinct(taken)?;
        let mut clash = false;
        for row in &rows {
            if member(&taken, &row.key)? {
                clash = true;
                break;
            }
        }
        require(!clash, "github_handoff_required", "")?;
    }
    let mut seen: Vec<Value> = Vec::new();
    for row in &rows {
        let title = heading(&row.title)?;
        let rev = &row.revision;
        require(
            matches!(rev, Value::String(s) if !s.is_empty()),
            "source_revision",
            "",
        )?;
        let ext = format!("{rid}/{}", text(&row.key)?);
        if !seen.iter().any(|x| x == &json!(ext)) {
            seen.push(json!(ext));
        }
        let source = dig(&json!([project, ext]))?;
        let old = c.get("source", &source)?.unwrap_or_else(|| json!({}));
        require(
            py::le(py::get(&old, "revision", &json!(""))?, rev)?,
            "stale_source",
            "",
        )?;
        let old_truthy = py::truthy(&old);
        // An issue the factory opened for a ticket of its own, read for the first time.
        let (own, sent) = if old_truthy {
            (None, None)
        } else {
            let Value::String(body) = &row.body else {
                return Err(Error::raised("TypeError").into());
            };
            match super::ticket_issue::found(c, r, &row.key, body)? {
                Some((t, sent)) => (Some(t), Some(sent)),
                None => (None, None),
            }
        };
        let edited = match (&own, &sent) {
            (Some(t), Some(sent)) => {
                let Value::String(body) = &row.body else {
                    return Err(Error::raised("TypeError").into());
                };
                super::ticket_issue::edited(r, body, sent)?
                    || !py::eq(at(t, "title")?, &json!(title))
            }
            _ => false,
        };
        let mut t = if let (Some(t), Some(sent)) = (&own, &sent) {
            super::ticket_issue::connect(c, t, sent, &json!(ext))?
        } else if !old_truthy {
            crate::call(
                c,
                "ticket.submit",
                &json!({
                    "project": project, "title": title, "priority": row.priority,
                    "source": at(r, "provider")?, "external": ext, "dedup": source,
                    "tracker_revision": rev,
                }),
            )?
        } else {
            c.need_value("ticket", at(&old, "ticket")?)?
        };
        let body_hash = dig(&row.body)?;
        let again = old_truthy && py::truthy(get(&t, "external_closed")?) && !row.closed;
        if old_truthy && py::eq(at(&old, "revision")?, rev) {
            let same = same_title(&titled(&t)?, &row.title)?
                && py::eq(
                    py::get(&old, "body_hash", &json!(body_hash))?,
                    &json!(body_hash),
                )
                && py::eq(get(&t, "external_closed")?, &json!(row.closed))
                && py::eq(at(&t, "priority")?, &row.priority);
            require(same, "conflicting_revision", "")?;
        }
        // Preserve only the digest. Changes to free-form requirements need
        // reconciliation; text from the tracker cannot authorize work.
        let has_hash = old.as_object().is_some_and(|m| m.contains_key("body_hash"));
        let body_changed = edited
            || (old_truthy
                && !py::eq(get(&old, "body_hash")?, &json!(body_hash))
                && (has_hash || py::truthy(&row.body) || !py::eq(at(&old, "revision")?, rev)));
        let current = [
            at(&t, "title")?.clone(),
            at(&t, "priority")?.clone(),
            get(&t, "tracker_revision")?.clone(),
            get(&t, "external_closed")?.clone(),
            get(&t, "dispute")?.clone(),
        ];
        let wanted = [
            json!(title),
            row.priority.clone(),
            rev.clone(),
            json!(row.closed),
            json!(false),
        ];
        let differs = current.iter().zip(&wanted).any(|(a, b)| !py::eq(a, b));
        if differs || body_changed {
            // Before 1.40.52 a blank title was kept as it was. Its note is no other title.
            let changed = !py::eq(&titled(&t)?, &json!(title)) || row.closed || body_changed;
            // A new ticket takes its purpose from its title. A note stands there only until there
            // is a real one.
            let follow = stands_in(at(&t, "title")?) && py::eq(get(&t, "value")?, at(&t, "title")?);
            let value = if follow {
                json!(title)
            } else {
                get(&t, "value")?.clone()
            };
            let source_changed =
                py::truthy(get(&t, "source_changed")?) || ((old_truthy || edited) && changed);
            let version = py::add(
                py::get(&t, "version", &json!(0))?,
                &json!(i64::from(changed)),
            )?;
            let authorized = if changed {
                json!(false)
            } else {
                at(&t, "authorized")?.clone()
            };
            let id = key_of(at(&t, "id")?)?.to_string();
            let mut fields = json!({
                "title": title, "value": value, "priority": row.priority,
                "external_closed": row.closed,
                "tracker_revision": rev, "dispute": false,
            });
            // While an issue says what the factory wrote there, nobody has asked for anything else.
            let said = py::truthy(get(&t, "own_issue")?)
                && !body_changed
                && !t
                    .as_object()
                    .is_some_and(|m| m.contains_key("tracker_body_hash"));
            if !said {
                fields["tracker_body_hash"] = json!(body_hash);
            }
            fields["source_changed"] = json!(source_changed);
            fields["version"] = version;
            fields["authorized"] = authorized;
            t = put(c, "ticket", &id, &with(&t, fields), None)?;
        }
        let mut fact_now = row.fact.clone();
        if let Some(fact) = fact_now.as_mut()
            && py::truthy(get(&t, "own_issue")?)
        {
            // The factory's account may look like a stranger's. It opened this one.
            let marks = py::iterate(at(fact, "marks")?)?;
            let unmoved = super::ticket_voice::unmoved(c, &t, &marks)?;
            let m = fact
                .as_object_mut()
                .ok_or_else(|| Error::raised("AttributeError"))?;
            m.insert("outside".into(), json!(false));
            m.insert("own".into(), json!(true));
            m.insert("unmoved".into(), json!(unmoved));
        }
        let seen_now = match rule {
            Some(rule) => {
                let fact = fact_now
                    .clone()
                    .ok_or_else(|| Error::raised("IndexError"))?;
                let mut ours = |marks: &[Value]| super::ticket_voice::placed(c, &t, r, marks);
                Some(super::ticket_start::observe(
                    rule,
                    &old,
                    &json!(title),
                    &json!(body_hash),
                    &fact,
                    &mut ours,
                    row.closed,
                    again,
                )?)
            }
            None => None,
        };
        let noted_changed = seen_now
            .as_ref()
            .is_some_and(|seen| !py::eq(get(&old, "seen").unwrap_or(&NONE), seen));
        if !py::eq(get(&old, "revision")?, rev) || !has_hash || noted_changed {
            let mut data = json!({"route": rid, "revision": rev, "ticket": at(&t, "id")?,
                                  "external": ext, "body_hash": body_hash});
            if let Some(seen) = &seen_now {
                data["seen"] = seen.clone();
            }
            put(c, "source", &source, &data, None)?;
        }
        let hold = seen_now
            .as_ref()
            .is_some_and(|seen| py::truthy(get(seen, "hold").unwrap_or(&NONE)));
        super::ticket_start::mirror(c, &t, hold)?;
        let Value::String(body) = &row.body else {
            return Err(Error::raised("TypeError").into());
        };
        for marker in MARKER.findall(body) {
            if let Some(e) = c.get("effect", marker)?.filter(py::truthy)
                && at(&e, "route")? == &json!(rid)
                && at(&e, "action")? == "issue"
                && at(&e, "state")? == "uncertain"
            {
                put(
                    c,
                    "effect",
                    marker,
                    &with(&e, json!({"state": "delivered", "receipt": row.key})),
                    None,
                )?;
            }
        }
    }
    for link in c.all("source")? {
        if at(&link, "route")? == &json!(rid) && !member(&seen, at(&link, "external")?)? {
            let t = c.need_value("ticket", at(&link, "ticket")?)?;
            let id = key_of(at(&t, "id")?)?.to_string();
            put(c, "ticket", &id, &with(&t, json!({"dispute": true})), None)?;
        }
    }
    // A signed alert can precede the issue it references. Reconcile by scoped ID only.
    for signal in c.all("signal")? {
        if py::eq(at(&signal, "project")?, &project) && py::truthy(get(&signal, "pending_source")?)
        {
            let link = record(c, "source", at(&signal, "pending_source")?)?;
            if let Some(link) = link.filter(py::truthy)
                && at(&link, "route")? == &json!(rid)
                && member(&seen, at(&link, "external")?)?
            {
                let id = key_of(at(&signal, "id")?)?.to_string();
                let saved = put(
                    c,
                    "signal",
                    &id,
                    &with(
                        &signal,
                        json!({"ticket": at(&link, "ticket")?, "disposition": "linked",
                               "pending_source": null}),
                    ),
                    None,
                )?;
                ticket_investigation::linked(c, saved)?;
            }
        }
    }
    if let Some(rule) = rule
        && !py::eq(at(rule, "tickets")?, &json!("ask"))
    {
        super::ticket_start::first_read(c, rule, at(r, "id")?)?;
    }
    execute(c, "RELEASE tracker_snapshot")?;
    let mut record = json!({
        "complete": true, "count": seen.len(), "cursor": dig(&rows_value(&rows))?, "failures": 0,
    });
    for (k, v) in options {
        record[k.as_str()] = v;
    }
    Ok(put(c, "sync", rid, &record, None)?)
}

pub fn outbound(r: &Value, action: &str, b: &Value, key: &str) -> Result<(String, Value), Error> {
    let p = at(r, "provider")?.clone();
    let target = get(r, "target")?.clone();
    let marker = format!("mw-{key}");
    if action == "notify" {
        // Whoever answers has to see all of the question, and its number at the end.
        let text_ = clean(at(b, "text")?, 4000)?;
        let thread = get(b, "thread")?.clone();
        if p == "slack" {
            let mut payload = json!({"channel": at(r, "channel")?, "text": text_, "mrkdwn": false,
                                     "unfurl_links": false});
            if py::truthy(&thread) {
                payload["thread_ts"] = thread;
            }
            return Ok(("/api/chat.postMessage".into(), payload));
        }
        if p == "teams" {
            let path = format!(
                "/teams/{}/channels/{}/messages",
                quote(&target),
                quote(at(r, "channel")?)
            );
            let path = if py::truthy(&thread) {
                format!("{path}/{}/replies", quote(&thread))
            } else {
                path
            };
            return Ok((
                path,
                json!({"body": {"contentType": "text", "content": text_}}),
            ));
        }
        if p == "telegram" {
            let mut payload = json!({"chat_id": at(r, "channel")?, "text": text_});
            if py::truthy(&thread) {
                payload["message_thread_id"] = thread;
            }
            return Ok(("/bot/sendMessage".into(), payload));
        }
    }
    if action == "issue" {
        let title = clean(at(b, "title")?, 500)?;
        let empty = json!("");
        let mut detail = format!("{} {marker}", clean(py::get(b, "body", &empty)?, 500)?);
        if let Some(given) = b.as_object().and_then(|m| m.get("text")) {
            // With its lines, as in a comment.
            clean(given, 500)?;
            let raw = text(given)?;
            require(py::len(raw) <= 4500, "oversize", "")?;
            detail = format!("{raw}\n\n{marker}");
        }
        if p == "github" {
            let mut data = json!({"title": title, "body": detail});
            if py::truthy(get(r, "label")?) {
                data["labels"] = json!([at(r, "label")?]);
            }
            return Ok((format!("/repos/{}/issues", text(&target)?), data));
        }
        if p == "linear" {
            return Ok((
                "/graphql".into(),
                json!({
                    "query": "mutation($input:IssueCreateInput!){issueCreate(input:$input){success issue{id}}}",
                    "variables": {"input": {"teamId": target, "title": title, "description": detail}},
                }),
            ));
        }
        if p == "jira" {
            return Ok((
                "/rest/api/3/issue".into(),
                json!({"fields": {
                    "project": {"key": target},
                    "summary": title,
                    "issuetype": {"name": "Task"},
                    "description": {"type": "doc", "version": 1, "content": py::splitlines(&detail)
                        .into_iter()
                        .filter(|line| !line.is_empty())
                        .map(|line| json!({"type": "paragraph", "content": [{"type": "text", "text": line}]}))
                        .collect::<Vec<Value>>()},
                }}),
            ));
        }
    }
    if action == "comment" {
        // Keep the lines of a list. The marker shows later whether an unanswered request arrived.
        let given = at(b, "text")?;
        clean(given, 500)?;
        let raw = text(given)?;
        require(py::len(raw) <= 4500, "oversize", "")?;
        let body = format!("{raw}\n\n{marker}");
        let ident = at(b, "ticket")?;
        if p == "github" {
            let path = format!(
                "/repos/{}/issues/{}/comments",
                py::str(&target),
                py_int(ident)?
            );
            return Ok((path, json!({"body": body})));
        }
        if p == "linear" {
            return Ok((
                "/graphql".into(),
                json!({
                    "query": "mutation($input:CommentCreateInput!){commentCreate(input:$input){success comment{id}}}",
                    "variables": {"input": {"issueId": ident, "body": body}},
                }),
            ));
        }
        let Value::String(key) = ident else {
            return Err(Error::raised("TypeError"));
        };
        require(
            crate::pylib::re::Regex::new("[A-Za-z][A-Za-z0-9_]*-[0-9]+")
                .fullmatch(key)
                .is_some(),
            "invalid_ticket",
            "",
        )?;
        let lines: Vec<Value> = py::splitlines(&body)
            .into_iter()
            .filter(|line| !line.is_empty())
            .map(|line| json!({"type": "paragraph", "content": [{"type": "text", "text": line}]}))
            .collect();
        return Ok((
            format!("/rest/api/3/issue/{key}/comment"),
            json!({"body": {"type": "doc", "version": 1, "content": lines}}),
        ));
    }
    require(p == "github", "unsupported", "")?;
    let base = format!("/repos/{}", text(&target)?);
    match action {
        "pr" => {
            let title = clean(at(b, "title")?, 500)?;
            let head = at(b, "head")?.clone();
            let base_ref = at(b, "base")?.clone();
            let body = format!("{} {marker}", clean(at(b, "body")?, 5000)?);
            Ok((
                format!("{base}/pulls"),
                json!({"title": title, "head": head, "base": base_ref, "body": body}),
            ))
        }
        "check" => Ok((
            format!("{base}/check-runs"),
            json!({"name": "Millwright", "head_sha": at(b, "sha")?, "status": "completed",
                   "conclusion": at(b, "conclusion")?, "external_id": marker}),
        )),
        "review" => {
            let path = format!("{base}/pulls/{}/reviews", py_int(at(b, "number")?)?);
            let sha = at(b, "sha")?.clone();
            let body = format!("{} {marker}", clean(at(b, "body")?, 500)?);
            Ok((
                path,
                json!({"commit_id": sha, "event": "COMMENT", "body": body}),
            ))
        }
        "deployment" => {
            let nonproduction = get(r, "nonproduction")?;
            require(
                py::truthy(nonproduction) && py::eq(at(b, "environment")?, at(r, "nonproduction")?),
                "target",
                "",
            )?;
            Ok((
                format!("{base}/deployments"),
                json!({"ref": at(b, "sha")?, "environment": at(r, "nonproduction")?,
                       "description": marker, "auto_merge": false,
                       "production_environment": false}),
            ))
        }
        "actions" => {
            require(
                get(r, "cost")? == "zero" && py::truthy(get(r, "nonproduction")?),
                "spend_denied",
                "",
            )?;
            let workflow = safe_v(at(b, "workflow")?)?;
            let path = format!(
                "{base}/actions/workflows/{}/dispatches",
                github_app::quote(&workflow)
            );
            let empty = json!({});
            Ok((
                path,
                json!({"ref": at(b, "ref")?, "inputs": py::get(b, "inputs", &empty)?}),
            ))
        }
        _ => Err(Error::new("unsupported", "")),
    }
}

/// `effect(c, r, action, key)`: what is sent is known by this from the beginning, also when
/// nobody hears whether it arrived.
pub fn effect(c: &Store, r: &Value, action: &Value, key: &Value) -> Result<String, Error> {
    dig(&json!([c.instance, at(r, "id")?, action, key]))
}

/// `plain(node)`: the words of a Jira document, one line for each paragraph or list item.
pub fn plain(node: &Value) -> Result<String, Error> {
    let Value::Object(m) = node else {
        return Ok(node.as_str().unwrap_or("").to_string());
    };
    let content = m.get("content").filter(|v| py::truthy(v));
    let mut inner = String::new();
    if let Some(content) = content {
        for child in py::iterate(content)? {
            inner += &plain(&child)?;
        }
    }
    let empty = json!({});
    let attrs = m.get("attrs").filter(|v| py::truthy(v)).unwrap_or(&empty);
    let kind = m.get("type").unwrap_or(&NONE);
    if kind == "blockquote" {
        return Ok(py::splitlines(&inner)
            .into_iter()
            .map(|line| format!("> {line}\n"))
            .collect());
    }
    let own_text = m.get("text").unwrap_or(&NONE);
    let own = if py::truthy(own_text) {
        own_text
            .as_str()
            .ok_or_else(|| Error::raised("TypeError"))?
            .to_string()
    } else if kind == "hardBreak" {
        "\n".to_string()
    } else {
        let Value::Object(a) = attrs else {
            return Err(Error::raised("AttributeError"));
        };
        let said = a
            .get("text")
            .filter(|v| py::truthy(v))
            .or_else(|| a.get("url").filter(|v| py::truthy(v)));
        said.map(py::str).unwrap_or_default()
    };
    let end = ["paragraph", "heading", "codeBlock", "tableRow"]
        .iter()
        .any(|k| kind == *k);
    Ok(own + &inner + if end { "\n" } else { "" })
}

pub fn send(
    c: &mut Store,
    r: &Value,
    action: &Value,
    key: &Value,
    b: &Value,
    question: Option<&Value>,
) -> Result<Value, Error> {
    py::hashable(action)?;
    let needed = if py::eq(action, &json!("comment")) {
        json!("issue")
    } else {
        action.clone()
    };
    require(
        py::within(at(r, "actions")?, &needed)? && py::truthy(at(r, "enabled")?),
        "denied",
        "",
    )?;
    let eid = effect(c, r, action, key)?;
    let fp = dig(b)?;
    let old = c.get("effect", &eid)?.filter(py::truthy);
    if let Some(old) = &old {
        // A pull request that the provider refused was never opened, so its text may still
        // change.
        require(
            py::eq(&json!(fp), at(old, "fingerprint")?)
                || (py::eq(action, &json!("pr")) && at(old, "state")? == "retry"),
            "effect_conflict",
            "",
        )?;
        if at(old, "state")? != "retry" || py::lt(&json!(now()), py::get(old, "after", &json!(0))?)?
        {
            return Ok(old.clone());
        }
    }
    let action_text = action.as_str().unwrap_or_default().to_string();
    let mut trailer = String::new();
    let review = py::truthy(get(r, "github_app")?) && action_text == "pr";
    if review {
        let applied = c.need("git_effect", &safe_v(key)?)?;
        let verified = (|| -> Result<bool, Error> {
            Ok(py::eq(get(&applied, "remote")?, at(r, "id")?)
                && at(&applied, "state")? == "confirmed"
                && at(&applied, "ref")? == &json!(format!("refs/heads/{}", text(at(b, "head")?)?))
                && py::eq(
                    at(b, "base")?,
                    at(&c.need_value("github_app", at(r, "id")?)?, "branch")?,
                ))
        })()?;
        require(verified, "verified_publication_required", "")?;
        let (ticket, repo) = super::publication::check_pull_request(c, &applied)?;
        if py::truthy(get(&ticket, "review_target")?) {
            let empty = json!({});
            let plan = py::get(&ticket, "review_submission", &empty)?;
            let ok = py::eq(get(plan, "publication")?, key)
                && py::eq(at(plan, "pull_request")?, &json!(eid))
                && py::eq(at(plan, "disclosure")?, b)
                && py::eq(
                    at(&ticket, "rev")?,
                    &py::add(at(plan, "revision")?, &json!(1))?,
                );
            require(ok, "review_changed", "")?;
        }
        trailer = github_app::work_item(c, &ticket, text(&repo)?)?;
    }
    let (path, mut body) = outbound(r, &action_text, b, &eid)?;
    if !trailer.is_empty() {
        // Append the controller's trailer after normalizing user text and adding the retry marker.
        let joined = py::add(at(&body, "body")?, &json!(format!("\n\n{trailer}")))?;
        body["body"] = joined;
    }
    let attempt = py::add(
        py::get(old.as_ref().unwrap_or(&json!({})), "attempt", &json!(0))?,
        &json!(1),
    )?;
    let intent = put(
        c,
        "effect",
        &eid,
        &json!({
            "route": at(r, "id")?, "revision": at(r, "rev")?, "project": at(r, "project")?,
            "state": "uncertain", "action": action, "fingerprint": fp, "attempt": attempt,
            "precondition": dig(&json!([path, body]))?,
        }),
        None,
    )?;
    // The provider request must be possible here before the reservation becomes durable.
    http_ready(r, &path)?;
    c.checkpoint()?;
    // The reservation yields the writer. Another operator can answer or revise
    // an individual question before this controller hands it to the transport.
    if let Some(q) = question {
        let changed = match record(c, "question", at(q, "id")?)? {
            Some(current) => !py::eq(&current, q),
            None => true,
        };
        if changed {
            let rev = at(&intent, "rev")?.as_i64();
            return put(
                c,
                "effect",
                &eid,
                &with(
                    &intent,
                    json!({"state": "superseded", "reason": "question_changed"}),
                ),
                rev,
            );
        }
    }
    let outcome = (|| -> Result<Value, Failed> {
        let route = c.need_value("route", at(r, "id")?)?;
        require(
            py::eq(at(&route, "rev")?, at(r, "rev")?),
            "route_changed",
            "",
        )?;
        let mut result = http(c, r, &path, Some(&body), Some(&eid), None)?;
        if at(r, "provider")? == "linear" {
            let comment = py::eq(action, &json!("comment"));
            let made = if comment {
                "commentCreate"
            } else {
                "issueCreate"
            };
            let created = at(at(&result, "data")?, made)?.clone();
            require(py::truthy(at(&created, "success")?), "provider_error", "")?;
            result = at(&created, if comment { "comment" } else { "issue" })?.clone();
        }
        if at(r, "provider")? == "telegram" {
            result = at(&result, "result")?.clone();
        }
        let mut receipt = Value::Null;
        for k in ["id", "key", "message_id", "ts"] {
            if py::within(&result, &json!(k))? {
                receipt = py::value::getitem_value(&result, &json!(k))?.clone();
                break;
            }
        }
        require(
            py::truthy(&receipt) || action_text == "actions",
            "ambiguous",
            "",
        )?;
        let mut intent = intent.clone();
        if action_text == "pr"
            && let Some(number) = py::get_opt(&result, "number")?
            && (number.is_i64() || number.is_u64())
        {
            intent["number"] = number.clone();
        }
        if action_text == "issue" {
            // As the list will call it.
            let number = py::get_opt(&result, "number")?.filter(|v| py::truthy(v));
            let key = py::get_opt(&result, "key")?.filter(|v| py::truthy(v));
            intent["issue"] = json!(py::str(number.or(key).unwrap_or(&receipt)));
        }
        let receipt = if py::truthy(&receipt) {
            receipt
        } else {
            json!("dispatch accepted")
        };
        Ok(put(
            c,
            "effect",
            &eid,
            &with(
                &intent,
                json!({"state": "delivered", "receipt": receipt, "response": dig(&result)?}),
            ),
            None,
        )?)
    })();
    match outcome {
        Ok(v) => Ok(v),
        Err(Failed { error, retry }) => {
            if error.code == FALLBACK
                || !(error.exception.is_none()
                    || py::raised(&error, "KeyError")
                    || py::raised(&error, "TypeError"))
            {
                return Err(error);
            }
            let code = code_of(&error, "invalid_response");
            let state = if matches!(code.as_str(), "http_429" | "http_401" | "CREDENTIAL_SCOPE") {
                "retry"
            } else {
                "uncertain"
            };
            put(
                c,
                "effect",
                &eid,
                &with(
                    &intent,
                    json!({"state": state, "after": now() + retry.max(15), "reason": code}),
                ),
                None,
            )
        }
    }
}

// ---- Signals ---------------------------------------------------------------------------------

pub fn mapped(provider: &Value, x: &Value) -> Result<(Value, Value), Error> {
    let p = provider.as_str().unwrap_or_default();
    let pair = |a: &Value, b: &Value| Ok((a.clone(), b.clone()));
    match p {
        "cloudwatch" => {
            let detail = at(x, "detail")?;
            pair(at(detail, "alarmName")?, at(at(detail, "state")?, "value")?)
        }
        "datadog" => pair(at(x, "alert_id")?, at(x, "transition")?),
        "dynatrace" => pair(at(x, "problemId")?, at(x, "status")?),
        "newrelic" => pair(at(x, "issueId")?, at(x, "state")?),
        "posthog" => pair(at(x, "event")?, &json!("measurement")),
        "sentry" => pair(at(at(at(x, "data")?, "issue")?, "id")?, at(x, "action")?),
        "github" => {
            // A deployment status may carry a null or unrelated associated check.
            // Its status is the observation, even when that check succeeded.
            if x.as_object()
                .is_some_and(|m| m.contains_key("deployment_status"))
            {
                let status = at(x, "deployment_status")?;
                return pair(at(status, "id")?, at(status, "state")?);
            }
            let check = get(x, "check_run")?;
            let empty = json!({});
            let obj = if py::truthy(check) {
                check
            } else {
                py::get(x, "workflow_run", &empty)?
            };
            let id = at(obj, "id")?.clone();
            let conclusion = get(obj, "conclusion")?;
            let state = if py::truthy(conclusion) {
                conclusion.clone()
            } else {
                let state = get(obj, "state")?;
                if py::truthy(state) {
                    state.clone()
                } else {
                    at(obj, "status")?.clone()
                }
            };
            Ok((id, state))
        }
        _ => pair(at(x, "subject")?, at(x, "state")?),
    }
}

/// Project independent findings together. A green check can clear only its own cause.
pub fn reconcile_holds(c: &mut Store, candidate: &Value) -> Result<(), Error> {
    let cand = c.need_value("candidate", candidate)?;
    let t = c.need_value("ticket", at(&cand, "ticket")?)?;
    let workspace = c.need_value("workspace", at(&cand, "attempt")?)?;
    if !py::eq(get(&workspace, "candidate")?, candidate)
        || !py::eq(py::get(&t, "candidate", candidate)?, candidate)
    {
        return Ok(());
    }
    if py::truthy(get(&t, "attempt")?) && !py::eq(at(&t, "attempt")?, at(&cand, "attempt")?) {
        return Ok(());
    }
    let mut gates = Vec::new();
    for g in c.all("gate")? {
        if py::eq(at(&g, "candidate")?, candidate) && py::truthy(at(&g, "failed")?) {
            gates.push(at(&g, "id")?.clone());
        }
    }
    sort_values(&mut gates, Value::clone)?;
    let blocked_by = get(&t, "blocked_by")?.clone();
    let mut episodes = Vec::new();
    for e in c.all("episode")? {
        if !py::truthy(at(&e, "recovered")?) {
            let empty = json!([]);
            let listed = py::within(py::get(&e, "candidates", &empty)?, candidate)?;
            if listed || py::eq(at(&e, "id")?, &blocked_by) {
                episodes.push(at(&e, "id")?.clone());
            }
        }
    }
    sort_values(&mut episodes, Value::clone)?;
    let hold = !gates.is_empty() || !episodes.is_empty();
    let first = episodes.first().cloned().unwrap_or(Value::Null);
    let mut blocking = gates;
    blocking.extend(episodes);
    let id = key_of(at(&t, "id")?)?.to_string();
    put(
        c,
        "ticket",
        &id,
        &with(
            &t,
            json!({"signal_hold": hold, "blocked_by": first, "blocking_signals": blocking}),
        ),
        None,
    )?;
    Ok(())
}

/// Keep the provider clock separate from the relay receipt time.
pub fn deployment_order(route: &Value, deployment: &Value, status: &Value) -> Result<Value, Error> {
    let mut number = get(status, "id")?.clone();
    if !is_int(&number) || number.as_i64().is_some_and(|n| n <= 0) {
        number = Value::Null;
    }
    let created = get(status, "created_at")?;
    let mut stamp = Value::Null;
    if let Value::String(s) = created
        && let Ok(Some(micros)) = super::metric_ci::fromisoformat(s)
        && let Some(text) = utc_isoformat(micros)
    {
        stamp = json!(text);
    }
    let source = dig(&json!([
        at(route, "origin")?,
        at(route, "target")?,
        deployment
    ]))?;
    Ok(json!({"source": source, "number": number, "created": stamp}))
}

/// `datetime.astimezone(timezone.utc).isoformat(timespec="microseconds")` for UTC microseconds
/// since the epoch; `None` where Python raises OverflowError (outside years 1 to 9999).
pub fn utc_isoformat(micros: i64) -> Option<String> {
    let seconds = micros.div_euclid(1_000_000);
    let fraction = micros.rem_euclid(1_000_000);
    let days = seconds.div_euclid(86_400);
    let rest = seconds.rem_euclid(86_400);
    let (year, month, day) = civil(days);
    if !(1..=9999).contains(&year) {
        return None;
    }
    Some(format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}.{fraction:06}+00:00",
        rest / 3600,
        rest / 60 % 60,
        rest % 60
    ))
}

/// Days since 1970-01-01 to a proleptic Gregorian date.
pub fn civil(days: i64) -> (i64, i64, i64) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    (year, month, day)
}

fn latest_observation(
    episode: &Value,
    order: Option<&Value>,
    at_: &Value,
    actionable: bool,
) -> Result<bool, Error> {
    let prior = get(episode, "deployment_order")?;
    // A shared incident can span deployments or repositories. Their status IDs
    // do not order each other. An older writer may have changed the latest signal.
    if let Some(order) = order.filter(|o| py::truthy(o))
        && py::truthy(prior)
        && py::eq(at(prior, "signal")?, get(episode, "latest")?)
        && let Some(decided) = provider_order(order, prior)?
    {
        return Ok(decided);
    }
    let at_episode = at(episode, "at")?;
    Ok(gt(at_, at_episode)? || (py::eq(at_, at_episode) && actionable))
}

/// Whether a status is newer by the provider's own record, or None when it cannot say.
/// Creation times order statuses of any deployment of one route; status IDs only within the
/// same deployment. Without either, the relay clock decides.
pub fn provider_order(order: &Value, prior: &Value) -> Result<Option<bool>, Error> {
    let fields: &[&str] = if py::eq(at(prior, "source")?, at(order, "source")?) {
        &["created", "number"]
    } else {
        &["created"]
    };
    for field in fields {
        let (current, previous) = (at(order, field)?, at(prior, field)?);
        if !current.is_null() && !previous.is_null() && !py::eq(current, previous) {
            return Ok(Some(gt(current, previous)?));
        }
    }
    Ok(None)
}

/// The incident a signal belongs to.
///
/// A provider's own identifier means something only within its route: Datadog alert 777 and
/// Sentry issue 777 are unrelated. Only an explicit ``group`` joins signals across routes, and
/// it never matches a bare identifier. ``scoped`` is an identity the route already qualified.
pub fn episode_key(
    r: &Value,
    x: &Value,
    obj: &Value,
    subject: &Value,
    fault: &Value,
    scoped: Option<&Value>,
) -> Result<String, Error> {
    let mut scope = vec![
        at(obj, "project")?.clone(),
        get(obj, "environment")?.clone(),
        get(obj, "service")?.clone(),
        get(obj, "release")?.clone(),
    ];
    let explicit = !get(x, "group")?.is_null();
    let part = if explicit {
        json!(["group", at(x, "group")?])
    } else if let Some(scoped) = scoped {
        scope.push(scoped.clone());
        scope.push(fault.clone());
        return dig(&Value::Array(scope));
    } else {
        json!(["route", at(r, "id")?, subject])
    };
    // Records from before 1.40.24 cannot show whether their key was a group or a bare identifier,
    // so they are never continued here: an old open incident stays open until it is closed,
    // instead of being closed or merged by a signal it may not belong to.
    scope.push(part);
    scope.push(fault.clone());
    dig(&Value::Array(scope))
}

/// The 1.40.23 incident an explicit group's signal supersedes nothing in, or None.
pub fn legacy_superseded(
    c: &Store,
    route: &Value,
    obj: &Value,
    x: &Value,
    fault: &Value,
    order: Option<&Value>,
) -> Result<Option<String>, Error> {
    let Some(order) = order.filter(|o| py::truthy(o)) else {
        return Ok(None);
    };
    if get(x, "group")?.is_null() {
        return Ok(None);
    }
    let scope = json!([
        at(obj, "project")?,
        get(obj, "environment")?,
        get(obj, "service")?,
        get(obj, "release")?,
        at(x, "group")?,
        fault
    ]);
    let key = dig(&scope)?;
    let old = c
        .get("episode", &key)?
        .filter(py::truthy)
        .unwrap_or_else(|| json!({}));
    let prior = get(&old, "deployment_order")?.clone();
    if !py::truthy(&prior) || !py::eq(get(&prior, "signal")?, get(&old, "latest")?) {
        return Ok(None);
    }
    let seen = record(c, "signal", at(&prior, "signal")?)?
        .filter(py::truthy)
        .unwrap_or_else(|| json!({}));
    let deployment = json!("deployment");
    if !py::eq(get(&seen, "route")?, route)
        || !py::eq(py::get(&seen, "deployment_kind", &deployment)?, &deployment)
    {
        return Ok(None);
    }
    for k in ["project", "environment", "service", "release"] {
        if !py::eq(get(&seen, k)?, get(obj, k)?) {
            return Ok(None);
        }
    }
    // 1.40.23 kept a provider order only for stable GitHub deployments, and keyed those by a
    // scoped list unless an explicit group was given, so this record is that explicit group even
    // when the group's text equals a status or deployment ID.
    Ok(if provider_order(order, &prior)? == Some(false) {
        Some(key)
    } else {
        None
    })
}

/// One alert of one route. A route's GitHub deployments are one alert: a newer deployment
/// replaces an older one, so a failed deployment is over once a later one succeeds.
pub fn alert(route: &Value, signal: &Value) -> Result<String, Error> {
    let route = text(route)?;
    if py::truthy(get(signal, "deployment")?) {
        let deployment = json!("deployment");
        if py::eq(
            py::get(signal, "deployment_kind", &deployment)?,
            &deployment,
        ) {
            return Ok(format!("{route}:deployment"));
        }
        return Ok(format!(
            "{route}:deployment_status:{}",
            text(at(signal, "deployment")?)?
        ));
    }
    Ok(format!("{route}:subject:{}", text(at(signal, "subject")?)?))
}

/// Each alert's latest state in an episode, by route and subject.
pub fn source_states(c: &Store, episode: &Value) -> Result<Map<String, Value>, Error> {
    let empty = json!({});
    let sources = py::get(episode, "sources", &empty)?;
    let mut sources = match sources {
        Value::Object(m) => m.clone(),
        _ => return Err(Error::raised("TypeError")),
    };
    let latest = get(episode, "latest")?.clone();
    let signal = if latest.is_null() {
        json!({})
    } else {
        record_or(c, "signal", &latest, json!({}))?
    };
    if !py::truthy(get(&signal, "route")?) {
        return Ok(sources);
    }
    let mut state = json!({"at": at(episode, "at")?, "recovered": py::truthy(get(episode, "recovered")?),
                           "signal": latest});
    let prior = get(episode, "deployment_order")?;
    if py::truthy(prior) && py::eq(get(prior, "signal")?, &latest) {
        state["order"] = json!({"source": at(prior, "source")?, "number": at(prior, "number")?,
                                "created": at(prior, "created")?});
    }
    let name = alert(at(&signal, "route")?, &signal)?;
    let replace = match sources.get(&name) {
        None => true,
        Some(own) if own.is_null() => true,
        Some(own) => {
            !py::eq(get(own, "signal")?, &latest)
                && alert_newer(
                    own,
                    state.get("order"),
                    &state["at"],
                    !py::truthy(&state["recovered"]),
                )?
        }
    };
    if replace {
        sources.insert(name, state);
    }
    Ok(sources)
}

/// Whether an observation is newer than its own alert's last one.
pub fn alert_newer(
    own: &Value,
    order: Option<&Value>,
    at_: &Value,
    actionable: bool,
) -> Result<bool, Error> {
    let prior = get(own, "order")?;
    if let Some(order) = order.filter(|o| py::truthy(o))
        && py::truthy(prior)
        && let Some(decided) = provider_order(order, prior)?
    {
        return Ok(decided);
    }
    let own_at = at(own, "at")?;
    Ok(gt(at_, own_at)? || (py::eq(at_, own_at) && actionable))
}

const RECOVERY: &[&str] = &[
    "success",
    "ok",
    "resolved",
    "recovered",
    "closed",
    "recovery",
    "normal",
];
const ACTIONABLE: &[&str] = &[
    "failed",
    "failure",
    "alarm",
    "alert",
    "activated",
    "open",
    "created",
    "triggered",
    "error",
    "uncertain",
    "unavailable",
    "regression",
];

fn signal_put(c: &Store, key: &str, data: &Value) -> Result<Value, Error> {
    put(c, "signal", key, data, None)
}

pub fn ingest(
    c: &mut Store,
    r: &Value,
    id: &Value,
    x: &Value,
    at_: &Value,
) -> Result<Value, Error> {
    let rid = at(r, "id")?.clone();
    let key = dig(&json!([rid, id]))?;
    if let Some(prior) = c.get("signal", &key)?.filter(py::truthy) {
        require(
            py::eq(at(&prior, "fingerprint")?, &json!(dig(x)?)),
            "delivery_conflict",
            "",
        )?;
        return Ok(prior);
    }
    let provider = at(r, "provider")?.clone();
    let project = at(r, "project")?.clone();
    let stamp_ok = is_int(at_) && py::le(at_, &json!(now() + 300))? && py::le(&json!(0), at_)?;
    require(stamp_ok, "timestamp", "")?;
    require(
        py::eq(py::get(x, "project", &project)?, &project),
        "wrong_project",
        "",
    )?;
    if provider == "github" {
        require(
            py::eq(at(at(x, "repository")?, "full_name")?, at(r, "target")?),
            "wrong_repository",
            "",
        )?;
    }
    let (subject, state) = match mapped(&provider, x) {
        Ok(v) => v,
        Err(e) if py::raised(&e, "KeyError") || py::raised(&e, "TypeError") => {
            return signal_put(
                c,
                &key,
                &json!({"project": project, "route": rid, "state": "poison",
                        "fingerprint": dig(x)?, "disposition": "repair mapping"}),
            );
        }
        Err(e) => return Err(e),
    };
    let state = crate::pylib::text::lower(&py::str(&state));
    safe(&state)?;
    let mut obj = json!({
        "route": rid, "provider": provider, "project": project, "subject": dig(&subject)?,
        "state": state, "at": at_, "fingerprint": dig(x)?, "disposition": "observation",
    });
    for name in [
        "service",
        "environment",
        "release",
        "trace",
        "metric",
        "candidate",
        "commit",
    ] {
        if py::truthy(get(x, name)?) {
            let v = py::str(at(x, name)?);
            safe(&v)?;
            obj[name] = json!(v);
        }
    }
    if let Some(value @ Value::Number(_)) = x.get("value") {
        obj["value"] = value.clone();
    }
    if let Some(Value::String(severity)) = x.get("severity") {
        let lowered = crate::pylib::text::lower(severity);
        if ["critical", "high", "medium", "low", "warning", "info"].contains(&lowered.as_str()) {
            obj["severity"] = json!(lowered);
        }
    }
    if provider == "generic"
        && let Value::String(s) = &subject
        && ADVISORY.fullmatch(s).is_some()
    {
        obj["advisory"] = subject.clone();
    }
    if py::eq(get(x, "origin")?, &json!(c.instance)) {
        return signal_put(c, &key, &with(&obj, json!({"disposition": "echo"})));
    }
    let recovery = RECOVERY.contains(&state.as_str());
    let actionable = ACTIONABLE.contains(&state.as_str());
    if !(recovery || actionable) {
        return signal_put(c, &key, &obj);
    }
    let deployment = get(x, "deployment_status")?.clone();
    let has_deployment = py::truthy(&deployment);
    let fault_default = json!(if has_deployment {
        "deployment"
    } else {
        "assertion"
    });
    let fault = py::get(x, "fault", &fault_default)?.clone();
    let mut stable = false;
    if has_deployment {
        let reference = get(x, "deployment")?;
        let deployment_id = match reference {
            Value::Object(m) => m.get("id").cloned().unwrap_or(Value::Null),
            _ => Value::Null,
        };
        stable = matches!(deployment_id, Value::String(_)) || is_int(&deployment_id);
        stable = stable && py::truthy(&deployment_id);
        let chosen = if stable {
            deployment_id
        } else {
            at(&deployment, "id")?.clone()
        };
        let chosen = py::str(&chosen);
        safe(&chosen)?;
        obj["deployment"] = json!(chosen);
        obj["deployment_kind"] = json!(if stable {
            "deployment"
        } else {
            "deployment_status"
        });
    }
    if fault == "deployment"
        && py::truthy(get(&obj, "release")?)
        && let Some(release) = record(c, "release", &obj["release"])?.filter(py::truthy)
    {
        require(
            py::eq(at(&release, "project")?, &project),
            "wrong_project",
            "",
        )?;
        let manifest = at(&release, "manifest")?;
        obj["manifest"] = json!(dig(manifest)?);
        obj["delivery_ticket"] = at(manifest, "ticket")?.clone();
    }
    if get(r, "creator")? == "tracker" {
        let external = get(x, "external")?;
        let source_key = match external {
            Value::String(s) if !s.is_empty() => Some(dig(&json!([project, external]))?),
            _ => None,
        };
        let link = match &source_key {
            Some(k) => match c.get("source", k)?.filter(py::truthy) {
                Some(l) => Some(l),
                None => c.get("source_alias", k)?.filter(py::truthy),
            },
            None => None,
        };
        let ticket = match &link {
            Some(l) => get(l, "ticket")?.clone(),
            None => Value::Null,
        };
        let pending_source = if link.is_some() {
            Value::Null
        } else {
            json!(source_key)
        };
        let saved = signal_put(
            c,
            &key,
            &with(
                &obj,
                json!({"disposition": if link.is_some() { "linked" } else { "pending sync" },
                       "ticket": ticket, "pending_source": pending_source}),
            ),
        )?;
        return ticket_investigation::linked(c, saved);
    }
    if get(r, "creator")? == "evidence" {
        return signal_put(c, &key, &obj);
    }
    let check = if provider == "github" && has_deployment {
        Value::Null
    } else {
        let check = get(x, "check_run")?;
        if py::truthy(check) {
            check.clone()
        } else {
            get(x, "workflow_run")?.clone()
        }
    };
    let has_check = py::truthy(&check);
    let sha = if has_check {
        at(&check, "head_sha")?.clone()
    } else {
        get(x, "commit")?.clone()
    };
    let mut cand = record(c, "candidate", get(x, "candidate")?)?.filter(py::truthy);
    if py::truthy(&sha) {
        obj["commit"] = json!(safe_v(&sha)?);
        if cand.is_none() && !py::truthy(get(x, "candidate")?) && fault != "deployment" {
            // An unchanged repo tip can occur on many candidates. Never guess which ticket owns it.
            let mut matches = Vec::new();
            for k in c.all("candidate")? {
                if py::eq(at(&k, "project")?, &project) && pinned(&k, &sha)? {
                    matches.push(k);
                }
            }
            cand = if matches.len() == 1 {
                matches.pop()
            } else {
                None
            };
        }
        if has_check {
            let empty = json!([]);
            let requests = py::get(&check, "pull_requests", &empty)?;
            let first: Vec<Value> = match requests {
                Value::Array(items) => items.iter().take(10).cloned().collect(),
                Value::String(s) => s.chars().take(10).map(|ch| json!(ch.to_string())).collect(),
                _ => return Err(Error::raised("TypeError")),
            };
            let pulls: Vec<Value> = first
                .iter()
                .filter_map(|pr| pr.as_object().and_then(|m| m.get("number")))
                .filter(|n| is_int(n))
                .cloned()
                .collect();
            obj["pulls"] = Value::Array(pulls);
            obj["ownership"] = json!(if cand.is_some() {
                "matched"
            } else {
                "unassigned"
            });
        }
    }
    if let Some(cand) = &cand {
        require(py::eq(at(cand, "project")?, &project), "wrong_project", "")?;
        let t = c.need_value("ticket", at(cand, "ticket")?)?;
        let w = c.need_value("workspace", at(cand, "attempt")?)?;
        let cid = at(cand, "id")?.clone();
        let superseded = (py::truthy(&sha) && !pinned(cand, &sha)?)
            || !py::eq(get(&w, "candidate")?, &cid)
            || !py::eq(py::get(&t, "candidate", &cid)?, &cid)
            || (py::truthy(get(&t, "attempt")?)
                && !py::eq(at(&t, "attempt")?, at(cand, "attempt")?));
        if superseded {
            return signal_put(c, &key, &with(&obj, json!({"disposition": "superseded"})));
        }
        if fault == "assertion" && py::truthy(py::get(x, "required", &json!(true))?) {
            let empty = json!({});
            let holder = if has_check { &check } else { &empty };
            let name = py::get(holder, "name", &subject)?.clone();
            let local = text_attr(&rid)?.starts_with("local:");
            let check_id = if local {
                dig(&json!([cid, name]))?
            } else {
                dig(&json!([cid, rid, name]))?
            };
            let old = c.get("gate", &check_id)?.unwrap_or_else(|| json!({}));
            let old_at = py::get(&old, "at", &json!(-1))?.clone();
            let old_at = &old_at;
            let stale = gt(old_at, at_)?
                || (py::eq(get(&old, "at")?, at_) && py::truthy(at(&old, "failed")?) && recovery);
            if stale {
                return signal_put(c, &key, &with(&obj, json!({"disposition": "stale"})));
            }
            put(
                c,
                "gate",
                &check_id,
                &json!({"at": at_, "failed": actionable, "candidate": cid}),
                None,
            )?;
            reconcile_holds(c, &cid)?;
            return signal_put(
                c,
                &key,
                &with(
                    &obj,
                    json!({"disposition": "gate", "ticket": at(&t, "id")?}),
                ),
            );
        }
    }
    let order = if provider == "github" && has_deployment && stable {
        Some(deployment_order(r, &obj["deployment"], &deployment)?)
    } else {
        None
    };
    let mut scoped = None;
    if provider == "github" && has_deployment && !py::truthy(get(x, "group")?) {
        // GitHub assigns each observation its own status ID. Only an actual
        // deployment ID joins statuses. Scope it to this repository.
        let kind = if stable {
            "deployment"
        } else {
            "deployment_status"
        };
        scoped = Some(json!([
            provider,
            at(r, "origin")?,
            at(r, "target")?,
            kind,
            obj["deployment"]
        ]));
    }
    let incident = episode_key(r, x, &obj, &subject, &fault, scoped.as_ref())?;
    let mut episode = c
        .get("episode", &incident)?
        .unwrap_or_else(|| json!({"count": 0, "at": -1, "project": project}));
    let source = alert(&rid, &obj)?;
    if !source_states(c, &episode)?.contains_key(&source) {
        // This route's first signal in the incident, even when another route opened it already.
        if let Some(legacy) = legacy_superseded(c, &rid, &obj, x, &fault, order.as_ref())? {
            // Older than the 1.40.23 record it would have joined: a receipt, never a ticket or containment.
            return signal_put(
                c,
                &key,
                &with(
                    &obj,
                    json!({"disposition": "stale", "legacy_episode": legacy}),
                ),
            );
        }
    }
    let before = get(&episode, "recovered")?.clone();
    super::ticket_investigation::remember(c, &mut episode, &obj)?;
    let count = py::add(at(&episode, "count")?, &json!(1))?;
    let first = py::get(&episode, "first", at_)?.clone();
    let first = if py::lt(&first, at_)? {
        first
    } else {
        at_.clone()
    };
    episode["count"] = count;
    episode["first"] = first;
    let newest = latest_observation(&episode, order.as_ref(), at_, actionable)?;
    let mut sources = source_states(c, &episode)?;
    let own = sources
        .get(&source)
        .cloned()
        .unwrap_or_else(|| json!({"at": -1}));
    let changed = alert_newer(&own, order.as_ref(), at_, actionable)?;
    if changed {
        let mut entry = json!({"at": at_, "recovered": recovery, "signal": key});
        if let Some(order) = &order {
            entry["order"] = json!({"source": at(order, "source")?, "number": at(order, "number")?,
                                    "created": at(order, "created")?});
        }
        sources.insert(source.clone(), entry);
    }
    if newest {
        episode["at"] = at_.clone();
        episode["latest"] = json!(key);
        if let Value::Object(m) = &mut episode {
            m.shift_remove("deployment_order");
        }
        if let Some(order) = &order {
            episode["deployment_order"] = with(order, json!({"signal": key}));
        }
    }
    // A shared incident is over only when every alert that reported it has recovered.
    let mut recovered = true;
    for s in sources.values() {
        if !py::truthy(at(s, "recovered")?) {
            recovered = false;
            break;
        }
    }
    episode["sources"] = Value::Object(sources.clone());
    episode["recovered"] = json!(recovered);
    // Pin the decisive observation, and the evidence of every alert still open, even during a
    // burst of late arrivals.
    let mut by_time: Vec<Value> = sources.values().cloned().collect();
    let mut keys = Vec::new();
    for s in &by_time {
        keys.push(py::sub(&json!(0), at(s, "at")?)?);
    }
    for i in 1..keys.len() {
        py::ordering(&keys[i - 1], &keys[i])?;
    }
    let mut indexed: Vec<(Value, Value)> = keys.into_iter().zip(by_time.drain(..)).collect();
    indexed.sort_by(|a, b| py::cmp(&a.0, &b.0).unwrap_or(Ordering::Equal));
    let mut active = Vec::new();
    for (_, s) in &indexed {
        if !py::truthy(at(s, "recovered")?) && py::truthy(get(s, "signal")?) {
            active.push(at(s, "signal")?.clone());
        }
    }
    let mut recent = vec![py::get(&episode, "latest", &json!(key))?.clone()];
    recent.extend(active);
    recent.push(json!(key));
    let none = json!([]);
    recent.extend(py::iterate(py::get(&episode, "recent", &none)?)?);
    let mut unique = distinct(recent)?;
    unique.truncate(ticket_investigation::LIMIT as usize);
    episode["recent"] = Value::Array(unique);
    if order.is_some() && !changed {
        // An older status of this route's deployments. Preserve the receipt and count, without
        // containment or ticket effects.
        put(c, "episode", &incident, &episode, None)?;
        let ticket = get(&episode, "ticket")?.clone();
        return signal_put(
            c,
            &key,
            &with(
                &obj,
                json!({"disposition": "episode", "episode": incident, "ticket": ticket}),
            ),
        );
    }
    let last = if py::truthy(get(&episode, "ticket")?) {
        Some(c.need_value("ticket", &episode["ticket"])?)
    } else {
        None
    };
    if let Some(t) = last
        .as_ref()
        .filter(|_| !py::eq(&before, &episode["recovered"]))
    {
        let p = c.need_value("project", &project)?;
        if !one_of(at(t, "state")?, &["completed", "cancelled", "rejected"])
            && !super::ticket_start::steady(c, &p, t)?
        {
            let version = py::add(py::get(t, "version", &json!(0))?, &json!(1))?;
            let id = key_of(at(t, "id")?)?.to_string();
            put(
                c,
                "ticket",
                &id,
                &with(
                    t,
                    json!({"authorized": false, "source_changed": true, "version": version}),
                ),
                None,
            )?;
        }
    }
    let again = super::ticket_investigation::again(c, last.as_ref(), &obj)?;
    if actionable && !recovered && (last.is_none() || again) {
        let kind = if one_of(&fault, &["runner", "analysis", "resource"]) {
            "infrastructure"
        } else if py::truthy(&sha) && !py::eq(&fault, &json!("deployment")) {
            "triage"
        } else {
            "incident"
        };
        let title = format!(
            "Investigate {kind} {}",
            py::slice(&incident, None, Some(12))
        );
        let mut fields = json!({"project": project, "source": provider, "kind": kind,
                                "title": title, "dedup": incident});
        let mut noticed_in = Value::Null;
        if again && let Some(last) = &last {
            fields["dedup"] = json!(dig(&json!([incident, at(last, "id")?]))?);
            fields["instructions"] = json!(format!(
                "{} was to fix this, and it is still reported. Find out first why that was not \
                 enough, and whether that change has reached the place the reports come from.",
                py::str(at(last, "id")?)
            ));
            noticed_in = last.clone();
        }
        let ticket = super::work::submit(
            c,
            &fields,
            &super::work::Submit {
                incident: with(&obj, json!({"id": key, "episode": incident})),
                noticed_in,
                ..Default::default()
            },
        )?;
        episode["ticket"] = at(&ticket, "id")?.clone();
    }
    if py::truthy(get(&obj, "manifest")?) {
        episode["release"] = obj["release"].clone();
        episode["manifest"] = obj["manifest"].clone();
        episode["delivery_ticket"] = obj["delivery_ticket"].clone();
    }
    if one_of(&fault, &["analysis", "runner", "resource"])
        && let Some(cand) = &cand
    {
        let empty = json!([]);
        let mut all = py::iterate(py::get(&episode, "candidates", &empty)?)?;
        all.push(at(cand, "id")?.clone());
        let mut all = distinct(all)?;
        sort_values(&mut all, Value::clone)?;
        episode["candidates"] = Value::Array(all);
    }
    if actionable
        && !recovered
        && py::within(at(r, "actions")?, &json!("contain"))?
        && py::truthy(get(&obj, "release")?)
        && !py::truthy(get(&episode, "contained")?)
    {
        let deployment = record_or(c, "deployment", &project, json!({}))?;
        let current = {
            let pending = get(&deployment, "pending")?;
            if py::truthy(pending) {
                pending.clone()
            } else {
                get(&deployment, "active")?.clone()
            }
        };
        if py::eq(&current, &obj["release"]) {
            put(
                c,
                "episode",
                &incident,
                &with(&episode, json!({"containment_signal": key})),
                None,
            )?;
            crate::call(
                c,
                "release.rollback",
                &json!({"release": obj["release"], "reason": format!("signal {key}")}),
            )?;
            episode["contained"] = json!(true);
        }
    }
    put(c, "episode", &incident, &episode, None)?;
    let empty = json!([]);
    for candidate in py::iterate(py::get(&episode, "candidates", &empty)?)? {
        reconcile_holds(c, &candidate)?;
    }
    let ticket = get(&episode, "ticket")?.clone();
    signal_put(
        c,
        &key,
        &with(
            &obj,
            json!({"disposition": "episode", "episode": incident, "ticket": ticket}),
        ),
    )
}

/// `sha in k["pins"].values()`.
fn pinned(k: &Value, sha: &Value) -> Result<bool, Error> {
    match at(k, "pins")? {
        Value::Object(m) => Ok(m.values().any(|v| py::eq(v, sha))),
        _ => Err(Error::raised("AttributeError")),
    }
}

/// `hmac.digest(key, msg, "sha256")`.
pub fn hmac_sha256(key: &[u8], message: &[u8]) -> [u8; 32] {
    let mut block = [0u8; 64];
    if key.len() > 64 {
        block[..32].copy_from_slice(&mw_core::sha256(key));
    } else {
        block[..key.len()].copy_from_slice(key);
    }
    let mut inner: Vec<u8> = block.iter().map(|b| b ^ 0x36).collect();
    inner.extend_from_slice(message);
    let inner = mw_core::sha256(&inner);
    let mut outer: Vec<u8> = block.iter().map(|b| b ^ 0x5c).collect();
    outer.extend_from_slice(&inner);
    mw_core::sha256(&outer)
}

/// `hmac.compare_digest(a, b)` for a str `a`: TypeError unless `b` is a str too, and for any
/// non-ASCII character.
fn compare_digest(a: &str, b: &Value) -> Result<bool, Error> {
    let Value::String(b) = b else {
        return Err(Error::raised("TypeError"));
    };
    if !a.is_ascii() || !b.is_ascii() {
        return Err(Error::raised("TypeError"));
    }
    Ok(a == b)
}

pub fn envelope(c: &mut Store, r: &Value, a: &Value, calls: &[&str]) -> Result<Value, Error> {
    let e = at(a, "envelope")?.clone();
    let ok = py::eq(at(&e, "project")?, at(r, "project")?)
        && py::eq(at(&e, "instance")?, &json!(c.instance))
        && py::eq(at(&e, "route")?, at(r, "id")?);
    require(ok, "wrong_project", "")?;
    let reference = at(r, "signing")?.clone();
    let action = format!("intake:{}", text(at(r, "id")?)?);
    let project = at(r, "project")?.clone();
    // What the verified envelope may reach must be served here before the credential is read.
    needs(calls)?;
    let secret = secret(c, &reference, &action, &project)?;
    let mac = hmac_sha256(secret.as_bytes(), canon(&e)?.as_bytes());
    let hex: String = mac.iter().map(|b| format!("{b:02x}")).collect();
    require(compare_digest(&hex, at(a, "signature")?)?, "signature", "")?;
    Ok(e)
}

const CHAT_CALLS: &[&str] = &["decision.answer", "ontology.search", "ticket.submit"];
/// `work.submit` (with `ticket.submit`'s owner) and `release.rollback`.
const INGEST_CALLS: &[&str] = &["ticket.submit", "release.rollback"];

pub fn chat(c: &mut Store, r: &Value, e: &Value) -> Result<Value, Error> {
    let provider = at(r, "provider")?;
    let ok = (in_set(provider, CHAT)? || in_set(provider, TRACKERS)?)
        && py::within(at(r, "actions")?, &json!("chat"))?;
    require(ok, "denied", "")?;
    let x = at(e, "payload")?.clone();
    let key = dig(&json!([at(r, "id")?, at(e, "id")?]))?;
    let audience = (|| -> Result<bool, Error> {
        Ok(py::eq(at(&x, "channel")?, at(r, "channel")?)
            && py::within(at(r, "members")?, at(&x, "user")?)?
            && py::lt(
                &py::abs(&py::sub(&json!(now()), at(e, "at")?)?)?,
                &json!(300),
            )?
            && (!py::truthy(get(r, "thread")?) || py::eq(get(&x, "thread")?, at(r, "thread")?)))
    })()?;
    require(audience, "audience", "")?;
    let actor = py::value::getitem_value(at(r, "members")?, at(&x, "user")?)?.clone();
    require(
        c.get("reply", &key)?.is_none_or(|v| !py::truthy(&v)),
        "replay",
        "",
    )?;
    put(
        c,
        "reply",
        &key,
        &json!({"actor": actor, "at": at(e, "at")?}),
        None,
    )?;
    let Value::String(actor) = actor else {
        return Err(Error::new(FALLBACK, "conversation actor is not text"));
    };
    let before = (c.actor.clone(), c.role.clone());
    c.actor = actor.clone();
    c.role = "conversation".into();
    let result = conversation(c, r, &x, &actor);
    (c.actor, c.role) = before;
    result
}

fn conversation(c: &mut Store, r: &Value, x: &Value, actor: &str) -> Result<Value, Error> {
    let op = at(x, "op")?.clone();
    if op == "answer" {
        let q = c.need_value("question", at(x, "question")?)?;
        require(in_scope(r, &q)?, "scope", "")?;
        let mut args = Map::new();
        for k in ["question", "answer", "expected"] {
            args.insert(k.into(), at(x, k)?.clone());
        }
        let d = crate::call(c, "decision.answer", &Value::Object(args))?;
        if get(&d, "state")? == "pending" {
            return Ok(
                json!({"accepted": true, "rule": at(&q, "rule")?, "question": at(&d, "id")?,
                             "revision": at(&d, "rev")?, "pending": at(&d, "fields")?}),
            );
        }
        return Ok(json!({"accepted": true, "rule": at(&d, "id")?, "revision": at(&d, "rev")?}));
    }
    if op == "questions" {
        let mut out = Vec::new();
        for q in c.all("question")? {
            if at(&q, "state")? == "pending"
                && in_scope(r, &q)?
                && py::within(at(&q, "audience")?, &json!(actor))?
                && py::within(at(&q, "tickets")?, get(x, "ticket")?)?
            {
                out.push(
                    json!({"question": at(&q, "id")?, "revision": at(&q, "rev")?,
                                "fields": at(&q, "fields")?}),
                );
            }
        }
        return Ok(Value::Array(out));
    }
    if one_of(&op, &["status", "evidence"]) {
        let t = c.need_value("ticket", at(x, "ticket")?)?;
        let tid = at(&t, "id")?.clone();
        require(
            py::eq(at(&t, "project")?, at(r, "project")?)
                && py::eq(py::get(r, "ticket", &tid)?, &tid),
            "scope",
            "",
        )?;
        let mut public = Map::new();
        for k in ["id", "rev", "state", "updated"] {
            public.insert(k.into(), at(&t, k)?.clone());
        }
        let public = Value::Object(public);
        if op == "status" {
            return Ok(public);
        }
        require(
            py::within(at(r, "actions")?, &json!("evidence"))?,
            "denied",
            "",
        )?;
        let proof = record_or(c, "proof", get(&t, "candidate")?, json!({}))?;
        let empty = json!({});
        let fitting = !py::truthy(&proof)
            || py::eq(get(py::get(&proof, "manifest", &empty)?, "ticket")?, &tid);
        require(fitting, "scope", "")?;
        // Never transmit raw tool output, workspace contents or a capability.
        let unavailable = json!("unavailable");
        let none = json!([]);
        let tests = py::get(&proof, "tests", &none)?;
        let count = match tests {
            Value::Array(a) => a.len(),
            Value::Object(m) => m.len(),
            Value::String(s) => py::len(s),
            _ => return Err(Error::raised("TypeError")),
        };
        let blocked = py::truthy(get(&t, "hold")?) || py::truthy(get(&t, "signal_hold")?);
        return Ok(with(
            &public,
            json!({
                "candidate": get(&t, "candidate")?, "revision": get(&proof, "rev")?,
                "verdict": py::get(&proof, "state", &unavailable)?,
                "passed": get(&proof, "passed")? == &json!(true), "case_count": count,
                "references": py::get(&proof, "evidence", &none)?, "blocked": blocked,
            }),
        ));
    }
    require(!py::truthy(get(r, "ticket")?), "scope", "")?;
    if op == "research" {
        let query = clean(at(x, "query")?, 500)?;
        let found = crate::call(
            c,
            "ontology.search",
            &json!({"project": at(r, "project")?, "query": query}),
        )?;
        let mut ids = Vec::new();
        for f in py::iterate(at(&found, "facts")?)? {
            ids.push(at(at(&f, "record")?, "id")?.clone());
        }
        return Ok(Value::Array(ids));
    }
    if op == "draft" {
        let problem = clean(at(x, "title")?, 500)?;
        let mut requirements = Vec::new();
        for i in py::iterate(at(x, "requirements")?)? {
            requirements.push(json!(clean(&i, 500)?));
        }
        return Ok(json!({"problem": problem, "project": at(r, "project")?,
                         "requirements": requirements, "state": "draft"}));
    }
    require(op == "submit", "denied", "")?;
    let project = c.need_value("project", at(r, "project")?)?;
    if py::truthy(get(&project, "tracker")?) {
        let external = get(x, "external")?;
        require(
            matches!(external, Value::String(s) if !s.is_empty()),
            "hosted_issue_required",
            "Create or select an issue in the hosted tracker and supply its route/ID.",
        )?;
        let link = c.get("source", &dig(&json!([at(&project, "id")?, external]))?)?;
        let ok = match link.as_ref().filter(|l| py::truthy(l)) {
            Some(l) => {
                let route = at(l, "route")?;
                super::trackers::of(&project)?
                    .iter()
                    .any(|t| py::eq(t, route))
            }
            None => false,
        };
        require(ok, "pending_sync", "")?;
        let link = link.unwrap_or_default();
        return Ok(json!({"ticket": at(&link, "ticket")?, "linked": true, "authorized": false}));
    }
    let title = clean(at(x, "title")?, 500)?;
    let t = crate::call(
        c,
        "ticket.submit",
        &json!({"project": at(r, "project")?, "title": title, "source": at(r, "provider")?}),
    )?;
    Ok(json!({"ticket": at(&t, "id")?, "authorized": false}))
}

pub fn in_scope(route: &Value, question: &Value) -> Result<bool, Error> {
    if !py::eq(at(question, "project")?, at(route, "project")?) {
        return Ok(false);
    }
    if !py::truthy(get(route, "ticket")?) {
        return Ok(true);
    }
    py::within(at(question, "tickets")?, at(route, "ticket")?)
}

/// `set(r["members"].values()) <= set(q["audience"])`.
fn members_heard(r: &Value, q: &Value) -> Result<bool, Error> {
    let members = match at(r, "members")? {
        Value::Object(m) => m.values().cloned().collect::<Vec<_>>(),
        _ => return Err(Error::raised("AttributeError")),
    };
    let members = distinct(members)?;
    let audience = distinct(py::iterate(at(q, "audience")?)?)?;
    Ok(members
        .iter()
        .all(|m| audience.iter().any(|a| py::eq(a, m))))
}

/// The scheduler's pass over routes (`work.tick` calls it).
pub fn poll(c: &mut Store) -> Result<(), Error> {
    for r in c.all("route")? {
        if !py::truthy(at(&r, "enabled")?) {
            continue;
        }
        let key = py::str(at(&r, "id")?);
        super::faults::aside(c, "route", &key, |c| poll_route(c, &r))?;
    }
    Ok(())
}

/// One route of `poll`, apart from the others.
fn poll_route(c: &mut Store, r: &Value) -> Result<(), Error> {
    let r = r.clone();
    let prior = record_or(c, "sync", at(&r, "id")?, json!({}))?;
    let due = if py::truthy(get(&r, "interval")?) {
        let retry = &py::get(&prior, "retry", &json!(0))?.clone();
        let next = py::add(py::get(&prior, "updated", &json!(0))?, at(&r, "interval")?)?;
        Some(if py::lt(retry, &next)? {
            next
        } else {
            retry.clone()
        })
    } else {
        None
    };
    if let Some(due) = &due {
        let deadline = due
            .as_i64()
            .ok_or_else(|| Error::new(FALLBACK, "deadline outside integers"))?;
        c.wake_by(deadline);
        if py::le(due, &json!(now()))? {
            if py::within(at(&r, "actions")?, &json!("sync"))? {
                sync(c, &r, false)?;
            } else if py::within(at(&r, "actions")?, &json!("relay"))? {
                relay(c, &r)?;
            }
        }
    }
    let provider = at(&r, "provider")?;
    let chat_route = in_set(provider, CHAT)?;
    let notifies = chat_route && py::within(at(&r, "actions")?, &json!("notify"))?;
    if notifies {
        c.wake_by(0); // A recipient can become available independently of local changes.
    }
    if notifies && get(&r, "preference")? == "digest" {
        // Freeze eligible references per day and route revision before any network operation.
        let day = py::floordiv(now(), 86_400).to_string();
        let key = dig(&json!([at(&r, "id")?, at(&r, "rev")?, day]))?;
        let mut report = c.get("digest", &key)?.filter(py::truthy);
        if report.is_none() {
            let mut counts: Map<String, Value> = Map::new();
            for t in c.all("ticket")? {
                let tid = at(&t, "id")?.clone();
                if py::eq(at(&t, "project")?, at(&r, "project")?)
                    && py::eq(py::get(&r, "ticket", &tid)?, &tid)
                {
                    let state = at(&t, "state")?;
                    py::hashable(state)?;
                    let name = state
                        .as_str()
                        .ok_or_else(|| Error::new(FALLBACK, "ticket state is not text"))?;
                    let n = counts.get(name).and_then(Value::as_i64).unwrap_or(0);
                    counts.insert(name.to_string(), json!(n + 1));
                }
            }
            let mut refs = Vec::new();
            for q in c.all("question")? {
                if in_scope(&r, &q)? && at(&q, "state")? == "pending" && members_heard(&r, &q)? {
                    refs.push(at(&q, "id")?.clone());
                }
            }
            if !counts.is_empty() || !refs.is_empty() {
                refs.truncate(10);
                report = Some(put(
                    c,
                    "digest",
                    &key,
                    &json!({"counts": counts, "questions": refs, "day": day}),
                    None,
                )?);
            }
        }
        if let Some(report) = report {
            let mut names = Vec::new();
            for q in py::iterate(at(&report, "questions")?)? {
                names.push(text(&q)?.to_string());
            }
            let body = json!({
                "text": format!("Work {} · decisions {}", canon(at(&report, "counts")?)?,
                                names.join(", ")),
                "thread": get(&r, "thread")?,
            });
            if let Err(error) = send(c, &r, &json!("notify"), &json!(key), &body, None) {
                if !py::is_error(&error) {
                    return Err(error);
                }
                c.event("notification.error", &key, &json!({"reason": error.code}))?;
            }
        }
    }
    let decisions = json!("decisions");
    if notifies && py::get(&r, "preference", &decisions)? == &decisions {
        for q in c.all("question")? {
            if in_scope(&r, &q)?
                && at(&q, "state")? == "pending"
                && members_heard(&r, &q)?
                && let Err(error) = notify(c, &r, &json!({"question": at(&q, "id")?}))
            {
                if !py::is_error(&error) {
                    return Err(error);
                }
                c.event(
                    "notification.error",
                    &py::str(at(&q, "id")?),
                    &json!({"reason": error.code}),
                )?;
            }
        }
    }
    Ok(())
}

const QUARANTINE: &[&str] = &[
    "wrong_project",
    "wrong_repository",
    "audience",
    "denied",
    "timestamp",
    "decision_denied",
    "replay",
    "stale_revision",
    "invalid_event",
    "incomplete",
    "sensitive",
    "scope",
    "invalid_id",
    "delivery_conflict",
    "missing",
];

pub fn relay(c: &mut Store, r: &Value) -> Result<Value, Error> {
    require(
        py::within(at(r, "actions")?, &json!("relay"))?,
        "denied",
        "",
    )?;
    let rid = key_of(at(r, "id")?)?.to_string();
    let previous = record_or(c, "sync", &json!(rid), json!({}))?;
    let mut cursor = py::get(&previous, "cursor", &json!(0))?.clone();
    let chatting = py::within(at(r, "actions")?, &json!("chat"))?;
    needs(if chatting { CHAT_CALLS } else { INGEST_CALLS })?;
    let mut quarantined: Vec<Value> = Vec::new();
    let outcome = relay_events(c, r, &rid, chatting, &mut cursor, &mut quarantined);
    match outcome {
        Ok(v) => Ok(v),
        Err(Failed { error, retry }) => {
            if !caught(&error, true) {
                return Err(error);
            }
            put(
                c,
                "sync",
                &rid,
                &json!({"cursor": cursor, "complete": false, "quarantined": quarantined,
                        "reason": code_of(&error, "relay_error"), "retry": now() + retry.max(60)}),
                None,
            )
        }
    }
}

fn relay_events(
    c: &mut Store,
    r: &Value,
    rid: &str,
    chatting: bool,
    cursor: &mut Value,
    quarantined: &mut Vec<Value>,
) -> Result<Value, Failed> {
    let path = format!("/events?after={}", py::str(cursor));
    let data = http(c, r, &path, None, None, None)?;
    for item in py::iterate(at(&data, "events")?)? {
        let e = envelope(c, r, &item, &[])?;
        let seq = at(&e, "sequence")?.clone();
        require(
            is_int(&seq) && seq.as_i64().is_some_and(|n| n > 0),
            "invalid_sequence",
            "",
        )?;
        let key = dig(&json!([rid, seq]))?;
        let fingerprint = dig(&e)?;
        if py::le(&seq, cursor)? {
            let receipt = c.get("relay_receipt", &key)?.unwrap_or_else(|| json!({}));
            require(
                py::eq(get(&receipt, "fingerprint")?, &json!(fingerprint)),
                "sequence_conflict",
                "",
            )?;
            continue;
        }
        require(py::eq(&seq, &py::add(cursor, &json!(1))?), "cursor_gap", "")?;
        // Never skip an unauthenticated delivery. A signed but unusable
        // command is isolated without applying any of its side effects.
        execute(c, "SAVEPOINT relay_item")?;
        let attempt = (|| -> Result<Option<String>, Error> {
            let ok = at(&e, "payload")?.is_object()
                && matches!(at(&e, "id")?, Value::String(s) if !s.is_empty())
                && is_int(at(&e, "at")?);
            require(ok, "invalid_event", "")?;
            if chatting {
                chat(c, r, &e)?;
                Ok(None)
            } else {
                let result = ingest(c, r, at(&e, "id")?, at(&e, "payload")?, at(&e, "at")?)?;
                Ok(if get(&result, "state")? == "poison" {
                    Some("repair_mapping".into())
                } else {
                    None
                })
            }
        })();
        let reason = match attempt {
            Ok(reason) => reason,
            Err(error) if caught(&error, true) => {
                execute(c, "ROLLBACK TO relay_item")?;
                let reason = code_of(&error, "invalid_event");
                if !QUARANTINE.contains(&reason.as_str()) {
                    execute(c, "RELEASE relay_item")?;
                    return Err(error.into());
                }
                Some(reason)
            }
            Err(error) => return Err(error.into()),
        };
        execute(c, "RELEASE relay_item")?;
        if reason.is_some() {
            quarantined.push(json!(key));
        }
        put(
            c,
            "relay_receipt",
            &key,
            &json!({"route": rid, "project": at(r, "project")?, "sequence": seq,
                    "fingerprint": fingerprint, "quarantine": reason}),
            None,
        )?;
        *cursor = seq;
    }
    Ok(put(
        c,
        "sync",
        rid,
        &json!({"cursor": cursor, "complete": true, "quarantined": quarantined}),
        None,
    )?)
}

pub fn notify(c: &mut Store, r: &Value, a: &Value) -> Result<Value, Error> {
    let q = c.need_value("question", at(a, "question")?)?;
    let ok = (|| -> Result<bool, Error> {
        Ok(at(&q, "state")? == "pending"
            && in_scope(r, &q)?
            && get(r, "preference")? != "off"
            && (!py::truthy(get(r, "thread")?)
                || py::eq(py::get(a, "thread", at(r, "thread")?)?, at(r, "thread")?))
            && members_heard(r, &q)?)
    })()?;
    require(ok, "audience", "")?;
    let qid = text(at(&q, "id")?)?;
    let rev = py::str(at(&q, "rev")?);
    let body = json!({
        "text": format!("{} [{qid} rev {rev}]", text(at(&q, "question")?)?),
        "thread": py::get(a, "thread", get(r, "thread")?)?,
    });
    send(
        c,
        r,
        &json!("notify"),
        &json!(format!("{qid}{rev}")),
        &body,
        Some(&q),
    )
}

pub fn health(c: &Store, route: &Value) -> Result<&'static str, Error> {
    if !py::truthy(at(route, "enabled")?) {
        return Ok("disabled");
    }
    for (key, purpose) in [("credential", "integration:"), ("signing", "intake:")] {
        if py::truthy(get(route, key)?) {
            let grant = record_or(c, "grant", at(route, key)?, json!({}))?;
            let action = format!("{purpose}{}", text(at(route, "id")?)?);
            let unusable = !py::truthy(get(&grant, "enabled")?)
                || py::le(py::get(&grant, "expires", &json!(0))?, &json!(now()))?
                || !py::eq(at(&grant, "project")?, at(route, "project")?)
                || !py::eq(at(&grant, "action")?, &json!(action));
            if unusable {
                return Ok("credential_unavailable");
            }
        }
    }
    let sync = record(c, "sync", at(route, "id")?)?.filter(py::truthy);
    if let Some(s) = &sync
        && !py::truthy(get(s, "complete")?)
    {
        return Ok("incomplete");
    }
    if py::truthy(get(route, "hosted")?) {
        let stale = match &sync {
            None => true,
            Some(s) => py::lt(at(s, "updated")?, &json!(now() - 300))?,
        };
        if stale {
            return Ok("stale");
        }
    }
    Ok("configured")
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    if op == "integrations.plan" || op == "integrations.configure" {
        let r = plan(c, a)?;
        if op == "integrations.plan" {
            return Ok(r);
        }
        if py::truthy(get(&r, "hosted")?) {
            let p = c.need_value("project", at(&r, "project")?)?;
            let joined = super::trackers::joined(&p, at(&r, "id")?)?;
            super::trackers::save(c, &p, &joined)?;
        }
        let zero = json!(0);
        return save_route(c, &r, py::get(a, "expected", &zero)?);
    }
    if op == "integrations.status" {
        let mut out = Vec::new();
        for r in c.all("route")? {
            let sync = record(c, "sync", at(&r, "id")?)?.unwrap_or(Value::Null);
            let health = health(c, &r)?;
            out.push(json!({"route": r, "sync": sync, "health": health}));
        }
        return Ok(Value::Array(out));
    }
    if op == "integrations.discover" {
        let p = c.need_value("project", at(a, "project")?)?;
        let pid = at(&p, "id")?.clone();
        let mut routes = Vec::new();
        for r in c.all("route")? {
            if py::eq(at(&r, "project")?, &pid) {
                routes.push(r);
            }
        }
        let local = json!("local");
        let tracker = py::get(&p, "tracker", &local)?.clone();
        let found = crate::call(
            c,
            "ontology.search",
            &json!({"project": pid, "query": "webhook integration workflow"}),
        )?;
        let lists = super::trackers::of(&p)?;
        return Ok(
            json!({"routes": routes, "tracker": tracker, "trackers": lists,
                         "sources": at(&found, "sources")?}),
        );
    }
    if op.starts_with("signals.") && op != "signals.accept" {
        c.need_value("project", at(a, "project")?)?;
        let project = at(a, "project")?;
        let route = json!({"id": format!("local:{}", text(project)?), "project": project,
                           "provider": "generic", "actions": []});
        let fallback = json!([a]);
        let events = py::get(a, "events", &fallback)?.clone();
        let mut results = Vec::new();
        for x in py::iterate(&events)? {
            let id = at(&x, "id")?.clone();
            let payload = at(&x, "payload")?.clone();
            let stamp = py::get(&x, "at", &json!(now()))?.clone();
            results.push(ingest(c, &route, &id, &payload, &stamp)?);
        }
        if op == "signals.batch" {
            return Ok(Value::Array(results));
        }
        return results
            .into_iter()
            .next()
            .ok_or_else(|| Error::raised("IndexError"));
    }
    if op == "effects.reconcile" {
        let effect = json!("effect");
        if py::get(a, "kind", &effect)? != &effect {
            return publisher_recovery::readback(c, a);
        }
        let e = c.need_value("effect", at(a, "effect")?)?;
        if at(&e, "state")? == "uncertain" && at(&e, "action")? == "issue" {
            let route = c.need_value("route", at(&e, "route")?)?;
            sync(c, &route, false)?;
        }
        return c.need_value("effect", at(&e, "id")?);
    }
    let fallback = get(a, "id")?.clone();
    let r = c.need_value("route", py::get(a, "route", &fallback)?)?;
    if op == "integrations.remove" {
        require(py::truthy(get(&r, "owned")?), "not_owned", "")?;
        let id = key_of(at(&r, "id")?)?.to_string();
        super::ticket_start::start_anew(c, at(&r, "project")?, std::slice::from_ref(&id))?;
        if py::truthy(get(&r, "hosted")?) {
            put(
                c,
                "sync",
                &id,
                &json!({"complete": false, "reason": "disabled"}),
                None,
            )?;
            let p = c.need_value("project", at(&r, "project")?)?;
            let left = super::trackers::without(&p, at(&r, "id")?)?;
            super::trackers::save(c, &p, &left)?;
        }
        let expected = at(a, "expected")?;
        return put_expected(
            c,
            "route",
            &id,
            &with(&r, json!({"enabled": false})),
            expected,
        );
    }
    require(py::truthy(at(&r, "enabled")?), "disabled", "")?;
    if op == "integrations.handoff" {
        return handoff(c, &r, a);
    }
    if op == "integrations.test" {
        let provider = at(&r, "provider")?;
        if in_set(provider, TRACKERS)? {
            let rows = tracked(c, &r, false).map_err(|f| f.error)?;
            return Ok(json!({"count": rows.len()}));
        }
        if in_set(provider, CHAT)? {
            let teams = format!(
                "/teams/{}/channels/{}",
                quote(at(&r, "target")?),
                quote(at(&r, "channel")?)
            );
            let path = match provider.as_str() {
                Some("slack") => "/api/auth.test".to_string(),
                Some("teams") => teams,
                _ => "/bot/getMe".to_string(),
            };
            let data = http(c, &r, &path, None, None, None).map_err(|f| f.error)?;
            return Ok(json!({"verified": dig(&data)?}));
        }
        let mut observed = false;
        for k in c.all("signal")? {
            if py::eq(at(&k, "route")?, at(&r, "id")?) {
                observed = true;
                break;
            }
        }
        return Ok(json!({"configured": true, "observed": observed}));
    }
    if op == "integrations.sync" {
        let open_only = py::get(a, "open_only", &json!(false))?.clone();
        let ok = match &open_only {
            Value::Bool(false) => true,
            Value::Bool(true) => {
                at(&r, "provider")? == "github" && !py::within(at(&r, "actions")?, &json!("relay"))?
            }
            _ => false,
        };
        require(ok, "invalid_open_only", "")?;
        if py::within(at(&r, "actions")?, &json!("relay"))? {
            return relay(c, &r);
        }
        return sync(c, &r, open_only == true);
    }
    if op == "integrations.send" {
        let action = at(a, "action")?.clone();
        let key = at(a, "key")?.clone();
        let body = at(a, "body")?.clone();
        return send(c, &r, &action, &key, &body, None);
    }
    if op == "chat.notify" {
        return notify(c, &r, a);
    }
    let calls = if op == "chat.receive" {
        CHAT_CALLS
    } else {
        INGEST_CALLS
    };
    let e = envelope(c, &r, a, calls)?;
    if op == "chat.receive" {
        return chat(c, &r, &e);
    }
    require(
        py::within(at(&r, "actions")?, &json!("intake"))?,
        "denied",
        "",
    )?;
    ingest(c, &r, at(&e, "id")?, at(&e, "payload")?, at(&e, "at")?)
}

/// `urllib.request` as `http` uses it: no proxy, no redirects, a 5 second socket timeout, and
/// at most 4 MiB of response.
pub mod transport {
    use super::{Failed, int_text};
    use crate::py;
    use mw_store::{Error, FALLBACK, now};
    use serde_json::{Value, json};
    use std::io::Read;
    use std::time::Duration;

    #[derive(Debug, Clone, PartialEq)]
    pub struct Request {
        pub url: String,
        pub method: String,
        /// In Python's insertion order, with the names given to `urllib.request.Request`.
        pub headers: Vec<(String, String)>,
        pub data: Option<Vec<u8>>,
    }

    const LIMIT: u64 = 4 << 20;

    fn failure(code: &str) -> Failed {
        Error::new(code, "").into()
    }

    /// The URL ureq is given, and the `Host` header urllib sends, for a URL urllib would request;
    /// `unavailable` where urllib raises a ValueError (InvalidURL, UnicodeEncodeError) before it
    /// connects, and FALLBACK for a URL the two clients do not read alike.
    pub fn prepare(url: &str) -> Result<(String, String), Error> {
        // http.client refuses control characters and spaces, and sends the request line as ASCII.
        if url
            .chars()
            .any(|ch| ch <= ' ' || ch == '\x7f' || !ch.is_ascii())
        {
            return Err(Error::new("unavailable", ""));
        }
        let different = || Error::new(FALLBACK, "a URL urllib and ureq read differently");
        let (scheme, rest) = url.split_once("://").ok_or_else(different)?;
        let scheme = scheme.to_ascii_lowercase();
        if !matches!(scheme.as_str(), "http" | "https") {
            return Err(different());
        }
        let end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
        let netloc = &rest[..end];
        let (host, port) = netloc.split_once(':').unwrap_or((netloc, ""));
        let simple_host = !host.is_empty()
            && host
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'.' || b == b'-');
        let simple_port = port.is_empty()
            || (port.len() <= 5
                && port.bytes().all(|b| b.is_ascii_digit())
                && port.parse::<u32>().is_ok_and(|p| p <= 65535));
        if !simple_host || !simple_port || (netloc.ends_with(':')) {
            return Err(different());
        }
        let target = format!("{scheme}://{netloc}{}", &rest[end..]);
        ureq::http::Uri::try_from(target.as_str()).map_err(|_| different())?;
        Ok((target, netloc.to_string()))
    }

    /// `urllib.request.build_opener(NoRedirect, ProxyHandler({})).open(request, timeout=5)` and
    /// the reading and decoding `http` does.
    pub fn send(request: &Request) -> Result<Value, Failed> {
        let (url, host) = prepare(&request.url)?;
        let mut headers = Vec::new();
        for (name, value) in &request.headers {
            // http.client encodes header values as Latin-1 and refuses a bare CR or LF.
            if value.chars().any(|ch| u32::from(ch) > 0xff) {
                return Err(failure("unavailable"));
            }
            let bytes: Vec<u8> = value.chars().map(|ch| u32::from(ch) as u8).collect();
            // Python sends other control characters as they are; the HTTP crate refuses them.
            let Ok(header) = ureq::http::HeaderValue::from_bytes(&bytes) else {
                return Err(failure("unavailable"));
            };
            headers.push((name.clone(), header));
        }
        let mut roots = Vec::new();
        for cert in rustls_native_certs::load_native_certs().certs {
            roots.push(ureq::tls::Certificate::from_der(cert.as_ref()).to_owned());
        }
        let tls = ureq::tls::TlsConfig::builder()
            .root_certs(ureq::tls::RootCerts::Specific(std::sync::Arc::new(roots)))
            .build();
        let five = Some(Duration::from_secs(5));
        let agent: ureq::Agent = ureq::Agent::config_builder()
            .tls_config(tls)
            .proxy(None)
            .max_redirects(0)
            .max_redirects_will_error(false)
            .http_status_as_error(false)
            .user_agent("Python-urllib/3.14")
            .accept("")
            .accept_encoding("identity")
            .timeout_resolve(five)
            .timeout_connect(five)
            .timeout_send_request(five)
            .timeout_send_body(five)
            .timeout_recv_response(five)
            .timeout_recv_body(five)
            .build()
            .into();
        let mut builder = ureq::http::Request::builder()
            .method(request.method.as_str())
            .uri(url.as_str());
        for (name, value) in headers {
            builder = builder.header(name.as_str(), value);
        }
        builder = builder
            .header("Host", host.as_str())
            .header("Connection", "close");
        let sent = match &request.data {
            Some(data) => builder
                .body(data.clone())
                .map_err(|_| failure("unavailable"))
                .map(|r| agent.run(r)),
            None => builder
                .body(())
                .map_err(|_| failure("unavailable"))
                .map(|r| agent.run(r)),
        }?;
        let Ok(mut response) = sent else {
            return Err(failure("unavailable"));
        };
        let status = response.status().as_u16();
        if !(200..300).contains(&status) {
            // http.client reads header values as Latin-1.
            let header = |name: &str| -> Option<String> {
                response
                    .headers()
                    .get(name)
                    .map(|v| v.as_bytes().iter().map(|&b| char::from(b)).collect())
            };
            if matches!(status, 301 | 302 | 303 | 307 | 308)
                && let Some(location) = header("location").or_else(|| header("uri"))
            {
                match super::super::ops::redirect_allowed(&location) {
                    Ok(true) => return Err(failure("REDIRECT_DENIED")),
                    Ok(false) => {}
                    Err(_) => return Err(failure("unavailable")),
                }
            }
            let mut failed = failure(&format!("http_{status}"));
            if status == 429 {
                failed.retry = retry_after(&header("retry-after").unwrap_or_default(), now())
                    .map_err(Failed::from)?;
            }
            return Err(failed);
        }
        let mut raw = Vec::new();
        let read = response
            .body_mut()
            .with_config()
            .limit(u64::MAX)
            .reader()
            .take(LIMIT + 1)
            .read_to_end(&mut raw);
        if read.is_err() {
            return Err(failure("unavailable"));
        }
        if raw.len() as u64 > LIMIT {
            return Err(failure("oversize"));
        }
        let data = if raw.is_empty() {
            json!({})
        } else {
            // A body Python parses into values Rust cannot hold (NaN, integers past 64 bits, lone
            // surrogates, UTF-16) arrives after the request was made: it reads as unavailable.
            py::json::loads(&raw).map_err(|_| failure("unavailable"))?
        };
        if let Value::Object(m) = &data {
            let errors = m.get("errors").is_some_and(py::truthy);
            if errors || m.get("ok") == Some(&Value::Bool(false)) {
                return Err(failure("provider_error"));
            }
        }
        Ok(data)
    }

    /// The `retry` a 429 carries: `max(1, delay)` from `Retry-After` seconds or an HTTP date,
    /// and 60 where Python's parsing raises ValueError, TypeError, OverflowError or OSError.
    /// Seconds beyond 2^62 are held at 2^62 (Python keeps the exact integer).
    pub fn retry_after(retry: &str, now: i64) -> Result<i64, Error> {
        const CAP: i64 = 1 << 62;
        let delay = if !retry.is_empty() && retry.bytes().all(|b| b.is_ascii_digit()) {
            retry.parse::<i64>().unwrap_or(CAP).min(CAP)
        } else {
            match http_date(retry)? {
                Some(seconds) => seconds - now,
                None => 60,
            }
        };
        Ok(delay.max(1))
    }

    const MONTHS: [&str; 24] = [
        "jan",
        "feb",
        "mar",
        "apr",
        "may",
        "jun",
        "jul",
        "aug",
        "sep",
        "oct",
        "nov",
        "dec",
        "january",
        "february",
        "march",
        "april",
        "may",
        "june",
        "july",
        "august",
        "september",
        "october",
        "november",
        "december",
    ];
    const DAYS: [&str; 7] = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
    const ZONES: [(&str, i64); 14] = [
        ("UT", 0),
        ("UTC", 0),
        ("GMT", 0),
        ("Z", 0),
        ("AST", -400),
        ("ADT", -300),
        ("EST", -500),
        ("EDT", -400),
        ("CST", -600),
        ("CDT", -500),
        ("MST", -700),
        ("MDT", -600),
        ("PST", -800),
        ("PDT", -700),
    ];

    /// `int(s)`: Ok(None) for ValueError, Err(()) past 64 bits (Python's later OverflowError).
    fn int(s: &str) -> Result<Option<i64>, ()> {
        match int_text(s) {
            Ok(n) => Ok(Some(n)),
            Err(e) if e.code == FALLBACK => Err(()),
            Err(_) => Ok(None),
        }
    }

    /// The last character of `s`, or Python's IndexError for an empty string.
    fn last(s: &str) -> Result<char, Error> {
        s.chars()
            .next_back()
            .ok_or_else(|| Error::raised("IndexError"))
    }

    fn drop_last(s: &str) -> String {
        let mut chars = s.chars();
        chars.next_back();
        chars.as_str().to_string()
    }

    /// `email.utils._parsedate_tz(data)`: the date fields and UTC offset (None for a naive date).
    /// Ok(None) where Python returns None, and also where an integer is past 64 bits (Python then
    /// raises OverflowError, which `http` catches as it catches None's ValueError).
    #[allow(clippy::type_complexity)]
    fn parsedate_tz(data: &str) -> Result<Option<([i64; 6], Option<i64>)>, Error> {
        if data.is_empty() {
            return Ok(None);
        }
        let mut data: Vec<String> = py::split(data).into_iter().map(String::from).collect();
        if data.is_empty() {
            return Ok(None);
        }
        let first = crate::pylib::text::lower(&data[0]);
        if data[0].ends_with(',') || DAYS.contains(&first.as_str()) {
            data.remove(0);
        } else if let Some(i) = data[0].rfind(',') {
            data[0] = data[0][i + 1..].to_string();
        }
        if data.len() == 3 {
            let stuff: Vec<String> = data[0].split('-').map(String::from).collect();
            if stuff.len() == 3 {
                data = stuff.into_iter().chain(data[1..].iter().cloned()).collect();
            }
        }
        if data.len() == 4 {
            let s = data[3].clone();
            let i = s.find('+').or_else(|| s.find('-'));
            match i.filter(|&i| i > 0) {
                Some(i) => {
                    data.truncate(3);
                    data.push(s[..i].to_string());
                    data.push(s[i..].to_string());
                }
                None => data.push(String::new()),
            }
        }
        if data.len() < 5 {
            return Ok(None);
        }
        data.truncate(5);
        let [mut dd, mm, mut yy, mut tm, mut tz]: [String; 5] =
            data.try_into().expect("five fields");
        if dd.is_empty() || mm.is_empty() || yy.is_empty() {
            return Ok(None);
        }
        let mut mm = crate::pylib::text::lower(&mm);
        if !MONTHS.contains(&mm.as_str()) {
            let lowered = crate::pylib::text::lower(&dd);
            dd = mm;
            mm = lowered;
            if !MONTHS.contains(&mm.as_str()) {
                return Ok(None);
            }
        }
        let mut month = MONTHS.iter().position(|m| *m == mm).expect("month") as i64 + 1;
        if month > 12 {
            month -= 12;
        }
        if last(&dd)? == ',' {
            dd = drop_last(&dd);
        }
        if yy.find(':').is_some_and(|i| i > 0) {
            std::mem::swap(&mut yy, &mut tm);
        }
        if last(&yy)? == ',' {
            yy = drop_last(&yy);
            if yy.is_empty() {
                return Ok(None);
            }
        }
        // str.isdigit for a Latin-1 header value: ASCII digits and superscripts one to three.
        let first = yy
            .chars()
            .next()
            .ok_or_else(|| Error::raised("IndexError"))?;
        if !(first.is_ascii_digit() || matches!(first, '\u{b2}' | '\u{b3}' | '\u{b9}')) {
            std::mem::swap(&mut yy, &mut tz);
        }
        if last(&tm)? == ',' {
            tm = drop_last(&tm);
        }
        let mut parts: Vec<String> = tm.split(':').map(String::from).collect();
        if parts.len() == 1 && parts[0].contains('.') {
            parts = parts[0].split('.').map(String::from).collect();
            if !(2..=3).contains(&parts.len()) {
                return Ok(None);
            }
        } else if !(2..=3).contains(&parts.len()) {
            return Ok(None);
        }
        if parts.len() == 2 {
            parts.push("0".into());
        }
        let mut fields = [0i64; 6];
        for (slot, text) in [
            (0, &yy),
            (2, &dd),
            (3, &parts[0]),
            (4, &parts[1]),
            (5, &parts[2]),
        ] {
            match int(text) {
                Ok(Some(n)) => fields[slot] = n,
                Ok(None) | Err(()) => return Ok(None),
            }
        }
        fields[1] = month;
        if fields[0] < 100 {
            fields[0] += if fields[0] > 68 { 1900 } else { 2000 };
        }
        let tz = tz.to_ascii_uppercase();
        let mut offset = None;
        if let Some((_, o)) = ZONES.iter().find(|(name, _)| *name == tz) {
            offset = Some(*o);
        } else {
            match int(&tz) {
                Ok(Some(n)) => {
                    offset = Some(n);
                    if n == 0 && tz.starts_with('-') {
                        offset = None;
                    }
                }
                Ok(None) => {}
                Err(()) => return Ok(None),
            }
        }
        if let Some(o) = offset.filter(|o| *o != 0) {
            let (sign, o) = if o < 0 { (-1, -o) } else { (1, o) };
            offset = Some(sign * ((o / 100) * 3600 + (o % 100) * 60));
        }
        Ok(Some((fields, offset)))
    }

    fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
        let y = if m <= 2 { y - 1 } else { y };
        let era = y.div_euclid(400);
        let yoe = y.rem_euclid(400);
        let mp = (m + 9) % 12;
        let doy = (153 * mp + 2) / 5 + d - 1;
        let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
        era * 146_097 + doe - 719_468
    }

    fn valid(f: &[i64; 6]) -> bool {
        let leap = f[0] % 4 == 0 && (f[0] % 100 != 0 || f[0] % 400 == 0);
        let days = [
            31,
            if leap { 29 } else { 28 },
            31,
            30,
            31,
            30,
            31,
            31,
            30,
            31,
            30,
            31,
        ];
        (1..=9999).contains(&f[0])
            && (1..=12).contains(&f[1])
            && f[2] >= 1
            && f[2] <= days[(f[1] - 1) as usize]
            && (0..24).contains(&f[3])
            && (0..60).contains(&f[4])
            && (0..60).contains(&f[5])
    }

    fn utc_seconds(f: &[i64; 6]) -> i64 {
        days_from_civil(f[0], f[1], f[2]) * 86_400 + f[3] * 3600 + f[4] * 60 + f[5]
    }

    /// `local(u)` of CPython's datetime module for Unix seconds: the local wall clock at `u`,
    /// read as if it were UTC; None where localtime fails or leaves years 1 to 9999.
    fn local(u: i64) -> Option<i64> {
        let t = libc::time_t::try_from(u).ok()?;
        // SAFETY: `tm` is plain data that localtime_r fills; both pointers are valid for the call.
        let mut tm: libc::tm = unsafe { std::mem::zeroed() };
        if unsafe { libc::localtime_r(&t, &mut tm) }.is_null() {
            return None;
        }
        let f = [
            i64::from(tm.tm_year) + 1900,
            i64::from(tm.tm_mon) + 1,
            i64::from(tm.tm_mday),
            i64::from(tm.tm_hour),
            i64::from(tm.tm_min),
            i64::from(tm.tm_sec),
        ];
        (1..=9999).contains(&f[0]).then(|| utc_seconds(&f))
    }

    /// `local_to_seconds` of CPython's datetime module with fold 0, in Unix seconds.
    fn local_to_seconds(f: &[i64; 6]) -> Option<i64> {
        const FOLD: i64 = 24 * 3600;
        let t = utc_seconds(f);
        let a = local(t)? - t;
        let u1 = t - a;
        let t1 = local(u1)?;
        let b;
        if t1 == t {
            let u2 = u1 - FOLD;
            b = local(u2)? - u2;
            if a == b {
                return Some(u1);
            }
        } else {
            b = t1 - u1;
        }
        let u2 = t - b;
        let t2 = local(u2)?;
        if t2 == t {
            return Some(u2);
        }
        if t1 == t {
            return Some(u1);
        }
        Some(u1.max(u2))
    }

    /// `int(email.utils.parsedate_to_datetime(data).timestamp())`, or None where that raises an
    /// exception `http` catches. Err carries one it does not (IndexError).
    pub fn http_date(data: &str) -> Result<Option<i64>, Error> {
        let Some((f, offset)) = parsedate_tz(data)? else {
            return Ok(None);
        };
        if !valid(&f) {
            return Ok(None);
        }
        Ok(match offset {
            None => local_to_seconds(&f),
            Some(o) if o.abs() < 86_400 => Some(utc_seconds(&f) - o),
            Some(_) => None,
        })
    }
}

/// `read_ticket(c, r, key)`: one issue as people wrote it, with every comment. For the moment
/// only: nothing here is stored.
///
/// A comment is from the team only when the tracker says so. A name proves nothing, and what is
/// unclear is outside.
pub fn read_ticket(c: &mut Store, r: &Value, key: &str) -> Result<Value, Error> {
    let call = |c: &mut Store, path: &str, body: Option<&Value>| {
        http(c, r, path, body, None, None).map_err(|f| f.error)
    };
    let actions = at(r, "actions")?;
    require(
        py::within(actions, &json!("sync"))? && py::truthy(at(r, "enabled")?),
        "denied",
        "",
    )?;
    let provider = at(r, "provider")?;
    // `sorted(rows, key=lambda n: n["at"])`: trackers give times as text.
    let sort_by_at = |rows: &mut Vec<Value>| -> Result<(), Error> {
        if rows.len() > 1 && !rows.iter().all(|n| n["at"].is_string()) {
            return Err(Error::new(FALLBACK, "comment times that are not text"));
        }
        rows.sort_by(|a, b| py::cmp(&a["at"], &b["at"]).unwrap_or(Ordering::Equal));
        Ok(())
    };
    if provider == "github" {
        let digits = key.len() <= 12 && !key.is_empty() && key.bytes().all(|b| b.is_ascii_digit());
        require(digits, "invalid_ticket", "")?;
        let base = format!("/repos/{}/issues/{key}", text(at(r, "target")?)?);
        let x = call(c, &base, None)?;
        let mut notes = Vec::new();
        let mut done = false;
        for page in 1..11 {
            let more_page = if page > 1 {
                format!("&page={page}")
            } else {
                String::new()
            };
            let more = call(c, &format!("{base}/comments?per_page=100{more_page}"), None)?;
            let items = py::iterate(&more)?;
            let n = match &more {
                Value::Array(a) => a.len(),
                Value::Object(m) => m.len(),
                Value::String(s) => py::len(s),
                _ => return Err(Error::raised("TypeError")),
            };
            notes.extend(items);
            if n < 100 {
                done = true;
                break;
            }
        }
        require(done, "page_budget", "")?;
        let mut rows = Vec::new();
        for n in &notes {
            let who = get_or_default(n, "user", json!({}))?;
            let kind = get(&who, "type")?.clone();
            let association = get(n, "author_association")?;
            let team = ["OWNER", "MEMBER", "COLLABORATOR"]
                .iter()
                .any(|a| association == *a);
            rows.push(json!({
                "id": py::str(get(n, "id")?), "at": at(n, "created_at")?,
                "bot": kind == "Bot", "by": get(&who, "login")?,
                "outside": kind != "User" || !team, "text": get_or_default(n, "body", json!(""))?,
            }));
        }
        return Ok(
            json!({"title": at(&x, "title")?, "text": get_or_default(&x, "body", json!(""))?,
                         "comments": rows}),
        );
    }
    if provider == "linear" {
        let mut rows = Vec::new();
        let mut after = Value::Null;
        let mut x = Value::Null;
        let mut done = false;
        for _ in 0..10 {
            let query = concat!(
                "query($id:String!,$after:String){issue(id:$id){title description ",
                "comments(first:100,after:$after){nodes{id body createdAt user{id app} externalUser{id} botActor{id}} ",
                "pageInfo{hasNextPage endCursor}}}}"
            );
            let body = json!({"query": query, "variables": {"id": key, "after": after}});
            let answer = call(c, "/graphql", Some(&body))?;
            x = at(at(&answer, "data")?, "issue")?.clone();
            let comments = at(&x, "comments")?;
            for n in py::iterate(at(comments, "nodes")?)? {
                let who = get_or_default(&n, "user", json!({}))?;
                let app = get(&who, "app")?;
                let bot = py::truthy(get(&n, "botActor")?) || py::truthy(app);
                let outside = *app != Value::Bool(false)
                    || py::truthy(get(&n, "externalUser")?)
                    || py::truthy(get(&n, "botActor")?);
                rows.push(json!({
                    "id": py::str(get(&n, "id")?), "at": at(&n, "createdAt")?, "by": get(&who, "id")?,
                    "bot": bot, "outside": outside, "text": at(&n, "body")?,
                }));
            }
            let info = at(comments, "pageInfo")?;
            after = at(info, "endCursor")?.clone();
            if !py::truthy(at(info, "hasNextPage")?) {
                done = true;
                break;
            }
        }
        require(done, "page_budget", "")?;
        sort_by_at(&mut rows)?;
        return Ok(
            json!({"title": at(&x, "title")?, "text": get_or_default(&x, "description", json!(""))?,
                         "comments": rows}),
        );
    }
    let jira_key = crate::pylib::re::Regex::new("[A-Za-z][A-Za-z0-9_]*-[0-9]+")
        .fullmatch(key)
        .is_some();
    require(provider == "jira" && jira_key, "invalid_ticket", "")?;
    let answer = call(
        c,
        &format!("/rest/api/3/issue/{key}?fields=summary,description,comment"),
        None,
    )?;
    let f = at(&answer, "fields")?;
    let notes = get_or_default(f, "comment", json!({}))?;
    let mut rows = py::iterate(&py::get(&notes, "comments", &json!([]))?.clone())?;
    let total = py::get(&notes, "total", &json!(rows.len()))?.clone();
    if py::lt(&json!(rows.len()), &total)? {
        rows = Vec::new();
        let mut done = false;
        for _ in 0..10 {
            let more = call(
                c,
                &format!(
                    "/rest/api/3/issue/{key}/comment?maxResults=100&startAt={}",
                    rows.len()
                ),
                None,
            )?;
            let page = at(&more, "comments")?;
            rows.extend(py::iterate(page)?);
            if py::le(at(&more, "total")?, &json!(rows.len()))? || !py::truthy(page) {
                done = true;
                break;
            }
        }
        require(done, "page_budget", "")?;
    }
    let mut out = Vec::new();
    for n in &rows {
        let who = get_or_default(n, "author", json!({}))?;
        let kind = get(&who, "accountType")?.clone();
        out.push(json!({
            "id": py::str(get(n, "id")?), "at": at(n, "created")?,
            "outside": kind != "atlassian" || *get(&who, "active")? == Value::Bool(false),
            "bot": kind == "app", "by": get(&who, "accountId")?,
            "text": py::strip(&plain(at(n, "body")?)?).to_string(),
        }));
    }
    sort_by_at(&mut out)?;
    let description = get(f, "description")?.clone();
    Ok(
        json!({"title": at(f, "summary")?, "text": py::strip(&plain(&description)?).to_string(),
              "comments": out, "body_hash": dig(&json!(canon(&description)?))?}),
    )
}

/// A stand-in for the tracker in tests that compare with Python, which patches `signals.http`.
#[cfg(test)]
pub(crate) mod fake {
    use mw_store::Error;
    use serde_json::Value;
    use std::cell::RefCell;

    /// The path, the body and the method of a request, and what the tracker says to it.
    type Reply = Box<dyn Fn(&str, Option<&Value>, Option<&str>) -> Result<Value, Error>>;

    thread_local! {
        pub(crate) static HTTP: RefCell<Option<Reply>> = const { RefCell::new(None) };
    }

    pub(super) fn reply(
        path: &str,
        body: Option<&Value>,
        method: Option<&str>,
    ) -> Option<Result<Value, Error>> {
        HTTP.with(|h| h.borrow().as_ref().map(|f| f(path, body, method)))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::twin::{root, run_python, show};

    /// Python's outcome for each case: `cases` is a JSON list, `body` maps one case `x` to a
    /// value; each line printed is `{"ok": v}`, `{"error": code, "message": text}` or
    /// `{"exception": name}`.
    fn python(cases: &Value, body: &str) -> Vec<Value> {
        let script = format!(
            "import json, sys, hmac, urllib.parse\nsys.path.insert(0, 'engine')\n\
             import signals\nfrom core import Error, canonical\n\
             def one(x):\n    return {body}\n\
             for x in json.load(sys.stdin):\n    try:\n        print(canonical({{'ok': one(x)}}))\n\
             \x20   except Error as e:\n        print(canonical({{'error': e.code, 'message': str(e)}}))\n\
             \x20   except Exception as e:\n        print(canonical({{'exception': type(e).__name__}}))\n"
        );
        let out = run_python(&["-c", &script], cases.to_string().as_bytes(), &root());
        let lines: Vec<Value> = String::from_utf8(out)
            .expect("utf-8")
            .lines()
            .map(|l| serde_json::from_str(l).expect("json"))
            .collect();
        assert_eq!(
            lines.len(),
            cases.as_array().expect("cases").len(),
            "python output"
        );
        lines
    }

    fn compare(cases: Value, body: &str, rust: impl Fn(&Value) -> Result<Value, Error>) {
        let expected = python(&cases, body);
        for (case, want) in cases.as_array().expect("cases").iter().zip(expected) {
            let got = rust(case);
            if got.as_ref().is_err_and(|e| e.code == FALLBACK) {
                panic!("fell back on {case}");
            }
            assert_eq!(
                mw_core::canonical(&show(got)).expect("canonical"),
                mw_core::canonical(&want).expect("canonical"),
                "case {case}"
            );
        }
    }

    #[test]
    fn same_title_matches_python() {
        let key = concat!("ghp_", "0123456789abcdefghij0123456789abcdef");
        let long = "word ".repeat(120);
        let mut cases = Vec::new();
        for title in [
            json!("Fix the login page"),
            json!("  Fix   the\tlogin page "),
            json!(""),
            json!("   "),
            json!(format!("Rotate {key}")),
            json!(long),
            json!(7),
        ] {
            let shown = heading(&title).ok();
            let note = title
                .as_str()
                .map(|_| format!("{LEFT_OUT}{}]", &dig(&title).expect("digest")[..12]));
            for kept in [
                json!(null),
                json!(""),
                json!(NO_TITLE),
                json!("Fix the login page"),
                json!(shown),
                json!(note),
                json!(long.split_whitespace().collect::<Vec<_>>().join(" ")),
                json!(3),
            ] {
                cases.push(json!([kept, title.clone()]));
            }
        }
        compare(Value::Array(cases), "signals.same_title(*x)", |x| {
            same_title(&x[0], &x[1]).map(|b| json!(b))
        });
    }

    #[test]
    fn urlsplit_matches_python() {
        let urls = json!([
            "https://example.com",
            "HTTPS://Example.COM:8443/base//",
            "https://user@example.com",
            "https://u:p@Host.Example:1/x",
            "https://:pw@example.com",
            "https://@example.com",
            "https://example.com/?a=1",
            "https://example.com/#f",
            "https://example.com?",
            "https://",
            "//example.com",
            "ftp://example.com",
            "  https://example.com",
            "https://exa\tmple.com",
            "///",
            "",
            "example.com",
            "mailto:a@b",
            "1https://x",
            "http://127.0.0.1:9000/",
            "http://LOCALHOST",
            "https://a@b@c:5/p",
            "https://host%25ZONE/",
            "https://x.example]",
            "https://[x.example",
            "https:x/y",
            "https://h/p?q#f?g",
            "\u{0}https://h",
            "https://h:port/",
            "a+b-c.d://h"
        ]);
        compare(
            urls,
            "(lambda u: dict(scheme=u.scheme, netloc=u.netloc, query=u.query, fragment=u.fragment, \
             username=u.username, password=u.password, hostname=u.hostname))(urllib.parse.urlsplit(x))",
            |x| {
                let u = urlsplit(x.as_str().expect("url"), false)?;
                Ok(
                    json!({"scheme": u.scheme, "netloc": u.netloc, "query": u.query,
                    "fragment": u.fragment, "username": u.username(), "password": u.password(),
                    "hostname": u.hostname()}),
                )
            },
        );
        for url in ["https://[::1]/", "https://ex\u{e4}mple.com/"] {
            assert_eq!(urlsplit(url, false).expect_err("fallback").code, FALLBACK);
            assert!(urlsplit(url, true).is_ok());
        }
    }

    /// `clean` and `heading` on titles with keys, words that end in "sk-" and blanks.
    #[test]
    fn headings_match_python() {
        compare(
            json!([
                "Update the task-list view",
                "desk-setup for the new office",
                "sk-live key sk-abc",
                "risk-assessment-for-the-quarterly-planning-cycle",
                "task-a1b2c3d4e5f6g7h8i9j0k1",
                "task-ABCDEFGHIJKLMNOPQRSTUVWXYZ",
                "Ask-ABCDEFGHIJKLMNOPQRSTUVWXYZ0",
                "\u{17f}k-hidden",
                "1sk-x",
                "\u{e9}sk-x",
                "",
                "   ",
                "y".repeat(5000),
                "Bearer abc",
                "[no title]",
                "[title left out, it seems to hold a credential 0123456789ab]",
                5,
                null
            ]),
            "[signals.heading(x), signals.stands_in(signals.heading(x))]",
            |x| {
                let h = heading(x)?;
                Ok(json!([h, stands_in(&json!(h))]))
            },
        );
    }

    #[test]
    fn text_helpers_match_python() {
        compare(
            json!([
                "a b",
                "  many   spaces\n\there ",
                "x".repeat(600),
                "y".repeat(5000),
                "Bearer x",
                "PASSWORD: no",
                "secret://a",
                "ghp_x",
                "sk-1",
                "@everyone",
                "<!here>",
                "fine sk",
                5,
                null,
                ["a"],
                "\u{a0}nbsp\u{2003}em\u{1c}sep",
                "caf\u{e9} \u{1F600}"
            ]),
            "[signals.clean(x), signals.clean(x, limit=3)] if True else None",
            |x| Ok(json!([clean(x, 500)?, clean(x, 3)?])),
        );
        compare(
            json!([
                "a b",
                "",
                "x/y",
                "~-_.",
                "caf\u{e9}",
                5,
                null,
                true,
                1.5,
                "%20",
                "\u{1F600}"
            ]),
            "signals.quote(x)",
            |x| Ok(json!(quote(x))),
        );
        compare(
            json!([
                "0",
                "-12",
                "+7",
                " 42 ",
                "1_000",
                "1__0",
                "_1",
                "1_",
                "",
                "-",
                "x",
                "\u{663}\u{661}",
                "9223372036854775807",
                "-9223372036854775808",
                "0x10",
                "1.5",
                "\u{2003}8\u{a0}"
            ]),
            "int(x)",
            |x| int_text(x.as_str().expect("text")).map(Value::from),
        );
        compare(
            json!([
                ["", ""],
                ["key", "message"],
                ["k".repeat(64), "m"],
                ["k".repeat(65), "m"],
                ["k".repeat(200), "long".repeat(100)],
                ["caf\u{e9}", "\u{1F600}"]
            ]),
            "hmac.digest(x[0].encode(), x[1].encode(), 'sha256').hex()",
            |x| {
                let d = hmac_sha256(
                    x[0].as_str().expect("key").as_bytes(),
                    x[1].as_str().expect("message").as_bytes(),
                );
                Ok(json!(
                    d.iter().map(|b| format!("{b:02x}")).collect::<String>()
                ))
            },
        );
        compare(
            json!([
                ["ab", "ab"],
                ["ab", "ac"],
                ["ab", 5],
                ["ab", null],
                ["\u{e9}", "\u{e9}"],
                ["a", "\u{e9}"]
            ]),
            "hmac.compare_digest(x[0], x[1])",
            |x| compare_digest(x[0].as_str().expect("a"), &x[1]).map(Value::from),
        );
    }

    #[test]
    fn signal_helpers_match_python() {
        compare(
            json!([
                ["cloudwatch", {"detail": {"alarmName": "a", "state": {"value": "ALARM"}}}],
                ["cloudwatch", {"detail": {"alarmName": "a"}}],
                ["datadog", {"alert_id": 7, "transition": "Triggered"}],
                ["dynatrace", {"problemId": "p", "status": "OPEN"}],
                ["newrelic", {"issueId": "i", "state": "ACTIVATED"}],
                ["posthog", {"event": "e"}],
                ["sentry", {"data": {"issue": {"id": "9"}}, "action": "resolved"}],
                ["sentry", {"data": []}],
                ["github", {"deployment_status": {"id": 3, "state": "failure"}, "check_run": {"id": 1}}],
                ["github", {"deployment_status": null}],
                ["github", {"check_run": {"id": 1, "conclusion": "success"}}],
                ["github", {"check_run": {"id": 1, "conclusion": null, "status": "queued"}}],
                ["github", {"check_run": {}, "workflow_run": {"id": 2, "state": "x"}}],
                ["github", {"check_run": null}],
                ["github", {"workflow_run": "run"}],
                ["github", []],
                ["local", {"subject": "s", "state": "ok"}],
                [null, {"subject": "s"}],
                ["local", "text"]
            ]),
            "list(signals.mapped(x[0], x[1]))",
            |x| mapped(&x[0], &x[1]).map(|(a, b)| json!([a, b])),
        );
        let route = json!({"origin": "https://api.github.com", "target": "o/r"});
        compare(
            json!([
                [5, {"id": 9, "created_at": "2026-01-02T03:04:05Z"}],
                [5, {"id": 0, "created_at": "2026-01-02T03:04:05.123+02:30"}],
                [5, {"id": -1, "created_at": "2026-01-02T03:04:05"}],
                [5, {"id": true, "created_at": "2026-01-02"}],
                [5, {"id": 1.0, "created_at": "garbage"}],
                [5, {"id": "9", "created_at": 5}],
                [5, {"created_at": "0001-01-01T00:00:00+01:00"}],
                [5, {"created_at": "9999-12-31T23:59:59-01:00"}],
                [5, {"created_at": "2026-W01-1T00:00Z"}],
                ["d", {}],
                ["d", []]
            ]),
            "signals.deployment_order(dict(origin='https://api.github.com', target='o/r'), x[0], x[1])",
            |x| deployment_order(&route, &x[0], &x[1]),
        );
        compare(
            json!([
                [{"source": "a", "created": "2", "number": 1}, {"source": "a", "created": "1", "number": 9}],
                [{"source": "a", "created": "1", "number": 1}, {"source": "a", "created": "1", "number": 9}],
                [{"source": "a", "created": null, "number": 3}, {"source": "b", "created": null, "number": 1}],
                [{"source": "a", "created": null, "number": 3}, {"source": "a", "created": "x", "number": 1}],
                [{"source": "a", "created": 5, "number": 3}, {"source": "a", "created": "x", "number": 1}],
                [{"source": "a"}, {"source": "a"}]
            ]),
            "signals.provider_order(x[0], x[1])",
            |x| provider_order(&x[0], &x[1]).map(|v| json!(v)),
        );
        compare(
            json!([
                [{"id": "r"}, {}, {"project": "p"}, "s", "assertion", null],
                [{"id": "r"}, {"group": "g"}, {"project": "p", "environment": "e", "service": "s",
                  "release": "v"}, "s", "runner", null],
                [{"id": "r"}, {"group": null}, {"project": "p"}, "s", "assertion", ["x", 1]],
                [{"id": "r"}, {"group": 0}, {"project": "p"}, "s", "assertion", "scoped"],
                [{}, {}, {"project": "p"}, "s", "assertion", null],
                [{"id": "r"}, {}, {}, "s", "assertion", null],
                [{"id": "r"}, [], {"project": "p"}, "s", "assertion", null]
            ]),
            "signals.episode_key(x[0], x[1], x[2], x[3], x[4], x[5]) if x[5] is not None \
             else signals.episode_key(x[0], x[1], x[2], x[3], x[4])",
            |x| {
                let scoped = (!x[5].is_null()).then_some(&x[5]);
                episode_key(&x[0], &x[1], &x[2], &x[3], &x[4], scoped).map(Value::from)
            },
        );
        compare(
            json!([
                ["r", {"subject": "s"}], ["r", {"deployment": "7", "subject": "s"}],
                ["r", {"deployment": "7", "deployment_kind": "deployment_status"}],
                ["r", {"deployment": "7", "deployment_kind": "deployment"}],
                ["r", {"deployment": 7, "deployment_kind": "x"}], ["r", {"deployment": ""}],
                [5, {"subject": "s"}], ["r", {"subject": 5}], ["r", {}]
            ]),
            "signals.alert(x[0], x[1])",
            |x| alert(&x[0], &x[1]).map(Value::from),
        );
        compare(
            json!([
                [{"project": "p"}, {"project": "p", "tickets": []}],
                [{"project": "p", "ticket": "t"}, {"project": "p", "tickets": ["t"]}],
                [{"project": "p", "ticket": "t"}, {"project": "p", "tickets": ["u"]}],
                [{"project": "p", "ticket": "t"}, {"project": "p", "tickets": "xtx"}],
                [{"project": "p", "ticket": ""}, {"project": "p"}],
                [{"project": "p"}, {"project": "q"}],
                [{"project": "p", "ticket": "t"}, {"project": "p"}]
            ]),
            "signals.in_scope(x[0], x[1])",
            |x| in_scope(&x[0], &x[1]).map(Value::from),
        );
    }

    #[test]
    fn outbound_matches_python() {
        let routes = json!({
            "slack": {"provider": "slack", "target": "T", "channel": "C", "thread": "th"},
            "teams": {"provider": "teams", "target": "T", "channel": "C"},
            "telegram": {"provider": "telegram", "target": "T", "channel": "-100"},
            "github": {"provider": "github", "target": "o/r", "label": "Bug"},
            "linear": {"provider": "linear", "target": "TEAM"},
            "jira": {"provider": "jira", "target": "PROJ"},
            "datadog": {"provider": "datadog"}
        });
        let mut cases = Vec::new();
        let bodies = json!({
            "notify": [{"text": "hello  there"}, {"text": "x", "thread": "t2"}, {"text": "<!x>"}, {}],
            "chat": [{"text": "hi"}],
            "issue": [{"title": "T", "body": "B"}, {"title": "T"}, {"title": "x".repeat(600), "body": 5}],
            "check": [{"name": "ci", "sha": "a", "conclusion": "success", "summary": "s"}, {"name": "ci"}],
            "deployment": [{"environment": "prod", "sha": "a"}, {"ref": "main"}],
            "actions": [{"workflow": "ci.yml", "ref": "main", "inputs": {"a": "b"}}, {"workflow": "../x"}],
            "review": [{"number": 4, "sha": "a", "body": "ok"}, {"number": "4", "sha": "a", "body": "ok"}],
            "pr": [{"title": "T", "head": "h", "base": "main", "body": "b"}, {"title": "T"}],
            "contain": [{}]
        });
        for (provider, r) in routes.as_object().expect("routes") {
            for (action, list) in bodies.as_object().expect("bodies") {
                for b in list.as_array().expect("list") {
                    cases.push(json!([provider, r, action, b]));
                }
            }
        }
        compare(
            Value::Array(cases),
            "list(signals.outbound(x[1], x[2], x[3], 'k1'))",
            |x| {
                let (path, body) = outbound(&x[1], x[2].as_str().expect("action"), &x[3], "k1")?;
                Ok(json!([path, body]))
            },
        );
    }

    #[test]
    fn http_dates_match_python() {
        let dates = json!([
            "Wed, 21 Oct 2015 07:28:00 GMT",
            "Wed, 21 Oct 2015 07:28:00 +0230",
            "21 Oct 2015 07:28:00 -0000",
            "21 Oct 2015 07:28:00",
            "Wednesday, 21-Oct-15 07:28:00 GMT",
            "Wed Oct 21 07:28:00 2015",
            "Wed,21 Oct 2015 07:28 EST",
            "21 October 99 7.28.5 PDT",
            "21 oct 2015 07:28:00 +2400",
            "21 Oct 2015 07:28:00 +2359",
            "31 Feb 2015 07:28:00 GMT",
            "21 Oct 2015 24:00:00 GMT",
            "21 Oct 0 07:28:00 GMT",
            "21 Oct 68 07:28:00 GMT",
            "21 Oct 69 07:28:00 UT",
            "21 Oct 10000 07:28:00 GMT",
            "1 Jan 1 00:00:00 +0100",
            "31 Dec 9999 23:59:59 -0100",
            "Oct 21 2015 07:28:00 GMT",
            "2015 Oct 21 07:28:00",
            "21 Oct 07:28:00 2015 GMT",
            "21 Oct 2015, 07:28:00, GMT",
            "21, Oct, 2015, 07:28:00",
            "21 Oct \u{b2}015 07:28:00",
            "21 Oct 2015 07:28:00+0100",
            "21 Oct 2015 07:28:00-0100",
            "21 Oct 2015 07:28",
            "21 Oct 2015 7",
            "21 Oct 2015 1.2.3.4",
            "21 Oct 2015 07:28:00 99999999999999999999",
            "99999999999999999999 Oct 2015 07:28:00",
            "21 Oct 2_015 07:28:00 +01_00",
            "",
            "   ",
            "soon",
            "Wed,",
            "a b c d e",
            "x,21 Oct 2015 07:28:00 GMT",
            "21-Oct-2015 07:28:00 GMT",
            "21 Oct 2015 07:28:00 bogus",
            "21 Oct 2015 07:28:00 -5",
            "21 Oct , 07:28:00 GMT",
            "21 Oct 2015 :28:00 GMT",
            "08 Mar 2026 02:30:00",
            "01 Nov 2026 01:30:00",
            "21 Oct 2015 07:28:00 \u{e9}",
            "mon 21 oct 2015 07:28:00 z"
        ]);
        compare(
            dates,
            "parsed(x)\nimport email.utils\ndef parsed(x):\n    try:\n        return int(email.utils.parsedate_to_datetime(x).timestamp())\n    except (ValueError, TypeError, OverflowError, OSError):\n        return None",
            |x| transport::http_date(x.as_str().expect("date")).map(|v| json!(v)),
        );
    }

    #[test]
    fn http_matches_python_on_a_loopback_provider() {
        use crate::ops::twin::{Scratch, Twin};
        use std::io::{BufRead, BufReader};
        use std::process::{Command, Stdio};
        let twin = Twin::new();
        let scratch = Scratch::new("signals-provider");
        let log = scratch.0.join("requests.jsonl");
        let mut server = Command::new("python3")
            .args(["-I", "-B"])
            .arg(root().join("engine-rs/shadow/signals/provider.py"))
            .arg(&log)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .expect("provider");
        let mut port = String::new();
        BufReader::new(server.stdout.take().expect("stdout"))
            .read_line(&mut port)
            .expect("port");
        let origin = format!("http://127.0.0.1:{}", port.trim());
        let seeded = twin.python(
            "import os\nc = Context(home, 'seed')\nkeys = home / 'keys'\nkeys.mkdir(mode=0o700, exist_ok=True)\n\
             for name, value in (('k1', 'tok-123'), ('k2', 'caf\\u00e9'), ('k3', 'a\\x01b'), ('k4', 'snow\\u2603')):\n\
             \x20   p = keys / name\n    p.write_text(value)\n    os.chmod(p, 0o600)\n\
             for g, f in (('g1', 'k1'), ('g2', 'k2'), ('g3', 'k3'), ('g4', 'k4')):\n\
             \x20   c.put('grant', g, dict(enabled=True, expires=4102444800, project='demo', action='integration:p1', actors=['owner'], file=f))\n\
             c.put('grant', 'g5', dict(enabled=True, expires=4102444800, project='demo', action='integration:other', actors=['owner'], file='k1'))\n\
             c.unlock()\nc.close()\nprint('{}')\n",
        );
        assert_eq!(seeded, vec![json!({})]);
        let route = |extra: Value| {
            py::merge(
                &json!({"id": "p1", "enabled": true, "origin": origin, "provider": "generic",
                        "credential": "g1", "project": "demo"}),
                extra,
            )
        };
        let mut cases: Vec<(Value, String, Value, Value)> = Vec::new();
        for case in [
            "ok",
            "empty",
            "list",
            "errors",
            "errors_empty",
            "ok_false",
            "ok_zero",
            "created",
            "no_content",
            "accepted_text",
            "not_found",
            "server",
            "rate_seconds",
            "rate_zero",
            "rate_date",
            "rate_garbage",
            "rate_none",
            "rate_huge",
            "redirect",
            "redirect_relative",
            "redirect_mailto",
            "redirect_none",
            "redirect_bad",
            "redirect_uri",
            "not_modified",
            "multiple",
            "oversize",
            "limit",
            "bad_json",
            "bom",
            "latin",
            "truncated",
            "string",
        ] {
            cases.push((
                route(json!({})),
                format!("/c/{case}"),
                Value::Null,
                Value::Null,
            ));
        }
        let body = json!({"text": "hi \u{e9}", "n": [1, 2.5, null]});
        cases.extend([
            (route(json!({})), "/c/created".into(), body.clone(), json!("idem-1")),
            (route(json!({"auth": "basic"})), "/c/ok?x=1&y=%20".into(), Value::Null, Value::Null),
            (route(json!({"auth": "raw"})), "/c/ok".into(), body.clone(), Value::Null),
            (route(json!({"provider": "telegram", "credential": "g2"})), "/bot/getMe".into(), Value::Null, Value::Null),
            (route(json!({"credential": "g4"})), "/c/ok".into(), Value::Null, Value::Null),
            (route(json!({"credential": "g5"})), "/c/ok".into(), Value::Null, Value::Null),
            (route(json!({"credential": "missing"})), "/c/ok".into(), Value::Null, Value::Null),
            (route(json!({"provider": "telegram"})), "/bot/getMe".into(), Value::Null, Value::Null),
            (route(json!({"enabled": false})), "/c/ok".into(), Value::Null, Value::Null),
            (route(json!({})), "c/ok".into(), Value::Null, Value::Null),
            (route(json!({})), "/c/ok#fragment".into(), Value::Null, Value::Null),
            (route(json!({})), "/c/ok/\u{e9}".into(), Value::Null, Value::Null),
            (route(json!({})), "/c/ok/a b".into(), Value::Null, Value::Null),
            (route(json!({"origin": format!("HTTP://127.0.0.1:{}", port.trim())})), "/c/ok".into(), Value::Null, Value::Null),
            (route(json!({"origin": "http://127.0.0.1:1"})), "/c/ok".into(), Value::Null, Value::Null),
            (route(json!({"auth": "public", "provider": "github", "origin": "https://api.github.com",
                          "target": "o/r"})), "/repos/o/r/pulls".into(), Value::Null, Value::Null),
        ]);
        let read_log = |from: usize| -> (usize, Vec<Value>) {
            let text = std::fs::read_to_string(&log).unwrap_or_default();
            let lines: Vec<Value> = text
                .lines()
                .map(|l| serde_json::from_str(l).expect("log"))
                .collect();
            (lines.len(), lines[from..].to_vec())
        };
        let mut seen = 0;
        for (n, (r, path, body, key)) in cases.iter().enumerate() {
            let args = json!([r, path, body, key]).to_string();
            let script = format!(
                "import json, signals\nr, path, body, key = json.loads({args:?})\n\
                 c = Context(home, 'h-{n}')\n\
                 try:\n    out = {{'ok': signals.http(c, r, path, body, key)}}\n\
                 except Error as e:\n    out = {{'error': e.code, 'message': str(e), 'retry': getattr(e, 'retry', None)}}\n\
                 except Exception as e:\n    out = {{'exception': type(e).__name__}}\n\
                 c.db.rollback()\nc.close()\nprint(canonical(out))\n"
            );
            let expected = twin.python(&script).remove(0);
            let (count, python_requests) = read_log(seen);
            seen = count;
            let got = {
                let mut store = twin.store();
                let body = (!body.is_null()).then_some(body);
                let got = http(&mut store, r, path, body, key.as_str(), None);
                store.rollback();
                got
            };
            let got = match got {
                Ok(v) => json!({"ok": v}),
                Err(Failed { error, retry }) => match error.exception {
                    Some(name) => json!({"exception": name}),
                    None => json!({"error": error.code, "message": error.text(),
                                   "retry": if retry == 0 { Value::Null } else { json!(retry) }}),
                },
            };
            let (count, rust_requests) = read_log(seen);
            seen = count;
            assert_eq!(
                mw_core::canonical(&got).expect("canonical"),
                mw_core::canonical(&expected).expect("canonical"),
                "case {n} {path}"
            );
            assert_eq!(
                rust_requests, python_requests,
                "requests of case {n} {path}"
            );
        }
        // Documented differences: Python sends a credential with Latin-1 letters or control
        // characters in the Authorization header; the HTTP crate refuses it, so Rust reports the
        // provider unavailable without a request.
        for credential in ["g2", "g3"] {
            let r = route(json!({"credential": credential}));
            let mut store = twin.store();
            let got = http(&mut store, &r, "/c/ok", None, None, None);
            store.rollback();
            drop(store);
            assert_eq!(got.expect_err("refused").error.code, "unavailable");
            assert_eq!(read_log(seen).1, Vec::<Value>::new());
        }
        // The HTTP parser trims a header value's trailing whitespace; Python keeps it, so its
        // `"120 ".isdecimal()` fails and the delay is 60.
        let mut store = twin.store();
        let got = http(
            &mut store,
            &route(json!({})),
            "/c/rate_spaces",
            None,
            None,
            None,
        );
        store.rollback();
        assert_eq!(got.expect_err("rate limited").retry, 120);
        drop(server.stdin.take());
        let _ = server.wait();
    }

    #[test]
    fn utc_isoformat_bounds() {
        assert_eq!(
            utc_isoformat(0).as_deref(),
            Some("1970-01-01T00:00:00.000000+00:00")
        );
        assert_eq!(
            utc_isoformat(-62_135_596_800_000_000).as_deref(),
            Some("0001-01-01T00:00:00.000000+00:00")
        );
        assert_eq!(utc_isoformat(-62_135_596_800_000_001), None);
        assert_eq!(
            utc_isoformat(253_402_300_799_999_999).as_deref(),
            Some("9999-12-31T23:59:59.999999+00:00")
        );
        assert_eq!(utc_isoformat(253_402_300_800_000_000), None);
    }
}

#[cfg(test)]
mod reading_tests {
    use super::*;
    use crate::ops::twin::{Twin, show};

    fn comment(n: usize, at: &str, kind: &str, association: &str) -> Value {
        json!({"id": n, "created_at": at, "body": format!("note {n}"),
               "user": {"type": kind, "login": format!("u{n}")}, "author_association": association})
    }

    /// Each case: the route, the key, and what the tracker answers to each path (GraphQL calls by
    /// path and cursor).
    fn cases() -> Vec<Value> {
        let github = json!({"provider": "github", "actions": ["sync"], "enabled": true,
                            "target": "team/project"});
        let issue = "/repos/team/project/issues/12";
        let comments = format!("{issue}/comments?per_page=100");
        let full: Vec<Value> = (0..100)
            .map(|n| comment(n, "2026-01-01T00:00:00Z", "User", "MEMBER"))
            .collect();
        let mut pages = serde_json::Map::new();
        pages.insert(issue.into(), json!({"title": "T", "body": null}));
        pages.insert(comments.clone(), json!(full));
        for page in 2..11 {
            pages.insert(format!("{comments}&page={page}"), json!(full));
        }
        let mut two = pages.clone();
        two.insert(
            format!("{comments}&page=2"),
            json!([comment(7, "2026-01-02T00:00:00Z", "Bot", "OWNER")]),
        );
        let linear = json!({"provider": "linear", "actions": ["sync", "write"], "enabled": true});
        let node = |id: &str, at: &str, user: Value, external: Value, bot: Value| {
            json!({"id": id, "body": format!("says {id}"), "createdAt": at, "user": user,
                   "externalUser": external, "botActor": bot})
        };
        let page = |nodes: Value, next: bool, end: Value| {
            json!({"data": {"issue": {"title": "L", "description": null,
                   "comments": {"nodes": nodes, "pageInfo": {"hasNextPage": next, "endCursor": end}}}}})
        };
        let jira = json!({"provider": "jira", "actions": ["sync"], "enabled": true});
        let adf = json!({"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Hello"}]}]});
        let author = |kind: &str, active: Value| json!({"accountType": kind, "active": active, "accountId": kind});
        let jira_comment = |id: i64, at: &str, who: Value| {
            json!({"id": id, "created": at, "author": who, "body": {"type": "doc", "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": format!(" c{id} ")}]}]}})
        };
        vec![
            json!({"route": github, "key": "12", "replies": {issue: {"title": "T", "body": "B"}, comments.clone(): [
                comment(1, "2026-01-01T00:00:00Z", "User", "MEMBER"),
                comment(2, "2026-01-01T00:00:01Z", "User", "NONE"),
                comment(3, "2026-01-01T00:00:02Z", "Bot", "OWNER"),
                {"created_at": "x", "body": null, "user": null},
                {"created_at": "y", "author_association": "COLLABORATOR", "user": {"type": "Organization"}}]}}),
            json!({"route": github, "key": "12", "replies": two}),
            json!({"route": github, "key": "12", "replies": pages}),
            json!({"route": github, "key": "12", "replies": {issue: {"title": "T"}, comments.clone(): [{"body": "no time"}]}}),
            json!({"route": github, "key": "1a", "replies": {}}),
            json!({"route": github, "key": "1234567890123", "replies": {}}),
            json!({"route": github, "key": "", "replies": {}}),
            json!({"route": {"provider": "github", "actions": ["write"], "enabled": true}, "key": "1", "replies": {}}),
            json!({"route": {"provider": "github", "actions": ["sync"], "enabled": false}, "key": "1", "replies": {}}),
            json!({"route": linear, "key": "L-1", "replies": {
                "/graphql|None": page(json!([
                    node("b", "2026-01-02", json!({"id": "u1", "app": false}), Value::Null, Value::Null),
                    node("a", "2026-01-01", json!({"id": "u2", "app": true}), Value::Null, Value::Null)]),
                    true, json!("c1")),
                "/graphql|c1": page(json!([
                    node("c", "2026-01-01", Value::Null, json!({"id": "x"}), Value::Null),
                    node("d", "2026-01-03", json!({"id": "u3"}), Value::Null, json!({"id": "bot"}))]),
                    false, Value::Null)}}),
            json!({"route": linear, "key": "L-2", "replies": {
                "/graphql|None": page(json!([]), true, json!("c1")),
                "/graphql|c1": page(json!([]), true, json!("c1"))}}),
            json!({"route": jira, "key": "PROJ-7", "replies": {
                "/rest/api/3/issue/PROJ-7?fields=summary,description,comment": {"fields": {
                    "summary": "J", "description": adf,
                    "comment": {"total": 3, "comments": [jira_comment(1, "2026-01-02", author("atlassian", json!(true)))]}}},
                "/rest/api/3/issue/PROJ-7/comment?maxResults=100&startAt=0": {"total": 3, "comments": [
                    jira_comment(1, "2026-01-02", author("atlassian", json!(true))),
                    jira_comment(2, "2026-01-01", author("app", Value::Null))]},
                "/rest/api/3/issue/PROJ-7/comment?maxResults=100&startAt=2": {"total": 3, "comments": [
                    jira_comment(3, "2026-01-03", author("atlassian", json!(false)))]}}}),
            json!({"route": jira, "key": "PROJ-8", "replies": {
                "/rest/api/3/issue/PROJ-8?fields=summary,description,comment": {"fields": {
                    "summary": "J", "description": null, "comment": null}}}}),
            json!({"route": jira, "key": "PROJ-9", "replies": {
                "/rest/api/3/issue/PROJ-9?fields=summary,description,comment": {"fields": {
                    "summary": "J", "comment": {"total": 5, "comments": []}}},
                "/rest/api/3/issue/PROJ-9/comment?maxResults=100&startAt=0": {"total": 5, "comments": []}}}),
            json!({"route": jira, "key": "9-PROJ", "replies": {}}),
            json!({"route": {"provider": "trello", "actions": ["sync"], "enabled": true}, "key": "A-1", "replies": {}}),
        ]
    }

    #[test]
    fn reading_a_ticket_matches_python() {
        let twin = Twin::new();
        let cases = cases();
        std::fs::write(twin.home.join("cases.json"), json!(cases).to_string()).expect("cases");
        let want = twin.python(
            r#"
import json
import signals
for case in json.loads((home / "cases.json").read_text()):
    replies = case["replies"]
    def http(c, r, path, body=None, *rest):
        key = path if body is None else path + "|" + str(body["variables"]["after"])
        if key not in replies:
            raise Error("no_reply", key)
        return replies[key]
    signals.http = http
    show(lambda: signals.read_ticket(None, case["route"], case["key"]))
"#,
        );
        let mut c = twin.store();
        for (i, (case, w)) in cases.iter().zip(&want).enumerate() {
            let replies = case["replies"].clone();
            fake::HTTP.with(|h| {
                *h.borrow_mut() = Some(Box::new(
                    move |path: &str, body: Option<&Value>, _: Option<&str>| {
                        let key = match body {
                            None => path.to_string(),
                            Some(b) => format!("{path}|{}", py::str(&b["variables"]["after"])),
                        };
                        Ok(replies
                            .get(&key)
                            .cloned()
                            .unwrap_or_else(|| json!({"missing": key})))
                    },
                ))
            });
            let got = show(read_ticket(
                &mut c,
                &case["route"],
                case["key"].as_str().expect("key"),
            ));
            assert_eq!(&got, w, "case {i}");
        }
        fake::HTTP.with(|h| *h.borrow_mut() = None);
        assert_eq!(want.len(), cases.len());
    }
}
