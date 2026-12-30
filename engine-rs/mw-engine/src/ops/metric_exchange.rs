//! Port of `engine/metric_exchange.py`: explicit, project-bound observation sharing. Transport
//! carries no execution authority. Helper-only: `metrics.handle` serves `metrics.identity`,
//! `metrics.trust`, `metrics.share`, `metrics.export` and `metrics.import` through `handle`.
//!
//! Signing runs the same `openssl` commands as Python (`genpkey`, `pkey -pubout`, `pkeyutl -sign`
//! and `pkeyutl -verify`, 5 second timeouts, the inherited environment), with temporary files in
//! the same temporary directory. Ed25519 signatures are deterministic, so both engines sign a page
//! with the same bytes; a key created by `identity` is random in both.

use super::metric_store as store;
use super::{embedded, metric_events, metrics, outcome_evidence, replay_bundle};
use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Store, now, require, safe};
use rusqlite::params_from_iter;
use rusqlite::types::Value as Sql;
use serde_json::{Map, Value, json};
use std::ffi::OsStr;
use std::io::{Read, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn canon(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

fn os_err(e: &std::io::Error) -> Error {
    py::value::os_error(e)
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

/// `a.get(key)` on a dict, `None` when missing.
fn get(a: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get_opt(a, key)?.cloned().unwrap_or(Value::Null))
}

fn at(d: &Value, key: &str) -> Result<Value, Error> {
    py::at(d, key).cloned()
}

/// `type(v) is int`.
fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

/// `set(a)` of a dict.
fn keys(a: &Value) -> Vec<&str> {
    a.as_object()
        .map(|m| m.keys().map(String::as_str).collect())
        .unwrap_or_default()
}

fn same_keys(a: &Value, fields: &[&str]) -> bool {
    let k = keys(a);
    k.len() == fields.len() && k.iter().all(|x| fields.contains(x))
}

fn subset_keys(a: &Value, fields: &[&str]) -> bool {
    keys(a).iter().all(|x| fields.contains(x))
}

/// `c.put(kind, id, data, expected)` with an int `expected` of any size: one beyond 64 bits never
/// equals a revision, so it reads as stale exactly as Python reports it.
fn put(c: &Store, kind: &str, id: &str, data: &Value, expected: &Value) -> Result<Value, Error> {
    let data = data.as_object().cloned().unwrap_or_default();
    match expected {
        Value::Null => c.put(kind, id, &data, None),
        Value::Number(n) if n.is_i64() => c.put(kind, id, &data, n.as_i64()),
        Value::Number(n) if n.is_u64() => {
            require(c.in_transaction(), "unlocked", "")?;
            let rev = c
                .get(kind, id)?
                .and_then(|v| v["rev"].as_i64())
                .unwrap_or(0);
            Err(Error::new(
                "stale_revision",
                format!("{kind} {id} at {rev}"),
            ))
        }
        _ => Err(Error::new(FALLBACK, "non-integer expected revision")),
    }
}

/// How a child's output streams are connected.
#[derive(Clone, Copy, PartialEq)]
enum Streams {
    /// `subprocess.run(argv, check=True, timeout=5)`: both inherited.
    Inherit,
    /// `subprocess.check_output(argv, timeout=5)`: stdout captured, stderr inherited.
    Stdout,
    /// `subprocess.run(argv, capture_output=True, timeout=5)`: both captured.
    Both,
}

/// Run `argv` with Python's five second timeout: the return code and captured stdout. A failed
/// start raises the OSError subclass and a timeout `TimeoutExpired`, after killing the child.
fn run(argv: &[&OsStr], streams: Streams) -> Result<(i32, Vec<u8>), Error> {
    let mut cmd = Command::new(argv[0]);
    cmd.args(&argv[1..]);
    if streams != Streams::Inherit {
        cmd.stdout(Stdio::piped());
    }
    if streams == Streams::Both {
        cmd.stderr(Stdio::piped());
    }
    let mut child = cmd.spawn().map_err(|e| os_err(&e))?;
    let reader = child.stdout.take().map(|mut out| {
        std::thread::spawn(move || {
            let mut b = Vec::new();
            let _ = out.read_to_end(&mut b);
            b
        })
    });
    let drain = child.stderr.take().map(|mut err| {
        std::thread::spawn(move || {
            let mut b = Vec::new();
            let _ = err.read_to_end(&mut b);
        })
    });
    let deadline = Instant::now() + Duration::from_secs(5);
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(5)),
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                break None;
            }
        }
    };
    let out = reader
        .map(|r| r.join().unwrap_or_default())
        .unwrap_or_default();
    if let Some(d) = drain {
        let _ = d.join();
    }
    let status = status.ok_or_else(|| Error::raised("TimeoutExpired"))?;
    use std::os::unix::process::ExitStatusExt;
    let code = status
        .code()
        .unwrap_or_else(|| -status.signal().unwrap_or(1));
    Ok((code, out))
}

/// `check=True` and `check_output`: a nonzero exit raises CalledProcessError.
fn checked(argv: &[&OsStr], streams: Streams) -> Result<Vec<u8>, Error> {
    let (code, out) = run(argv, streams)?;
    if code != 0 {
        return Err(Error::raised("CalledProcessError"));
    }
    Ok(out)
}

/// A private temporary directory in `tempfile.gettempdir()`, removed when dropped (as
/// `tempfile.TemporaryDirectory()`; `NamedTemporaryFile()` is a single file inside one here).
/// Names come from the operating system's randomness, never from `core.uid`.
struct Scratch(PathBuf);

impl Scratch {
    fn new() -> Result<Scratch, Error> {
        let base = std::env::temp_dir();
        for _ in 0..100 {
            let mut bytes = [0u8; 8];
            std::fs::File::open("/dev/urandom")
                .and_then(|mut f| f.read_exact(&mut bytes))
                .map_err(|e| os_err(&e))?;
            let name: String = bytes.iter().map(|b| format!("{b:02x}")).collect();
            let dir = base.join(format!("tmp{name}"));
            match std::fs::DirBuilder::new().mode(0o700).create(&dir) {
                Ok(()) => return Ok(Scratch(dir)),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(e) => return Err(os_err(&e)),
            }
        }
        Err(Error::raised("FileExistsError"))
    }

    /// Write a new private file inside the directory.
    fn write(&self, name: &str, data: &[u8]) -> Result<PathBuf, Error> {
        let path = self.0.join(name);
        let mut f = std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&path)
            .map_err(|e| os_err(&e))?;
        f.write_all(data).map_err(|e| os_err(&e))?;
        Ok(path)
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

/// `subprocess.check_output(..., text=True)`: strict UTF-8 with universal newlines.
fn text(out: &[u8]) -> Result<String, Error> {
    Ok(py::decode(out)?.replace("\r\n", "\n").replace('\r', "\n"))
}

/// `c.home / "keys" / "observations.pem"`, with the home resolved as Python's controller resolves
/// MW_HOME.
fn key_path(c: &Store) -> Result<PathBuf, Error> {
    let home = c
        .home
        .to_str()
        .ok_or_else(|| Error::new(FALLBACK, "non-UTF-8 home"))?;
    Ok(embedded::realpath_with(home, false)?
        .join("keys")
        .join("observations.pem"))
}

/// `identity(c)`: the controller's observation signing identity, created once and pinned.
pub fn identity(c: &Store) -> Result<Value, Error> {
    let key = key_path(c)?;
    let pin = c.get("metric_key", &c.instance)?;
    let shown = key
        .to_str()
        .ok_or_else(|| Error::new(FALLBACK, "non-UTF-8 home"))?;
    require(
        embedded::realpath_with(shown, false)? == key,
        "unsafe_observation_key",
        "",
    )?;
    if !key.exists() {
        require(
            !pin.as_ref().is_some_and(py::truthy),
            "restore_observation_key",
            "",
        )?;
        checked(
            &[
                OsStr::new("openssl"),
                OsStr::new("genpkey"),
                OsStr::new("-algorithm"),
                OsStr::new("ed25519"),
                OsStr::new("-out"),
                key.as_os_str(),
            ],
            Streams::Inherit,
        )?;
        std::fs::set_permissions(&key, std::fs::Permissions::from_mode(0o600))
            .map_err(|e| os_err(&e))?;
    }
    let stat = std::fs::metadata(&key).map_err(|e| os_err(&e))?;
    require(
        stat.is_file()
            && stat.uid() == mw_store::current_uid()
            && stat.nlink() == 1
            && stat.mode() & 0o077 == 0,
        "unsafe_observation_key",
        "",
    )?;
    let public = text(&checked(
        &[
            OsStr::new("openssl"),
            OsStr::new("pkey"),
            OsStr::new("-in"),
            key.as_os_str(),
            OsStr::new("-pubout"),
        ],
        Streams::Stdout,
    )?)?;
    let fingerprint = dig(&json!(public))?;
    match pin.filter(py::truthy) {
        Some(pin) => require(
            py::eq(&at(&pin, "fingerprint")?, &json!(fingerprint)),
            "restore_observation_key",
            "",
        )?,
        None => {
            put(
                c,
                "metric_key",
                &c.instance,
                &json!({"fingerprint": fingerprint}),
                &json!(0),
            )?;
        }
    }
    Ok(json!({"producer": c.instance, "public": public}))
}

/// `sign_key(path, body)`: an Ed25519 signature over the canonical body.
pub fn sign_key(path: &Path, body: &Value) -> Result<Value, Error> {
    let scratch = Scratch::new()?;
    let msg = scratch.write("msg", canon(body)?.as_bytes())?;
    let signature = checked(
        &[
            OsStr::new("openssl"),
            OsStr::new("pkeyutl"),
            OsStr::new("-sign"),
            OsStr::new("-rawin"),
            OsStr::new("-inkey"),
            path.as_os_str(),
            OsStr::new("-in"),
            msg.as_os_str(),
        ],
        Streams::Stdout,
    )?;
    Ok(json!({"payload": body, "signature": replay_bundle::b64encode(&signature)}))
}

/// `re.fullmatch(r"[A-Za-z0-9+/]{86}==", s)`.
fn signature_text(s: &str) -> bool {
    let b = s.as_bytes();
    b.len() == 88
        && b[..86]
            .iter()
            .all(|&x| x.is_ascii_alphanumeric() || x == b'+' || x == b'/')
        && &b[86..] == b"=="
}

/// `verify(public, envelope)`: `invalid_signature` unless `public` signed the payload.
pub fn verify(public: &Value, envelope: &Value) -> Result<(), Error> {
    let scratch = Scratch::new()?;
    let Value::String(public) = public else {
        return Err(Error::raised("TypeError"));
    };
    let pubfile = scratch.write("pub", public.as_bytes())?;
    let msg = scratch.write("msg", canon(&at(envelope, "payload")?)?.as_bytes())?;
    let signature = at(envelope, "signature")?;
    require(
        signature.as_str().is_some_and(signature_text),
        "invalid_signature",
        "",
    )?;
    let sig = scratch.write("sig", &replay_bundle::b64decode_strict(&signature)?)?;
    let (code, _) = run(
        &[
            OsStr::new("openssl"),
            OsStr::new("pkeyutl"),
            OsStr::new("-verify"),
            OsStr::new("-rawin"),
            OsStr::new("-pubin"),
            OsStr::new("-inkey"),
            pubfile.as_os_str(),
            OsStr::new("-in"),
            msg.as_os_str(),
            OsStr::new("-sigfile"),
            sig.as_os_str(),
        ],
        Streams::Both,
    )?;
    require(code == 0, "invalid_signature", "")
}

/// `metric_store.decode(r)`: the row as a dict with its tags parsed.
fn decode(row: &Map<String, Value>) -> Result<Value, Error> {
    let mut d = row.clone();
    let tags = match d.get("tags") {
        Some(Value::String(s)) => py::json::loads_str(s).map_err(|e| match e {
            py::json::Loads::Invalid(name) => Error::raised(name),
            py::json::Loads::Unrepresentable => {
                Error::new(FALLBACK, "stored tags outside Rust's exact range")
            }
        })?,
        Some(_) => return Err(Error::raised("TypeError")),
        None => return Err(Error::raised("KeyError")),
    };
    d.insert("tags".into(), tags);
    Ok(Value::Object(d))
}

/// The producer key format `trust` accepts.
fn public_text(s: &str) -> bool {
    let Some(rest) = s.strip_prefix("-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEA") else {
        return false;
    };
    let b = rest.as_bytes();
    if b.len() < 43
        || !b[..43]
            .iter()
            .all(|&x| x.is_ascii_alphanumeric() || x == b'+' || x == b'/')
    {
        return false;
    }
    matches!(
        &rest[43..],
        "=\n-----END PUBLIC KEY-----" | "=\n-----END PUBLIC KEY-----\n"
    )
}

/// `x in (options...)` with Python equality.
fn among(v: &Value, options: &[&str]) -> bool {
    options.iter().any(|o| py::eq(v, &json!(o)))
}

/// `grant(c, op, project, a)`: `metrics.share` and `metrics.trust`.
pub fn grant(c: &Store, op: &str, project: &str, a: &Value) -> Result<Value, Error> {
    let sending = op == "metrics.share";
    let side = if sending { "recipient" } else { "producer" };
    let peer = safe_value(&get(a, side)?)?;
    let expected = get(a, "expected")?;
    let enabled = py::get_opt(a, "enabled")?.cloned().unwrap_or(json!(true));
    require(
        is_int(&expected) && enabled.is_boolean() && peer != c.instance,
        "invalid_metric_grant",
        "",
    )?;
    let kind = if sending {
        "metric_share"
    } else {
        "metric_peer"
    };
    let key = dig(&json!([project, peer]))?;
    let old = c.get(kind, &key)?.unwrap_or_else(|| json!({}));
    if enabled == json!(false) {
        require(
            py::truthy(&old) && same_keys(a, &["project", side, "expected", "enabled"]),
            "invalid_metric_grant",
            "",
        )?;
        return put(
            c,
            kind,
            &key,
            &py::merge(&old, json!({"enabled": false})),
            &expected,
        );
    }
    let source = py::get_opt(a, "source")?
        .cloned()
        .unwrap_or(json!("factory"));
    let mut fields: Vec<&str> = vec!["project", side, "expected", "enabled"];
    let mut data = Map::new();
    data.insert("project".into(), json!(project));
    data.insert("peer".into(), json!(peer));
    data.insert("enabled".into(), json!(true));
    data.insert("source".into(), source.clone());
    if !sending {
        fields.extend(["public", "source", "freshness"]);
        let public = get(a, "public")?;
        let freshness = py::get_opt(a, "freshness")?
            .cloned()
            .unwrap_or(json!(86400));
        let fresh_ok = is_int(&freshness)
            && freshness
                .as_i64()
                .is_some_and(|f| (60..=2_592_000).contains(&f));
        require(
            among(&source, &["github-actions", "factory", "evidence"])
                && public.as_str().is_some_and(public_text)
                && fresh_ok,
            "invalid_metric_producer",
            "",
        )?;
        data.insert("public".into(), public);
        data.insert("freshness".into(), freshness);
    }
    if py::eq(&source, &json!("factory")) {
        fields.push("metrics");
        let names = get(a, "metrics")?;
        let catalog = metrics::catalog();
        let ok = match &names {
            Value::Array(list) => {
                !list.is_empty()
                    && list.len() <= 128
                    && list.iter().all(|n| {
                        n.as_str().is_some_and(|n| {
                            catalog.contains_key(n) && !metric_events::installation(n)
                        })
                    })
            }
            _ => false,
        };
        require(ok, "invalid_measure", "")?;
        let mut sorted: Vec<String> = names
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|n| n.as_str().map(String::from))
            .collect();
        sorted.sort();
        sorted.dedup();
        data.insert("metrics".into(), json!(sorted));
    } else if py::eq(&source, &json!("github-actions")) {
        fields.push("repository_id");
        let rid = get(a, "repository_id")?;
        let positive = match &rid {
            Value::Number(n) => n.as_i64().map_or(n.is_u64(), |i| i > 0),
            _ => false,
        };
        require(positive, "metric_repository", "")?;
        data.insert("repository_id".into(), rid);
    }
    require(subset_keys(a, &fields), "invalid_metric_grant", "")?;
    // A producer identifier never changes its key or granted measures in place.
    let same = data
        .iter()
        .filter(|(k, _)| !matches!(k.as_str(), "enabled" | "freshness"))
        .all(|(k, v)| py::eq(old.get(k).unwrap_or(&Value::Null), v));
    require(
        !py::truthy(&old) || same,
        "new_metric_identity_required",
        "",
    )?;
    if !sending && py::truthy(&old) && !py::truthy(&at(&old, "enabled")?) {
        data.insert("complete".into(), json!(false));
    }
    put(
        c,
        kind,
        &key,
        &py::merge(&old, Value::Object(data)),
        &expected,
    )
}

/// `outgoing(c, project, a)`: `metrics.export`, the next signed page for a recipient.
pub fn outgoing(c: &Store, project: &str, a: &Value) -> Result<Value, Error> {
    let dest = safe_value(&get(a, "recipient")?)?;
    require(
        subset_keys(a, &["project", "recipient", "ack"]),
        "metric_scope",
        "",
    )?;
    let policy = c.need("metric_share", &dig(&json!([project, dest]))?)?;
    require(py::truthy(&at(&policy, "enabled")?), "metric_disabled", "")?;
    let key = at(&policy, "id")?;
    let key = key
        .as_str()
        .ok_or_else(|| Error::new(FALLBACK, "non-text record id"))?
        .to_string();
    let prev = c.get("metric_out", &key)?.unwrap_or_else(|| json!({}));
    let ack = get(a, "ack")?;
    if py::truthy(&prev) && !py::truthy(&ack) {
        let blob = at(&prev, "blob")?;
        let Value::String(blob) = blob else {
            return Err(Error::raised("TypeError"));
        };
        let bytes = c.read_artifact(&blob)?;
        return py::json::loads(&bytes).map_err(|e| match e {
            py::json::Loads::Invalid(name) => Error::raised(name),
            py::json::Loads::Unrepresentable => {
                Error::new(FALLBACK, "stored page outside Rust's exact range")
            }
        });
    }
    require(
        py::eq(&ack, &get(&prev, "receipt")?),
        "invalid_metric_ack",
        "",
    )?;
    let names = at(&policy, "metrics")?;
    let start = py::get_opt(&prev, "after")?
        .cloned()
        .unwrap_or(json!([0, ""]));
    let (mut after, mut reference) = match &start {
        Value::Array(pair) if pair.len() == 2 => (pair[0].clone(), pair[1].clone()),
        _ => return Err(Error::new(FALLBACK, "stored cursor of another shape")),
    };
    let opened = store::opened(c, &json!(metrics::definition()))?;
    let state = opened.progress.clone();
    require(
        py::truthy(&at(&state, "complete")?),
        "metrics_catching_up",
        "",
    )?;
    let rows = {
        let mut stmt = opened
            .db
            .prepare(
                "SELECT * FROM facts WHERE project=? AND origin='' AND
                (seq,ref)>(?,?) AND metric IN (SELECT value FROM json_each(?)) ORDER BY seq,ref LIMIT ?",
            )
            .map_err(py::sql_error)?;
        let args = [
            Sql::Text(project.into()),
            py::sql_param(&after)?,
            py::sql_param(&reference)?,
            Sql::Text(canon(&names)?),
            Sql::Integer(store::PAGE + 1),
        ];
        let mut cursor = stmt
            .query(params_from_iter(args.iter()))
            .map_err(py::sql_error)?;
        let mut out = Vec::new();
        while let Some(r) = cursor.next().map_err(py::sql_error)? {
            out.push(store::row_dict(r)?);
        }
        out
    };
    drop(opened);
    let mut events = Vec::new();
    for row in rows.iter().take(store::PAGE as usize) {
        let f = decode(row)?;
        let source = at(&f, "source")?;
        let metric = at(&f, "metric")?;
        let metric_text = metric
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "non-text metric"))?;
        // No free-form labels or cross-project identifiers leave this controller.
        let tags =
            metrics::shared_tags(project, &c.instance, &source, &at(&f, "tags")?, metric_text)?;
        let stable = source
            .as_str()
            .is_some_and(|s| metrics::PROVIDER.contains(&s))
            || outcome_evidence::METRICS
                .iter()
                .any(|(n, _, _)| *n == metric_text);
        let id = if stable {
            store::provider_id(&at(&f, "id")?)?
        } else {
            json!(dig(&at(&f, "id")?)?)
        };
        events.push(json!({
            "project": project, "source": source, "metric": metric, "id": id,
            "revision": at(&f, "revision")?, "at": at(&f, "at")?, "amount": at(&f, "amount")?,
            "tags": tags,
        }));
        after = at(&f, "seq")?;
        reference = at(&f, "ref")?;
    }
    // A full page says nothing about the upstream observer's coverage.
    let mut coverage = !py::truthy(&at(&state, "truncated")?);
    if coverage {
        for n in names.as_array().into_iter().flatten() {
            let n = n
                .as_str()
                .ok_or_else(|| Error::new(FALLBACK, "non-text measure"))?;
            if !metrics::feed_gaps(c, project, n)?.is_empty() {
                coverage = false;
                break;
            }
        }
    }
    let producer = at(&identity(c)?, "producer")?;
    let sequence = py::add(
        py::get_opt(&prev, "sequence")?.unwrap_or(&json!(0)),
        &json!(1),
    )?;
    let body = json!({
        "schema": 1, "source": "factory", "definition": metrics::definition(), "project": project,
        "producer": producer, "recipient": dest, "sequence": sequence, "at": now(),
        "events": events, "complete": coverage && rows.len() <= store::PAGE as usize,
        "prior": ack, "metrics": names,
    });
    let env = sign_key(&key_path(c)?, &body)?;
    let receipt = dig(&env)?;
    let blob = c.blob(canon(&env)?.as_bytes())?;
    put(
        c,
        "metric_out",
        &key,
        &json!({"sequence": body["sequence"], "receipt": receipt, "after": [after, reference],
                "blob": blob}),
        &Value::Null,
    )?;
    Ok(env)
}

/// `incoming(c, project, a)`: `metrics.import`, one signed page from a trusted producer.
pub fn incoming(c: &mut Store, project: &str, a: &Value) -> Result<Value, Error> {
    let env = get(a, "envelope")?;
    let shaped = same_keys(a, &["project", "envelope"])
        && env.is_object()
        && same_keys(&env, &["payload", "signature"])
        && env["payload"].is_object();
    require(shaped, "invalid_metric_page", "")?;
    let b = env["payload"].clone();
    let peer = safe_value(&get(&b, "producer")?)?;
    let pin = c.need("metric_peer", &dig(&json!([project, peer]))?)?;
    let scoped = py::truthy(&at(&pin, "enabled")?)
        && py::eq(&get(&b, "project")?, &json!(project))
        && py::eq(&get(&b, "source")?, &at(&pin, "source")?);
    require(scoped, "metric_scope", "")?;
    let source = at(&pin, "source")?;
    verify(&at(&pin, "public")?, &env)?;
    let mut fields = vec![
        "schema", "source", "project", "at", "events", "sequence", "producer", "complete",
    ];
    let actions = py::eq(&source, &json!("github-actions"));
    let evidence = py::eq(&source, &json!("evidence"));
    if actions {
        fields.push("repository_id");
    } else {
        fields.extend(["recipient", "prior"]);
    }
    if !actions && !evidence {
        fields.extend(["definition", "metrics"]);
    }
    let shaped = same_keys(&b, &fields) && {
        let stamp = &b["at"];
        let fresh = match stamp {
            Value::Number(n) if n.is_i64() => n.as_i64().is_some_and(|t| 0 < t && t <= now() + 30),
            _ => false,
        };
        fresh
            && is_int(&b["schema"])
            && py::eq(&b["schema"], &json!(1))
            && is_int(&b["sequence"])
            && b["events"].is_array()
            && b["complete"].is_boolean()
    };
    require(shaped, "invalid_metric_page", "")?;
    let receipt = dig(&env)?;
    if py::eq(&get(&pin, "receipt")?, &json!(receipt)) {
        return Ok(json!({
            "accepted": 0, "duplicates": b["events"].as_array().map_or(0, Vec::len),
            "sequence": b["sequence"], "ack": receipt,
        }));
    }
    let next = py::add(
        py::get_opt(&pin, "sequence")?.unwrap_or(&json!(0)),
        &json!(1),
    )?;
    let ordered = py::eq(&b["sequence"], &next) && {
        let observed = py::get_opt(&pin, "observed")?.cloned().unwrap_or(json!(0));
        py::le(&observed, &b["at"])?
    };
    require(ordered, "metric_sequence", "")?;
    let result = if evidence {
        require(
            py::eq(&b["recipient"], &json!(c.instance))
                && py::eq(&b["prior"], &get(&pin, "receipt")?),
            "metric_scope",
            "",
        )?;
        let result = outcome_evidence::ingest(c, &b, &json!(receipt))?;
        c.blob(canon(&env)?.as_bytes())?;
        result
    } else {
        if actions {
            let rid = at(&pin, "repository_id")?;
            let shown = json!(py::str(&rid));
            let ok = py::eq(&b["repository_id"], &rid)
                && b["events"].as_array().into_iter().flatten().all(|f| {
                    f.is_object()
                        && f.get("tags").is_some_and(Value::is_object)
                        && py::eq(f["tags"].get("repository").unwrap_or(&Value::Null), &shown)
                });
            require(ok, "metric_repository", "")?;
        } else {
            let mut ok = py::eq(&b["definition"], &json!(metrics::definition()))
                && py::eq(&b["recipient"], &json!(c.instance))
                && py::eq(&b["prior"], &get(&pin, "receipt")?)
                && py::eq(&b["metrics"], &at(&pin, "metrics")?);
            if ok {
                let granted = at(&pin, "metrics")?;
                for f in b["events"].as_array().into_iter().flatten() {
                    if !f.is_object() {
                        ok = false;
                        break;
                    }
                    if !py::within(&granted, f.get("metric").unwrap_or(&Value::Null))? {
                        ok = false;
                        break;
                    }
                }
            }
            require(ok, "metric_scope", "")?;
        }
        let feed = if actions {
            format!("ci-{}", dig(&json!(peer))?)
        } else {
            peer.clone()
        };
        let page = json!({
            "project": project, "source": b["source"], "events": b["events"],
            "complete": b["complete"], "feed": feed,
        });
        let origin = if actions { "" } else { peer.as_str() };
        metrics::record(c, &page, origin, Some(&b["at"]))?
    };
    let id = at(&pin, "id")?;
    let id = id
        .as_str()
        .ok_or_else(|| Error::new(FALLBACK, "non-text record id"))?
        .to_string();
    let updated = py::merge(
        &pin,
        json!({
            "sequence": b["sequence"], "observed": b["at"], "receipt": receipt,
            "complete": at(&result, "complete")?, "expired": at(&result, "expired")?,
        }),
    );
    put(c, "metric_peer", &id, &updated, &at(&pin, "rev")?)?;
    Ok(py::merge(
        &result,
        json!({"sequence": b["sequence"], "ack": receipt}),
    ))
}

/// `handle(c, op, a)`, reached from `metrics.handle` for the exchange operations.
pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    if op == "metrics.identity" {
        return identity(c);
    }
    let p = metrics::project_scope(c, a)?;
    require(!p.is_empty(), "metric_scope", "")?;
    if matches!(op, "metrics.trust" | "metrics.share") {
        return grant(c, op, &p, a);
    }
    if op == "metrics.export" {
        return outgoing(c, &p, a);
    }
    incoming(c, &p, a)
}
