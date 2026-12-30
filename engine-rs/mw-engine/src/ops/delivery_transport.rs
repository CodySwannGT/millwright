//! Port of `engine/delivery_transport.py`: the narrow attested service boundary shared by
//! self-hosted CI and distribution.
//!
//! The receiver is independently provisioned. It must verify signed requests, deduplicate IDs and
//! expose the resulting state through signed GET readback. Helper-only: `delivery` and `readiness`
//! call `deliver`, `attest`, `publish`, `compensate`, `authenticate_sample` and
//! `announcement_readbacks`.
//!
//! Dependencies: `ureq` with rustls and `rustls-native-certs` (the same pins as the credential
//! broker in `ops`) send the signed requests as `urllib.request` does (PORTING.md "HTTPS client").
//! `ops.secret` is not in Rust yet (`pending`).
//!
//! Python's exception types reach stored records (`delivery_outage.reason`). HTTP statuses, refused
//! connections, timeouts, invalid receipts and redirects map to the names urllib raises; rarer
//! socket failures are named by the phase ureq reports (see `transport_error`).

use crate::py;
use mw_core::{canonical, digest, sha256, sha256_hex};
use mw_store::{Error, FALLBACK, Store, now, require, safe};
use serde_json::{Map, Value, json};
use std::io::Read;
use std::time::Duration;

pub const OUTAGE_HOLD: i64 = 60;

fn item<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::value::getitem(d, key)
}

fn get(d: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get(d, key, &Value::Null)?.clone())
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn text(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

fn object(v: Value) -> Map<String, Value> {
    match v {
        Value::Object(m) => m,
        _ => Map::new(),
    }
}

/// `hmac.new(key, message, hashlib.sha256).hexdigest()`.
pub fn hmac_sha256(key: &[u8], message: &[u8]) -> String {
    let mut block = if key.len() > 64 {
        sha256(key).to_vec()
    } else {
        key.to_vec()
    };
    block.resize(64, 0);
    let mut inner: Vec<u8> = block.iter().map(|b| b ^ 0x36).collect();
    inner.extend_from_slice(message);
    let mut outer: Vec<u8> = block.iter().map(|b| b ^ 0x5c).collect();
    outer.extend_from_slice(&sha256(&inner));
    sha256_hex(&outer)
}

/// `hmac.compare_digest(a, b)` for two strings: TypeError unless both are ASCII.
fn compare_digest(a: &str, b: &str) -> Result<bool, Error> {
    if !(a.is_ascii() && b.is_ascii()) {
        return Err(Error::raised("TypeError"));
    }
    Ok(a == b)
}

/// `destination_name(name)`: never substitute a grant reference or address for a missing
/// destination alias.
pub fn destination_name(name: &Value) -> Value {
    match name {
        Value::String(s) if safe(s).is_ok() => name.clone(),
        _ => Value::Null,
    }
}

fn column(v: rusqlite::types::ValueRef) -> Value {
    use rusqlite::types::ValueRef;
    match v {
        ValueRef::Null => Value::Null,
        ValueRef::Integer(i) => json!(i),
        ValueRef::Real(f) => json!(f),
        ValueRef::Text(t) | ValueRef::Blob(t) => json!(String::from_utf8_lossy(t)),
    }
}

/// `announcement_readbacks(c, project)`: only local facts about unresolved writes. A missing
/// receipt never authorizes a repeat send.
pub fn announcement_readbacks(c: &Store, project: &Value) -> Result<Vec<Value>, Error> {
    let mut stmt = c
        .db()
        .prepare(
            "SELECT id, json_extract(data, '$.destination'), json_extract(data, '$.started') AS started,
                  json_extract(data, '$.last_readback')
           FROM records WHERE kind='delivery_effect' AND json_extract(data, '$.project')=?
             AND json_extract(data, '$.action')='announce' AND json_extract(data, '$.state') IN ('pending','waiting')
             AND json_extract(data, '$.started')<=? ORDER BY started, id",
        )
        .map_err(py::sql_error)?;
    let rows = stmt
        .query_map(
            rusqlite::params![py::sql_param(project)?, now() - OUTAGE_HOLD],
            |r| {
                Ok([
                    column(r.get_ref(0)?),
                    column(r.get_ref(1)?),
                    column(r.get_ref(2)?),
                    column(r.get_ref(3)?),
                ])
            },
        )
        .map_err(py::sql_error)?;
    let guidance = "Check the original ID with the receiver before taking action. \
                    Review any correction separately. Use notes.compensate only for a confirmed announcement \
                    on a withdrawn release.";
    let mut pending = Vec::new();
    for row in rows {
        let [key, name, started, result] = row.map_err(py::sql_error)?;
        let known = [
            "not_observed",
            "absent",
            "waiting",
            "invalid_receipt",
            "unavailable",
        ];
        let result = match &result {
            Value::String(s) if known.contains(&s.as_str()) => result.clone(),
            _ => json!("unknown"),
        };
        pending.push(json!({
            "effect": key, "destination": destination_name(&name), "started": started,
            "last_readback": result, "next": guidance,
        }));
    }
    Ok(pending)
}

/// `ops.secret(c, ref, action, project)`.
fn ops_secret(
    c: &mut Store,
    reference: &Value,
    action: &Value,
    project: &Value,
) -> Result<String, Error> {
    super::ops::secret(c, reference, action, project, &Value::Null, false)
}

/// One answer from the receiver, as urllib's opener returns it: a 2xx body with its signature
/// header, or the status of an HTTPError.
enum Reply {
    Body(Option<Vec<u8>>, Vec<u8>),
    Status(u16),
}

/// `urlsplit(url).scheme`, and the ValueError `urlsplit` raises for an unbalanced bracketed host.
fn url_scheme(url: &str) -> Result<String, Error> {
    let trimmed = url.trim_matches(|ch: char| ch <= ' ');
    let cleaned: String = trimmed
        .chars()
        .filter(|ch| !matches!(ch, '\t' | '\r' | '\n'))
        .collect();
    let mut scheme = String::new();
    let mut rest = cleaned.as_str();
    if let Some(i) = cleaned.find(':')
        && i > 0
        && cleaned.as_bytes()[0].is_ascii_alphabetic()
        && cleaned[..i]
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"+-.".contains(&b))
    {
        scheme = cleaned[..i].to_ascii_lowercase();
        rest = &cleaned[i + 1..];
    }
    if let Some(after) = rest.strip_prefix("//") {
        let end = after.find(['/', '?', '#']).unwrap_or(after.len());
        let netloc = &after[..end];
        if netloc.contains('[') != netloc.contains(']') {
            return Err(Error::raised("ValueError"));
        }
    }
    Ok(scheme)
}

/// The phase-specific exception urllib raises for a failed exchange.
fn transport_error(e: &ureq::Error) -> Error {
    use ureq::Timeout;
    match e {
        // Inside `h.request(...)`: wrapped as URLError.
        ureq::Error::Timeout(
            Timeout::Resolve | Timeout::Connect | Timeout::SendRequest | Timeout::SendBody,
        ) => Error::raised("URLError"),
        // `getresponse()` and `read()`: the socket timeout itself.
        ureq::Error::Timeout(_) => Error::raised("TimeoutError"),
        ureq::Error::HostNotFound
        | ureq::Error::ConnectionFailed
        | ureq::Error::BadUri(_)
        | ureq::Error::Io(_)
        | ureq::Error::Tls(_)
        | ureq::Error::Rustls(_) => Error::raised("URLError"),
        // A malformed status line or headers: http.client's HTTPException, which deliver does not
        // catch.
        ureq::Error::Protocol(_) => Error::raised("BadStatusLine"),
        _ => Error::raised("URLError"),
    }
}

/// `urllib.request.build_opener(NoRedirect, ProxyHandler({})).open(req, timeout=5)`, then
/// `response.read(65536)`.
fn exchange_http(
    method: &str,
    url: &str,
    headers: &[(&str, String)],
    data: Option<&[u8]>,
) -> Result<Reply, Error> {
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
        .timeout_connect(five)
        .timeout_send_request(five)
        .timeout_send_body(five)
        .timeout_recv_response(five)
        .timeout_recv_body(five)
        .build()
        .into();
    let sent = match data {
        Some(body) => {
            let mut req = agent.put(url).header("Connection", "close");
            for (k, v) in headers {
                req = req.header(*k, v.as_str());
            }
            req.send(body)
        }
        None => {
            debug_assert_eq!(method, "GET");
            let mut req = agent.get(url).header("Connection", "close");
            for (k, v) in headers {
                req = req.header(*k, v.as_str());
            }
            req.call()
        }
    };
    let mut response = sent.map_err(|e| transport_error(&e))?;
    let status = response.status().as_u16();
    if !(200..300).contains(&status) {
        if matches!(status, 301 | 302 | 303 | 307 | 308) {
            // http.client reads header values as Latin-1.
            let headers = response.headers();
            let location: Option<String> = headers
                .get("location")
                .or_else(|| headers.get("uri"))
                .map(|v| v.as_bytes().iter().map(|&b| char::from(b)).collect());
            if let Some(location) = location
                && matches!(
                    url_scheme(&location)?.as_str(),
                    "http" | "https" | "ftp" | ""
                )
            {
                // NoRedirect.redirect_request.
                return Err(Error::new("REDIRECT_DENIED", ""));
            }
        }
        return Ok(Reply::Status(status));
    }
    let signature = response
        .headers()
        .get("x-signature")
        .map(|v| v.as_bytes().to_vec());
    let mut body = Vec::new();
    response
        .body_mut()
        .with_config()
        .limit(u64::MAX)
        .reader()
        .take(65536)
        .read_to_end(&mut body)
        .map_err(|e| {
            if e.kind() == std::io::ErrorKind::TimedOut {
                Error::raised("TimeoutError")
            } else {
                Error::raised("ConnectionResetError")
            }
        })?;
    Ok(Reply::Body(signature, body))
}

/// The receipt request inside `deliver`.
struct Channel<'a> {
    origin: &'a str,
    path: &'a str,
    effect: &'a str,
    token: &'a [u8],
    payload_hash: String,
}

impl Channel<'_> {
    fn mac(&self, message: &str) -> String {
        hmac_sha256(self.token, message.as_bytes())
    }

    /// `request(method, data=b"")`: a verified receipt, or None for a GET the receiver never saw.
    fn request(&self, method: &str, data: &[u8]) -> Result<Option<Value>, Error> {
        let url = format!("{}{}", self.origin, self.path);
        let headers = [
            ("Content-Type", "application/json".to_string()),
            ("Idempotency-Key", self.effect.to_string()),
            (
                "X-Signature",
                self.mac(&format!("{method}\n{}\n{}", self.path, sha256_hex(data))),
            ),
        ];
        let body = if data.is_empty() { None } else { Some(data) };
        match exchange_http(method, &url, &headers, body)? {
            Reply::Status(404) if method == "GET" => Ok(None),
            Reply::Status(_) => Err(Error::raised("HTTPError")),
            Reply::Body(signature, reply) => {
                let header: String = signature
                    .unwrap_or_default()
                    .iter()
                    .map(|&b| char::from(b))
                    .collect();
                let expected = self.mac(&format!("RECEIPT\n{}\n{}", self.path, sha256_hex(&reply)));
                require(compare_digest(&header, &expected)?, "bad_receipt", "")?;
                let observed = match py::json::loads(&reply) {
                    Ok(v) => v,
                    Err(py::json::Loads::Invalid(name)) => return Err(Error::raised(name)),
                    // Non-finite numbers or integers beyond 64 bits in a receipt.
                    Err(py::json::Loads::Unrepresentable) => {
                        return Err(Error::raised("ValueError"));
                    }
                };
                let fresh = py::eq(item(&observed, "input")?, &json!(self.payload_hash))
                    && py::eq(item(&observed, "id")?, &json!(self.effect));
                require(fresh, "stale_receipt", "")?;
                Ok(Some(observed))
            }
        }
    }
}

/// `except (OSError, ValueError, TypeError, KeyError, Error)` around one exchange.
fn caught(e: &Error) -> bool {
    py::is_error(e)
        || matches!(e.exception.as_deref(), Some("HTTPError" | "URLError"))
        || ["OSError", "ValueError", "TypeError", "KeyError"]
            .iter()
            .any(|cls| py::raised(e, cls))
}

fn is_os_error(e: &Error) -> bool {
    matches!(e.exception.as_deref(), Some("HTTPError" | "URLError")) || py::raised(e, "OSError")
}

/// `type(e).__name__`.
fn type_name(e: &Error) -> String {
    e.exception.clone().unwrap_or_else(|| "Error".to_string())
}

/// `deliver(c, project, target, action, body, *, readback=False, destination=None)`.
pub fn deliver(
    c: &mut Store,
    project: &Value,
    target: &Value,
    action: &str,
    body: &Value,
    readback: bool,
    destination: &Value,
) -> Result<Value, Error> {
    let origin = match item(target, "origin")? {
        Value::String(s) => s.trim_end_matches('/').to_string(),
        _ => return Err(Error::raised("AttributeError")),
    };
    let reference = item(target, "credential")?.clone();
    let grant = c.need_value("grant", &reference)?;
    require(
        json!(origin) == get(&grant, "url")?,
        "unapproved_target",
        "",
    )?;
    // urllib accepts only these schemes here; leave anything else to Python before any effect.
    let lowered = origin.to_ascii_lowercase();
    if !(lowered.starts_with("http://") || lowered.starts_with("https://")) {
        return Err(Error::new(FALLBACK, "receiver URL outside http and https"));
    }
    let token = ops_secret(c, &reference, &json!(action), project)?;
    let payload = text(body)?.into_bytes();
    let payload_hash = sha256_hex(&payload);
    let effect = hash(&json!([
        c.instance,
        project,
        action,
        origin,
        reference,
        payload_hash
    ]))?;
    let previous = c.get("delivery_effect", &effect)?;
    if let Some(prev) = &previous
        && py::truthy(prev)
        && item(prev, "state")? == &json!("confirmed")
        && !readback
    {
        return Ok(item(prev, "receipt")?.clone());
    }
    let block = c
        .get_value("delivery_outage", &reference)?
        .unwrap_or(json!({}));
    require(
        py::le(&py::get(&block, "retry", &json!(0))?.clone(), &json!(now()))?,
        "service_unavailable",
        "",
    )?;
    let name = if action == "ci" {
        "checks"
    } else {
        "announcements"
    };
    let path = format!("/{name}/{effect}");
    if readback {
        require(previous.is_some(), "missing_receipt", "")?;
    }
    let channel = Channel {
        origin: &origin,
        path: &path,
        effect: &effect,
        token: token.as_bytes(),
        payload_hash: payload_hash.clone(),
    };
    let previous_or_empty = match &previous {
        Some(p) if py::truthy(p) => p.clone(),
        _ => json!({}),
    };
    let attempt = py::add(
        py::get(&previous_or_empty, "attempt", &json!(0))?,
        &json!(1),
    )?;
    let mut record = Map::new();
    record.insert("state".into(), json!("pending"));
    record.insert("project".into(), project.clone());
    record.insert("action".into(), json!(action));
    record.insert("body_hash".into(), json!(payload_hash));
    record.insert("ref".into(), reference.clone());
    record.insert("started".into(), json!(now()));
    record.insert("attempt".into(), attempt);
    if action == "announce"
        && let Some(prev) = previous.as_ref().filter(|p| py::truthy(p))
    {
        // A retry must not reset the clock or assign today's policy name to an older intent.
        record.insert("started".into(), item(prev, "started")?.clone());
        record.insert("destination".into(), get(prev, "destination")?);
    }

    let exchange = |c: &mut Store,
                    record: &Map<String, Value>,
                    method: &str,
                    data: &[u8],
                    allow_missing: bool|
     -> Result<Option<Value>, Error> {
        let attempt = (|| {
            let observed = channel.request(method, data)?;
            require(observed.is_some() || allow_missing, "unconfirmed", "")?;
            if action == "announce"
                && let Some(o) = &observed
            {
                require(get(o, "state")?.is_string(), "bad_receipt", "")?;
            }
            Ok(observed)
        })();
        match attempt {
            Ok(v) => Ok(v),
            Err(e) if caught(&e) => {
                if action == "announce" && method == "GET" && !allow_missing {
                    let mut result = if is_os_error(&e) {
                        "unavailable"
                    } else {
                        "invalid_receipt"
                    };
                    if py::is_error(&e) && e.code == "unconfirmed" {
                        result = "absent";
                    }
                    let base = match &previous {
                        Some(p) if py::truthy(p) => object(p.clone()),
                        _ => record.clone(),
                    };
                    let mut row = base;
                    row.insert("last_readback".into(), json!(result));
                    c.put("delivery_effect", &effect, &row, None)?;
                }
                let reason = type_name(&e);
                // sqlite3 binds the reference as the record ID; the TEXT column keeps its text.
                let key = mw_store::id_text(&reference)?.unwrap_or_default();
                let mut outage = Map::new();
                outage.insert("retry".into(), json!(now() + OUTAGE_HOLD));
                outage.insert("reason".into(), json!(reason));
                c.put("delivery_outage", &key, &outage, None)?;
                c.checkpoint()?;
                // `Error("service_unavailable", ref)`: str(e) is `message or code`.
                let message = if py::truthy(&reference) {
                    py::str(&reference)
                } else {
                    String::new()
                };
                Err(Error::new("service_unavailable", message))
            }
            Err(e) => Err(e),
        }
    };

    if action == "ci" && !readback {
        c.put("delivery_effect", &effect, &record, None)?;
        c.checkpoint()?;
    }
    // An announcement receipt can lag the write. Once an intent exists,
    // even a 404 must lead to readback only. No-charge CI keeps its retries.
    let can_start = !readback && (action == "ci" || previous.is_none());
    let mut receipt = exchange(c, &record, "GET", b"", can_start)?;
    if receipt.is_none() {
        if action == "announce" {
            // A failed initial GET leaves no intent. Commit before the PUT
            // so a restart can reconcile, but never submit the same note again.
            record.insert("started".into(), json!(now()));
            record.insert("destination".into(), destination_name(destination));
            record.insert("last_readback".into(), json!("not_observed"));
            c.put("delivery_effect", &effect, &record, None)?;
            c.checkpoint()?;
        }
        exchange(c, &record, "PUT", &payload, false)?;
        receipt = exchange(c, &record, "GET", b"", false)?;
    }
    let receipt = receipt.unwrap_or(Value::Null);
    // Store only protocol fields. No arbitrary receiver logs or identifiers.
    let mut result = Map::new();
    for k in ["id", "input", "state", "cases", "verifier", "subject"] {
        if let Some(v) = receipt.get(k) {
            result.insert(k.into(), v.clone());
        }
    }
    let result = Value::Object(result);
    if readback {
        c.event(
            "verdict.readback",
            &effect,
            &json!({"project": project, "receipt": hash(&result)?}),
        )?;
        return Ok(result);
    }
    let mut terminal = get(&result, "state")? == json!("sent") && action == "announce";
    if action == "announce" {
        record.insert(
            "last_readback".into(),
            json!(if terminal { "sent" } else { "waiting" }),
        );
    }
    if action == "ci" {
        // Do not cache an incomplete green wrapper. An exception can land
        // trunk, but a later GET must independently attest every missing case.
        terminal = ci_terminal(&result, body)?;
    }
    let mut row = record;
    row.insert(
        "state".into(),
        json!(if terminal { "confirmed" } else { "waiting" }),
    );
    row.insert("receipt".into(), result.clone());
    c.put("delivery_effect", &effect, &row, None)?;
    c.checkpoint()?;
    Ok(result)
}

/// The `terminal` test for a CI receipt.
fn ci_terminal(result: &Value, body: &Value) -> Result<bool, Error> {
    let state = get(result, "state")?;
    if !["passed", "failed"]
        .iter()
        .any(|s| py::eq(&state, &json!(s)))
    {
        return Ok(false);
    }
    if !py::eq(&get(result, "subject")?, item(body, "subject")?)
        || !py::eq(&get(result, "verifier")?, item(body, "verifier")?)
    {
        return Ok(false);
    }
    let cases = get(result, "cases")?;
    if !cases.is_object() {
        return Ok(false);
    }
    let expected = py::iterate(item(body, "cases")?)?;
    for case in &expected {
        if !py::within(&cases, case)? {
            return Ok(false);
        }
    }
    if state == json!("failed") {
        return Ok(true);
    }
    for case in &expected {
        if !py::eq(py::value::getitem_value(&cases, case)?, &json!("passed")) {
            return Ok(false);
        }
    }
    Ok(true)
}

/// `attest(c, p, spec, manifest, *, readback=False)`: a self-hosted CI verdict for this subject.
pub fn attest(
    c: &mut Store,
    p: &Value,
    spec: &Value,
    manifest: &Value,
    readback: bool,
) -> Result<Value, Error> {
    require(
        get(spec, "no_charge")? == json!(true) && py::truthy(&get(spec, "cases")?),
        "unbounded_ci",
        "",
    )?;
    let subject = hash(manifest)?;
    let body = json!({
        "schema": 1, "project": item(p, "id")?, "pins": item(manifest, "pins")?,
        "artifact": item(manifest, "artifact")?, "subject": subject, "check": item(spec, "id")?,
        "verifier": item(spec, "verifier")?, "cases": item(spec, "cases")?,
    });
    let receipt = deliver(
        c,
        &item(p, "id")?.clone(),
        spec,
        "ci",
        &body,
        readback,
        &Value::Null,
    )?;
    let verifier = item(spec, "verifier")?;
    require(
        get(&receipt, "subject")? == json!(subject)
            && py::eq(&get(&receipt, "verifier")?, verifier),
        "wrong_verifier",
        "",
    )?;
    let cases = py::get(&receipt, "cases", &json!({}))?.clone();
    require(
        cases.is_object() && py::within(&receipt, &json!("state"))?,
        "invalid_verdict",
        "",
    )?;
    let state = item(&receipt, "state")?.clone();
    require(
        [
            "passed",
            "failed",
            "skipped",
            "inconclusive",
            "unavailable",
            "waiting",
        ]
        .iter()
        .any(|s| py::eq(&state, &json!(s))),
        "invalid_verdict",
        "",
    )?;
    let mut missing = Vec::new();
    for case in py::iterate(item(spec, "cases")?)? {
        let observed = py::value::dict_get(&cases, &case)?.cloned();
        if observed != Some(json!("passed")) {
            missing.push(case);
        }
    }
    let state = if !missing.is_empty() && state == json!("passed") {
        json!("inconclusive")
    } else {
        state
    };
    Ok(json!({
        "rule": item(spec, "id")?, "state": state, "missing": missing,
        "expected": item(spec, "cases")?, "log": text(&receipt)?, "observed": cases,
        "verifier": verifier, "effect": item(&receipt, "id")?,
    }))
}

/// `publish(c, a, draft)`: send an approved release note to a consented destination.
pub fn publish(c: &mut Store, a: &Value, draft: &Value) -> Result<Value, Error> {
    let ok = c.role == "owner"
        && py::eq(item(draft, "id")?, item(a, "draft")?)
        && py::truthy(item(draft, "body")?);
    require(ok, "stale_or_empty_draft", "")?;
    let project = item(a, "project")?.clone();
    let p = c.need_value("project", &project)?;
    let destinations = py::get(item(&p, "policy")?, "destinations", &json!({}))?.clone();
    let destination = item(a, "destination")?.clone();
    let target = py::value::dict_get(&destinations, &destination)?
        .cloned()
        .unwrap_or(Value::Null);
    let audience = py::get(a, "audience", &json!("public"))?.clone();
    let ok = py::truthy(&target)
        && py::eq(item(&target, "audience")?, &audience)
        && py::eq(item(&target, "format")?, item(draft, "format")?)
        && py::eq(
            py::get(&target, "language", &json!("en"))?,
            item(draft, "language")?,
        )
        && py::lt(&json!(now()), item(&target, "consent_until")?)?;
    require(ok, "destination_denied", "")?;
    let d = c.need_value("deployment", &project)?;
    require(
        py::truthy(&get(&d, "active")?) && !py::truthy(&get(&d, "pending")?),
        "not_active",
        "",
    )?;
    let body = json!({
        "schema": 1, "format": item(draft, "format")?, "audience": audience,
        "text": item(draft, "body")?, "draft": item(draft, "id")?,
    });
    let receipt = deliver(c, &project, &target, "announce", &body, false, &destination)?;
    require(
        item(&receipt, "state")? == &json!("sent"),
        "announcement_pending",
        "",
    )?;
    let receipt_id = item(&receipt, "id")?.clone();
    if !py::truthy(
        &c.get_value("announcement", &receipt_id)?
            .unwrap_or(Value::Null),
    ) {
        let key = match &receipt_id {
            Value::String(s) => s.clone(),
            _ => return Err(Error::new(FALLBACK, "non-text receipt ID")),
        };
        let row = json!({
            "project": project, "release": get(&d, "active")?, "destination": destination,
            "target": hash(&target)?, "draft": item(draft, "id")?, "state": "sent",
        });
        c.put("announcement", &key, &object(row), None)?;
    }
    Ok(json!({"sent": true, "draft": item(draft, "id")?, "receipt": receipt_id}))
}

/// `compensate(c, a)`: a rollback cannot unsend an announcement. Authorize a distinct correction.
pub fn compensate(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let record = c.need_value("announcement", item(a, "receipt")?)?;
    let r = c.need_value("release", item(&record, "release")?)?;
    let project = item(&record, "project")?.clone();
    let p = c.need_value("project", &project)?;
    let destinations = py::get(item(&p, "policy")?, "destinations", &json!({}))?.clone();
    let target = py::value::dict_get(&destinations, item(&record, "destination")?)?
        .cloned()
        .unwrap_or(Value::Null);
    let ok = c.role == "owner"
        && item(&r, "state")? == &json!("withdrawn")
        && py::eq(&get(a, "release")?, item(&r, "id")?)
        && py::truthy(&target)
        && py::eq(item(&record, "target")?, &json!(hash(&target)?))
        && get(&target, "corrections")? == json!(true)
        && py::lt(&json!(now()), item(&target, "consent_until")?)?;
    require(ok, "correction_denied", "")?;
    if py::truthy(&get(&record, "correction")?) {
        return Ok(record);
    }
    let version = match item(item(&r, "manifest")?, "version")? {
        Value::String(s) => s.clone(),
        _ => return Err(Error::raised("TypeError")),
    };
    let mut message = format!(
        "Version {version} has been withdrawn. Check the running version for current details."
    );
    if get(&target, "language")? == json!("es") {
        message = format!(
            "Se retiró la versión {version}. Consulta la versión actual para más detalles."
        );
    }
    let body = json!({
        "schema": 1, "format": item(&target, "format")?, "audience": item(&target, "audience")?,
        "text": message, "draft": hash(&json!([item(&record, "id")?, message]))?,
        "corrects": item(&record, "id")?,
    });
    let destination = item(&record, "destination")?.clone();
    let receipt = deliver(c, &project, &target, "announce", &body, false, &destination)?;
    require(
        item(&receipt, "state")? == &json!("sent"),
        "announcement_pending",
        "",
    )?;
    let key = match item(&record, "id")? {
        Value::String(s) => s.clone(),
        _ => return Err(Error::new(FALLBACK, "non-text announcement ID")),
    };
    let row = py::merge(
        &record,
        json!({"state": "corrected", "correction": item(&receipt, "id")?}),
    );
    c.put("announcement", &key, &object(row), None)
}

/// `type(v) is int`.
fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

/// `authenticate_sample(c, project, release, request)`: verify an observer attestation before
/// recording a new telemetry window.
pub fn authenticate_sample(
    c: &mut Store,
    project: &Value,
    release: &Value,
    request: &Value,
) -> Result<(), Error> {
    let policy = item(item(project, "policy")?, "telemetry")?.clone();
    require(
        policy.is_object()
            && py::truthy(&get(&policy, "source")?)
            && py::truthy(&get(&policy, "credential")?),
        "invalid_observer",
        "",
    )?;
    let audience = item(&policy, "source")?.clone();
    let signature = get(request, "signature")?;
    let signed = py::eq(&get(request, "source")?, &audience)
        && signature.as_str().is_some_and(|s| {
            s.len() == 64
                && s.bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        });
    require(signed, "unsigned_telemetry", "")?;
    let mut sample = object(request.clone());
    sample.shift_remove("signature");
    let message = text(&json!([
        "millwright.telemetry.v1",
        c.instance,
        item(project, "id")?,
        sample
    ]))?;
    let purpose = match &audience {
        Value::String(s) => format!("telemetry:{s}"),
        _ => return Err(Error::raised("TypeError")),
    };
    let key = ops_secret(
        c,
        item(&policy, "credential")?,
        &json!(purpose),
        item(project, "id")?,
    )?;
    let expected = hmac_sha256(key.as_bytes(), message.as_bytes());
    require(
        compare_digest(&expected, signature.as_str().unwrap_or_default())?,
        "unsigned_telemetry",
        "",
    )?;
    let age = py::get(&policy, "max_age", &json!(300))?.clone();
    require(
        is_int(&age) && age.as_i64().is_some_and(|a| 0 < a && a <= 3600),
        "invalid_observer",
        "",
    )?;
    let timestamp = get(request, "at")?;
    let sequence = get(request, "sequence")?;
    let cursor = hash(&json!([item(release, "id")?, audience]))?;
    let last = c.get("telemetry_cursor", &cursor)?.unwrap_or(json!({}));
    let fresh = is_int(&timestamp) && is_int(&sequence) && {
        let floor = [
            item(release, "created")?.clone(),
            json!(now() - age.as_i64().unwrap_or(0)),
            py::get(&last, "at", &json!(0))?.clone(),
        ];
        let floor = py::extreme(&floor, true)?;
        py::le(floor, &timestamp)?
            && py::le(&timestamp, &json!(now()))?
            && py::lt(py::get(&last, "sequence", &json!(0))?, &sequence)?
            && py::le(&sequence, &json!((1i64 << 53) - 1))?
            && is_int(&get(request, "cohort")?)
            && py::eq(item(request, "cohort")?, item(release, "exposure")?)
    };
    require(fresh, "stale_telemetry", "")?;
    let row = json!({
        "project": item(project, "id")?, "release": item(release, "id")?, "at": timestamp,
        "sequence": sequence, "source": audience,
    });
    c.put("telemetry_cursor", &cursor, &object(row), None)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hmac_matches_python() {
        // hmac.new(key, msg, hashlib.sha256).hexdigest(), Python 3.14.
        assert_eq!(
            hmac_sha256(b"key", b"GET\n/checks/x\nabc"),
            "5a3b3ef5e910d2482e1eae50e22c8195be290b98784fdec93b60bd9997c8905c"
        );
        // A key longer than the block is hashed first.
        assert_eq!(
            hmac_sha256(&[b'k'; 100], b"m"),
            "0482265a92ce176b0374f2192380b21e2d40126432c52f865cc0957053ae7a14"
        );
    }

    /// Serve one canned reply on a local port; hand back what the client sent.
    fn serve(reply: Vec<u8>) -> (u16, std::thread::JoinHandle<(String, Vec<u8>)>) {
        use std::io::Write;
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = std::thread::spawn(move || {
            let (mut conn, _) = listener.accept().unwrap();
            let mut data = Vec::new();
            let mut buf = [0u8; 65536];
            let end = loop {
                let n = conn.read(&mut buf).unwrap();
                data.extend_from_slice(&buf[..n]);
                if let Some(i) = data.windows(4).position(|w| w == b"\r\n\r\n") {
                    break i;
                }
            };
            let head = String::from_utf8_lossy(&data[..end]).into_owned();
            let length = head
                .lines()
                .find_map(|l| {
                    let (k, v) = l.split_once(':')?;
                    k.eq_ignore_ascii_case("content-length")
                        .then(|| v.trim().parse::<usize>().unwrap())
                })
                .unwrap_or(0);
            let mut body = data[end + 4..].to_vec();
            while body.len() < length {
                let n = conn.read(&mut buf).unwrap();
                body.extend_from_slice(&buf[..n]);
            }
            conn.write_all(&reply).unwrap();
            (head, body)
        });
        (port, handle)
    }

    #[test]
    fn receipt_requests_match_urllib() {
        // vectors/delivery_transport.py: the same canned replies answered to Python's urllib.
        let path = format!("/checks/{}", "e".repeat(64));
        let payload = br#"{"a":1}"#;
        let effect = "e".repeat(64);
        let file = std::fs::read_to_string(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/vectors/delivery_transport.json"
        ))
        .unwrap();
        let cases: Map<String, Value> = serde_json::from_str(&file).unwrap();
        assert_eq!(cases.len(), 19);
        for (name, case) in &cases {
            let method = case["method"].as_str().unwrap();
            let data: &[u8] = if method == "PUT" { payload } else { b"" };
            let (origin, handle) = match case["reply"].as_str() {
                Some(reply) => {
                    let bytes = reply.chars().map(|c| c as u32 as u8).collect();
                    let (port, handle) = serve(bytes);
                    (format!("http://127.0.0.1:{port}"), Some(handle))
                }
                None => {
                    let port = std::net::TcpListener::bind("127.0.0.1:0")
                        .unwrap()
                        .local_addr()
                        .unwrap()
                        .port();
                    (format!("http://127.0.0.1:{port}"), None)
                }
            };
            let channel = Channel {
                origin: &origin,
                path: &path,
                effect: &effect,
                token: b"tok",
                payload_hash: sha256_hex(payload),
            };
            let got = match channel.request(method, data) {
                Ok(None) => "none".to_string(),
                Ok(Some(v)) => format!("ok:{}", canonical(&v).unwrap()),
                Err(e) => match e.exception {
                    Some(t) => format!("raise:{t}"),
                    None => format!("error:{}", e.code),
                },
            };
            let want = case["outcome"].as_str().unwrap();
            let want = match want.strip_prefix("ok:") {
                Some(v) => format!(
                    "ok:{}",
                    canonical(&serde_json::from_str(v).unwrap()).unwrap()
                ),
                None => want.to_string(),
            };
            assert_eq!(got, want, "{name}");
            if let Some(handle) = handle {
                let (head, body) = handle.join().unwrap();
                let lines: Vec<&str> = head.split("\r\n").collect();
                assert_eq!(lines[0], case["request"].as_str().unwrap(), "{name}");
                let signature = lines.iter().find_map(|l| {
                    let (k, v) = l.split_once(": ")?;
                    k.eq_ignore_ascii_case("x-signature").then_some(v)
                });
                assert_eq!(signature, case["signature"].as_str(), "{name}");
                assert_eq!(
                    String::from_utf8(body).unwrap(),
                    case["body"].as_str().unwrap(),
                    "{name}"
                );
            }
        }
    }

    #[test]
    fn destination_names_are_safe_ids() {
        assert_eq!(destination_name(&json!("news")), json!("news"));
        for bad in [json!("bad name"), json!(5), json!(null), json!(["a"])] {
            assert_eq!(destination_name(&bad), Value::Null);
        }
    }

    #[test]
    fn redirect_schemes_follow_urlsplit() {
        for (url, want) in [
            ("http://a/b", "http"),
            ("HTTPS://a", "https"),
            ("/relative", ""),
            ("mailto:x", "mailto"),
            ("1http://a", ""),
            (" \tftp://a", "ftp"),
            ("ht\ntp://a", "http"),
        ] {
            assert_eq!(url_scheme(url).unwrap(), want, "{url}");
        }
        assert!(url_scheme("http://[::1/x").is_err());
    }
}
