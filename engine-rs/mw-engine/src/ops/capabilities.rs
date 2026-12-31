//! `engine/capabilities.py`: resolve an operation to scoped evidence. A binding is never an
//! execution grant. Owns `capability.inventory`, `capability.bind` and `capability.observe`.
//!
//! Signatures are checked as Python does, with `openssl pkeyutl -verify` over files in a private
//! temporary directory, so the same verifier decides on both sides.

use super::Owner;
use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Store, now, require, safe, uid};
use serde_json::{Map, Value, json};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

pub const OWNER: Owner = Owner {
    module: "capabilities",
    ops: &[
        "capability.inventory",
        "capability.bind",
        "capability.observe",
    ],
    calls: &[],
    handle,
};

/// RFC 8410 Ed25519 SubjectPublicKeyInfo prefix.
const ED25519_SPKI: [u8; 12] = [
    0x30, 0x2a, 0x30, 0x05, 0x06, 0x03, 0x2b, 0x65, 0x70, 0x03, 0x21, 0x00,
];

fn item<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::value::getitem(v, key)
}

/// `d.get(key)` on a dict known to be one.
fn get<'a>(v: &'a Value, key: &str) -> Option<&'a Value> {
    v.as_object().and_then(|m| m.get(key))
}

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// `core.safe(v)` for any value.
fn safe_value(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => {
            safe(s)?;
            Ok(s.clone())
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

/// `type(v) is int`, as an i64. Integers Rust cannot hold exactly (beyond i64, or a float that may
/// have been an integer literal beyond 64 bits) go back to Python before any effect.
fn int(v: &Value) -> Result<Option<i64>, Error> {
    match v {
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                Ok(Some(i))
            } else if n.is_u64() {
                Err(Error::new(FALLBACK, "integer outside Rust's exact range"))
            } else {
                let f = n.as_f64().unwrap_or(f64::NAN);
                if f.fract() == 0.0 && f.abs() >= 9_223_372_036_854_775_808.0 {
                    Err(Error::new(FALLBACK, "integer outside Rust's exact range"))
                } else {
                    Ok(None)
                }
            }
        }
        _ => Ok(None),
    }
}

/// `set(d) == {keys}` for a dict.
fn keys_are(d: &Map<String, Value>, keys: &[&str]) -> bool {
    d.len() == keys.len() && keys.iter().all(|k| d.contains_key(*k))
}

/// `re.fullmatch("[a-f0-9]{64}", s)`.
fn hex64(v: &Value) -> bool {
    v.as_str().is_some_and(|s| {
        s.len() == 64
            && s.bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    })
}

pub fn key(project: &Value, operation: &Value, environment: &Value) -> Result<String, Error> {
    let p = safe_value(project)?;
    let o = safe_value(operation)?;
    let e = safe_value(environment)?;
    dig(&json!([p, o, e]))
}

/// `binascii.a2b_base64(s, strict_mode=True)`; `None` where Python raises binascii.Error.
fn b64decode_strict(s: &[u8]) -> Option<Vec<u8>> {
    let mut out = Vec::with_capacity(s.len() / 4 * 3);
    let (mut quad, mut left, mut pads) = (0u8, 0u8, 0u8);
    let mut padding = false;
    for (i, &ch) in s.iter().enumerate() {
        if ch == b'=' {
            padding = true;
            if quad == 0 {
                return None;
            }
            if quad >= 2 {
                pads += 1;
                if quad + pads >= 4 {
                    if i + 1 < s.len() {
                        return None;
                    }
                    return Some(out);
                }
            }
            continue;
        }
        let v = match ch {
            b'A'..=b'Z' => ch - b'A',
            b'a'..=b'z' => ch - b'a' + 26,
            b'0'..=b'9' => ch - b'0' + 52,
            b'+' => 62,
            b'/' => 63,
            _ => return None,
        };
        if padding {
            return None;
        }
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
    (quad == 0).then_some(out)
}

pub fn decode(value: &Value, length: usize) -> Result<Vec<u8>, Error> {
    let s = value.as_str().filter(|s| py::len(s) <= 128);
    require(s.is_some(), "invalid_encoding", "")?;
    let s = s.unwrap_or_default();
    // `str.encode('ascii')` fails with a ValueError, which Python maps to invalid_encoding too.
    let raw = (s.is_ascii())
        .then(|| b64decode_strict(s.as_bytes()))
        .flatten();
    let Some(raw) = raw else {
        return Err(Error::new("invalid_encoding", ""));
    };
    require(raw.len() == length, "invalid_encoding", "")?;
    Ok(raw)
}

/// `re.fullmatch(r"(secret://)?[a-zA-Z0-9_./:-]{1,200}", s)`.
fn read_ref(s: &str) -> bool {
    let body = |t: &str| {
        let n = t.chars().count();
        (1..=200).contains(&n)
            && t.bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'/' | b':' | b'-'))
    };
    body(s) || s.strip_prefix("secret://").is_some_and(body)
}

pub fn validate(source: &Value) -> Result<(), Error> {
    let Some(src) = source.as_object() else {
        return Err(Error::new("invalid_source", ""));
    };
    let kind = src.get("kind").and_then(Value::as_str);
    match kind {
        Some("gateway") => {
            require(
                keys_are(src, &["kind", "subject", "public"]),
                "invalid_source",
                "",
            )?;
            safe_value(&src["subject"])?;
            let raw = decode(&src["public"], 44)?;
            require(raw[..12] == ED25519_SPKI, "invalid_key", "")?;
        }
        Some("read") => {
            let ok = keys_are(src, &["kind", "ref"]) && src["ref"].as_str().is_some_and(read_ref);
            require(ok, "invalid_source", "")?;
        }
        Some(k @ ("check" | "integration")) => {
            safe_value(src.get("id").unwrap_or(&Value::Null))?;
            if k == "integration" {
                safe_value(src.get("action").unwrap_or(&Value::Null))?;
            }
            let want: &[&str] = if k == "integration" {
                &["kind", "id", "action"]
            } else {
                &["kind", "id"]
            };
            require(keys_are(src, want), "invalid_source", "")?;
        }
        _ => require(
            py::eq(source, &json!({"kind": "none"})),
            "invalid_source",
            "",
        )?,
    }
    Ok(())
}

pub fn describe(c: &Store, binding: &Value) -> Result<Value, Error> {
    let src = item(binding, "source")?;
    let via = item(src, "kind")?.clone();
    let mut out = Map::new();
    out.insert("id".into(), item(binding, "operation")?.clone());
    out.insert("environment".into(), item(binding, "environment")?.clone());
    out.insert("rev".into(), item(binding, "rev")?.clone());
    out.insert("via".into(), via.clone());
    if py::eq(&via, &json!("gateway")) {
        let mut scope = Map::new();
        scope.insert("purpose".into(), json!("millwright-capability-v1"));
        scope.insert("instance".into(), json!(c.instance));
        scope.insert("project".into(), item(binding, "project")?.clone());
        scope.insert("operation".into(), out["id"].clone());
        scope.insert("environment".into(), out["environment"].clone());
        scope.insert("subject".into(), item(src, "subject")?.clone());
        scope.insert("binding".into(), item(binding, "nonce")?.clone());
        out.insert("scope".into(), Value::Object(scope));
    }
    if py::eq(&via, &json!("check")) || py::eq(&via, &json!("integration")) {
        out.insert("source".into(), src.clone());
    }
    Ok(Value::Object(out))
}

/// A private directory as `tempfile.TemporaryDirectory()`, removed when dropped.
struct TempDir(PathBuf);

impl TempDir {
    fn new() -> Result<TempDir, Error> {
        use std::os::unix::fs::DirBuilderExt;
        let base = std::env::temp_dir();
        loop {
            let path = base.join(format!("tmp{}", uid_suffix()));
            match std::fs::DirBuilder::new().mode(0o700).create(&path) {
                Ok(()) => return Ok(TempDir(path)),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(e) => return Err(py::value::os_error(&e)),
            }
        }
    }
}

/// Eight random name characters, as `tempfile`'s names. Never the seeded `uid`, which the
/// comparison counts.
fn uid_suffix() -> String {
    let mut bytes = [0u8; 8];
    if let Ok(mut f) = std::fs::File::open("/dev/urandom") {
        let _ = f.read_exact(&mut bytes);
    }
    let alphabet = b"abcdefghijklmnopqrstuvwxyz0123456789_";
    bytes
        .iter()
        .map(|b| alphabet[usize::from(*b) % alphabet.len()] as char)
        .collect()
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

/// `subprocess.run(cmd, capture_output=True, timeout=...)`: the exit status, or `None` for an
/// OSError or a timeout (after killing the child, as Python does).
fn run_captured(program: &str, args: &[&Path], timeout: Duration) -> Option<i32> {
    use std::os::unix::process::ExitStatusExt;
    let mut child = Command::new(program)
        .args(args)
        .stdin(Stdio::inherit())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .ok()?;
    let drain = |pipe: Option<Box<dyn Read + Send>>| {
        std::thread::spawn(move || {
            let mut buf = Vec::new();
            if let Some(mut p) = pipe {
                let _ = p.read_to_end(&mut buf);
            }
        })
    };
    let out = drain(
        child
            .stdout
            .take()
            .map(|p| Box::new(p) as Box<dyn Read + Send>),
    );
    let err = drain(
        child
            .stderr
            .take()
            .map(|p| Box::new(p) as Box<dyn Read + Send>),
    );
    let start = Instant::now();
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) if start.elapsed() < timeout => std::thread::sleep(Duration::from_millis(2)),
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                break None;
            }
        }
    };
    let _ = out.join();
    let _ = err.join();
    status.map(|s| s.code().unwrap_or_else(|| -s.signal().unwrap_or(1)))
}

pub fn verify_signature(binding: &Value, data: &Value, signature: &Value) -> Result<(), Error> {
    let signature = decode(signature, 64)?;
    let tmp = TempDir::new()?;
    let (public, message, sig) = (
        tmp.0.join("public.der"),
        tmp.0.join("message"),
        tmp.0.join("signature"),
    );
    let key = decode(item(item(binding, "source")?, "public")?, 44)?;
    std::fs::write(&public, key).map_err(|e| py::value::os_error(&e))?;
    let text = canonical(data).map_err(|_| Error::raised("ValueError"))?;
    std::fs::write(&message, text).map_err(|e| py::value::os_error(&e))?;
    std::fs::write(&sig, signature).map_err(|e| py::value::os_error(&e))?;
    let (pkeyutl, verify, pubin, keyform, der, rawin) = (
        Path::new("pkeyutl"),
        Path::new("-verify"),
        Path::new("-pubin"),
        Path::new("-keyform"),
        Path::new("DER"),
        Path::new("-rawin"),
    );
    let args = [
        pkeyutl,
        verify,
        pubin,
        keyform,
        der,
        rawin,
        Path::new("-inkey"),
        &public,
        Path::new("-in"),
        &message,
        Path::new("-sigfile"),
        &sig,
    ];
    let Some(code) = run_captured("openssl", &args, Duration::from_secs(5)) else {
        return Err(Error::new("verifier_unavailable", ""));
    };
    require(code == 0, "bad_signature", "")
}

pub fn observe(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let args = a
        .as_object()
        .ok_or_else(|| Error::raised("AttributeError"))?;
    let data = args.get("data").unwrap_or(&Value::Null);
    require(
        keys_are(args, &["data", "signature"]) && data.is_object(),
        "invalid_receipt",
        "",
    )?;
    let d = data.as_object().unwrap_or(&Map::new()).clone();
    let none = Value::Null;
    let field = |k: &str| d.get(k).unwrap_or(&none);
    let reference = key(field("project"), field("operation"), field("environment"))?;
    let binding = c.need("capability", &reference)?;
    let described = describe(c, &binding)?;
    let scope = get(&described, "scope");
    if let Some(w) = d.get("delivery") {
        require(delivery(w)?, "invalid_delivery", "")?;
    }
    let scoped = match scope {
        Some(Value::Object(s)) if !s.is_empty() => {
            let extra = ["sequence", "observed", "expires", "result"];
            let mut want: Vec<&str> = s.keys().map(String::as_str).collect();
            for k in extra {
                if !want.contains(&k) {
                    want.push(k);
                }
            }
            let have: Vec<&str> = d
                .keys()
                .map(String::as_str)
                .filter(|k| *k != "delivery")
                .collect();
            have.len() == want.len()
                && want.iter().all(|k| have.contains(k))
                && s.iter().all(|(k, v)| py::eq(&d[k], v))
        }
        _ => false,
    };
    require(scoped, "wrong_scope", "")?;
    let result = &d["result"];
    let mut ok = ["succeeded", "denied", "unavailable"]
        .iter()
        .any(|r| result.as_str() == Some(r));
    let mut ints = [0i64; 3];
    if ok {
        for (n, k) in ["observed", "expires", "sequence"].iter().enumerate() {
            match int(&d[*k])? {
                Some(i) => ints[n] = i,
                None => {
                    ok = false;
                    break;
                }
            }
        }
    }
    let [observed, expires, sequence] = ints;
    require(ok && 0 < sequence, "invalid_receipt", "")?;
    let t = now();
    require(
        observed <= t && t < expires && i128::from(expires) <= i128::from(observed) + 300,
        "stale_receipt",
        "",
    )?;
    verify_signature(&binding, data, &args["signature"])?;
    let old = c.get("capability_receipt", &reference)?;
    if let Some(old) = old.filter(py::truthy) {
        let previous = item(&old, "data")?;
        if py::eq(item(previous, "binding")?, &d["binding"]) {
            if py::eq(previous, data) {
                return Ok(old);
            }
            let newer = py::cmp(&d["sequence"], item(previous, "sequence")?)
                .ok_or_else(|| Error::raised("TypeError"))?
                .is_gt();
            let later = newer
                && py::cmp(&d["observed"], item(previous, "observed")?)
                    .ok_or_else(|| Error::raised("TypeError"))?
                    .is_ge();
            require(later, "stale_receipt", "")?;
        }
    }
    let mut row = Map::new();
    row.insert("project".into(), d["project"].clone());
    row.insert("data".into(), data.clone());
    row.insert("signature".into(), args["signature"].clone());
    c.put("capability_receipt", &reference, &row, None)
}

/// The `delivery` clause of `observe`: `Ok(false)` where Python's condition is false.
fn delivery(w: &Value) -> Result<bool, Error> {
    let Some(m) = w.as_object() else {
        return Ok(false);
    };
    let fields = [
        "tracker",
        "revision",
        "source",
        "event",
        "matches",
        "deduplicated",
        "filtered",
    ];
    if !keys_are(m, &fields) {
        return Ok(false);
    }
    safe_value(&m["tracker"])?;
    if !int(&m["revision"])?.is_some_and(|r| r > 0) {
        return Ok(false);
    }
    if !(hex64(&m["source"]) && hex64(&m["event"])) {
        return Ok(false);
    }
    if !int(&m["matches"])?.is_some_and(|n| n >= 0) {
        return Ok(false);
    }
    Ok(m["deduplicated"].is_boolean() && m["filtered"].is_boolean())
}

/// `readiness_operations.result(state, reason, owner, step, **evidence)`.
fn result(
    state: &str,
    reason: &str,
    owner: &str,
    step: &str,
    evidence: Map<String, Value>,
) -> Result<Value, Error> {
    Ok(super::readiness_operations::result(
        state,
        &json!(reason),
        owner,
        step,
        evidence,
    ))
}

pub fn gateway(c: &Store, binding: &Value) -> Result<Value, Error> {
    let id = item(binding, "id")?;
    let receipt = c.get_value("capability_receipt", id)?;
    let empty = json!({});
    let data = match &receipt {
        Some(r) => py::value::dict_get(r, &json!("data"))?.unwrap_or(&empty),
        None => &empty,
    };
    let bound = py::value::dict_get(data, &json!("binding"))?.unwrap_or(&Value::Null);
    if !py::eq(bound, item(binding, "nonce")?) {
        return result(
            "unknown",
            "gateway_unobserved",
            "agent",
            "Obtain a signed result for this operation from the approved gateway.",
            Map::new(),
        );
    }
    let mut info = Map::new();
    for k in ["observed", "expires", "sequence"] {
        info.insert(k.into(), item(data, k)?.clone());
    }
    let t = json!(now());
    let before = |x: &Value, y: &Value| -> Result<bool, Error> {
        Ok(py::cmp(x, y)
            .ok_or_else(|| Error::raised("TypeError"))?
            .is_le())
    };
    let current = before(&data["observed"], &t)?
        && py::cmp(&t, &data["expires"])
            .ok_or_else(|| Error::raised("TypeError"))?
            .is_lt();
    if !current {
        return result(
            "partial",
            "gateway_stale",
            "agent",
            "Refresh the scoped gateway evidence.",
            info,
        );
    }
    let outcome = item(data, "result")?;
    if py::eq(outcome, &json!("denied")) {
        return result(
            "blocked",
            "gateway_denied",
            "human",
            "Review the intended access boundary or revise the mission.",
            info,
        );
    }
    if py::eq(outcome, &json!("unavailable")) {
        return result(
            "blocked",
            "gateway_unavailable",
            "agent",
            "Investigate gateway availability and recover a fresh observation.",
            info,
        );
    }
    result(
        "ready",
        "gateway_observed",
        "none",
        "Monitor the next authorized observation.",
        info,
    )
}

pub fn assess(c: &Store, p: &Value, need: &Value) -> Result<Value, Error> {
    let reference = key(
        item(p, "id")?,
        item(need, "id")?,
        item(need, "environment")?,
    )?;
    let binding = c.get("capability", &reference)?;
    let none = json!({"kind": "none"});
    let src = match &binding {
        Some(b) if py::truthy(b) => item(b, "source")?.clone(),
        _ => none,
    };
    let kind = item(&src, "kind")?.clone();
    let mut row = match kind.as_str() {
        Some("gateway") => gateway(c, binding.as_ref().unwrap_or(&Value::Null))?,
        Some("read") => super::readiness_operations::broker_read(c, p, item(&src, "ref")?)?,
        Some("integration") => {
            // `row, = integration(...)`: exactly one row.
            let rows = super::readiness_operations::integration(
                c,
                p,
                item(&src, "id")?,
                item(&src, "action")?,
            )?;
            match <[Value; 1]>::try_from(rows) {
                Ok([row]) => row,
                Err(_) => return Err(Error::raised("ValueError")),
            }
        }
        Some("check") => {
            // `row, = readiness.assess(...)` on the need itself.
            let rows = super::readiness::protected_check(c, p, &src)?;
            match <[Value; 1]>::try_from(rows) {
                Ok([row]) => row,
                Err(_) => return Err(Error::raised("ValueError")),
            }
        }
        _ => result(
            "unknown",
            "capability_unbound",
            "agent",
            "Find existing evidence for the operation. Bind only a reviewed source within authority.",
            Map::new(),
        )?,
    };
    let expect = py::value::dict_get(need, &json!("expect"))?.unwrap_or(&Value::Null);
    if py::eq(expect, &json!("restricted")) {
        let reason = item(&row, "reason")?.clone();
        let mut evidence = Map::new();
        evidence.insert("observed_reason".into(), reason.clone());
        if py::eq(item(&row, "state")?, &json!("ready")) {
            row = result(
                "blocked",
                "restriction_conflict",
                "human",
                "Successful access contradicts the declared restriction. Review the boundary.",
                evidence,
            )?;
            if kind.as_str() == Some("integration") {
                row["evidence"]["route"] = item(&src, "id")?.clone();
            }
        } else {
            let why = if py::eq(&reason, &json!("gateway_denied")) {
                "restriction_observed"
            } else {
                "restriction_declared"
            };
            row = result(
                "restricted",
                why,
                "none",
                "Keep this restriction. Never request broader access.",
                evidence,
            )?;
        }
    }
    let mut out = row
        .as_object()
        .cloned()
        .ok_or_else(|| Error::raised("TypeError"))?;
    out.insert("via".into(), kind);
    Ok(Value::Object(out))
}

/// `x in container` for a dict (keys), list or string; TypeError for anything else.
fn within(container: &Value, x: &str) -> Result<bool, Error> {
    match container {
        Value::Object(m) => Ok(m.contains_key(x)),
        Value::Array(items) => Ok(items.iter().any(|i| i.as_str() == Some(x))),
        Value::String(s) => Ok(s.contains(x)),
        _ => Err(Error::raised("TypeError")),
    }
}

/// Iterate a value as Python's `for x in v` does: list items, dict keys, string characters.
fn iterate(v: &Value) -> Result<Vec<Value>, Error> {
    match v {
        Value::Array(items) => Ok(items.clone()),
        Value::Object(m) => Ok(m.keys().map(|k| json!(k)).collect()),
        Value::String(s) => Ok(s.chars().map(|ch| json!(ch.to_string())).collect()),
        _ => Err(Error::raised("TypeError")),
    }
}

fn inventory(c: &Store, a: &Map<String, Value>, p: &Value) -> Result<Value, Error> {
    require(keys_are(a, &["project"]), "invalid_arguments", "")?;
    let project = item(p, "id")?.clone();
    let mut bindings = Vec::new();
    for b in c.all("capability")? {
        if py::eq(item(&b, "project")?, &project) {
            bindings.push(describe(c, &b)?);
        }
    }
    let mut routes = Vec::new();
    for r in c.all("route")? {
        if py::eq(item(&r, "project")?, &project) {
            routes.push(json!({
                "id": item(&r, "id")?, "actions": item(&r, "actions")?, "enabled": item(&r, "enabled")?,
            }));
        }
    }
    // `{(id, environment): via}`: a later binding with an equal key wins.
    let modes: Vec<(&Value, &Value, &Value)> = bindings
        .iter()
        .map(|b| (&b["id"], &b["environment"], &b["via"]))
        .collect();
    let mut uses = Vec::new();
    for m in c.all("mission")? {
        if !(py::truthy(item(&m, "active")?) && py::eq(item(&m, "project")?, &project)) {
            continue;
        }
        for n in iterate(item(&m, "needs")?)? {
            let kind = item(&n, "kind")?;
            if !(py::eq(kind, &json!("capability")) || py::eq(kind, &json!("path"))) {
                continue;
            }
            let (id, environment) = (item(&n, "id")?, item(&n, "environment")?);
            let mission = item(&m, "name")?;
            py::value::hashable(id)?;
            py::value::hashable(environment)?;
            let via = modes
                .iter()
                .rev()
                .find(|(i, e, _)| py::eq(i, id) && py::eq(e, environment))
                .map_or(json!("none"), |(_, _, v)| (*v).clone());
            let expect = get(&n, "expect").cloned().unwrap_or(json!("required"));
            uses.push(json!({
                "id": id, "environment": environment, "mission": mission, "via": via, "expect": expect,
            }));
        }
    }
    let mut reads = Vec::new();
    for g in c.all("grant")? {
        let chosen = py::eq(item(&g, "project")?, &project)
            && py::eq(item(&g, "action")?, &json!("read"))
            && within(item(&g, "actors")?, "owner")?
            && get(&g, "ticket").is_none_or(Value::is_null);
        if chosen {
            reads.push(g);
        }
    }
    let mut checks = Vec::new();
    let policy = item(p, "policy")?;
    for k in ["checks", "remote_checks"] {
        let listed = py::value::dict_get(policy, &json!(k))?.unwrap_or(&Value::Null);
        if !py::truthy(listed) {
            continue;
        }
        for x in iterate(listed)? {
            if let Some(id) = get(&x, "id").filter(|i| i.is_string()) {
                checks.push(id.clone());
            }
        }
    }
    let t = json!(now());
    let mut enabled = Vec::new();
    for g in &reads {
        let on = item(g, "enabled")?;
        enabled.push(if py::truthy(on) {
            let later =
                py::cmp(item(g, "expires")?, &t).ok_or_else(|| Error::raised("TypeError"))?;
            json!(later.is_gt())
        } else {
            on.clone()
        });
    }
    let enabled = py::sum(&enabled)?;
    let sources = super::readiness_inventory::discovery(c, p)?;
    Ok(json!({
        "project": project, "bindings": bindings, "routes": routes, "uses": uses, "checks": checks,
        "reads": {"configured": reads.len(), "enabled": enabled},
        "sources": sources,
    }))
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    require(c.role == "owner", "denied", "")?;
    if op == "capability.observe" {
        return observe(c, a);
    }
    let args = a
        .as_object()
        .ok_or_else(|| Error::raised("AttributeError"))?;
    let name = safe_value(args.get("project").unwrap_or(&Value::Null))?;
    let p = c.need("project", &name)?;
    if op == "capability.inventory" {
        return inventory(c, args, &p);
    }
    let allowed = ["project", "id", "environment", "source", "expected"];
    let known = args.keys().all(|k| allowed.contains(&k.as_str()));
    let expected = match args.get("expected") {
        _ if !known => None,
        None => Some(0),
        Some(v) => int(v)?,
    };
    require(known && expected.is_some(), "invalid_arguments", "")?;
    let none = Value::Null;
    let reference = key(
        item(&p, "id")?,
        args.get("id").unwrap_or(&none),
        args.get("environment").unwrap_or(&none),
    )?;
    validate(args.get("source").unwrap_or(&none))?;
    let mut row = Map::new();
    row.insert("project".into(), item(&p, "id")?.clone());
    row.insert("operation".into(), args["id"].clone());
    row.insert("environment".into(), args["environment"].clone());
    row.insert("source".into(), args["source"].clone());
    row.insert("nonce".into(), json!(uid()));
    let binding = c.put("capability", &reference, &row, expected)?;
    describe(c, &binding)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Outcomes of `capabilities.decode` and `binascii.a2b_base64(strict_mode=True)` recorded from
    /// Python 3.14 (vectors/capabilities.json, written by vectors/gen_capabilities.py).
    #[test]
    fn decode_and_validate_match_python() {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/vectors/capabilities.json");
        let cases: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
        let cases = cases.as_array().unwrap();
        assert!(cases.len() > 100);
        for case in cases {
            let got = match case["fn"].as_str().unwrap() {
                "decode" => decode(&case["args"][0], case["args"][1].as_u64().unwrap() as usize)
                    .map(|raw| json!(raw.iter().map(|b| format!("{b:02x}")).collect::<String>())),
                "validate" => validate(&case["args"][0]).map(|()| Value::Null),
                "key" => key(&case["args"][0], &case["args"][1], &case["args"][2]).map(Value::from),
                other => panic!("{other}"),
            };
            let got = match got {
                Ok(v) => json!({"ok": v}),
                Err(e) => match e.exception {
                    Some(name) => json!({"raised": name}),
                    None => json!({"error": e.code}),
                },
            };
            assert_eq!(got, case["expect"], "{case}");
        }
    }
}
