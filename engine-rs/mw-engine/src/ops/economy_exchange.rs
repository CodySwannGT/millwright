//! `engine/economy_exchange.py`: signed route recommendations with separate publisher and
//! subscriber qualifications. Helpers only (no `HANDLERS` entry of its own): `economy_learn.handle`
//! serves `learning.publisher`, `learning.pin`, `learning.approve`, `learning.export` and
//! `learning.qualify` through `handle`, and `economy_trials.reconcile_parents` calls `reconcile`.
//!
//! Keys, signatures and verification use the `openssl` command with the same arguments as Python.

use super::delivery_checks::{cmd, gettempdir};
use super::economy_trials;
use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Store, now, require, uid};
use serde_json::{Map, Value, json};
use std::path::{Path, PathBuf};

fn at<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::value::getitem(v, key)
}

fn get(v: &Value, key: &str, default: Value) -> Result<Value, Error> {
    Ok(py::get_opt(v, key)?.cloned().unwrap_or(default))
}

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn canon(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

fn is(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

/// `a > b` (TypeError when Python cannot order them).
fn gt(a: &Value, b: &Value) -> Result<bool, Error> {
    py::lt(b, a)
}

/// `dict(base, **changes)`: changed keys keep their place, new keys go last.
fn with(base: &Value, changes: &[(&str, Value)]) -> Result<Map<String, Value>, Error> {
    let mut out = base
        .as_object()
        .cloned()
        .ok_or_else(|| Error::raised("TypeError"))?;
    for (k, v) in changes {
        out.insert((*k).to_string(), v.clone());
    }
    Ok(out)
}

/// `c.put(..., expected)` where `expected` came from a request or a record: `None` skips the
/// check; any value that cannot equal an integer revision makes it stale, as `rev == expected`.
fn expected(v: &Value) -> Option<i64> {
    match v {
        Value::Null => None,
        Value::Bool(b) => Some(i64::from(*b)),
        Value::Number(n) => match n.as_i64() {
            Some(i) => Some(i),
            None => {
                let f = n.as_f64().unwrap_or(f64::NAN);
                if f.fract() == 0.0 && f.abs() < 9.0e18 {
                    Some(f as i64)
                } else {
                    Some(i64::MIN)
                }
            }
        },
        _ => Some(i64::MIN),
    }
}

/// A record id Python passes on as stored: `c.put` keys are strings in every record written here.
fn key_text(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => Ok(s.clone()),
        _ => Err(Error::new(FALLBACK, "non-text record id")),
    }
}

/// `c.read(h)`: `re.fullmatch` raises TypeError for anything but a string.
fn read(c: &Store, h: &Value) -> Result<Vec<u8>, Error> {
    match h {
        Value::String(s) => c.read_artifact(s),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `json.loads(bytes)`.
fn loads(bytes: &[u8]) -> Result<Value, Error> {
    py::json::loads(bytes).map_err(|e| match e {
        py::json::Loads::Invalid(name) => Error::raised(name),
        py::json::Loads::Unrepresentable => Error::new(FALLBACK, "JSON outside Rust's exact range"),
    })
}

/// `set(x) == {keys}`: iterate `x` (TypeError when it cannot be iterated or holds unhashable
/// items) and compare as sets.
fn set_is(x: &Value, keys: &[&str]) -> Result<bool, Error> {
    let items = py::iterate(x)?;
    for i in &items {
        py::value::hashable(i)?;
    }
    Ok(items
        .iter()
        .all(|i| i.as_str().is_some_and(|s| keys.contains(&s)))
        && keys.iter().all(|k| items.iter().any(|i| is(i, k))))
}

fn strings(args: &[&str]) -> Vec<String> {
    args.iter().map(|s| (*s).to_string()).collect()
}

/// A fresh name for a private temporary file or folder. Not `uid()`: Python's `tempfile` names
/// do not advance the engine's ID sequence.
pub(crate) fn temp_name() -> String {
    use std::sync::atomic::{AtomicU64, Ordering};
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    format!(
        "tmp{}-{}-{nanos}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    )
}

/// `publisher(c)`: the dedicated signing key and its public half.
pub fn publisher(c: &Store) -> Result<(PathBuf, String), Error> {
    let key = c.home.join("keys").join("endorsement.pem");
    let name = key.to_string_lossy().into_owned();
    if !key.exists() {
        cmd(
            &strings(&["openssl", "genpkey", "-algorithm", "ed25519", "-out", &name]),
            b"",
            60.0,
            None,
            true,
            None,
        )?;
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&key, std::fs::Permissions::from_mode(0o600))
            .map_err(|e| py::value::os_error(&e))?;
    }
    let (_, public) = cmd(
        &strings(&["openssl", "pkey", "-in", &name, "-pubout"]),
        b"",
        60.0,
        None,
        true,
        None,
    )?;
    Ok((key, public))
}

/// `fingerprint(c, alias)`: the identity of a profile's method.
pub fn fingerprint(c: &Store, alias: &Value) -> Result<String, Error> {
    let p = economy_trials::profile(c, alias)?;
    let mut m = Map::new();
    for k in ["provider", "image", "argv", "model", "effort"] {
        m.insert(k.into(), get(&p, k, Value::Null)?);
    }
    dig(&Value::Object(m))
}

/// `x[0]` for a list, a string or a dict.
fn first(v: &Value) -> Result<Value, Error> {
    match v {
        Value::Array(a) => a
            .first()
            .cloned()
            .ok_or_else(|| Error::raised("IndexError")),
        Value::String(s) => s
            .chars()
            .next()
            .map(|c| json!(c.to_string()))
            .ok_or_else(|| Error::raised("IndexError")),
        Value::Object(_) => Err(Error::raised("KeyError")),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `approve(c, a)`.
pub fn approve(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let p = c.need_value("proposal", at(a, "proposal")?)?;
    require(
        is(at(&p, "state")?, "untrusted") && is(at(at(&p, "payload")?, "topic")?, "routing"),
        "not_route_proposal",
        "",
    )?;
    let e = c.need_value("evaluation", at(a, "evaluation")?)?;
    let s = c.need_value("suite", at(&e, "suite")?)?;
    let ok = py::eq(at(&e, "target")?, at(&p, "ticket")?)
        && py::eq(at(&p, "ticket")?, at(&s, "ticket")?)
        && is(at(&s, "kind")?, "route")
        && py::eq(at(&s, "batch")?, at(&e, "id")?)
        && is(at(&s, "state")?, "finished")
        && is(at(&s, "metric")?, "distance")
        && py::le(&json!(8), at(&e, "pairs")?)?
        && is(at(at(&e, "result")?, "verdict")?, "accepted")
        && py::eq(
            at(&e, "evaluator")?,
            &json!(economy_trials::fingerprint(&c.root)?),
        )
        && gt(at(&s, "until")?, &json!(now()))?;
    require(ok, "independent_evaluation_required", "")?;
    let profiles = at(&e, "profiles")?;
    let Value::Object(profiles) = profiles else {
        return Err(Error::raised("AttributeError"));
    };
    for (name, revision) in profiles {
        let p = economy_trials::profile(c, &json!(name))?;
        require(py::eq(at(&p, "rev")?, revision), "profile_changed", "")?;
    }
    // Recheck paired statistics against the protected casebook at approval time.
    let rows = loads(&read(c, &first(at(&e, "evidence")?)?)?)?;
    let cases = loads(&read(c, at(&e, "casebook")?)?)?;
    let mut inputs: Vec<String> = Vec::new();
    for x in py::iterate(&cases)? {
        inputs.push(dig(at(&x, "input")?)?);
    }
    let mut found: Vec<Value> = Vec::new();
    for r in py::iterate(&rows)? {
        let case = at(&r, "case")?.clone();
        py::value::hashable(&case)?;
        found.push(case);
    }
    let same = found
        .iter()
        .all(|f| f.as_str().is_some_and(|s| inputs.iter().any(|i| i == s)))
        && inputs.iter().all(|i| found.iter().any(|f| is(f, i)));
    require(
        same && is(at(&learn_paired(c, &rows)?, "verdict")?, "accepted"),
        "invalid_proof",
        "",
    )?;
    let mut binding = Map::new();
    for k in ["baseline", "candidate"] {
        binding.insert(k.into(), json!(fingerprint(c, at(&s, k)?)?));
    }
    require(
        binding["baseline"] != binding["candidate"],
        "same_method",
        "",
    )?;
    let limit = json!(now() + 604800);
    let until = at(&s, "until")?;
    let expires = py::extreme([until, &limit], false)?.clone();
    let id = key_text(at(&p, "id")?)?;
    let data = with(
        &p,
        &[
            ("state", json!("approved")),
            ("evaluation", at(&e, "id")?.clone()),
            ("approved_by", json!(c.actor)),
            ("binding", Value::Object(binding)),
            ("expires", expires),
        ],
    )?;
    c.put("proposal", &id, &data, expected(at(a, "expected")?))
}

/// `openssl pkeyutl -sign` through a private temporary file, as `subprocess.check_output(...,
/// timeout=10)`: CalledProcessError on failure, TimeoutExpired after ten seconds.
fn sign(key: &Path, message: &[u8]) -> Result<Vec<u8>, Error> {
    sign_with(key, message, Some(std::time::Duration::from_secs(10)))
}

/// `sign` with any timeout (`None`: wait as `check_output` without one does). `economy_learn`
/// signs proposals this way.
pub(crate) fn sign_with(
    key: &Path,
    message: &[u8],
    timeout: Option<std::time::Duration>,
) -> Result<Vec<u8>, Error> {
    use std::io::{Read, Write};
    use std::os::unix::fs::OpenOptionsExt;
    use std::process::{Command, Stdio};
    use std::time::{Duration, Instant};
    let path = gettempdir()?.join(temp_name());
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&path)
        .map_err(|e| py::value::os_error(&e))?;
    let result = (|| -> Result<Vec<u8>, Error> {
        file.write_all(message)
            .and_then(|()| file.flush())
            .map_err(|e| py::value::os_error(&e))?;
        let mut child = Command::new("openssl")
            .args(["pkeyutl", "-sign", "-rawin", "-inkey"])
            .arg(key)
            .arg("-in")
            .arg(&path)
            .stdout(Stdio::piped())
            .spawn()
            .map_err(|e| py::value::os_error(&e))?;
        let mut out = child.stdout.take().expect("stdout");
        let reader = std::thread::spawn(move || {
            let mut b = Vec::new();
            let _ = out.read_to_end(&mut b);
            b
        });
        let deadline = timeout.map(|t| Instant::now() + t);
        let status = loop {
            match child.try_wait().map_err(|e| py::value::os_error(&e))? {
                Some(status) => break status,
                None if deadline.is_some_and(|d| Instant::now() >= d) => {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(Error::raised("TimeoutExpired"));
                }
                None => std::thread::sleep(Duration::from_millis(2)),
            }
        };
        let raw = reader.join().unwrap_or_default();
        if status.code() != Some(0) {
            return Err(Error::raised("CalledProcessError"));
        }
        Ok(raw)
    })();
    drop(file);
    let _ = std::fs::remove_file(&path);
    result
}

/// `base64.b64encode(raw).decode()`.
pub(crate) fn b64encode(raw: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(raw.len().div_ceil(3) * 4);
    for chunk in raw.chunks(3) {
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

/// `base64.b64decode(s, validate=True)`: `binascii.a2b_base64(s, strict_mode=True)`. Python raises
/// `binascii.Error` (type name `Error`) for any input outside strict base64, ValueError for a
/// string with non-ASCII characters and TypeError for anything but a string.
pub(crate) fn b64decode_strict(v: &Value) -> Result<Vec<u8>, Error> {
    let Value::String(s) = v else {
        return Err(Error::raised("TypeError"));
    };
    if !s.is_ascii() {
        return Err(Error::raised("ValueError"));
    }
    let bad = || Error::raised("Error");
    let data = s.as_bytes();
    let mut out = Vec::new();
    let (mut quad, mut left, mut pads) = (0u8, 0u8, 0u8);
    let mut padding = false;
    for (i, &ch) in data.iter().enumerate() {
        if ch == b'=' {
            padding = true;
            if quad == 0 {
                return Err(bad());
            }
            if quad >= 2 {
                pads += 1;
                if quad + pads >= 4 {
                    if i + 1 < data.len() {
                        return Err(bad());
                    }
                    return Ok(out);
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
            _ => return Err(bad()),
        };
        if padding {
            return Err(bad());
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
    if quad != 0 {
        return Err(bad());
    }
    Ok(out)
}

/// `export(c, a)`: sign a minimal route recommendation.
pub fn export(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let sharing = c.get("preference", "sharing")?.unwrap_or(json!({}));
    require(
        py::truthy(&get(&sharing, "enabled", Value::Null)?),
        "sharing_denied",
        "",
    )?;
    let p = c.need_value("proposal", at(a, "proposal")?)?;
    require(
        is(at(&p, "state")?, "approved") && gt(at(&p, "expires")?, &json!(now()))?,
        "approval_required",
        "",
    )?;
    let e = c.need_value("evaluation", at(&p, "evaluation")?)?;
    let s = c.need_value("suite", at(&e, "suite")?)?;
    let mut ok = py::eq(at(&s, "batch")?, at(&e, "id")?)
        && py::eq(
            at(&e, "evaluator")?,
            &json!(economy_trials::fingerprint(&c.root)?),
        );
    if ok {
        let binding = at(&p, "binding")?;
        let Value::Object(binding) = binding else {
            return Err(Error::raised("AttributeError"));
        };
        for (k, v) in binding {
            if !py::eq(&json!(fingerprint(c, at(&s, k)?)?), v) {
                ok = false;
                break;
            }
        }
    }
    require(ok, "stale_evaluation", "")?;
    for h in py::iterate(at(&e, "evidence")?)? {
        read(c, &h)?;
    }
    let (key, public) = publisher(c)?;
    let signer = dig(&json!(public))?;
    require(
        !py::eq(&json!(signer), &get(&p, "contributor", Value::Null)?),
        "independent_publisher_required",
        "",
    )?;
    let mut data = Map::new();
    data.insert("schema".into(), json!(1));
    data.insert("purpose".into(), json!("route-distance"));
    data.insert("issued".into(), json!(now()));
    data.insert("expires".into(), at(&p, "expires")?.clone());
    let binding = at(&p, "binding")?;
    let Value::Object(binding) = binding else {
        return Err(Error::raised("TypeError"));
    };
    for (k, v) in binding {
        // `dict(..., **binding)`: a repeated keyword raises TypeError.
        if data.contains_key(k) {
            return Err(Error::raised("TypeError"));
        }
        data.insert(k.clone(), v.clone());
    }
    let data = Value::Object(data);
    let raw = sign(&key, canon(&data)?.as_bytes())?;
    let envelope = json!({"data": data, "signature": b64encode(&raw), "signer": signer});
    let reference = c.blob(canon(&envelope)?.as_bytes())?;
    let id = key_text(at(&p, "id")?)?;
    let signed = with(
        &p,
        &[("state", json!("signed")), ("envelope", json!(reference))],
    )?;
    c.put("proposal", &id, &signed, expected(at(a, "expected")?))?;
    Ok(envelope)
}

/// `verify(c, envelope)`: the trusted publisher whose key signed this endorsement.
pub fn verify(c: &Store, envelope: &Value) -> Result<Value, Error> {
    require(
        set_is(envelope, &["data", "signer", "signature"])?,
        "invalid_envelope",
        "",
    )?;
    let pin = py::context_get(c, "publisher", at(envelope, "signer")?)?;
    let trusted = match &pin {
        Some(p) => py::truthy(p) && py::truthy(at(p, "enabled")?),
        None => false,
    };
    require(trusted, "untrusted_publisher", "")?;
    let pin = pin.unwrap_or_default();
    let data = at(envelope, "data")?;
    let t = json!(now());
    let mut ok = set_is(
        data,
        &[
            "schema",
            "purpose",
            "issued",
            "expires",
            "baseline",
            "candidate",
        ],
    )? && py::eq(at(data, "schema")?, &json!(1))
        && is(at(data, "purpose")?, "route-distance");
    if ok {
        let issued = at(data, "issued")?;
        let expires = at(data, "expires")?;
        ok = py::le(issued, &t)?
            && py::lt(&t, expires)?
            && py::le(expires, &py::add(issued, &json!(604800))?)?;
    }
    require(ok, "invalid_endorsement", "")?;
    let dir = gettempdir()?.join(temp_name());
    {
        use std::os::unix::fs::DirBuilderExt;
        std::fs::DirBuilder::new()
            .mode(0o700)
            .create(&dir)
            .map_err(|e| py::value::os_error(&e))?;
    }
    let result = (|| -> Result<(), Error> {
        let (public, message, signature) =
            (dir.join("key"), dir.join("message"), dir.join("signature"));
        let text = at(&pin, "public")?;
        let Value::String(text) = text else {
            return Err(Error::raised("TypeError"));
        };
        std::fs::write(&public, text).map_err(|e| py::value::os_error(&e))?;
        std::fs::write(&message, canon(data)?).map_err(|e| py::value::os_error(&e))?;
        let given = at(envelope, "signature")?;
        let raw = b64decode_strict(given)?;
        // Use the publisher's canonical wire representation for replay identity.
        require(
            given.as_str() == Some(b64encode(&raw).as_str()),
            "invalid_envelope",
            "",
        )?;
        std::fs::write(&signature, &raw).map_err(|e| py::value::os_error(&e))?;
        let path = |p: &Path| p.to_string_lossy().into_owned();
        let (rc, _) = cmd(
            &strings(&[
                "openssl",
                "pkeyutl",
                "-verify",
                "-pubin",
                "-rawin",
                "-inkey",
                &path(&public),
                "-sigfile",
                &path(&signature),
                "-in",
                &path(&message),
            ]),
            b"",
            60.0,
            None,
            false,
            None,
        )?;
        require(rc == 0, "bad_signature", "")
    })();
    let _ = std::fs::remove_dir_all(&dir);
    result?;
    Ok(pin)
}

/// `reconcile(c, record)`: fence a lost caller with the same deadline as its protected comparison.
pub fn reconcile(c: &mut Store, record: &Value) -> Result<Value, Error> {
    if !is(at(record, "state")?, "running") {
        return Ok(record.clone());
    }
    let suite = py::context_get(c, "suite", at(record, "suite")?)?;
    let open = match &suite {
        Some(s) if py::truthy(s) => {
            let state = at(s, "state")?;
            is(state, "running") || is(state, "interrupted")
        }
        _ => false,
    };
    let id = key_text(at(record, "id")?)?;
    let rev = expected(at(record, "rev")?);
    if !open {
        let data = with(
            record,
            &[
                ("state", json!("unavailable")),
                ("reason", json!("missing_trial")),
                ("retry_remaining", json!(0)),
            ],
        )?;
        return c.put("qualification", &id, &data, rev);
    }
    let suite = economy_trials::reconcile_lease(c, &suite.unwrap_or_default())?;
    if is(at(&suite, "state")?, "interrupted") {
        let retry = get(record, "retry_suite", Value::Null)?;
        let data = with(
            record,
            &[
                ("state", json!("interrupted")),
                ("reason", json!("trial_lease_expired")),
                ("batch", at(&suite, "batch")?.clone()),
                (
                    "retry_remaining",
                    json!(if py::truthy(&retry) { 0 } else { 1 }),
                ),
            ],
        )?;
        return c.put("qualification", &id, &data, rev);
    }
    Ok(record.clone())
}

// ---- Calls into other modules.

/// `economy._class(ticket)`.
fn economy_class(_c: &Store, ticket: &Value) -> Result<Value, Error> {
    super::economy::class(ticket).map(Value::from)
}

/// `economy._options(ticket)`.
fn economy_options(_c: &Store, ticket: &Value) -> Result<Value, Error> {
    super::economy::options(ticket)
}

/// `economy_learn.paired(c, rows)`.
fn learn_paired(c: &mut Store, rows: &Value) -> Result<Value, Error> {
    super::economy_learn::paired(c, rows, &json!(0.05))
}

/// `qualify(c, a)`: validate a recommendation and run new local trials.
pub fn qualify(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let args = a.as_object().ok_or_else(|| Error::raised("TypeError"))?;
    let wanted = ["ticket", "envelope", "baseline", "candidate", "cases"];
    let keys: Vec<&String> = args.keys().filter(|k| *k != "retry_suite").collect();
    require(
        keys.len() == wanted.len() && wanted.iter().all(|w| args.contains_key(*w)),
        "protected_evaluation",
        "",
    )?;
    let retry = args.get("retry_suite").cloned().unwrap_or(Value::Null);
    require(
        !args.contains_key("retry_suite") || (retry.is_string() && py::truthy(&retry)),
        "invalid_retry",
        "",
    )?;
    let envelope = at(a, "envelope")?;
    let pin = verify(c, envelope)?;
    let data = at(envelope, "data")?.clone();
    let ticket = c.need_value("ticket", at(a, "ticket")?)?;
    let class = economy_class(c, &ticket)?;
    let key = dig(&json!([
        class,
        get(&ticket, "role", json!("implementation"))?
    ]))?;
    let token = dig(&json!([envelope, key]))?;
    let recommendation = dig(envelope)?;
    let mut prior = c.get("qualification", &token)?;
    if let Some(found) = prior.take() {
        let found = reconcile(c, &found)?;
        if retry.is_null() || py::eq(&retry, &get(&found, "retry_suite", Value::Null)?) {
            return Ok(found);
        }
        require(
            is(at(&found, "state")?, "interrupted") && py::eq(&retry, at(&found, "suite")?),
            "stale_retry",
            "",
        )?;
        require(
            !py::truthy(&get(&found, "retry_suite", Value::Null)?),
            "retry_exhausted",
            "",
        )?;
        let old = c.need_value("suite", &retry)?;
        require(
            py::eq(&get(&old, "batch", Value::Null)?, at(&found, "batch")?),
            "changed_retry",
            "",
        )?;
        // Legacy running records did not store the publisher revision. Never
        // resurrect one across a trust change or let a retry select a new book.
        require(
            py::eq(&get(&found, "trust", json!(1))?, at(&pin, "rev")?),
            "publisher_changed",
            "",
        )?;
        let mut same = py::eq(at(&ticket, "id")?, at(&found, "ticket")?)
            && is(at(&old, "casebook")?, &dig(at(a, "cases")?)?);
        if same {
            for k in ["baseline", "candidate"] {
                if !py::eq(at(a, k)?, at(&old, k)?) {
                    same = false;
                    break;
                }
            }
        }
        require(same, "changed_retry", "")?;
        prior = Some(found);
    } else {
        require(retry.is_null(), "stale_retry", "")?;
        let mut changed = false;
        for q in c.all("qualification")? {
            if py::eq(at(&q, "ticket")?, at(&ticket, "id")?)
                && py::eq(
                    &get(&q, "recommendation", Value::Null)?,
                    &json!(recommendation),
                )
            {
                changed = true;
                break;
            }
        }
        require(!changed, "changed_work_class", "")?;
    }
    for k in ["baseline", "candidate"] {
        let ok = py::within(&economy_options(c, &ticket)?, at(a, k)?)?
            && py::eq(&json!(fingerprint(c, at(a, k)?)?), at(&data, k)?);
        require(ok, "incompatible_profile", "")?;
    }
    let current = c.get("choice", &key)?.unwrap_or(json!({}));
    require(
        gt(at(&data, "issued")?, &get(&current, "endorsed", json!(-1))?)?,
        "older_recommendation",
        "",
    )?;
    let request = json!({
        "id": uid(), "ticket": at(&ticket, "id")?, "baseline": at(a, "baseline")?,
        "candidate": at(a, "candidate")?, "cases": at(a, "cases")?, "kind": "route",
        "metric": "distance", "until": at(&data, "expires")?,
    });
    let s = economy_trials::register(c, &request, false)?;
    let running = json!({
        "state": "running", "suite": at(&s, "id")?, "ticket": at(&ticket, "id")?,
        "recommendation": recommendation, "trust": at(&pin, "rev")?, "retry_suite": retry,
    });
    let base = match &prior {
        Some(p) => expected(at(p, "rev")?),
        None => Some(0),
    };
    let running = c.put(
        "qualification",
        &token,
        running.as_object().expect("dict"),
        base,
    )?;
    let (pin_id, pin_rev) = (at(&pin, "id")?.clone(), at(&pin, "rev")?.clone());
    let check_trust = |c: &mut Store| -> Result<(), Error> {
        let current = c.need_value("publisher", &pin_id)?;
        require(
            py::eq(at(&current, "rev")?, &pin_rev),
            "publisher_changed",
            "",
        )
    };
    let result = economy_trials::run(c, &s, true, Some(&check_trust))?;
    // The evaluator releases the write lock around each child process.
    // A late caller may no longer own this qualification or its route.
    let latest = c.need("qualification", &token)?;
    if !py::eq(at(&latest, "rev")?, at(&running, "rev")?) {
        return Ok(latest);
    }
    if is(
        at(&c.need_value("suite", at(&s, "id")?)?, "state")?,
        "interrupted",
    ) {
        return reconcile(c, &latest);
    }
    let verdict = at(at(&result, "result")?, "verdict")?.clone();
    let winner = is(&verdict, "accepted");
    let fresh = py::eq(at(&c.need_value("publisher", &pin_id)?, "rev")?, &pin_rev)
        && py::lt(&json!(now()), at(&data, "expires")?)?
        && py::eq(
            &get(
                &c.get("choice", &key)?.unwrap_or(json!({})),
                "rev",
                Value::Null,
            )?,
            &get(&current, "rev", Value::Null)?,
        );
    let state = if !fresh {
        json!("superseded")
    } else if winner {
        json!("accepted")
    } else {
        verdict
    };
    if is(&state, "accepted") {
        let profiles = at(&s, "profiles")?;
        let choice = json!({
            "profile": at(a, "candidate")?,
            "revision": py::value::getitem_value(profiles, at(a, "candidate")?)?,
            "until": at(&data, "expires")?, "publisher": pin_id, "trust": pin_rev,
            "endorsed": at(&data, "issued")?, "evaluation": at(&result, "id")?,
            "result": at(&result, "result")?, "project": at(&ticket, "project")?,
            "comparable": economy_class(c, &ticket)?, "baseline": at(a, "baseline")?,
            "pins": profiles, "stage": "pilot",
        });
        c.put("choice", &key, choice.as_object().expect("dict"), None)?;
    }
    let done = with(
        &running,
        &[
            ("state", state),
            ("evaluation", at(&result, "id")?.clone()),
            ("signer", pin_id),
            ("choice", json!(key)),
            ("evidence", at(&result, "evidence")?.clone()),
        ],
    )?;
    c.put(
        "qualification",
        &token,
        &done,
        expected(at(&running, "rev")?),
    )
}

/// Public key PEM of an Ed25519 key: `re.fullmatch` of the pinned layout.
fn public_pem(v: &Value) -> Result<bool, Error> {
    let Value::String(s) = v else {
        return Err(Error::raised("TypeError"));
    };
    let body = s
        .strip_prefix("-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEA")
        .and_then(|r| r.strip_suffix("\n-----END PUBLIC KEY-----\n"));
    Ok(body.is_some_and(|b| {
        b.len() == 44
            && b.bytes()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'+' | b'/' | b'='))
    }))
}

/// `handle(c, op, a)`, reached through `economy_learn.handle` for the operations in
/// `ECONOMY_EXCHANGE`.
pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    require(c.role == "owner", "protected_evaluation", "")?;
    match op {
        "learning.publisher" => Ok(json!({"public": publisher(c)?.1})),
        "learning.pin" => {
            let public = at(a, "public")?;
            require(public_pem(public)?, "invalid_public", "")?;
            let id = dig(public)?;
            require(
                c.get("contributor", &id)?.is_none_or(|v| !py::truthy(&v)),
                "contributor_key",
                "",
            )?;
            let data = json!({"public": public, "enabled": at(a, "enabled")? == &json!(true)});
            c.put(
                "publisher",
                &id,
                data.as_object().expect("dict"),
                expected(at(a, "expected")?),
            )
        }
        "learning.approve" => approve(c, a),
        "learning.export" => export(c, a),
        _ => qualify(c, a),
    }
}
