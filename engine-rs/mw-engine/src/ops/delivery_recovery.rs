//! Port of `engine/delivery_recovery.py`: restore one deployment even when its active fallback
//! fails during a canary. Helper only: `delivery` calls `cancel_unsent`, `unsent`, `restore`,
//! `both` and `resume`.

use super::delivery_checks as checks;
use super::delivery_rollout as rollout;
use crate::py;
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store, require};
use serde_json::{Map, Value, json};
use std::cell::Cell;

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// `delivery.authenticate(c, r)`.
fn authenticate(c: &mut Store, r: &Value) -> Result<(), Error> {
    super::delivery::authenticate(c, r).map(|_| ())
}

/// `delivery.remote(c, r, target, send=..., recovery=..., before_write=...)`.
fn remote(
    c: &mut Store,
    r: &Value,
    target: &Value,
    send: bool,
    recovery: &Value,
    before_write: &dyn Fn(),
) -> Result<Value, Error> {
    let mut before = || before_write();
    super::delivery::remote(
        c,
        r,
        target,
        send,
        recovery,
        &Value::Null,
        Some(&mut before),
    )
}

/// `delivery.production(c, r, install=False)`.
fn production(c: &mut Store, r: &Value, install: bool) -> Result<Value, Error> {
    super::delivery::production(c, r, install)
}

/// `delivery.withdrawn(c, r, previous, reason)`. The reason is the text `rollout.progress` stored.
fn withdrawn(c: &mut Store, r: &Value, previous: &Value, reason: &Value) -> Result<(), Error> {
    let reason = reason.as_str().ok_or_else(|| Error::raised("TypeError"))?;
    super::delivery::withdrawn(c, r, previous, reason).map(|_| ())
}

fn object(v: &Value) -> Result<&Map<String, Value>, Error> {
    v.as_object().ok_or_else(|| Error::raised("TypeError"))
}

/// A record key read from stored data.
fn key(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => Ok(s.clone()),
        Value::Array(_) | Value::Object(_) => Err(Error::raised("ProgrammingError")),
        _ => Err(Error::new(FALLBACK, "non-text record key")),
    }
}

/// `c.put(kind, id, data, expected)` with Python's `rev == expected`.
fn put(c: &Store, kind: &str, id: &Value, data: &Value, expected: &Value) -> Result<Value, Error> {
    let id = key(id)?;
    if expected.is_null() {
        return c.put(kind, &id, object(data)?, None);
    }
    require(c.in_transaction(), "unlocked", "")?;
    let rev = match c.get(kind, &id)? {
        Some(v) => py::get(&v, "rev", &json!(0))?.clone(),
        None => json!(0),
    };
    if !py::eq(&rev, expected) {
        return Err(Error::new(
            "stale_revision",
            format!("{kind} {id} at {}", py::str(&rev)),
        ));
    }
    let rev = rev
        .as_i64()
        .ok_or_else(|| Error::new(FALLBACK, "non-integer revision"))?;
    c.put(kind, &id, object(data)?, Some(rev))
}

fn item<'a>(v: &'a Value, k: &str) -> Result<&'a Value, Error> {
    py::item(v, k)
}

fn get<'a>(v: &'a Value, k: &str) -> Result<&'a Value, Error> {
    static NONE: Value = Value::Null;
    py::get(v, k, &NONE)
}

/// `unsent(c, p, r, cand, *, suspending=False)`: bind the initial reader's refusal to this
/// reservation and suspended writer.
pub fn unsent(
    c: &Store,
    p: &Value,
    r: &Value,
    cand: &Value,
    suspending: bool,
) -> Result<Value, Error> {
    let ticket = c.need_value("ticket", item(cand, "ticket")?)?;
    let slot = c.need_value("attempt", item(cand, "attempt")?)?;
    // Each of release, attempt and ticket is written once on the failure path.
    let delta = json!(i64::from(suspending));
    let release = item(r, "id")?.clone();
    let revision = py::add(item(r, "rev")?, &delta)?;
    let project = item(p, "id")?.clone();
    let project_revision = item(p, "rev")?.clone();
    let deployment = item(&c.need_value("deployment", item(p, "id")?)?, "rev")?.clone();
    Ok(json!({
        "reason": "deployment_uncertain", "state": "not_sent", "release": release,
        "revision": revision, "project": project, "project_revision": project_revision,
        "deployment": deployment, "attempt": item(&slot, "id")?,
        "attempt_revision": py::add(item(&slot, "rev")?, &delta)?,
        "ticket_revision": py::add(item(&ticket, "rev")?, &delta)?,
        "candidate_revision": item(cand, "rev")?,
    }))
}

/// `type(v) is int and v > 0`.
fn positive_int(v: &Value) -> bool {
    match v {
        Value::Number(n) if n.is_i64() || n.is_u64() => n.as_i64().is_none_or(|i| i > 0),
        _ => false,
    }
}

/// `cancel_unsent(c, a)`: a delayed cancellation must never resume an unrelated remote withdrawal.
pub fn cancel_unsent(c: &mut Store, a: &Value) -> Result<Value, Error> {
    require(c.actor == c.role && c.role == "owner", "denied", "")?;
    let keys_ok = a
        .as_object()
        .is_some_and(|m| m.len() == 2 && m.contains_key("release") && m.contains_key("expected"));
    let ok = keys_ok && positive_int(&a["expected"]) && a["release"].is_string();
    require(ok, "invalid_cancellation", "")?;
    let r = c.need_value("release", &a["release"])?;
    if py::eq(item(&r, "state")?, &json!("withdrawn"))
        && py::eq(get(&r, "cancelled_unsent")?, &a["expected"])
    {
        return Ok(r);
    }
    require(
        py::eq(item(&r, "rev")?, &a["expected"]),
        "stale_revision",
        "",
    )?;
    let p = c.need_value("project", item(&r, "project")?)?;
    let d = c.need_value("deployment", item(&p, "id")?)?;
    let m = item(&r, "manifest")?.clone();
    let fenced = ["restoring", "activating", "receipt", "flag", "canary_until"];
    let ok = py::eq(item(&r, "state")?, &json!("installing"))
        && py::eq(item(&r, "stages")?, &json!(["development", "staging"]))
        && !py::truthy(get(&r, "container")?)
        && !object(&r)?.keys().any(|k| fenced.contains(&k.as_str()))
        && py::truthy(item(&r, "canary")?)
        && py::truthy(get(&m, "rollout")?)
        && py::within(item(&p, "policy")?, &json!("remote_target"))?
        && py::eq(&json!(hash(item(&p, "policy")?)?), item(&m, "policy")?)
        && py::eq(get(&d, "pending")?, item(&r, "id")?)
        && py::eq(get(&d, "active")?, item(&m, "previous")?)
        && py::eq(item(&d, "sequence")?, item(&m, "deployment")?);
    require(ok, "installation_uncertain", "")?;
    authenticate(c, &r)?;
    let t = c.need_value("ticket", item(&m, "ticket")?)?;
    let cand = c.need_value("candidate", item(&m, "candidate")?)?;
    let slot = c.need_value("attempt", item(&cand, "attempt")?)?;
    let ok = py::eq(
        get(&r, "install_refusal")?,
        &unsent(c, &p, &r, &cand, false)?,
    ) && py::eq(item(&cand, "ticket")?, item(&slot, "ticket")?)
        && py::eq(item(&slot, "ticket")?, item(&t, "id")?)
        && py::eq(item(&t, "project")?, item(&r, "project")?)
        && py::eq(item(&r, "project")?, item(&p, "id")?)
        && py::eq(get(&t, "candidate")?, item(&cand, "id")?)
        && py::eq(get(&t, "last_attempt")?, item(&slot, "id")?)
        && !py::truthy(get(&t, "attempt")?)
        && py::eq(item(&t, "state")?, item(&slot, "state")?)
        && py::eq(item(&slot, "state")?, &json!("suspended"))
        && py::eq(get(&t, "cause")?, get(&slot, "reason")?)
        && py::eq(get(&slot, "reason")?, &json!("predecessor_unconfirmed"));
    require(ok, "installation_uncertain", "")?;
    rollout::check_predecessor(c, &r)?;
    put(
        c,
        "deployment",
        item(&p, "id")?,
        &py::merge(&d, json!({"pending": null})),
        item(&d, "rev")?,
    )?;
    let rev = item(&r, "rev")?.clone();
    put(
        c,
        "release",
        item(&r, "id")?,
        &py::merge(
            &r,
            json!({"state": "withdrawn", "exposure": 0, "cancelled_unsent": rev,
                   "reason": "cancelled before canary installation"}),
        ),
        &rev,
    )
}

/// `identity(c, expected, old)`: the rollback effect ID and its payload.
pub fn identity(
    c: &Store,
    expected: &Value,
    old: Option<&Value>,
) -> Result<(String, Value), Error> {
    // `if old`: an empty record counts as none.
    let old = old.filter(|o| py::truthy(o));
    let payload = json!({
        "expected": item(expected, "id")?,
        "restore": match old { Some(o) => item(o, "id")?.clone(), None => Value::Null },
        "artifact": match old {
            Some(o) => item(item(o, "manifest")?, "artifact")?.clone(),
            None => Value::Null,
        },
    });
    let effect = hash(&json!([
        c.instance,
        item(expected, "project")?,
        "rollback",
        payload
    ]))?;
    Ok((effect, payload))
}

/// `confirm(c, target, expected, record, *, send)`.
pub fn confirm(
    c: &mut Store,
    target: &Value,
    expected: &Value,
    record: &Value,
    send: bool,
) -> Result<(), Error> {
    // Only the writer that opened this attempt can distinguish a failed initial
    // read from an uncertain write. A later 404 cannot establish the difference.
    let unsent = Cell::new(send);
    let sending = || unsent.set(false);
    let receipt = match remote(c, expected, target, send, record, &sending) {
        Ok(receipt) => receipt,
        Err(exc) => {
            if py::is_error(&exc) && unsent.get() {
                put(
                    c,
                    "rollback",
                    item(record, "id")?,
                    &py::merge(record, json!({"state": "not_sent", "reason": exc.code})),
                    item(record, "rev")?,
                )?;
                c.checkpoint()?;
            }
            return Err(exc);
        }
    };
    put(
        c,
        "rollback",
        item(record, "id")?,
        &py::merge(record, json!({"state": "confirmed", "receipt": receipt})),
        item(record, "rev")?,
    )?;
    Ok(())
}

/// `restore(c, d, expected, previous, *, paired=False)`: one conditional receiver change and
/// independent readback of the restored artifact.
pub fn restore(
    c: &mut Store,
    d: &Value,
    expected: &Value,
    previous: &Value,
    paired: bool,
) -> Result<(), Error> {
    let project = item(expected, "project")?.clone();
    let policy = item(&c.need_value("project", &project)?, "policy")?.clone();
    let target = get(&policy, "remote_target")?.clone();
    let old = if py::truthy(previous) {
        Some(c.need_value("release", previous)?)
    } else {
        None
    };
    let old = old.filter(py::truthy);
    if let Some(old) = &old {
        let ok = py::eq(item(old, "project")?, &project) && !py::truthy(get(old, "restoring")?);
        require(ok, "rollback_target_unavailable", "")?;
    }
    if py::truthy(&target) {
        if let Some(old) = &old {
            authenticate(c, old)?;
            if paired {
                let serving = get(item(old, "manifest")?, "serving_policy")?;
                require(
                    rollout::compatible(&policy, serving)?,
                    "rollback_target_unavailable",
                    "",
                )?;
            }
        }
        let (effect, payload) = identity(c, expected, old.as_ref())?;
        let mut record = c.get("rollback", &effect)?;
        if let Some(found) = &record {
            let ok = py::eq(item(found, "payload")?, &payload)
                && py::eq(item(found, "project")?, &project);
            require(ok, "rollback_uncertain", "")?;
        }
        let send = match &record {
            None => true,
            Some(found) => py::eq(item(found, "state")?, &json!("not_sent")),
        };
        if send {
            let rev = match &record {
                Some(found) => item(found, "rev")?.clone(),
                None => json!(0),
            };
            let data = json!({"state": "pending", "payload": payload, "project": project});
            record = Some(put(c, "rollback", &json!(effect), &data, &rev)?);
            c.checkpoint()?;
        }
        let record = record.unwrap_or_default();
        let ok = py::eq(
            item(&c.need_value("deployment", &project)?, "rev")?,
            item(d, "rev")?,
        ) && py::eq(
            item(&c.need_value("release", item(expected, "id")?)?, "rev")?,
            item(expected, "rev")?,
        ) && py::eq(
            item(&c.need("rollback", &effect)?, "rev")?,
            item(&record, "rev")?,
        );
        require(ok, "stale_release", "")?;
        confirm(c, &target, expected, &record, send)?;
    }
    if let Some(old) = &old {
        let receipt = production(c, old, !py::truthy(&target))?;
        put(
            c,
            "release",
            previous,
            &py::merge(old, json!({"state": "active", "receipt": receipt})),
            item(old, "rev")?,
        )?;
    }
    put(
        c,
        "deployment",
        &project,
        &py::merge(d, json!({"active": previous, "pending": null})),
        item(d, "rev")?,
    )?;
    Ok(())
}

/// `both(c, d, active, pending, reason)`: fence both releases and keep the bad observation before
/// any remote effect.
pub fn both(
    c: &mut Store,
    d: &Value,
    active: &Value,
    pending: &Value,
    reason: &str,
) -> Result<Value, Error> {
    let ok = py::eq(item(active, "state")?, &json!("active"))
        && py::within(
            &json!(["installing", "canary", "paused"]),
            item(pending, "state")?,
        )?
        && py::eq(
            item(item(pending, "manifest")?, "previous")?,
            item(active, "id")?,
        )
        && py::eq(item(pending, "project")?, item(active, "project")?);
    require(ok, "stale_release", "")?;
    for (release, other, cause) in [
        (active, pending, reason),
        (pending, active, "unhealthy predecessor"),
    ] {
        let fallback = item(item(pending, "manifest")?, "rollout")?;
        let spec = py::get(item(release, "manifest")?, "rollout", fallback)?;
        let restoring = get(release, "restoring")?;
        let clock = if py::truthy(restoring) {
            restoring.clone()
        } else {
            rollout::progress(release, cause, spec)?
        };
        object(&clock)?;
        let paired = py::merge(
            &clock,
            json!({"paired": item(other, "id")?, "prior_state": item(release, "state")?}),
        );
        put(
            c,
            "release",
            item(release, "id")?,
            &py::merge(
                release,
                json!({"state": "withdrawing", "restoring": paired}),
            ),
            item(release, "rev")?,
        )?;
    }
    // A single-release restoration may have committed its intent and released the lock.
    let saved = put(c, "deployment", item(d, "id")?, d, item(d, "rev")?)?;
    c.checkpoint()?;
    let current = c.need_value("deployment", item(d, "id")?)?;
    require(
        py::eq(item(&current, "rev")?, item(&saved, "rev")?),
        "stale_release",
        "",
    )?;
    let requested = c.need_value("release", item(active, "id")?)?;
    resume(c, &saved, &requested)
}

/// `receiver_source(c, target, active, pending)`: never request a return to the known bad
/// target, even on interrupted recovery. Returns `(expected, pending)`.
pub fn receiver_source(
    c: &mut Store,
    target: &Value,
    active: &Value,
    pending: &Value,
) -> Result<(Value, Value), Error> {
    let (effect, payload) = identity(c, pending, Some(active))?;
    let earlier = c.get("rollback", &effect)?;
    if let Some(found) = &earlier {
        let ok = py::eq(item(found, "payload")?, &payload)
            && py::eq(item(found, "project")?, item(active, "project")?);
        require(ok, "rollback_uncertain", "")?;
    }
    if let Some(found) = &earlier
        && !py::eq(item(found, "state")?, &json!("not_sent"))
    {
        // An older withdrawal might already have applied. Only read its signed receipt.
        confirm(c, target, pending, found, false)?;
        return Ok((active.clone(), pending.clone()));
    }
    let mut pending = pending.clone();
    let prior = item(item(&pending, "restoring")?, "prior_state")?;
    if py::eq(prior, &json!("installing")) && !py::truthy(get(&pending, "receipt")?) {
        if !py::within(&pending, &json!("canary_until"))? {
            return Ok((active.clone(), pending));
        }
        // The install may have crossed the boundary. Prove it without sending another one.
        let receipt = production(
            c,
            &py::merge(&pending, json!({"state": "installing"})),
            false,
        )?;
        let rev = item(&pending, "rev")?.clone();
        pending = put(
            c,
            "release",
            item(&pending, "id")?,
            &py::merge(&pending, json!({"receipt": receipt})),
            &rev,
        )?;
    }
    Ok((pending.clone(), pending))
}

/// `resume(c, d, requested)`.
pub fn resume(c: &mut Store, d: &Value, requested: &Value) -> Result<Value, Error> {
    let ok = py::truthy(get(d, "pending")?) && py::truthy(get(d, "active")?) && {
        let id = item(requested, "id")?;
        py::eq(id, item(d, "active")?) || py::eq(id, item(d, "pending")?)
    };
    require(ok, "stale_release", "")?;
    let active = c.need_value("release", item(d, "active")?)?;
    let pending = c.need_value("release", item(d, "pending")?)?;
    for (release, other) in [(&active, &pending), (&pending, &active)] {
        let empty = json!({});
        let ok = py::eq(item(release, "project")?, item(d, "id")?)
            && py::eq(item(release, "state")?, &json!("withdrawing"))
            && py::eq(
                get(py::get(release, "restoring", &empty)?, "paired")?,
                item(other, "id")?,
            );
        require(ok, "stale_release", "")?;
        authenticate(c, release)?;
    }
    require(
        py::eq(
            item(item(&pending, "manifest")?, "previous")?,
            item(&active, "id")?,
        ),
        "stale_release",
        "",
    )?;
    let previous = item(item(&active, "manifest")?, "previous")?.clone();
    if py::truthy(&previous) {
        let state = item(&c.need_value("release", &previous)?, "state")?.clone();
        require(
            py::eq(&state, &json!("retired")),
            "rollback_target_unavailable",
            "",
        )?;
    }
    let policy = item(&c.need_value("project", item(d, "id")?)?, "policy")?.clone();
    require(
        py::eq(
            &json!(hash(&policy)?),
            item(item(&pending, "manifest")?, "policy")?,
        ),
        "policy_changed",
        "",
    )?;
    let target = get(&policy, "remote_target")?.clone();
    let mut expected = pending.clone();
    let mut pending = pending;
    if py::truthy(&target) {
        (expected, pending) = receiver_source(c, &target, &active, &pending)?;
    }
    restore(c, d, &expected, &previous, true)?;
    for release in [&pending, &active] {
        let reason = item(item(release, "restoring")?, "reason")?.clone();
        withdrawn(c, release, &previous, &reason)?;
    }
    let result = c.need_value("release", item(requested, "id")?)?;
    c.checkpoint()?;
    for release in [&pending, &active] {
        match get(release, "container")? {
            Value::String(name) => checks::remove(name, None)?,
            other if !py::truthy(other) => {}
            _ => return Err(Error::raised("TypeError")),
        }
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::twin::{Twin, show};

    /// `unsent` and `identity` against Python on the same home.
    #[test]
    fn unsent_and_identity_match_python() {
        let twin = Twin::new();
        {
            let mut c = twin.store();
            c.lock().expect("lock");
            for (kind, id, data) in [
                ("ticket", "t1", json!({"project": "demo"})),
                ("attempt", "a1", json!({"ticket": "t1"})),
                ("deployment", "demo", json!({"active": null})),
                ("deployment", "demo", json!({"active": "r0"})),
            ] {
                c.put(kind, id, data.as_object().unwrap(), None)
                    .expect("put");
            }
            c.commit().expect("commit");
        }
        let p = json!({"id": "demo", "rev": 4});
        let r = json!({"id": "r1", "rev": 2});
        let cands = [
            json!({"ticket": "t1", "attempt": "a1", "rev": 3}),
            json!({"ticket": "t1", "attempt": "a-missing", "rev": 3}),
            json!({"ticket": "t-missing", "attempt": "a1", "rev": 3}),
            json!({"ticket": "t1", "attempt": "a1"}),
            json!({"ticket": "t1", "attempt": "a1", "rev": 3}),
        ];
        let rs = [
            r.clone(),
            r.clone(),
            r.clone(),
            r.clone(),
            json!({"id": "r1", "rev": "2"}),
        ];
        let olds = [
            json!(null),
            json!({}),
            json!({"id": "r0", "manifest": {"artifact": "f".repeat(64)}}),
            json!({"id": "r0", "manifest": {}}),
            json!({"id": "r0"}),
        ];
        let expected = json!({"id": "r1", "project": "demo"});
        let code = format!(
            "import json, delivery_recovery\nc = Context(home, 'twin-request')\n\
             p = json.loads({p:?})\nfor r, cand in zip(json.loads({rs:?}), json.loads({cands:?})):\n\
             \x20   for s in (False, True):\n\
             \x20       show(lambda: delivery_recovery.unsent(c, p, r, cand, suspending=s))\n\
             for old in json.loads({olds:?}):\n\
             \x20   show(lambda: list(delivery_recovery.identity(c, json.loads({expected:?}), old)))\n\
             show(lambda: list(delivery_recovery.identity(c, {{'id': 'r1'}}, None)))\nc.close()\n",
            p = p.to_string(),
            rs = Value::Array(rs.to_vec()).to_string(),
            cands = Value::Array(cands.to_vec()).to_string(),
            olds = Value::Array(olds.to_vec()).to_string(),
            expected = expected.to_string(),
        );
        let want = twin.python(&code);
        let c = twin.store();
        let mut got = Vec::new();
        for (r, cand) in rs.iter().zip(&cands) {
            for s in [false, true] {
                got.push(show(unsent(&c, &p, r, cand, s)));
            }
        }
        for old in &olds {
            let old = if old.is_null() { None } else { Some(old) };
            got.push(show(
                identity(&c, &expected, old).map(|(e, p)| json!([e, p])),
            ));
        }
        got.push(show(
            identity(&c, &json!({"id": "r1"}), None).map(|(e, p)| json!([e, p])),
        ));
        assert_eq!(got, want);
    }
}
