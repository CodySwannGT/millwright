//! Port of `engine/delivery_gateway.py`: the local serving boundary for the disposable product,
//! independent of the CI account. Python runs it as its own process (`python3 -IB
//! delivery_gateway.py SESSION EXPIRES`, started by `delivery.gateway`), an `http.server` loop on
//! 127.0.0.1 that answers each request with `Handler.serve`.
//!
//! This module ports the decisions: `select`, `appointment` and `serve` (one request in, one
//! status, header set and body out). The listening loop and process entry belong to the
//! `millwright` binary, as the laptop helpers do (PORTING.md), and move with `delivery.gateway`.
//!
//! Not in Rust yet (`pending`): `delivery.production` and `delivery.feed`. `secrets.compare_digest`
//! is a constant-time comparison here too.

use super::delivery_checks as checks;
use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Open, Store, now, require};
use serde_json::{Value, json};
use std::path::Path;

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn item<'a>(v: &'a Value, k: &str) -> Result<&'a Value, Error> {
    py::item(v, k)
}

fn get<'a>(v: &'a Value, k: &str) -> Result<&'a Value, Error> {
    static NONE: Value = Value::Null;
    py::get(v, k, &NONE)
}

/// `delivery.production(c, r)`.
fn production(_c: &mut Store, _r: &Value) -> Result<Value, Error> {
    Err(crate::pending("delivery.production"))
}

/// `delivery.feed(c, project, audience, release)`.
fn feed(
    _c: &mut Store,
    _project: &Value,
    _audience: &Value,
    _release: &Value,
) -> Result<Value, Error> {
    Err(crate::pending("delivery.feed"))
}

/// `select(c, session)`: the release this session sees, and its audience.
pub fn select(c: &mut Store, session: &Value) -> Result<(Value, Value), Error> {
    let ok =
        py::truthy(item(session, "enabled")?) && py::lt(&json!(now()), item(session, "expires")?)?;
    require(ok, "expired", "")?;
    let project = item(session, "project")?.clone();
    let policy = item(&c.need_value("project", &project)?, "policy")?.clone();
    let deploy = c.need_value("deployment", &project)?;
    let mut active = get(&deploy, "active")?.clone();
    if py::truthy(get(&deploy, "pending")?) {
        let pending = c.need_value("release", &deploy["pending"])?;
        if py::eq(item(&pending, "state")?, &json!("canary"))
            && py::lt(&json!(now()), item(item(&pending, "flag")?, "expires")?)?
        {
            let pilots = get(&policy, "pilot_subjects")?.clone();
            let subject = item(session, "subject")?;
            let prefix = hash(&json!([c.instance, project, subject]))?;
            let bucket = i64::from_str_radix(&prefix[..8], 16).unwrap_or_default() % 100;
            let mut selected = pilots.is_null() || py::within(&pilots, subject)?;
            if pilots.is_null() || py::truthy(get(item(&pending, "manifest")?, "rollout")?) {
                // With a rollout limit, named pilots can only narrow the eligible cohort.
                selected = selected && py::lt(&json!(bucket), item(&pending, "exposure")?)?;
            }
            if selected && !py::truthy(get(&pending, "restoring")?) {
                active = item(&pending, "id")?.clone();
            }
        }
    }
    require(py::truthy(&active), "no_release", "")?;
    let r = c.need_value("release", &active)?;
    let ok = py::within(&json!(["active", "canary"]), item(&r, "state")?)?
        && !py::truthy(get(&r, "restoring")?);
    require(ok, "not_serving", "")?;
    let receipt = production(c, &r)?;
    require(py::eq(&receipt, item(&r, "receipt")?), "wrong_target", "")?;
    let empty = json!({});
    let subject = item(session, "subject")?;
    let entitlement = c
        .get("entitlement", &hash(&json!([item(&r, "id")?, subject]))?)?
        .unwrap_or_else(|| empty.clone());
    let public = json!("public");
    let audiences = py::get(&policy, "audiences", &empty)?;
    let fallback = match py::value::dict_get(audiences, subject)? {
        Some(v) => v.clone(),
        None => public,
    };
    let audience = py::get(&entitlement, "audience", &fallback)?.clone();
    Ok((r, audience))
}

/// The booking client that `appointment` runs inside the release's container.
pub const BOOKING: &str = r#"
import json, sys, time, http.client
c=http.client.HTTPConnection("127.0.0.1",8025,timeout=3)
start=time.monotonic()
c.request("POST", "/api/booking", sys.stdin.buffer.read(), {"Content-Type":"application/json"})
r=c.getresponse()
if r.status != 200: raise ValueError("booking declined")
body=json.loads(r.read(8192))
print(json.dumps([body, (time.monotonic()-start)*1000]))
"#;

/// `appointment(c, session, release, data)`: one synthetic booking step for this session's own
/// subject. Returns the response body.
pub fn appointment(
    c: &mut Store,
    session: &Value,
    release: &Value,
    data: &Value,
) -> Result<Vec<u8>, Error> {
    let ok =
        py::truthy(get(session, "synthetic_booking")?) && py::truthy(get(release, "container")?);
    require(ok, "denied", "")?;
    let action = item(data, "action")?.clone();
    let known = ["status", "join", "offer", "accept", "decline"]
        .iter()
        .any(|a| py::eq(&action, &json!(a)));
    require(known, "invalid_action", "")?;
    // Never forward a caller-selected identity. A pilot cannot write another
    // subject's synthetic booking or read notices for another cohort.
    let ident = hash(&json!([
        c.instance,
        item(release, "id")?,
        item(session, "subject")?
    ]))?;
    let mut request = json!({"id": &ident[..32], "action": action, "slot": 10});
    if py::within(data, &json!("generation"))? {
        request["generation"] = item(data, "generation")?.clone();
    }
    let container = match &release["container"] {
        Value::String(s) => s.clone(),
        _ => return Err(Error::raised("TypeError")),
    };
    let stdin = canonical(&request).map_err(|_| Error::raised("ValueError"))?;
    let args: Vec<String> = [
        "docker",
        "exec",
        "-i",
        &container,
        "/usr/local/bin/python3",
        "-ISc",
        BOOKING,
    ]
    .iter()
    .map(|s| s.to_string())
    .collect();
    let (_, payload) = checks::cmd(&args, stdin.as_bytes(), 6.0, None, true, None)?;
    let parsed = match crate::py::json::loads_str(&payload) {
        Ok(v) => v,
        Err(crate::py::json::Loads::Invalid(name)) => return Err(Error::raised(name)),
        Err(crate::py::json::Loads::Unrepresentable) => {
            return Err(Error::raised("ValueError"));
        }
    };
    let pair = py::iterate(&parsed)?;
    let [body, latency] = pair.as_slice() else {
        return Err(Error::raised("ValueError"));
    };
    let empty = json!({});
    let prior = c.get("pilot_visit", &ident)?.unwrap_or(empty);
    let is = |v: &Value, x: Value| py::eq(v, &x);
    let joined = py::truthy(get(&prior, "joined")?)
        || (is(&action, json!("join"))
            && py::truthy(item(body, "waiting")?)
            && is(item(body, "slot")?, json!(14)));
    let offered = py::truthy(get(&prior, "offered")?)
        || (joined
            && is(&action, json!("offer"))
            && is(item(body, "slot")?, json!(14))
            && is(item(body, "offer")?, json!(10)));
    let zero = json!(0);
    let before = py::get(&prior, "latency_ms", &zero)?;
    // `max(before, latency)`: the first unless the second is larger.
    let latency_ms = if py::lt(before, latency)? {
        latency.clone()
    } else {
        before.clone()
    };
    let visit = json!({
        "project": item(release, "project")?, "release": item(release, "id")?, "joined": joined,
        "offered": offered, "latency_ms": latency_ms,
    });
    c.put("pilot_visit", &ident, visit.as_object().unwrap(), None)?;
    let deciding = is(&action, json!("accept")) || is(&action, json!("decline"));
    if offered && deciding && c.get("pilot_outcome", &ident)?.is_none() {
        let slot = if is(&action, json!("accept")) { 10 } else { 14 };
        let correct = !py::truthy(item(body, "waiting")?)
            && !py::truthy(item(body, "offer")?)
            && is(item(body, "notices")?, json!(1))
            && py::le(&json!(2), item(body, "attempts")?)?
            && is(item(body, "slot")?, json!(slot));
        let duplicates = i64::from(py::lt(&json!(1), item(body, "notices")?)?);
        let outcome = py::merge(
            &visit,
            json!({"decision": action, "correct": correct, "duplicates": duplicates,
                   "scope": "local synthetic"}),
        );
        c.put("pilot_outcome", &ident, outcome.as_object().unwrap(), None)?;
    }
    Ok(canonical(body)
        .map_err(|_| Error::raised("ValueError"))?
        .into_bytes())
}

/// One request as `Handler` reads it: the method, path and the headers it consults, with the body
/// read on demand (`self.rfile.read(size)`).
pub struct Request<'a> {
    pub post: bool,
    pub path: &'a str,
    /// The first value of each header, as `self.headers.get(name)` returns it.
    pub host: Option<&'a str>,
    pub authorization: Option<&'a str>,
    pub content_type: Option<&'a str>,
    pub content_length: Option<&'a str>,
    pub read: &'a mut dyn FnMut(usize) -> std::io::Result<Vec<u8>>,
}

/// What `Handler.serve` sends: `send_error(status)` or a 200 response.
#[derive(Debug, PartialEq)]
pub enum Reply {
    Error(u16),
    Ok {
        headers: Vec<(&'static str, String)>,
        body: Vec<u8>,
    },
}

/// `secrets.compare_digest(a, b)` for bytes: constant time in the length of `b`.
fn compare_digest(a: &[u8], b: &[u8]) -> bool {
    let mut diff = u8::from(a.len() != b.len());
    for (i, y) in b.iter().enumerate() {
        diff |= a.get(i).copied().unwrap_or(0) ^ y;
    }
    diff == 0
}

/// `Message.get_content_type()` for one Content-Type header value (or its absence).
fn content_type(value: Option<&str>) -> String {
    let Some(value) = value else {
        return "text/plain".into();
    };
    let main = py::strip(value.split_once(';').map_or(value, |(a, _)| a));
    let lower = crate::pylib::text::lower(main);
    if lower.matches('/').count() != 1 {
        return "text/plain".into();
    }
    lower
}

/// `base64.b64decode(s)`: CPython's non-strict `binascii.a2b_base64`, which skips characters
/// outside the alphabet and stops at the first complete padding.
fn b64decode(s: &str) -> Result<Vec<u8>, Error> {
    if !s.is_ascii() {
        return Err(Error::raised("ValueError"));
    }
    let (mut quad, mut pads, mut left) = (0u8, 0u8, 0u32);
    let mut out = Vec::new();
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
        let v = u32::from(v);
        pads = 0;
        match quad {
            0 => {
                quad = 1;
                left = v;
            }
            1 => {
                quad = 2;
                out.push(((left << 2) | (v >> 4)) as u8);
                left = v & 0x0f;
            }
            2 => {
                quad = 3;
                out.push(((left << 4) | (v >> 2)) as u8);
                left = v & 0x03;
            }
            _ => {
                quad = 0;
                out.push(((left << 6) | v) as u8);
                left = 0;
            }
        }
    }
    if quad != 0 {
        return Err(Error::raised("Error"));
    }
    Ok(out)
}

/// A served body, its MIME type and the release that produced it.
type Served = (Vec<u8>, &'static str, Value);

/// The `try` block of `Handler.serve`, after the request was accepted. `Ok(None)` is the 403 for a
/// session without synthetic bookings.
fn answer(
    c: &mut Store,
    session_id: &str,
    token: &str,
    req: &Request,
    data: &Value,
) -> Result<Option<Served>, Error> {
    let s = c.need("gateway", session_id)?;
    require(
        py::eq(item(&s, "token_hash")?, &json!(hash(&json!(token))?)),
        "stale_gateway",
        "",
    )?;
    let (release, audience) = select(c, &s)?;
    let (body, mime) = if req.post {
        if !py::truthy(get(&s, "synthetic_booking")?) {
            return Ok(None);
        }
        (appointment(c, &s, &release, data)?, "application/json")
    } else if req.path == "/notes.json" {
        let history = feed(c, item(&s, "project")?, &audience, item(&release, "id")?)?;
        let text = canonical(&json!({"schema": 1, "history": history}))
            .map_err(|_| Error::raised("ValueError"))?;
        (text.into_bytes(), "application/json")
    } else {
        let Value::String(container) = item(&release, "container")? else {
            return Err(Error::raised("TypeError"));
        };
        let reply = checks::response(container, req.path)?;
        require(
            py::eq(item(&reply, "status")?, &json!(200)),
            "unhealthy",
            "",
        )?;
        let Value::String(content) = item(&reply, "content")? else {
            return Err(Error::raised("TypeError"));
        };
        let mime = match req.path {
            "/millwright.js" => "application/javascript",
            "/health" => "application/json",
            _ => "text/html",
        };
        (b64decode(content)?, mime)
    };
    require(py::lt(&json!(now()), item(&s, "expires")?)?, "expired", "")?;
    c.event(
        "served",
        session_id,
        &json!({"release": item(&release, "id")?, "status": 200, "project": item(&s, "project")?,
                "path": req.path, "bytes": body.len()}),
    )?;
    c.unlock()?;
    Ok(Some((body, mime, release)))
}

/// `Handler.serve(post)`: authorize, route and answer one request for session `session_id`.
pub fn serve(
    home: &Path,
    root: &Path,
    session_id: &str,
    token: &str,
    port: u16,
    req: &mut Request,
) -> Result<Reply, Error> {
    let origin = format!("127.0.0.1:{port}");
    let bearer = format!("Bearer {token}");
    if req.host != Some(origin.as_str())
        || !compare_digest(
            req.authorization.unwrap_or("").as_bytes(),
            bearer.as_bytes(),
        )
    {
        return Ok(Reply::Error(403));
    }
    let mut data = Value::Null;
    if req.post {
        if req.path != "/api/booking" {
            return Ok(Reply::Error(404));
        }
        let size = match req.content_length {
            None => Some(0),
            Some(text) => crate::pylib::tarfile::int_str(text, 10),
        };
        let Some(size) = size else {
            return Ok(Reply::Error(400));
        };
        if content_type(req.content_type) != "application/json" || !(0 < size && size <= 4096) {
            return Ok(Reply::Error(400));
        }
        let Ok(bytes) = (req.read)(size as usize) else {
            return Ok(Reply::Error(400));
        };
        data = match crate::py::json::loads(&bytes) {
            Ok(v) => v,
            Err(crate::py::json::Loads::Invalid(_)) => return Ok(Reply::Error(400)),
            Err(crate::py::json::Loads::Unrepresentable) => {
                return Err(Error::new(FALLBACK, "booking request outside Rust's range"));
            }
        };
    } else if ![
        "/",
        "/health",
        "/index.html",
        "/millwright.js",
        "/notes.json",
    ]
    .contains(&req.path)
    {
        return Ok(Reply::Error(404));
    }
    let mut c = match Store::open(home, root, session_id, false) {
        Open::Ready(c) => c,
        Open::Failed(_) => return Ok(Reply::Error(503)),
        Open::Python(why) => return Err(Error::new(FALLBACK, why)),
    };
    let outcome = answer(&mut c, session_id, token, req, &data);
    let (body, mime, release) = match outcome {
        Ok(Some(found)) => found,
        Ok(None) => {
            c.rollback();
            return Ok(Reply::Error(403));
        }
        Err(e) if e.code == FALLBACK => {
            c.rollback();
            return Err(e);
        }
        Err(_) => {
            c.rollback();
            return Ok(Reply::Error(503));
        }
    };
    let version = py::str(item(item(&release, "manifest")?, "version")?);
    let headers = vec![
        ("Cache-Control", "private, no-store".to_string()),
        ("Content-Type", format!("{mime}; charset=utf-8")),
        ("Content-Length", body.len().to_string()),
        ("X-Millwright-Version", version),
        ("X-Millwright-Release", py::str(item(&release, "id")?)),
        (
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'"
                .to_string(),
        ),
    ];
    Ok(Reply::Ok { headers, body })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn content_type_matches_email_message() {
        // Message.get_content_type() in Python 3.14 for each header value.
        for (value, expected) in [
            (None, "text/plain"),
            (Some("application/json"), "application/json"),
            (
                Some(" Application/JSON ; charset=utf-8"),
                "application/json",
            ),
            (Some("application"), "text/plain"),
            (Some("a/b/c"), "text/plain"),
            (Some(""), "text/plain"),
        ] {
            assert_eq!(content_type(value), expected, "{value:?}");
        }
    }

    #[test]
    fn base64_matches_python() {
        // base64.b64decode(s) in Python 3.14.
        assert_eq!(b64decode("aGVsbG8=").unwrap(), b"hello");
        assert_eq!(b64decode("aGVs\nbG8h").unwrap(), b"hello!");
        assert_eq!(b64decode("").unwrap(), b"");
        assert_eq!(b64decode("aGk=").unwrap(), b"hi");
        assert_eq!(b64decode("aGk=aGk=").unwrap(), b"hi");
        assert_eq!(b64decode("aGk==").unwrap(), b"hi");
        assert!(b64decode("aGVsbG8").is_err());
        assert!(b64decode("a===").is_err());
    }

    #[test]
    fn refusals_before_the_store() {
        let mut read = |_: usize| -> std::io::Result<Vec<u8>> { Ok(b"{}".to_vec()) };
        let home = Path::new("/nonexistent");
        let mut req = Request {
            post: false,
            path: "/",
            host: Some("127.0.0.1:8000"),
            authorization: Some("Bearer t"),
            content_type: None,
            content_length: None,
            read: &mut read,
        };
        let s = |r: &mut Request| serve(home, home, "s1", "t", 8000, r).unwrap();
        req.authorization = Some("Bearer x");
        assert_eq!(s(&mut req), Reply::Error(403));
        req.authorization = Some("Bearer t");
        req.host = Some("localhost:8000");
        assert_eq!(s(&mut req), Reply::Error(403));
        req.host = Some("127.0.0.1:8000");
        req.path = "/secret";
        assert_eq!(s(&mut req), Reply::Error(404));
        req.path = "/";
        // No private home: the Context cannot open, which Python reports as 503.
        assert_eq!(s(&mut req), Reply::Error(503));
        req.post = true;
        assert_eq!(s(&mut req), Reply::Error(404));
        req.path = "/api/booking";
        req.content_type = Some("application/json");
        assert_eq!(s(&mut req), Reply::Error(400));
        req.content_length = Some(" 2 ");
        assert_eq!(s(&mut req), Reply::Error(503));
        req.content_length = Some("4097");
        assert_eq!(s(&mut req), Reply::Error(400));
        req.content_length = Some("x");
        assert_eq!(s(&mut req), Reply::Error(400));
        req.content_length = Some("2");
        req.content_type = Some("text/json");
        assert_eq!(s(&mut req), Reply::Error(400));
    }
}
