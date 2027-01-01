//! `engine/readiness_operations.py`: read-only operational evidence. No remote calls, probes,
//! secret reads or admission grants. Helper-only: `readiness`, `capabilities`, `delivery`,
//! `delivery_readiness`, `delivery_rollout` and `feedback_readiness` call it.

use crate::py;
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store, now};
use serde_json::{Map, Value, json};
use std::cmp::Ordering;
use std::os::unix::fs::MetadataExt;

/// `result(state, reason, owner, step, **evidence)`.
pub fn result(
    state: &str,
    reason: &Value,
    owner: &str,
    step: &str,
    evidence: Map<String, Value>,
) -> Value {
    json!({"state": state, "reason": reason, "owner": owner, "next": step, "evidence": evidence})
}

fn res(state: &str, reason: &str, owner: &str, step: &str, evidence: &Map<String, Value>) -> Value {
    result(state, &json!(reason), owner, step, evidence.clone())
}

fn bare(state: &str, reason: &str, owner: &str, step: &str) -> Value {
    res(state, reason, owner, step, &Map::new())
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// Python's `except (Error, OSError)`: a handled engine error or an OSError subclass, never a
/// request to fall back to Python.
fn handled(e: &Error, oserror: bool) -> bool {
    if e.code == FALLBACK {
        return false;
    }
    match &e.exception {
        None => true,
        Some(name) => oserror && is_oserror(name),
    }
}

fn is_oserror(name: &str) -> bool {
    matches!(
        name,
        "OSError"
            | "FileExistsError"
            | "FileNotFoundError"
            | "PermissionError"
            | "IsADirectoryError"
            | "NotADirectoryError"
            | "BlockingIOError"
            | "InterruptedError"
            | "ChildProcessError"
            | "BrokenPipeError"
            | "ConnectionAbortedError"
            | "ConnectionRefusedError"
            | "ConnectionResetError"
            | "ProcessLookupError"
            | "TimeoutError"
    )
}

pub fn order(c: &Store, kind: &str, key: &Value) -> Result<i64, Error> {
    // Context.put replaces records. Use its insertion order even for two
    // revisions in the same second, as Context.all and scheduler health do.
    let key = py::sql_param(key)?;
    match c.db().query_row(
        "select rowid from records where kind=? and id=?",
        rusqlite::params![kind, key],
        |r| r.get::<_, i64>(0),
    ) {
        Ok(id) => Ok(id),
        Err(rusqlite::Error::QueryReturnedNoRows) => Ok(0),
        Err(e) => Err(py::sql_error(e)),
    }
}

/// `a - b` for numbers.
fn sub(a: &Value, b: &Value) -> Result<Value, Error> {
    let int = |v: &Value| match v {
        Value::Bool(x) => Some(i64::from(*x)),
        Value::Number(n) => n.as_i64(),
        _ => None,
    };
    let float = |v: &Value| match v {
        Value::Bool(x) => Some(f64::from(u8::from(*x))),
        Value::Number(n) => n.as_f64(),
        _ => None,
    };
    if let (Some(x), Some(y)) = (int(a), int(b)) {
        return x
            .checked_sub(y)
            .map(|d| json!(d))
            .ok_or_else(|| Error::new(FALLBACK, "integer beyond 64 bits"));
    }
    match (float(a), float(b)) {
        (Some(x), Some(y)) => serde_json::Number::from_f64(x - y)
            .map(Value::Number)
            .ok_or_else(|| Error::new(FALLBACK, "non-finite float")),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `low <= x <= high`.
fn between(low: &Value, x: &Value, high: &Value) -> Result<bool, Error> {
    Ok(py::le(low, x)? && py::le(x, high)?)
}

pub fn fresh(stamp: &Value, age: &Value) -> Result<bool, Error> {
    // An integer beyond 64 bits is an int too, but `now() - stamp` is then negative: not fresh.
    let Some(stamp) = stamp.as_i64().filter(|_| stamp.is_i64()) else {
        return Ok(false);
    };
    let delta = sub(&json!(now()), &json!(stamp))?;
    between(&json!(0), &delta, age)
}

/// `p / "keys" / name`, as `pathlib` joins a string (TypeError for anything else).
fn key_path(c: &Store, name: &Value) -> Result<std::path::PathBuf, Error> {
    match name {
        Value::String(s) => Ok(c.home.join("keys").join(py::path_arg(s)?)),
        _ => Err(Error::raised("TypeError")),
    }
}

pub fn grant(
    c: &Store,
    p: &Value,
    reference: &Value,
    purpose: &str,
    evidence: &Map<String, Value>,
    origin: Option<&Value>,
) -> Result<Option<Value>, Error> {
    let g = match reference {
        Value::String(s) => c.get("grant", s)?,
        _ => None,
    };
    let mut info = evidence.clone();
    info.insert(
        "purpose".into(),
        json!(purpose.split(':').next().unwrap_or_default()),
    );
    let g = match g {
        Some(g) if py::truthy(&g) && py::eq(py::at(&g, "project")?, py::at(p, "id")?) => g,
        _ => {
            return Ok(Some(res(
                "blocked",
                "credential_missing",
                "human",
                "Authorize a project-scoped credential with credential.grant.",
                &info,
            )));
        }
    };
    if !py::truthy(py::at(&g, "enabled")?) {
        return Ok(Some(res(
            "blocked",
            "credential_disabled",
            "human",
            "Review revocation before enrolling a replacement.",
            &info,
        )));
    }
    if py::le(py::at(&g, "expires")?, &json!(now()))? {
        return Ok(Some(res(
            "blocked",
            "credential_expired",
            "human",
            "Rotate the expired credential with credential.grant.",
            &info,
        )));
    }
    let scoped = !py::eq(py::at(&g, "action")?, &json!(purpose))
        || !py::within(py::at(&g, "actors")?, &json!("owner"))?
        || !py::get_default(&g, "ticket", &Value::Null)?.is_null()
        || origin.is_some_and(|o| !o.is_null())
            && !py::eq(
                origin.unwrap_or(&Value::Null),
                py::get_default(&g, "url", &Value::Null)?,
            );
    if scoped {
        return Ok(Some(res(
            "blocked",
            "credential_scope",
            "human",
            "Review the grant's actor, action, ticket and endpoint scope.",
            &info,
        )));
    }
    let path = key_path(c, py::at(&g, "file")?)?;
    if let Ok(meta) = std::fs::symlink_metadata(&path) {
        let uid = current_uid();
        if meta.file_type().is_file()
            && meta.uid() == uid
            && meta.nlink() == 1
            && meta.mode() & 0o077 == 0
            && meta.len() > 0
            && meta.len() <= 65536
        {
            return Ok(None);
        }
    }
    Ok(Some(res(
        "blocked",
        "credential_unavailable",
        "human",
        "Re-enroll the missing or unsafe private file with credential.grant.",
        &info,
    )))
}

fn current_uid() -> u32 {
    #[allow(unsafe_code)]
    // SAFETY: getuid has no preconditions and cannot fail.
    unsafe {
        libc::getuid()
    }
}

pub fn broker_read(c: &Store, p: &Value, reference: &Value) -> Result<Value, Error> {
    if let Some(problem) = grant(c, p, reference, "read", &Map::new(), None)? {
        return Ok(problem);
    }
    let g = c.need("grant", reference.as_str().unwrap_or_default())?;
    if !py::truthy(py::get_default(&g, "url", &Value::Null)?) {
        return Ok(bare(
            "blocked",
            "credential_scope",
            "human",
            "Approve a fixed endpoint for the project read grant.",
        ));
    }
    let key = hash(&json!([py::at(p, "id")?, reference]))?;
    let read = c.get("broker_read", &key)?;
    let retry = "Run credential.use for the authorized project read and inspect the result.";
    let read = match read {
        Some(r) if py::truthy(&r) && py::eq(py::at(&r, "project")?, py::at(p, "id")?) => r,
        _ => return Ok(bare("unknown", "broker_read_unverified", "agent", retry)),
    };
    if !py::eq(py::at(&read, "grant_revision")?, py::at(&g, "rev")?)
        || !py::eq(py::at(&read, "project_revision")?, py::at(p, "rev")?)
    {
        return Ok(bare("partial", "broker_read_changed", "agent", retry));
    }
    read_verdict(&read, now())
}

/// `_read_verdict(read, at)`.
pub fn read_verdict(read: &Value, at: i64) -> Result<Value, Error> {
    let status = py::at(read, "status")?.clone();
    let mut info = Map::new();
    info.insert("observed".into(), py::at(read, "updated")?.clone());
    info.insert("max_age".into(), json!(300));
    info.insert("status".into(), status.clone());
    let age = sub(&json!(at), py::at(read, "updated")?)?;
    if !between(&json!(0), &age, &info["max_age"])? {
        return Ok(res(
            "partial",
            "broker_read_stale",
            "agent",
            "Refresh the authorized read with credential.use.",
            &info,
        ));
    }
    if py::eq(&status, &json!(401)) || py::eq(&status, &json!(403)) {
        return Ok(res(
            "blocked",
            "broker_read_denied",
            "human",
            "Review endpoint authorization before retrying the read.",
            &info,
        ));
    }
    let outcome = || py::at(read, "outcome");
    let redirect = py::eq(outcome()?, &json!("redirect"))
        || (py::truthy(&status) && py::le(&json!(300), &status)? && py::lt(&status, &json!(400))?);
    if redirect {
        return Ok(res(
            "blocked",
            "broker_read_redirect",
            "human",
            "Review the approved endpoint. Redirects are prohibited.",
            &info,
        ));
    }
    if py::eq(outcome()?, &json!("vault")) {
        return Ok(res(
            "blocked",
            "broker_vault_unavailable",
            "agent",
            "Inspect local vault access and retry the authorized read after recovery.",
            &info,
        ));
    }
    let failed = !py::eq(outcome()?, &json!("success"))
        || !py::truthy(&status)
        || !(py::le(&json!(200), &status)? && py::lt(&status, &json!(300))?);
    if failed {
        return Ok(res(
            "blocked",
            "broker_read_failed",
            "agent",
            "Inspect service health and retry the authorized read after backoff.",
            &info,
        ));
    }
    Ok(res(
        "ready",
        "broker_read_observed",
        "none",
        "Monitor the next authorized read.",
        &info,
    ))
}

fn is(v: &Value, options: &[&str]) -> bool {
    options.iter().any(|o| py::eq(v, &json!(o)))
}

/// `prefix + key` for a string key.
fn concat(prefix: &str, key: &Value) -> Result<String, Error> {
    match key {
        Value::String(s) => Ok(format!("{prefix}{s}")),
        _ => Err(Error::raised("TypeError")),
    }
}

pub fn route_action(c: &Store, p: &Value, r: &Value, action: &Value) -> Result<Value, Error> {
    let key = py::at(r, "id")?.clone();
    let mut info = Map::new();
    info.insert("route".into(), key.clone());
    info.insert("route_revision".into(), py::at(r, "rev")?.clone());
    info.insert("action".into(), action.clone());
    let get = |k: &str| py::get_default(r, k, &Value::Null);
    if py::eq(action, &json!("notify")) && py::eq(get("preference")?, &json!("off")) {
        return Ok(res(
            "blocked",
            "notifications_off",
            "human",
            "Confirm notification consent before changing the route preference.",
            &info,
        ));
    }
    if is(action, &["deployment", "actions"])
        && (!py::truthy(get("nonproduction")?)
            || py::eq(action, &json!("actions")) && !py::eq(get("cost")?, &json!("zero")))
    {
        return Ok(res(
            "blocked",
            "integration_authority",
            "human",
            "Confirm the nonproduction target and any required zero-cost boundary.",
            &info,
        ));
    }
    let mut required: Vec<(&str, &str)> = Vec::new();
    if is(action, &["intake", "chat", "relay", "contain", "evidence"]) {
        required.push(("signing", "intake:"));
    }
    if !is(action, &["intake", "chat", "contain", "evidence"]) {
        if !py::truthy(get("origin")?) {
            return Ok(res(
                "blocked",
                "integration_origin_missing",
                "human",
                "Confirm the endpoint and configure its origin.",
                &info,
            ));
        }
        if py::truthy(get("github_app")?) {
            let app = py::context_get(c, "github_app", &key)?;
            let status = py::context_get(c, "github_status", &key)?.unwrap_or_else(py::dict);
            let unavailable = match &app {
                Some(app) if py::truthy(app) => {
                    !py::truthy(py::at(app, "enabled")?)
                        || !py::truthy(py::get_default(&status, "available", &Value::Null)?)
                        || !py::eq(
                            py::get_default(&status, "binding_revision", &Value::Null)?,
                            py::at(app, "rev")?,
                        )
                }
                _ => true,
            };
            if unavailable {
                return Ok(res(
                    "blocked",
                    "github_unavailable",
                    "agent",
                    "Inspect github.status and verify the gateway policy.",
                    &info,
                ));
            }
            if !fresh(py::at(&status, "updated")?, &json!(3600))? {
                return Ok(res(
                    "partial",
                    "github_probe_stale",
                    "agent",
                    "Check the current installation with github.status.",
                    &info,
                ));
            }
        } else if !py::eq(get("auth")?, &json!("public")) {
            required.push(("credential", "integration:"));
        }
    }
    let mut baseline = order(c, "project", py::at(p, "id")?)?.max(order(c, "route", &key)?);
    for (name, prefix) in required {
        let purpose = concat(prefix, &key)?;
        if let Some(problem) = grant(c, p, get(name)?, &purpose, &info, None)? {
            return Ok(problem);
        }
        baseline = baseline.max(order(c, "grant", py::at(r, name)?)?);
    }
    let poll = is(action, &["sync", "relay"]);
    let retry = if poll {
        "Run integrations.sync on the authorized route and inspect the result."
    } else {
        "Inspect a new authorized delivery receipt for this action."
    };
    let kind;
    let receipt: Option<Value>;
    if poll {
        kind = "sync";
        let found = py::context_get(c, kind, &key)?;
        receipt = match found {
            Some(rc)
                if py::truthy(&rc)
                    && py::truthy(py::get_default(&rc, "complete", &Value::Null)?)
                    && (py::within(&rc, &json!("count"))? != py::eq(action, &json!("sync"))) =>
            {
                None // A relay poll is not a tracker snapshot.
            }
            other => other,
        };
    } else {
        kind = if py::eq(action, &json!("intake")) {
            "signal"
        } else {
            "effect"
        };
        let mut rows = Vec::new();
        for x in c.all(kind)? {
            if py::eq(py::get_default(&x, "route", &Value::Null)?, &key)
                && py::eq(py::at(&x, "project")?, py::at(p, "id")?)
                && (kind == "signal" || py::eq(py::at(&x, "action")?, action))
            {
                rows.push(x);
            }
        }
        receipt = rows.last().cloned();
        if kind == "effect" {
            for x in &rows {
                if py::eq(py::at(x, "state")?, &json!("uncertain")) {
                    return Ok(res(
                        "blocked",
                        "integration_uncertain",
                        "agent",
                        "Reconcile unresolved effects before retrying any write.",
                        &info,
                    ));
                }
            }
        }
    }
    let Some(receipt) = receipt.filter(py::truthy) else {
        return Ok(res(
            "unknown",
            "integration_unverified",
            "agent",
            retry,
            &info,
        ));
    };
    info.insert("observed".into(), py::at(&receipt, "updated")?.clone());
    info.insert("max_age".into(), json!(300));
    if kind == "signal" {
        info.insert(
            "event_time".into(),
            py::get_default(&receipt, "at", &Value::Null)?.clone(),
        );
    }
    let changed = order(c, kind, py::at(&receipt, "id")?)? <= baseline
        || (kind == "effect" && !py::eq(py::at(&receipt, "revision")?, py::at(r, "rev")?))
        || (kind == "signal"
            && py::ordering(py::at(&receipt, "rev")?, &json!(1))? == Ordering::Greater);
    if changed {
        return Ok(res("partial", "integration_changed", "agent", retry, &info));
    }
    let failed = (poll && !py::truthy(py::get_default(&receipt, "complete", &Value::Null)?))
        || (kind == "effect" && !py::eq(py::at(&receipt, "state")?, &json!("delivered")))
        || (kind == "signal" && py::eq(py::at(&receipt, "state")?, &json!("poison")));
    if failed {
        let reason = py::get_default(&receipt, "reason", &Value::Null)?;
        if is(reason, &["http_401", "http_403", "CREDENTIAL_SCOPE"]) {
            return Ok(res(
                "blocked",
                "integration_denied",
                "human",
                "Review provider authorization before another attempt.",
                &info,
            ));
        }
        return Ok(res(
            "blocked",
            "integration_failed",
            "agent",
            "Inspect the failed operation and retry only after reconciliation and backoff.",
            &info,
        ));
    }
    let stale = !fresh(py::at(&receipt, "updated")?, &json!(300))?
        || (kind == "signal"
            && !fresh(py::get_default(&receipt, "at", &Value::Null)?, &json!(300))?);
    if stale {
        return Ok(res("partial", "integration_stale", "agent", retry, &info));
    }
    if py::truthy(py::get_default(&receipt, "quarantined", &Value::Null)?) {
        return Ok(res(
            "partial",
            "integration_quarantined",
            "agent",
            "Inspect quarantined relay deliveries and repair the mapping.",
            &info,
        ));
    }
    Ok(res(
        "ready",
        "integration_observed",
        "none",
        "Monitor the next authorized delivery.",
        &info,
    ))
}

pub fn integration(c: &Store, p: &Value, key: &Value, action: &Value) -> Result<Vec<Value>, Error> {
    let route = match py::context_get(c, "route", key)? {
        Some(r) if py::truthy(&r) && py::eq(py::at(&r, "project")?, py::at(p, "id")?) => r,
        _ => {
            return Ok(vec![bare(
                "blocked",
                "integration_missing",
                "human",
                "Select and authorize a route belonging to this project.",
            )]);
        }
    };
    let mut route_only = Map::new();
    route_only.insert("route".into(), key.clone());
    if !py::truthy(py::at(&route, "enabled")?) {
        return Ok(vec![res(
            "blocked",
            "integration_disabled",
            "human",
            "Confirm consent before enabling the route with integrations.configure.",
            &route_only,
        )]);
    }
    let actions = py::at(&route, "actions")?;
    if !py::truthy(actions) || (py::truthy(action) && !py::within(actions, action)?) {
        return Ok(vec![res(
            "blocked",
            "integration_action_missing",
            "human",
            "Review the required action and authorize only its intended scope.",
            &route_only,
        )]);
    }
    let chosen = if py::truthy(action) {
        vec![action.clone()]
    } else {
        let mut unique: Vec<Value> = Vec::new();
        for a in py::iterate(actions)? {
            py::hashable(&a)?;
            if !unique.iter().any(|u| py::eq(u, &a)) {
                unique.push(a);
            }
        }
        for i in 1..unique.len() {
            py::ordering(&unique[i - 1], &unique[i])?;
        }
        py::sort_by_key(&mut unique, Value::clone);
        unique
    };
    let mut out = Vec::new();
    for item in chosen {
        let checked = route_action(c, p, &route, &item)?;
        out.push(py::merge(&checked, json!({"action": item})));
    }
    Ok(out)
}

pub fn worker(c: &Store, p: &Value, key: &Value) -> Result<Value, Error> {
    let local = json!("local");
    let none = json!([]);
    if !py::eq(key, &local)
        && !py::within(
            py::get_default(py::at(p, "policy")?, "workers", &none)?,
            key,
        )?
    {
        return Ok(bare(
            "blocked",
            "worker_scope",
            "human",
            "Decide whether the worker belongs in this project's worker policy.",
        ));
    }
    let w = match py::context_get(c, "worker", key)? {
        Some(w) if py::truthy(&w) && py::truthy(py::at(&w, "enabled")?) => w,
        _ => {
            return Ok(bare(
                "blocked",
                "worker_unavailable",
                "human",
                "Review enrollment and authorize an enabled worker.",
            ));
        }
    };
    let mut info = Map::new();
    info.insert("generation".into(), py::at(&w, "generation")?.clone());
    info.insert("observed".into(), py::at(&w, "updated")?.clone());
    if !py::eq(key, &local) {
        let mut bound = false;
        for b in c.all("binding")? {
            if py::eq(py::at(&b, "worker")?, key)
                && py::eq(py::at(&b, "generation")?, py::at(&w, "generation")?)
                && py::ordering(py::at(&b, "expires")?, &json!(now()))? == Ordering::Greater
            {
                bound = true;
                break;
            }
        }
        if !bound {
            return Ok(res(
                "blocked",
                "worker_binding_missing",
                "human",
                "Enroll the worker with a fresh invitation.",
                &info,
            ));
        }
    }
    let empty = json!({});
    let proof = py::get_default(&w, "qualification", &empty)?;
    if !py::truthy(py::at(&w, "qualified")?)
        || !py::eq(
            py::get_default(proof, "generation", &Value::Null)?,
            py::at(&w, "generation")?,
        )
        || !py::truthy(py::get_default(proof, "readback", &Value::Null)?)
        || !py::truthy(py::get_default(&w, "fingerprint", &Value::Null)?)
    {
        return Ok(res(
            "blocked",
            "worker_unqualified",
            "agent",
            "Check worker prerequisites and run commission for this worker.",
            &info,
        ));
    }
    // The dispatch fingerprint includes system capacity. Changing autonomous
    // mode alone also revises system, so compare slots at qualification.
    let system = c.need("system", "instance")?;
    if order(c, "system", &json!("instance"))? > order(c, "worker", key)? {
        let param = py::sql_param(key)?;
        let row: Option<String> = match c.db().query_row(
            "select data from events where kind='system' and id='instance'
            and seq < (select max(seq) from events where kind='worker' and id=?)
            order by seq desc limit 1",
            rusqlite::params![param],
            |r| r.get(0),
        ) {
            Ok(s) => Some(s),
            Err(rusqlite::Error::QueryReturnedNoRows) => None,
            Err(e) => return Err(py::sql_error(e)),
        };
        let changed = match row {
            None => true,
            Some(text) => {
                let event = mw_store::stored(&text)?;
                !py::eq(
                    py::get_default(py::at(&event, "body")?, "slots", &Value::Null)?,
                    py::at(&system, "slots")?,
                )
            }
        };
        if changed {
            return Ok(res(
                "blocked",
                "worker_capacity_changed",
                "agent",
                "Run commission against the current capacity.",
                &info,
            ));
        }
    }
    info.insert("max_age".into(), json!(86400));
    if !fresh(py::at(&w, "updated")?, &json!(86400))? {
        return Ok(res(
            "partial",
            "worker_stale",
            "agent",
            "Refresh qualification with commission fresh=true.",
            &info,
        ));
    }
    if !py::eq(key, &local) {
        return Ok(res(
            "partial",
            "worker_liveness_unknown",
            "agent",
            "Confirm remote availability before dispatch. Qualification is recorded.",
            &info,
        ));
    }
    Ok(res(
        "ready",
        "worker_qualified",
        "none",
        "Use the recorded qualification. Dispatch rechecks the runtime fingerprint.",
        &info,
    ))
}

pub fn automation(c: &Store, p: &Value) -> Result<Vec<Value>, Error> {
    let s = c.need("system", "instance")?;
    if !py::truthy(py::at(&s, "autonomous")?) {
        return Ok(vec![bare(
            "blocked",
            "automation_manual",
            "human",
            "Keep manual operation or explicitly authorize autonomy with configure.",
        )]);
    }
    let hold = c.get("health_hold", "storage")?.unwrap_or_else(py::dict);
    if py::truthy(py::get_default(&hold, "pause_rev", &Value::Null)?) {
        return Ok(vec![bare(
            "blocked",
            "automation_storage_hold",
            "agent",
            "Inspect health and relieve storage pressure before resuming.",
        )]);
    }
    if py::truthy(py::at(&s, "paused")?) {
        return Ok(vec![bare(
            "blocked",
            "automation_paused",
            "human",
            "Review the pause and resume only when authorized.",
        )]);
    }
    let mut checks = vec![worker(c, p, &json!("local"))?];
    let row: Option<String> = match c.db().query_row(
        "select data from records where kind='schedule' and id glob 'scheduler-*'
                         order by rowid desc limit 1",
        [],
        |r| r.get(0),
    ) {
        Ok(s) => Some(s),
        Err(rusqlite::Error::QueryReturnedNoRows) => None,
        Err(e) => return Err(py::sql_error(e)),
    };
    let job = match row {
        Some(text) => mw_store::stored(&text)?,
        None => json!({}),
    };
    let policy = c.get("health_policy", "limits")?.unwrap_or_else(py::dict);
    let limit = py::get_default(&policy, "max_idle", &json!(60))?.clone();
    let mut info = Map::new();
    info.insert(
        "observed".into(),
        py::get_default(&job, "time", &Value::Null)?.clone(),
    );
    info.insert("max_age".into(), limit.clone());
    let stage = || py::at(&job, "stage");
    let settled = |s: &Value| is(s, &["success", "empty"]);
    let check = if !py::truthy(&job)
        || order(c, "schedule", py::at(&job, "id")?)? <= order(c, "system", &json!("instance"))?
    {
        bare(
            "unknown",
            "scheduler_unobserved",
            "agent",
            "Inspect the next supervised tick under the current configuration.",
        )
    } else if py::truthy(py::get_default(&job, "blocked", &Value::Null)?) {
        result(
            "blocked",
            py::at(&job, "blocked")?,
            "agent",
            "Run commission. No autonomous work starts before it passes.",
            info,
        )
    } else if py::eq(stage()?, &json!("failed"))
        || (!settled(stage()?) && py::lt(py::at(&job, "due")?, &json!(now()))?)
    {
        res(
            "blocked",
            "scheduler_failed",
            "agent",
            "Investigate the failed or overdue tick.",
            &info,
        )
    } else if !settled(stage()?) {
        res(
            "partial",
            "scheduler_running",
            "none",
            "Wait for the tick to finish.",
            &info,
        )
    } else if !fresh(py::at(&job, "time")?, &limit)? {
        res(
            "partial",
            "scheduler_stale",
            "agent",
            "Inspect scheduler supervision and health.",
            &info,
        )
    } else {
        res(
            "ready",
            "scheduler_observed",
            "none",
            "Monitor the next scheduled tick.",
            &info,
        )
    };
    checks.push(check);
    Ok(checks)
}

pub fn signed_record(c: &Store, r: &Value) -> Result<bool, Error> {
    // A receipt attests that activation verified the Ed25519 signature. Recheck
    // the small content-addressed blobs, never start a verifier or a container.
    let refs = match (py::at(r, "signer"), py::at(r, "signature")) {
        (Ok(a), Ok(b)) => [a.clone(), b.clone()],
        // KeyError is handled; a TypeError (r is not a dict) is not.
        (Err(e), _) | (_, Err(e)) if e.message == "KeyError" => return Ok(false),
        (Err(e), _) | (_, Err(e)) => return Err(e),
    };
    for reference in refs {
        let Value::String(name) = &reference else {
            return Err(Error::raised("TypeError"));
        };
        let path = c.home.join("artifacts").join(name);
        let linked = !name.contains('\0')
            && std::fs::symlink_metadata(&path).is_ok_and(|m| m.file_type().is_symlink());
        if linked {
            return Ok(false);
        }
        py::path_arg(name)?;
        match std::fs::metadata(&path) {
            Ok(m) if m.len() > 4096 => return Ok(false),
            Ok(_) => {}
            Err(_) => return Ok(false),
        }
        if let Err(e) = c.read_artifact(name) {
            if e.exception.is_none() {
                return Ok(false);
            }
            return Err(e);
        }
    }
    Ok(true)
}

pub fn readback_scope(c: &Store, p: &Value, d: &Value, r: &Value) -> Result<String, Error> {
    // Include the signed manifest, signer, receipt and exact deployment generation.
    hash(&json!([
        c.instance,
        py::at(p, "id")?,
        py::at(p, "rev")?,
        d,
        r
    ]))
}

// Calls into modules that are not in Rust yet.

fn readiness_contract(policy: &Value) -> Result<Value, Error> {
    super::delivery_readiness::contract(policy)
}

fn readiness_control() -> Result<&'static str, Error> {
    Ok(super::delivery_readiness::CONTROL)
}

fn rollout_control() -> Result<&'static str, Error> {
    Ok(super::delivery_rollout::CONTROL)
}

fn rollout_enabled(policy: &Value) -> Result<Value, Error> {
    super::delivery_rollout::enabled(policy).map(Value::Bool)
}

fn assurance_stored(c: &Store, p: &Value) -> Result<Value, Error> {
    Ok(super::assurance::stored(c, p)?.unwrap_or(Value::Null))
}

fn assurance_approval_valid(p: &Value, stored: &Value) -> Result<bool, Error> {
    super::assurance::approval_valid(p, stored)
}

fn code_review_binding(c: &Store, p: &Value) -> Result<Value, Error> {
    super::code_review::binding(c, p)
}

fn code_review_operation() -> Result<&'static str, Error> {
    Ok(super::review_protocol::OPERATION)
}

fn delivery_heads(p: &Value) -> Result<Value, Error> {
    super::delivery::heads(p)
}

fn knowledge_pins(c: &Store, ticket: &Value) -> Result<Value, Error> {
    super::knowledge::pins(c, ticket, None)
}

fn is_file(path: &std::path::Path) -> bool {
    std::fs::metadata(path).is_ok_and(|m| m.is_file())
}

pub fn delivery(c: &Store, p: &Value, include_readback: bool) -> Result<Value, Error> {
    if py::truthy(py::get_default(p, "gaps", &Value::Null)?) {
        return Ok(bare(
            "blocked",
            "delivery_source_gap",
            "agent",
            "Resolve missing source mirrors in the project inventory.",
        ));
    }
    let (empty, none) = (json!({}), json!([]));
    let policy = py::at(p, "policy")?;
    let remote = py::get_default(policy, "remote_checks", &none)?;
    let checks = py::get_default(policy, "checks", &none)?;
    let malformed = (|| -> Result<bool, Error> {
        let (Value::Array(remote), Value::Array(checks)) = (remote, checks) else {
            return Ok(true);
        };
        if checks
            .iter()
            .chain(remote)
            .any(|x| !x.is_object() || !x.get("id").is_some_and(Value::is_string))
        {
            return Ok(true);
        }
        let Value::Array(required) = py::get_default(policy, "required", &none)? else {
            return Ok(true);
        };
        if required.iter().any(|k| !k.is_string()) {
            return Ok(true);
        }
        Ok(!py::get_default(policy, "remote_target", &empty)?.is_object())
    })()?;
    if malformed {
        return Ok(bare(
            "blocked",
            "delivery_configuration",
            "agent",
            "Review malformed check definitions and delivery target.",
        ));
    }
    let (remote, checks) = (
        remote.as_array().cloned().unwrap_or_default(),
        checks.as_array().cloned().unwrap_or_default(),
    );
    let mut executors: Vec<String> = Vec::new();
    for x in checks.iter().chain(&remote) {
        let id = x["id"].as_str().unwrap_or_default().to_string();
        if !executors.contains(&id) {
            executors.push(id);
        }
    }
    if py::truthy(py::get_default(policy, "product", &Value::Null)?)
        && !executors.iter().any(|e| e == "product")
    {
        executors.push("product".into());
    }
    let mut mandatory: Vec<String> = Vec::new();
    for k in py::iterate(py::get_default(policy, "required", &none)?)? {
        let k = k.as_str().unwrap_or_default().to_string();
        if !mandatory.contains(&k) {
            mandatory.push(k);
        }
    }
    if py::truthy(py::at(&readiness_contract(policy)?, "active")?) {
        let control = readiness_control()?;
        mandatory.retain(|k| k != control);
    }
    let rollout = rollout_control()?;
    if mandatory.iter().any(|k| k == rollout) {
        if let Err(e) = rollout_enabled(policy) {
            if handled(&e, false) {
                return Ok(bare(
                    "blocked",
                    "progressive_unavailable",
                    "agent",
                    "Check rollout and observer support.",
                ));
            }
            return Err(e);
        }
        let stored = assurance_stored(c, p)?;
        if !assurance_approval_valid(p, &stored)? {
            return Ok(bare(
                "blocked",
                "rollout_approval_required",
                "human",
                "Review the rollout limits and approve the current assurance policy.",
            ));
        }
        if py::within(policy, &json!("remote_target"))? {
            let observer = py::at(policy, "telemetry")?;
            let credential = py::at(observer, "credential")?;
            let purpose = concat("telemetry:", py::at(observer, "source")?)?;
            if let Some(problem) = grant(c, p, credential, &purpose, &Map::new(), None)? {
                return Ok(problem);
            }
        }
        mandatory.retain(|k| k != rollout);
    }
    if py::within(policy, &json!("code_review"))? {
        if !py::truthy(&code_review_binding(c, p)?) {
            return Ok(bare(
                "blocked",
                "review_unavailable",
                "agent",
                "Bind an independent reviewer before integration.",
            ));
        }
        let operation = code_review_operation()?;
        mandatory.retain(|k| k != operation);
    }
    if (executors.is_empty() && !py::truthy(py::get_default(policy, "static_only", &Value::Null)?))
        || mandatory.iter().any(|k| !executors.contains(k))
    {
        return Ok(bare(
            "blocked",
            "delivery_checks_missing",
            "agent",
            "Identify the missing check executors and propose a project policy update.",
        ));
    }
    let mut baseline = order(c, "project", py::at(p, "id")?)?;
    let mut targets: Vec<(&str, Value)> = remote.iter().map(|spec| ("ci", spec.clone())).collect();
    if py::within(policy, &json!("remote_target"))? {
        targets.push(("deploy", py::at(policy, "remote_target")?.clone()));
    }
    for (purpose, target) in &targets {
        let get = |k: &str| py::get_default(target, k, &Value::Null);
        if *purpose == "ci"
            && (get("no_charge")? != &Value::Bool(true)
                || !py::truthy(get("cases")?)
                || !py::truthy(get("verifier")?))
        {
            return Ok(bare(
                "blocked",
                "delivery_ci_scope",
                "human",
                "Confirm the independent verifier, cases and no-charge authorization.",
            ));
        }
        let origin = match get("origin")? {
            Value::String(s) => s.trim_end_matches('/').to_string(),
            _ => String::new(),
        };
        if origin.is_empty() {
            return Ok(bare(
                "blocked",
                "delivery_origin_missing",
                "human",
                "Approve a service endpoint.",
            ));
        }
        if let Some(problem) = grant(
            c,
            p,
            get("credential")?,
            purpose,
            &Map::new(),
            Some(&json!(origin)),
        )? {
            return Ok(problem);
        }
        if *purpose == "ci" {
            let outage = py::context_get(c, "delivery_outage", py::at(target, "credential")?)?
                .unwrap_or_else(py::dict);
            let zero = json!(0);
            let retry = py::get_default(&outage, "retry", &zero)?;
            if py::ordering(retry, &json!(now()))? == Ordering::Greater {
                return Ok(bare(
                    "blocked",
                    "delivery_outage",
                    "agent",
                    "Review the CI failure and wait for retry eligibility.",
                ));
            }
        }
        baseline = baseline.max(order(c, "grant", py::at(target, "credential")?)?);
    }
    let external = !targets.is_empty();
    let d = py::context_get(c, "deployment", py::at(p, "id")?)?.unwrap_or_else(py::dict);
    if py::truthy(py::get_default(&d, "pending", &Value::Null)?) {
        return Ok(bare(
            "partial",
            "delivery_pending",
            "agent",
            "Reconcile the pending deployment before promotion.",
        ));
    }
    if !py::truthy(py::get_default(&d, "active", &Value::Null)?) {
        let mut info = Map::new();
        info.insert("external".into(), json!(external));
        return Ok(res(
            "partial",
            "delivery_unproven",
            "agent",
            "Verify a candidate and inspect the first authorized signed release.",
            &info,
        ));
    }
    let r = py::context_get(c, "release", py::at(&d, "active")?)?.unwrap_or_else(py::dict);
    let m = py::get_default(&r, "manifest", &empty)?.clone();
    let proof = py::context_get(c, "verification", py::get_default(&m, "run", &Value::Null)?)?
        .unwrap_or_else(py::dict);
    let missing = (|| -> Result<bool, Error> {
        let rget = |k: &str| py::get_default(&r, k, &Value::Null);
        let pget = |k: &str| py::get_default(&proof, k, &Value::Null);
        if !py::eq(rget("project")?, py::at(p, "id")?)
            || !py::eq(rget("state")?, &json!("active"))
            || !py::eq(&json!(hash(&m)?), py::at(&d, "active")?)
        {
            return Ok(true);
        }
        let trust = py::context_get(c, "release_trust", rget("signer")?)?.unwrap_or_else(py::dict);
        if !py::truthy(py::get_default(&trust, "enabled", &Value::Null)?)
            || !signed_record(c, &r)?
            || !py::truthy(pget("passed")?)
            || !py::truthy(py::get_default(&m, "artifact", &Value::Null)?)
            || !py::eq(pget("verifier")?, &json!(c.instance))
            || !py::eq(pget("project")?, py::at(p, "id")?)
        {
            return Ok(true);
        }
        let receipt = py::get_default(&r, "receipt", &empty)?;
        if !py::eq(
            py::get_default(receipt, "artifact", &Value::Null)?,
            py::at(&m, "artifact")?,
        ) {
            return Ok(true);
        }
        let mut refs = vec![
            py::at(&r, "signer")?.clone(),
            rget("signature")?.clone(),
            py::at(&m, "artifact")?.clone(),
        ];
        refs.extend(py::iterate(py::at(&m, "evidence")?)?);
        for reference in refs {
            if !py::truthy(&reference) {
                return Ok(true);
            }
            let Value::String(name) = &reference else {
                return Err(Error::raised("TypeError"));
            };
            if name.contains('\0') || !is_file(&c.home.join("artifacts").join(name)) {
                return Ok(true);
            }
        }
        Ok(false)
    })()?;
    if missing {
        return Ok(bare(
            "blocked",
            "delivery_evidence_missing",
            "agent",
            "Inspect the signed manifest, verification and target receipt with release.readback.",
        ));
    }
    let mut info = Map::new();
    info.insert("observed".into(), py::at(&r, "updated")?.clone());
    info.insert("max_age".into(), json!(86400));
    info.insert("external".into(), json!(external));
    let current = (|| -> Result<bool, Error> {
        let pins = py::at(&m, "pins")?;
        if !py::eq(pins, &delivery_heads(p)?) {
            return Ok(false);
        }
        let intent = py::at(&m, "intent")?;
        let ticket = need(c, "ticket", py::at(&m, "ticket")?)?;
        Ok(py::eq(intent, &knowledge_pins(c, &ticket)?))
    })();
    let current = match current {
        Ok(v) => v,
        Err(e) if handled(&e, true) => false,
        Err(e) => return Err(e),
    };
    let activation = order(c, "release", py::at(&r, "id")?)?;
    if !current || !py::eq(py::at(&m, "policy")?, &json!(hash(policy)?)) || activation <= baseline {
        return Ok(res(
            "partial",
            "delivery_changed",
            "agent",
            "Revalidate the deployment against the current project and grants.",
            &info,
        ));
    }
    // Restore rewrites paths and timestamps before recording the new writer.
    // Neither those edits nor a replayed response observe a target on this host.
    let readback = if include_readback {
        order(c, "release_readback", py::at(&r, "id")?)?
    } else {
        0
    };
    let restored: Option<i64> = c
        .db()
        .query_row(
            "select max(rowid) from records where kind='restore'",
            [],
            |row| row.get(0),
        )
        .map_err(py::sql_error)?;
    if let Some(restored) = restored.filter(|r| *r != 0)
        && activation.max(readback) < restored
    {
        info.insert("observed".into(), Value::Null);
        return Ok(res(
            "partial",
            "delivery_stale",
            "agent",
            "Verify the target after recovery with a new release.readback request.",
            &info,
        ));
    }
    // Reactivating a previous release during rollback supersedes its old readbacks.
    if readback > activation {
        let read = need(c, "release_readback", py::at(&r, "id")?)?;
        if !py::eq(
            py::get_default(&read, "scope", &Value::Null)?,
            &json!(readback_scope(c, p, &d, &r)?),
        ) {
            return Ok(res(
                "partial",
                "delivery_changed",
                "agent",
                "Inspect the current deployment with release.readback.",
                &info,
            ));
        }
        if py::get_default(&read, "verified", &Value::Null)? != &Value::Bool(true) {
            return Ok(res(
                "blocked",
                "delivery_readback_failed",
                "agent",
                "Repair the target or verification failure and repeat release.readback.",
                &info,
            ));
        }
        info.insert("observed".into(), py::at(&read, "updated")?.clone());
    }
    if !fresh(&info["observed"], &info["max_age"])? {
        return Ok(res(
            "partial",
            "delivery_stale",
            "agent",
            "Inspect the target with release.readback.",
            &info,
        ));
    }
    Ok(res(
        "ready",
        "delivery_observed",
        "none",
        "Use release.readback for live verification of the recorded signed deployment.",
        &info,
    ))
}

/// `c.need(kind, id)` for an ID of any type.
fn need(c: &Store, kind: &str, id: &Value) -> Result<Value, Error> {
    py::context_get(c, kind, id)?
        .ok_or_else(|| Error::new("missing", format!("{kind} {} not found", py::str(id))))
}

pub fn assess(c: &Store, p: &Value, need: &Value) -> Result<Vec<Value>, Error> {
    let kind = py::at(need, "kind")?;
    if py::eq(kind, &json!("integration")) {
        return integration(
            c,
            p,
            py::at(need, "id")?,
            py::get_default(need, "action", &Value::Null)?,
        );
    }
    if py::eq(kind, &json!("intake")) {
        let start = super::ticket_start::brief(c, py::at(p, "id")?)?;
        if py::truthy(py::get_default(p, "tracker", &Value::Null)?) {
            let mut out = Vec::new();
            for key in super::trackers::of(p)? {
                for row in integration(c, p, &key, &json!("sync"))? {
                    out.push(py::merge(&row, json!({"ticket_start": start.clone()})));
                }
            }
            return Ok(out);
        }
        let mut extra = Map::new();
        extra.insert("ticket_start".into(), start);
        return Ok(vec![res(
            "ready",
            "local_intake",
            "none",
            "Submit local work with ticket.submit.",
            &extra,
        )]);
    }
    if py::eq(kind, &json!("worker")) {
        return Ok(vec![worker(c, p, py::at(need, "id")?)?]);
    }
    if py::eq(kind, &json!("automation")) {
        return automation(c, p);
    }
    if py::eq(kind, &json!("delivery")) {
        return Ok(vec![delivery(c, p, true)?]);
    }
    Err(Error::raised("ValueError"))
}
