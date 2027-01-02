//! `engine/delivery_rollout.py`: an optional, release-bound canary gate. Only the controller can
//! widen exposure. A helper module: `delivery`, `assurance`, `work`, `knowledge`, `readiness` and
//! `delivery_readiness` call it; it owns no operations.

use crate::py;
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store, now, require, uid};
use serde_json::{Map, Value, json};
use std::cmp::Ordering;

pub const CONTROL: &str = "millwright.progressive";
pub const FINAL: [&str; 4] = ["passed", "failed", "unavailable", "superseded"];

fn hashed(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn is(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

fn one_of(v: &Value, options: &[&str]) -> bool {
    options.iter().any(|o| is(v, o))
}

fn get<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::get(d, key, &Value::Null)
}

fn list(v: &Value) -> Result<&Vec<Value>, Error> {
    v.as_array()
        .ok_or_else(|| Error::new(FALLBACK, "iterable other than a list"))
}

fn dict(v: &Value) -> Result<&Map<String, Value>, Error> {
    v.as_object().ok_or_else(|| Error::raised("AttributeError"))
}

/// `int > now()` and friends: Python's comparison of a stored number with an integer.
fn compare(a: &Value, b: &Value) -> Result<Ordering, Error> {
    py::cmp(a, b).ok_or_else(|| Error::raised("TypeError"))
}

fn rev(v: &Value) -> Result<i64, Error> {
    let r = py::item(v, "rev")?;
    match r.as_i64() {
        Some(i) if !r.is_f64() => Ok(i),
        _ => Err(Error::new(FALLBACK, "non-integer revision")),
    }
}

fn id_of(v: &Value) -> Result<String, Error> {
    match py::item(v, "id")? {
        Value::String(s) => Ok(s.clone()),
        _ => Err(Error::new(FALLBACK, "non-text record id")),
    }
}

fn put(
    c: &Store,
    kind: &str,
    id: &str,
    data: Value,
    expected: Option<i64>,
) -> Result<Value, Error> {
    c.put(kind, id, dict(&data)?, expected)
}

pub fn enabled(policy: &Value) -> Result<bool, Error> {
    // A previous controller sees a missing required executor and stops before landing.
    let empty = json!([]);
    let rules = py::get(policy, "required", &empty)?;
    for key in ["checks", "remote_checks"] {
        if let Some(Value::Array(items)) = policy.get(key) {
            let reserved = items.iter().any(|x| {
                x.is_object() && py::eq(py::get_or(x, "id", &Value::Null), &json!(CONTROL))
            });
            require(!reserved, "reserved_check", "")?;
        }
    }
    let Value::Array(rules) = rules else {
        let named = match rules {
            Value::String(s) => s.contains(CONTROL),
            Value::Object(m) => m.contains_key(CONTROL),
            _ => false,
        };
        require(!named, "invalid_progressive_delivery", "")?;
        return Ok(false);
    };
    let count = rules.iter().filter(|r| is(r, CONTROL)).count();
    if count == 0 {
        return Ok(false);
    }
    require(count == 1, "invalid_progressive_delivery", "")?;
    if let Some(target) = policy.get("remote_target") {
        let observer = policy.get("telemetry").unwrap_or(&Value::Null);
        let text = |v: Option<&Value>| v.is_some_and(Value::is_string);
        let ok = target.is_object()
            && target.get("progressive") == Some(&Value::Bool(true))
            && text(target.get("origin"))
            && text(target.get("credential"))
            && observer.is_object()
            && ["source", "credential"].iter().all(|k| {
                observer
                    .get(*k)
                    .and_then(Value::as_str)
                    .is_some_and(|s| !py::strip(s).is_empty())
            })
            && !py::eq(&target["credential"], &observer["credential"])
            && {
                let age = observer.get("max_age").cloned().unwrap_or(json!(300));
                (age.is_i64() || age.is_u64()) && age.as_i64().is_some_and(|a| 0 < a && a <= 3600)
            };
        require(ok, "unsupported_remote_canary", "")?;
    }
    Ok(true)
}

/// A previously healthy release can still serve after enrolling the same target.
pub fn compatible(policy: &Value, previous: &Value) -> Result<bool, Error> {
    if py::eq(&delivery_serving_policy(policy)?, previous) {
        return Ok(true);
    }
    if !enabled(policy)? {
        return Ok(false);
    }
    let required: Vec<Value> = list(py::item(policy, "required")?)?
        .iter()
        .filter(|r| !is(r, CONTROL))
        .cloned()
        .collect();
    let prior = py::merge(policy, json!({"required": required}));
    let pruned: Map<String, Value> = dict(&prior)?
        .iter()
        .filter(|(k, v)| *k != "required" || py::truthy(v))
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    for legacy in [prior.clone(), Value::Object(pruned)] {
        if py::eq(&delivery_serving_policy(&legacy)?, previous) {
            return Ok(true);
        }
        if let Some(remote) = legacy.get("remote_target") {
            let target: Map<String, Value> = dict(remote)?
                .iter()
                .filter(|(k, _)| *k != "progressive")
                .map(|(k, v)| (k.clone(), v.clone()))
                .collect();
            let target = Value::Object(target);
            let olds = [
                target.clone(),
                remote.clone(),
                py::merge(&target, json!({"progressive": false})),
            ];
            for old_target in olds {
                let base = py::merge(&legacy, json!({"remote_target": old_target}));
                if py::eq(&delivery_serving_policy(&base)?, previous) {
                    return Ok(true);
                }
                // Adding the first independent observer is part of enrollment. A
                // replacement observer or a different receiver must still fail.
                let mut bare = base.clone();
                if let Some(m) = bare.as_object_mut() {
                    m.shift_remove("telemetry");
                }
                if py::eq(&delivery_serving_policy(&bare)?, previous) {
                    return Ok(true);
                }
            }
        }
    }
    Ok(false)
}

pub fn check_observer(c: &mut Store, p: &Value) -> Result<(), Error> {
    let policy = py::item(p, "policy")?;
    if py::contains(policy, &json!("remote_target")) {
        // Establish the ability to observe before permitting the first exposure.
        let observer = py::item(policy, "telemetry")?;
        let purpose = concat(&json!("telemetry:"), py::item(observer, "source")?)?;
        ops_secret(
            c,
            py::item(observer, "credential")?,
            &purpose,
            py::item(p, "id")?,
        )?;
    }
    Ok(())
}

/// `a + b` for two strings; TypeError otherwise.
fn concat(a: &Value, b: &Value) -> Result<String, Error> {
    match (a, b) {
        (Value::String(x), Value::String(y)) => Ok(format!("{x}{y}")),
        _ => Err(Error::raised("TypeError")),
    }
}

/// The first release needs a complete baseline. Only subsequent releases have a rollback target.
pub fn plan(
    c: &mut Store,
    p: &Value,
    t: &Value,
    spec: &Value,
    previous: &Value,
) -> Result<Value, Error> {
    if !enabled(py::item(p, "policy")?)? || py::truthy(get(spec, "review_only")?) {
        return Ok(Value::Null);
    }
    let policy = py::item(p, "policy")?;
    let entry = assurance_stored(c, p)?;
    let settings = assurance_settings_of(c, p)?;
    require(
        py::truthy(&settings) && assurance_approval_valid(p, &entry)?,
        "rollout_approval_required",
        "",
    )?;
    if !py::truthy(previous) {
        require(
            !py::truthy(get(t, "canary")?),
            "rollback_target_unavailable",
            "",
        )?;
        return Ok(Value::Null);
    }
    if py::contains(policy, &json!("remote_target")) {
        require(
            !py::truthy(get(t, "experiment")?),
            "unsupported_remote_canary",
            "",
        )?;
    }
    // A 100% policy permits any smaller fraction. Use the existing pilot default instead
    // of exposing everyone while there are still checks or a health verdict outstanding.
    let limit = py::item(&settings, "first_exposure_percent")?;
    let percent = if py::truthy(get(t, "canary")?) || py::eq(limit, &json!(100)) {
        // min(limit, 5) keeps the first of equal values.
        if compare(&json!(5), limit)? == Ordering::Less {
            json!(5)
        } else {
            limit.clone()
        }
    } else {
        limit.clone()
    };
    let deferred = py::item(spec, "deferred")?;
    let mut post = Vec::new();
    for cmd in list(deferred)? {
        let id = py::item(cmd, "id")?;
        let key = id
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "non-text check id"))?;
        let mode = py::item(py::item(py::item(&settings, "placement")?, key)?, "mode")?;
        if is(mode, "post_deploy") {
            post.push(id.clone());
        }
    }
    Ok(json!({
        "first_exposure_percent": percent, "post_deploy": post,
        "approval": py::item(py::item(&entry, "approval")?, "digest")?,
        "command_digest": hashed(&json!([deferred, get(spec, "execution")?]))?,
        "rollback_objective_seconds": py::item(&settings, "rollback_objective_seconds")?,
        "ttl_seconds": py::get(policy, "canary_seconds", &json!(86400))?,
    }))
}

fn passed_run(runs: &Value, command: &Value) -> Result<bool, Error> {
    let id = py::item(command, "id")?;
    for t in list(runs)? {
        if py::eq(py::item(t, "rule")?, id) && is(py::item(t, "state")?, "passed") {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Causal attribution needs the same measured command on the immediate predecessor.
pub fn recorded_pass(c: &Store, previous: &Value, command: &Value) -> Result<bool, Error> {
    let m = py::item(previous, "manifest")?;
    let proof = c.get_id("verification", py::item(m, "run")?)?;
    let Some(proof) = proof.filter(py::truthy) else {
        return Ok(false);
    };
    let attested = py::truthy(get(&proof, "passed")?)
        && py::eq(py::item(&proof, "verifier")?, &json!(c.instance))
        && py::eq(
            py::item(py::item(&proof, "manifest")?, "artifact")?,
            py::item(m, "artifact")?,
        );
    if !attested {
        return Ok(false);
    }
    let plan = py::item(&proof, "plan")?;
    if py::contains(py::item(plan, "commands")?, command) {
        return passed_run(py::item(&proof, "tests")?, command);
    }
    if py::contains(py::get(plan, "deferred", &json!([]))?, command) {
        let row = c
            .get_id("post_deploy", py::item(previous, "id")?)?
            .unwrap_or(json!({}));
        return Ok(py::eq(get(&row, "artifact")?, py::item(m, "artifact")?)
            && passed_run(py::item(&row, "runs")?, command)?);
    }
    Ok(false)
}

/// Check the immutable release and the authority to continue after an unlocked interval.
pub fn current(c: &mut Store, release: &Value, reconcile: bool) -> Result<Value, Error> {
    let m = py::item(release, "manifest")?;
    let spec = py::item(m, "rollout")?;
    let p = c.need_id("project", py::item(release, "project")?)?;
    let t = c.need_id("ticket", py::item(m, "ticket")?)?;
    let d = c.need_id("deployment", py::item(&p, "id")?)?;
    let entry = assurance_stored(c, &p)?;
    let rid = py::item(release, "id")?;
    let live = one_of(py::item(release, "state")?, &["canary", "paused"])
        && !py::truthy(get(release, "restoring")?)
        && py::eq(get(&d, "pending")?, rid)
        && py::eq(get(&d, "active")?, py::item(m, "previous")?)
        && compare(
            py::item(py::item(release, "flag")?, "expires")?,
            &json!(now()),
        )? == Ordering::Greater;
    require(live, "stale_release", "")?;
    let intent = py::eq(get(&t, "release")?, rid)
        && is(py::item(&t, "state")?, "observing")
        && !py::truthy(&work_blockers(c, &t, false)?)
        && py::eq(py::item(m, "intent")?, &knowledge_pins(c, &t)?)
        && py::eq(
            py::item(spec, "acceptance")?,
            &ticket_refinement_fingerprint(&t)?,
        );
    require(intent, "stale_intent", "")?;
    let policy = py::item(&p, "policy")?;
    let governed = py::eq(&json!(hashed(policy)?), py::item(m, "policy")?)
        && assurance_approval_valid(&p, &entry)?
        && py::eq(
            py::item(py::item(&entry, "approval")?, "digest")?,
            py::item(spec, "approval")?,
        );
    require(governed, "stale_policy", "")?;
    if py::contains(policy, &json!("remote_target")) {
        let observer = py::item(policy, "telemetry")?;
        let purpose = concat(&json!("telemetry:"), py::item(observer, "source")?)?;
        let grant = readiness_operations_grant(c, &p, py::item(observer, "credential")?, &purpose)?;
        require(!py::truthy(&grant), "observer_unavailable", "")?;
    }
    require(
        py::eq(py::item(m, "pins")?, &delivery_heads(&p)?),
        "stale_candidate",
        "",
    )?;
    let cand = c.need_id("candidate", py::item(m, "candidate")?)?;
    let gate = code_review_gate(c, &p, &cand)?;
    require(
        py::eq(get(&gate, "code_review")?, get(m, "code_review")?),
        "review_changed",
        "",
    )?;
    if reconcile {
        delivery_authenticate(c, release)?;
    } else {
        let receipt = delivery_production(c, release)?;
        require(
            get(&receipt, "healthy")? != &Value::Bool(false),
            "target_unhealthy",
            "",
        )?;
        require(
            py::eq(&receipt, py::item(release, "receipt")?),
            "target_mismatch",
            "",
        )?;
    }
    Ok(p)
}

pub fn complete(c: &Store, release: &Value) -> Result<bool, Error> {
    let m = py::item(release, "manifest")?;
    let spec = get(m, "rollout")?;
    if !py::truthy(spec) || !py::truthy(py::item(spec, "post_deploy")?) {
        return Ok(true);
    }
    let result = c
        .get_id("post_deploy", py::item(release, "id")?)?
        .unwrap_or(json!({}));
    if !is(get(&result, "state")?, "passed")
        || !py::eq(py::item(&result, "artifact")?, py::item(m, "artifact")?)
    {
        return Ok(false);
    }
    let mut passed = Vec::new();
    for item in list(py::item(&result, "runs")?)? {
        if is(py::item(item, "state")?, "passed") {
            passed.push(py::item(item, "rule")?.clone());
        }
    }
    Ok(py::eq(
        &Value::Array(passed),
        py::item(spec, "post_deploy")?,
    ))
}

/// Whole-second timestamps cannot order a check and sample in the same second.
pub fn after_checks(c: &Store, release: &Value, sample: &Value) -> Result<(), Error> {
    let result = c
        .get_id("post_deploy", py::item(release, "id")?)?
        .unwrap_or(json!({}));
    let runs = py::get(&result, "runs", &json!([]))?.clone();
    // `[release["exposed_at"], *(test["finished"] for test in runs)]`, then `max`.
    let mut values = vec![py::item(release, "exposed_at")?.clone()];
    for test in list(&runs)? {
        values.push(py::item(test, "finished")?.clone());
    }
    let mut last = values[0].clone();
    for item in &values[1..] {
        if compare(item, &last)? == Ordering::Greater {
            last = item.clone();
        }
    }
    let at = get(sample, "at")?;
    let fresh = (at.is_i64() || at.is_u64())
        && compare(py::item(sample, "at")?, &last)? == Ordering::Greater;
    require(fresh, "stale_telemetry", "")
}

/// Python's `except (Error, ValueError, OSError, KeyError, TypeError)` around the check run.
fn check_failure(e: &Error) -> bool {
    py::is_error(e)
        || ["ValueError", "OSError", "KeyError", "TypeError"]
            .iter()
            .any(|cls| py::raised(e, cls))
}

/// One protected check per step. Always execute the actual signed archive with the original isolation.
pub fn run(c: &mut Store, a: &Value) -> Result<Value, Error> {
    require(c.actor == c.role && c.role == "owner", "denied", "")?;
    let only_release = a
        .as_object()
        .is_some_and(|m| m.len() == 1 && m.contains_key("release"));
    require(only_release, "invalid_post_deploy", "")?;
    let rid = &a["release"];
    let mut r = c.need_id("release", rid)?;
    let m = py::item(&r, "manifest")?.clone();
    let rules = py::get(
        &py::get(&m, "rollout", &json!({}))?.clone(),
        "post_deploy",
        &Value::Null,
    )?
    .clone();
    require(py::truthy(&rules), "no_post_deploy_checks", "")?;
    let rid_text = rid
        .as_str()
        .ok_or_else(|| Error::new(FALLBACK, "non-text release id"))?
        .to_string();
    let fresh = json!({"project": py::item(&r, "project")?, "artifact": py::item(&m, "artifact")?, "runs": []});
    let row = c.get_id("post_deploy", rid)?.unwrap_or(fresh);
    let state = get(&row, "state")?;
    if FINAL.iter().any(|f| is(state, f)) {
        return Ok(row);
    }
    let zero = json!(0);
    let expires = py::get(&row, "expires", &zero)?;
    require(
        compare(expires, &json!(now()))? != Ordering::Greater,
        "busy",
        "",
    )?;
    let p = match current(c, &r, false) {
        Ok(p) => p,
        Err(exc)
            if py::is_error(&exc)
                && one_of(
                    &json!(exc.code),
                    &["target_unhealthy", "observer_unavailable"],
                ) =>
        {
            delivery_rollback(c, &r, &exc.code, false)?;
            let data = py::merge(&row, json!({"state": "superseded", "reason": exc.code}));
            return put(c, "post_deploy", &rid_text, data, None);
        }
        Err(exc) => return Err(exc),
    };
    let proof = c.need_id("verification", py::item(&m, "run")?)?;
    let plan = py::item(&proof, "plan")?.clone();
    let mut expected = dict(py::item(&proof, "manifest")?)?.clone();
    let acceptance = expected
        .shift_remove("acceptance")
        .ok_or_else(|| Error::raised("KeyError"))?;
    let rollout = py::merge(
        expected
            .get("rollout")
            .ok_or_else(|| Error::raised("KeyError"))?,
        json!({"acceptance": acceptance}),
    );
    expected.insert("rollout".into(), rollout);
    let proven = py::truthy(py::item(&proof, "passed")?)
        && py::eq(py::item(&proof, "verifier")?, &json!(c.instance))
        && py::eq(py::item(&proof, "candidate")?, py::item(&m, "candidate")?)
        && py::eq(py::item(&proof, "project")?, py::item(&p, "id")?)
        && expected
            .iter()
            .all(|(k, v)| py::eq(m.get(k).unwrap_or(&Value::Null), v))
        && py::eq(
            py::item(py::item(&m, "rollout")?, "command_digest")?,
            &json!(hashed(&json!([
                py::item(&plan, "deferred")?,
                get(&plan, "execution")?
            ]))?),
        );
    require(proven, "proof_required", "")?;
    let rules_list = list(&rules)?;
    let done = list(py::item(&row, "runs")?)?.len();
    let rule = rules_list
        .get(done)
        .ok_or_else(|| Error::raised("IndexError"))?
        .clone();
    let mut cmd = None;
    for x in list(py::item(&plan, "deferred")?)? {
        if py::eq(py::item(x, "id")?, &rule) {
            cmd = Some(x.clone());
            break;
        }
    }
    let runnable = cmd.as_ref().is_some_and(|x| {
        x.as_object()
            .is_some_and(|k| !k.contains_key("components") && !k.contains_key("compare_paths"))
    });
    require(runnable, "invalid_post_deploy", "")?;
    let cmd = cmd.expect("command");
    let holder = uid();
    let deadline = now() + assurance_lease_seconds(&p)?;
    let lease_data = py::merge(
        &row,
        json!({"state": "running", "holder": holder, "check": rule, "expires": deadline, "started": now()}),
    );
    let lease = put(c, "post_deploy", &rid_text, lease_data, None)?;
    c.unlock()?;
    let artifact = c
        .home
        .join("artifacts")
        .join(py::str(py::item(&m, "artifact")?));
    let outcome = execution_run(c, &plan, &artifact, py::item(&p, "policy")?, &cmd)
        .and_then(|test| Ok((judge(&test, &rule, &cmd)?, test)));
    c.lock()?;
    let (mut state, mut test) = match outcome {
        Ok(done) => done,
        Err(exc) if check_failure(&exc) => {
            let reason = match &exc.exception {
                Some(name) => name.clone(),
                None => exc.code.clone(),
            };
            ("unavailable".to_string(), json!({"reason": reason}))
        }
        Err(exc) => return Err(exc),
    };
    let saved = c.need("post_deploy", &rid_text)?;
    if !py::eq(get(&saved, "holder")?, &json!(holder)) {
        return Ok(saved);
    }
    r = c.need_id("release", rid)?;
    let still = current(c, &r, false).and_then(|_| {
        require(
            compare(py::item(&saved, "expires")?, &json!(now()))? == Ordering::Greater,
            "lease_expired",
            "",
        )
    });
    match still {
        Ok(()) => {}
        Err(exc) if py::is_error(&exc) => {
            state = "superseded".into();
            test = json!({"reason": exc.code});
        }
        Err(exc) => return Err(exc),
    }
    let log = match get(&test, "log")? {
        Value::Null if test.get("log").is_none() => String::new(),
        Value::String(s) => s.clone(),
        _ => return Err(Error::raised("AttributeError")),
    };
    let mut evidence = Map::new();
    for k in [
        "expected",
        "observed",
        "passed_cases",
        "missing",
        "controls",
        "test_digest",
        "elapsed",
        "adapter",
    ] {
        if let Some(v) = test.get(k) {
            evidence.insert(k.into(), v.clone());
        }
    }
    let result = json!({
        "rule": rule, "state": state, "started": py::item(&lease, "started")?, "finished": now(),
        "release": rid, "artifact": py::item(&m, "artifact")?, "rc": get(&test, "rc")?,
        "reason": get(&test, "reason")?, "log_ref": c.blob(log.as_bytes())?,
        "execution": get(&test, "execution")?, "evidence": evidence,
    });
    let mut runs = list(py::item(&lease, "runs")?)?.clone();
    runs.push(result);
    let next_state = if state == "passed" && runs.len() < rules_list.len() {
        "pending".to_string()
    } else {
        state.clone()
    };
    let saved = put(
        c,
        "post_deploy",
        &rid_text,
        py::merge(
            &lease,
            json!({"state": next_state, "holder": null, "expires": 0, "runs": runs}),
        ),
        None,
    )?;
    if state == "superseded"
        && (!one_of(py::item(&r, "state")?, &["canary", "paused"])
            || py::truthy(get(&r, "restoring")?))
    {
        return Ok(saved);
    }
    let rule_key = rule
        .as_str()
        .ok_or_else(|| Error::new(FALLBACK, "non-text rule"))?;
    let deferral = py::slice(&hashed(&json!([rid, rule]))?, None, Some(32));
    let row = c.need("deferral", &deferral)?;
    if state == "passed" {
        assurance_clear(c, &[row], "post_deploy")?;
        return Ok(saved);
    }
    if state == "failed" {
        // A failure with no passing predecessor warrants withdrawal, but not causal attribution.
        let prior = c.need_id("release", py::item(&m, "previous")?)?;
        if recorded_pass(c, &prior, &cmd)? {
            assurance_escape(c, &p, rule_key, &r, &row, &saved)?;
        }
    }
    delivery_rollback(c, &r, &format!("post-deploy {state}: {rule_key}"), false)?;
    Ok(saved)
}

/// The state a post-deploy run earns, evaluated lazily as Python's `or` chain is.
fn judge(test: &Value, rule: &Value, cmd: &Value) -> Result<String, Error> {
    let observed_state = py::item(test, "state")?;
    let state = if one_of(observed_state, &["passed", "failed"]) {
        observed_state.as_str().unwrap_or_default().to_string()
    } else {
        "unavailable".to_string()
    };
    let inconsistent = !py::eq(py::item(test, "rule")?, rule)
        || (state == "passed"
            && (py::truthy(py::item(test, "missing")?)
                || !py::eq(py::item(test, "rc")?, &json!(0))
                || {
                    let observed = py::item(test, "observed")?;
                    !(observed.is_i64() || observed.is_u64())
                }
                || {
                    let one = json!(1);
                    let minimum = py::get(cmd, "minimum", &one)?;
                    let floor = if compare(&one, minimum)? == Ordering::Less {
                        minimum
                    } else {
                        &one
                    };
                    compare(py::item(test, "observed")?, floor)? == Ordering::Less
                }
                || {
                    let mut seen: Vec<&Value> = Vec::new();
                    for case in list(py::item(test, "passed_cases")?)? {
                        if case.is_array() || case.is_object() {
                            return Err(Error::raised("TypeError"));
                        }
                        if !seen.iter().any(|s| py::eq(s, case)) {
                            seen.push(case);
                        }
                    }
                    !py::eq(py::item(test, "observed")?, &json!(seen.len()))
                }));
    Ok(if inconsistent {
        "unavailable".to_string()
    } else {
        state
    })
}

/// Only releases still referenced by a deployment can need recovery.
pub fn watching(c: &Store) -> Result<Vec<Value>, Error> {
    let mut stmt = c
        .db()
        .prepare(
            "SELECT r.id FROM records d CROSS JOIN records r ON r.kind='release' AND \
             r.id=coalesce(json_extract(d.data,'$.pending'),json_extract(d.data,'$.active')) \
             WHERE d.kind='deployment' AND (json_extract(d.data,'$.pending') IS NOT NULL \
             OR json_extract(r.data,'$.restoring') IS NOT NULL)",
        )
        .map_err(|e| Error::new("storage", e.to_string()))?;
    let ids = stmt
        .query_map([], |row| row.get::<_, rusqlite::types::Value>(0))
        .map_err(|e| Error::new("storage", e.to_string()))?;
    let mut out = Vec::new();
    for id in ids {
        out.push(
            match id.map_err(|e| Error::new("storage", e.to_string()))? {
                rusqlite::types::Value::Text(s) => Value::String(s),
                rusqlite::types::Value::Null => Value::Null,
                rusqlite::types::Value::Integer(i) => json!(i),
                _ => return Err(Error::new(FALLBACK, "unusual release id")),
            },
        );
    }
    Ok(out)
}

fn wake(c: &mut Store, deadline: &Value) -> Result<(), Error> {
    match deadline.as_i64() {
        Some(d) if !deadline.is_f64() => {
            c.wake_by(d);
            Ok(())
        }
        _ => Err(Error::new(FALLBACK, "non-integer deadline")),
    }
}

/// At most one step a tick. Do not let another holder's lease starve other projects.
pub fn schedule(c: &mut Store) -> Result<(), Error> {
    for rid in watching(c)? {
        let key = py::str(&rid);
        // `Ok(true)`: it took its step, so this tick takes no other.
        if super::faults::apart(c, "release", &key, |c| step(c, &rid))? == Ok(true) {
            return Ok(());
        }
    }
    Ok(())
}

/// One release of `schedule`: whether it took a step.
fn step(c: &mut Store, rid: &Value) -> Result<bool, Error> {
    let r = c.need_id("release", rid)?;
    let m = py::item(&r, "manifest")?;
    if !one_of(py::item(&r, "state")?, &["canary", "paused"]) || !py::truthy(get(m, "rollout")?) {
        return Ok(false);
    }
    wake(c, py::item(py::item(&r, "flag")?, "expires")?)?;
    if py::truthy(get(&r, "restoring")?)
        || !py::truthy(py::item(py::item(m, "rollout")?, "post_deploy")?)
    {
        return Ok(false);
    }
    let saved = c
        .get_id("post_deploy", py::item(&r, "id")?)?
        .unwrap_or(json!({}));
    if FINAL
        .iter()
        .any(|f| is(get(&saved, "state").unwrap_or(&Value::Null), f))
    {
        return Ok(false);
    }
    let zero = json!(0);
    let expires = py::get(&saved, "expires", &zero)?;
    if compare(expires, &json!(now()))? == Ordering::Greater {
        wake(c, py::item(&saved, "expires")?)?;
        return Ok(false);
    }
    let id = py::item(&r, "id")?.clone();
    match run(c, &json!({"release": id})) {
        Ok(result) => {
            if is(py::item(&result, "state")?, "pending") {
                c.wake_by(now());
            }
        }
        Err(exc) if py::is_error(&exc) => {
            c.event(
                "post_deploy.deferred",
                &py::str(&id),
                &json!({"reason": exc.code}),
            )?;
            return Ok(false);
        }
        Err(exc) => return Err(exc),
    }
    Ok(true)
}

pub fn progress(r: &Value, reason: &str, spec: &Value) -> Result<Value, Error> {
    let mut start = json!(now());
    let flag = get(r, "flag")?;
    if py::truthy(flag) {
        let expires = py::item(flag, "expires")?;
        if compare(expires, &start)? == Ordering::Less {
            start = expires.clone();
        }
    }
    let objective = py::item(spec, "rollback_objective_seconds")?;
    Ok(json!({"start": start, "reason": reason, "objective_seconds": objective}))
}

/// Start the clock before a target operation. An interruption must not reset it.
pub fn begin_restore(c: &mut Store, r: &Value, reason: &str) -> Result<Value, Error> {
    if py::truthy(get(r, "restoring")?) {
        return Ok(r.clone());
    }
    let clock = progress(r, reason, py::item(py::item(r, "manifest")?, "rollout")?)?;
    let state = py::item(r, "state")?;
    let state = if is(state, "canary") {
        json!("paused")
    } else {
        state.clone()
    };
    let id = id_of(r)?;
    let saved = put(
        c,
        "release",
        &id,
        py::merge(r, json!({"state": state, "restoring": clock})),
        Some(rev(r)?),
    )?;
    c.checkpoint()?;
    require(
        py::eq(
            py::item(&c.need("release", &id)?, "rev")?,
            py::item(&saved, "rev")?,
        ),
        "stale_release",
        "",
    )?;
    Ok(saved)
}

pub fn restored(r: &Value) -> Result<Value, Error> {
    if !py::truthy(get(r, "restoring")?) {
        return Ok(r.clone());
    }
    let mut r = dict(r)?.clone();
    let progress = r.shift_remove("restoring").expect("restoring");
    let end = now();
    let start = py::item(&progress, "start")?;
    let seconds = match start.as_i64() {
        Some(s) if !start.is_f64() => json!(end - s),
        _ => json!(end as f64 - start.as_f64().ok_or_else(|| Error::raised("TypeError"))?),
    };
    let objective = py::item(&progress, "objective_seconds")?;
    let met = compare(&json!(0), &seconds)? != Ordering::Greater
        && compare(&seconds, objective)? != Ordering::Greater;
    let restoration = py::merge(
        &progress,
        json!({"confirmed": end, "seconds": seconds, "met": met}),
    );
    r.insert("restoration".into(), restoration);
    Ok(Value::Object(r))
}

/// Do not widen exposure after losing the verified fallback.
pub fn check_predecessor(c: &mut Store, release: &Value) -> Result<(), Error> {
    let old = c.need_id(
        "release",
        py::item(py::item(release, "manifest")?, "previous")?,
    )?;
    // Python's `and` chain: each operand is read only when the previous one held.
    let usable = is(py::item(&old, "state")?, "active")
        && !py::truthy(get(&old, "restoring")?)
        && py::eq(py::item(&old, "project")?, py::item(release, "project")?);
    require(usable, "rollback_target_unavailable", "")?;
    let receipt = match delivery_production(c, &old) {
        Ok(receipt) => receipt,
        Err(exc) if py::is_error(&exc) && exc.code == "target_unhealthy" => {
            return Err(Error::new("predecessor_unhealthy", ""));
        }
        Err(exc) => return Err(exc),
    };
    require(
        py::eq(&receipt, py::item(&old, "receipt")?),
        "rollback_target_unavailable",
        "",
    )
}

/// A signed failure can arrive before the canary is even sent.
pub fn before_install(c: &mut Store, release: &Value) -> Result<(), Error> {
    match check_predecessor(c, release) {
        Err(exc) if py::is_error(&exc) => {
            if exc.code == "predecessor_unhealthy" {
                let prior = c.need_id(
                    "release",
                    py::item(py::item(release, "manifest")?, "previous")?,
                )?;
                delivery_rollback(c, &prior, "unhealthy predecessor on readback", true)?;
            }
            // The worker must suspend this ticket even if recovery succeeded.
            Err(exc)
        }
        other => other,
    }
}

/// Recover an acknowledged external effect by readback alone, even on a fresh controller.
pub fn activate_remote(
    c: &mut Store,
    r: &Value,
    observation: &Value,
    reconcile: bool,
) -> Result<Value, Error> {
    let m = py::item(r, "manifest")?.clone();
    let ready = py::truthy(get(&m, "rollout")?)
        && complete(c, r)?
        && py::truthy(get(r, "activating")?) == reconcile;
    require(ready, "promotion_pending", "")?;
    let mut r = r.clone();
    let id = id_of(&r)?;
    if !reconcile {
        let payload = json!({
            "previous": py::item(&m, "previous")?, "release": py::item(&r, "id")?,
            "artifact": py::item(&m, "artifact")?, "expires": py::item(py::item(&r, "flag")?, "expires")?,
            "observation": observation,
        });
        let effect = hashed(&json!([
            c.instance,
            py::item(&r, "project")?,
            "promote",
            payload
        ]))?;
        put(
            c,
            "promotion",
            &effect,
            json!({"project": py::item(&r, "project")?, "payload": payload, "state": "pending"}),
            None,
        )?;
        let expected = rev(&r)?;
        r = put(
            c,
            "release",
            &id,
            py::merge(&r, json!({"activating": effect})),
            Some(expected),
        )?;
        c.checkpoint()?;
    }
    require(
        py::eq(
            py::item(&c.need("release", &id)?, "rev")?,
            py::item(&r, "rev")?,
        ),
        "stale_release",
        "",
    )?;
    let record = c.need_id("promotion", py::item(&r, "activating")?)?;
    // The commit above releases the writer lock. Revalidate after acquiring it
    // again. Only the caller that created this intent knows whether it sent a PUT.
    let mut uncertain = reconcile;
    let attempt = (|| -> Result<(Value, Value), Error> {
        let p = current(c, &r, reconcile)?;
        let cand = c.need_id("candidate", py::item(&m, "candidate")?)?;
        let t = c.need_id("ticket", py::item(&m, "ticket")?)?;
        let (_, reconciliation) = delivery_reconcile(c, &p, &cand, py::item(&m, "previous")?)?;
        require(
            py::eq(&reconciliation, py::item(&m, "reconciliation")?),
            "stale_companion",
            "",
        )?;
        let proof = c.need_id("proof", py::item(&cand, "id")?)?;
        delivery_review_remote(c, &p, &proof)?;
        let payload = py::item(&record, "payload")?;
        let event = c.need_id("observation", py::item(payload, "observation")?)?;
        let rid = py::item(&r, "id")?;
        let fresh = py::eq(py::item(&event, "release")?, rid)
            && py::item(py::item(&event, "sample")?, "healthy")? == &Value::Bool(true)
            && py::eq(py::item(payload, "release")?, rid)
            && py::eq(py::item(&t, "release")?, rid);
        require(fresh, "stale_release", "")?;
        after_checks(c, &r, py::item(&event, "sample")?)?;
        if !reconcile {
            check_predecessor(c, &r)?;
        }
        let target = py::item(py::item(&p, "policy")?, "remote_target")?.clone();
        let receipt = delivery_remote(c, &r, &target, !reconcile, &record, &mut || {
            uncertain = true
        })?;
        Ok((p, receipt))
    })();
    let (_, receipt) = match attempt {
        Ok(done) => done,
        Err(exc) if py::is_error(&exc) => {
            if !uncertain
                && py::eq(
                    py::item(&c.need("release", &id)?, "rev")?,
                    py::item(&r, "rev")?,
                )
            {
                let record_id = id_of(&record)?;
                put(
                    c,
                    "promotion",
                    &record_id,
                    py::merge(&record, json!({"state": "not_sent", "reason": exc.code})),
                    Some(rev(&record)?),
                )?;
                let mut retry = dict(&r)?.clone();
                retry.shift_remove("activating");
                let saved = put(c, "release", &id, Value::Object(retry), Some(rev(&r)?))?;
                if exc.code == "predecessor_unhealthy" {
                    let prior = c.need_id("release", py::item(&m, "previous")?)?;
                    delivery_rollback(c, &prior, "unhealthy predecessor on readback", true)?;
                    return c.need("release", &id);
                }
                if exc.code == "target_unhealthy" {
                    return delivery_rollback(c, &saved, "unhealthy target", false);
                }
                let expires = py::item(py::item(&saved, "flag")?, "expires")?;
                if compare(expires, &json!(now()))? != Ordering::Greater {
                    return delivery_rollback(c, &saved, "expired canary", false);
                }
                c.checkpoint()?;
            }
            return Err(exc);
        }
        Err(exc) => return Err(exc),
    };
    let mut activated = dict(&py::merge(
        &r,
        json!({"state": "active", "exposure": 100, "reason": "healthy cohort"}),
    ))?
    .clone();
    activated
        .shift_remove("activating")
        .ok_or_else(|| Error::raised("KeyError"))?;
    let mut activated = Value::Object(activated);
    let record_id = id_of(&record)?;
    match delivery_production(c, &activated) {
        Ok(production) => activated["receipt"] = production,
        Err(exc) if py::is_error(&exc) && exc.code == "target_unhealthy" => {
            put(
                c,
                "promotion",
                &record_id,
                py::merge(&record, json!({"state": "confirmed", "receipt": receipt})),
                Some(rev(&record)?),
            )?;
            let mut pending = dict(&r)?.clone();
            pending.shift_remove("activating");
            let saved = put(c, "release", &id, Value::Object(pending), Some(rev(&r)?))?;
            return delivery_rollback(c, &saved, "unhealthy promoted target", false);
        }
        Err(exc) => return Err(exc),
    }
    put(
        c,
        "promotion",
        &record_id,
        py::merge(&record, json!({"state": "confirmed", "receipt": receipt})),
        None,
    )?;
    delivery_activate(c, &activated)
}

// Calls into modules that are not ported yet.

fn delivery_serving_policy(policy: &Value) -> Result<Value, Error> {
    super::delivery::serving_policy(policy)
}

fn ops_secret(
    c: &mut Store,
    credential: &Value,
    purpose: &str,
    project: &Value,
) -> Result<Value, Error> {
    super::ops::secret(c, credential, &json!(purpose), project, &Value::Null, false)
        .map(Value::String)
}

fn assurance_stored(c: &mut Store, p: &Value) -> Result<Value, Error> {
    Ok(crate::ops::assurance::stored(c, p)?.unwrap_or(Value::Null))
}

fn assurance_settings_of(c: &mut Store, p: &Value) -> Result<Value, Error> {
    Ok(crate::ops::assurance::settings_of(c, p)?.unwrap_or(Value::Null))
}

fn assurance_approval_valid(p: &Value, entry: &Value) -> Result<bool, Error> {
    crate::ops::assurance::approval_valid(p, entry)
}

fn assurance_lease_seconds(p: &Value) -> Result<i64, Error> {
    crate::ops::assurance::lease_seconds(p)
}

fn assurance_clear(c: &mut Store, rows: &[Value], how: &str) -> Result<Value, Error> {
    Ok(Value::Array(crate::ops::assurance::clear(c, rows, how)?))
}

fn assurance_escape(
    c: &mut Store,
    p: &Value,
    check: &str,
    release: &Value,
    row: &Value,
    trace: &Value,
) -> Result<Value, Error> {
    crate::ops::assurance::escape(c, p, &Value::String(check.into()), release, row, trace)
}

fn work_blockers(c: &mut Store, t: &Value, admit: bool) -> Result<Value, Error> {
    let reasons = super::work::blockers(c, t, admit, &json!("local"), false, None)?;
    Ok(json!(reasons))
}

fn knowledge_pins(c: &mut Store, t: &Value) -> Result<Value, Error> {
    super::knowledge::pins(c, t, None)
}

fn ticket_refinement_fingerprint(t: &Value) -> Result<Value, Error> {
    super::ticket_refinement::fingerprint(t)
}

fn readiness_operations_grant(
    c: &mut Store,
    p: &Value,
    credential: &Value,
    purpose: &str,
) -> Result<Value, Error> {
    Ok(
        super::readiness_operations::grant(c, p, credential, purpose, &Map::new(), None)?
            .unwrap_or(Value::Null),
    )
}

fn delivery_heads(p: &Value) -> Result<Value, Error> {
    super::delivery::heads(p)
}

fn code_review_gate(c: &mut Store, p: &Value, cand: &Value) -> Result<Value, Error> {
    super::code_review::gate(c, p, cand)
}

fn delivery_authenticate(c: &mut Store, release: &Value) -> Result<Value, Error> {
    super::delivery::authenticate(c, release)
        .map(|path| Value::String(path.to_string_lossy().into_owned()))
}

fn delivery_production(c: &mut Store, release: &Value) -> Result<Value, Error> {
    super::delivery::production(c, release, false)
}

fn delivery_rollback(
    c: &mut Store,
    release: &Value,
    reason: &str,
    regression: bool,
) -> Result<Value, Error> {
    super::delivery::rollback(c, release, reason, regression)
}

fn delivery_reconcile(
    c: &mut Store,
    p: &Value,
    cand: &Value,
    previous: &Value,
) -> Result<(Value, Value), Error> {
    let (contributions, reconciliation) = super::delivery::reconcile(c, p, cand, previous, false)?;
    Ok((Value::Array(contributions), reconciliation))
}

fn delivery_review_remote(c: &mut Store, p: &Value, proof: &Value) -> Result<Value, Error> {
    super::delivery::review_remote(c, p, proof).map(|()| Value::Null)
}

fn delivery_remote(
    c: &mut Store,
    release: &Value,
    target: &Value,
    send: bool,
    promotion: &Value,
    before_write: &mut dyn FnMut(),
) -> Result<Value, Error> {
    super::delivery::remote(
        c,
        release,
        target,
        send,
        &Value::Null,
        promotion,
        Some(before_write),
    )
}

fn delivery_activate(c: &mut Store, release: &Value) -> Result<Value, Error> {
    super::delivery::activate(c, release)
}

fn execution_run(
    c: &mut Store,
    plan: &Value,
    artifact: &std::path::Path,
    policy: &Value,
    cmd: &Value,
) -> Result<Value, Error> {
    super::execution::run(c, plan, artifact, policy, cmd, None)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::twin::{Twin, show, timeless};
    use mw_core::canonical;

    fn store_put(c: &Store, kind: &str, id: &str, data: Value) {
        c.put(kind, id, data.as_object().expect("dict"), None)
            .expect("put");
    }

    /// Compare without the times each side stamps on stored rows.
    fn same(got: Value, want: &Value, label: &str) {
        let strip = |mut v: Value| {
            if let Some(ok) = v.get_mut("ok") {
                *ok = timeless(ok.take());
            }
            canonical(&v).expect("json")
        };
        assert_eq!(strip(got), strip(want.clone()), "{label}");
    }

    fn policies() -> Vec<Value> {
        let target = json!({"progressive": true, "origin": "https://o.example", "credential": "a"});
        let observer = json!({"source": "s", "credential": "b"});
        let remote = |t: Value, o: Value| {
            let mut p = json!({"required": [CONTROL], "remote_target": t});
            if !o.is_null() {
                p["telemetry"] = o;
            }
            p
        };
        let with = |base: &Value, k: &str, v: Value| {
            let mut out = base.clone();
            out[k] = v;
            out
        };
        vec![
            json!({}),
            json!({"required": [CONTROL]}),
            json!({"required": ["unit", CONTROL]}),
            json!({"required": ["unit"]}),
            json!({"required": [CONTROL, CONTROL]}),
            json!({"required": CONTROL}),
            json!({"required": "unit"}),
            json!({"required": {CONTROL: 1}}),
            json!({"required": {"x": 1}}),
            json!({"required": 5}),
            json!({"required": null}),
            json!({"checks": [{"id": CONTROL}], "required": []}),
            json!({"remote_checks": [1, {"id": "x"}, {"id": CONTROL}]}),
            json!({"checks": "text", "required": [CONTROL]}),
            json!({"checks": [[CONTROL]], "required": [CONTROL]}),
            remote(target.clone(), observer.clone()),
            remote(target.clone(), json!(null)),
            remote(target.clone(), with(&observer, "credential", json!("a"))),
            remote(target.clone(), with(&observer, "source", json!("  "))),
            remote(target.clone(), with(&observer, "max_age", json!(0))),
            remote(target.clone(), with(&observer, "max_age", json!(3600))),
            remote(target.clone(), with(&observer, "max_age", json!(3601))),
            remote(target.clone(), with(&observer, "max_age", json!(true))),
            remote(target.clone(), with(&observer, "max_age", json!(60.0))),
            remote(with(&target, "progressive", json!(1)), observer.clone()),
            remote(with(&target, "origin", json!(5)), observer.clone()),
            remote(json!("target"), observer.clone()),
            json!({"remote_target": {}, "required": ["unit"]}),
            json!([]),
        ]
    }

    #[test]
    fn enabled_matches_python() {
        let twin = Twin::new();
        let cases = policies();
        let code = format!(
            "import json, delivery_rollout\nfor p in json.loads({:?}):\n    show(delivery_rollout.enabled, p)\n",
            Value::Array(cases.clone()).to_string()
        );
        let want = twin.python(&code);
        assert_eq!(want.len(), cases.len());
        for (p, w) in cases.iter().zip(&want) {
            same(show(enabled(p).map(Value::Bool)), w, &p.to_string());
        }
        assert!(want.iter().any(|w| w["ok"] == json!(true)));
    }

    fn release(id: &str, state: &str, rollout: Value, extra: Value) -> Value {
        let mut r = json!({"id": id, "project": "p1", "state": state,
                           "flag": {"expires": 2_000_000_000},
                           "manifest": {"artifact": "A", "run": "run1", "previous": "rel0"}});
        if !rollout.is_null() {
            r["manifest"]["rollout"] = rollout;
        }
        for (k, v) in extra.as_object().expect("extra") {
            r[k] = v.clone();
        }
        r
    }

    /// Releases watched through deployments, the scheduler, the early checks of `run`, and the
    /// helpers that read recorded proof, all against Python on the same home.
    #[test]
    fn stored_helpers_match_python() {
        let twin = Twin::new();
        let c = twin.store();
        let instance = c.instance.clone();
        let smoke = json!({"post_deploy": ["smoke"], "rollback_objective_seconds": 600});
        let rows = [
            release("rel1", "canary", smoke.clone(), json!({})),
            release(
                "rel2",
                "paused",
                smoke.clone(),
                json!({"restoring": {"start": 1}, "flag": {"expires": 1_900_000_000}}),
            ),
            release("rel3", "active", smoke.clone(), json!({})),
            release("rel4", "canary", json!({"post_deploy": []}), json!({})),
            release("rel5", "canary", smoke.clone(), json!({})),
            release("rel6", "canary", smoke.clone(), json!({})),
            release("rel7", "canary", json!(null), json!({})),
            release("rel8", "active", smoke.clone(), json!({})),
            release("rel9", "canary", smoke.clone(), json!({})),
        ];
        for r in &rows {
            let id = r["id"].as_str().expect("id");
            store_put(&c, "release", id, r.clone());
            if id != "rel8" {
                store_put(&c, "deployment", &format!("d{id}"), json!({"pending": id}));
            }
        }
        store_put(&c, "deployment", "dx", json!({"active": "rel8"}));
        store_put(
            &c,
            "post_deploy",
            "rel5",
            json!({"state": "passed", "artifact": "A",
            "runs": [{"rule": "smoke", "state": "passed"}]}),
        );
        store_put(
            &c,
            "post_deploy",
            "rel6",
            json!({"state": "running", "expires": 2_100_000_000,
            "artifact": "A", "runs": []}),
        );
        store_put(
            &c,
            "verification",
            "run1",
            json!({"passed": true, "verifier": instance,
            "manifest": {"artifact": "A"},
            "plan": {"commands": [{"id": "unit"}], "deferred": [{"id": "smoke"}]},
            "tests": [{"rule": "unit", "state": "passed"}]}),
        );
        store_put(
            &c,
            "verification",
            "run2",
            json!({"passed": true, "verifier": "other",
            "manifest": {"artifact": "A"}, "plan": {"commands": []}, "tests": []}),
        );
        store_put(
            &c,
            "post_deploy",
            "prev",
            json!({"artifact": "A",
            "runs": [{"rule": "smoke", "state": "passed"}, {"rule": "unit", "state": "failed"}]}),
        );
        store_put(
            &c,
            "post_deploy",
            "relC",
            json!({"state": "passed", "artifact": "A",
            "runs": [{"rule": "smoke", "state": "passed"}, {"rule": "x", "state": "failed"}]}),
        );
        c.commit().expect("commit");
        drop(c);

        let previous = |run: &str, artifact: &str| json!({"id": "prev", "manifest": {"run": run, "artifact": artifact}});
        let passes = json!([
            [previous("run1", "A"), {"id": "unit"}],
            [previous("run1", "A"), {"id": "smoke"}],
            [previous("run1", "A"), {"id": "other"}],
            [previous("run1", "B"), {"id": "unit"}],
            [previous("run2", "A"), {"id": "unit"}],
            [previous("missing", "A"), {"id": "unit"}],
        ]);
        let completes = json!([
            release("relC", "canary", smoke.clone(), json!({})),
            release(
                "relC",
                "canary",
                json!({"post_deploy": ["smoke", "x"]}),
                json!({})
            ),
            release("relD", "canary", smoke.clone(), json!({})),
            release("relC", "canary", json!(null), json!({})),
            release("relC", "canary", json!({"post_deploy": []}), json!({})),
        ]);
        let runs = json!([
            {}, {"release": "nope"}, {"release": "rel7"}, {"release": "rel5"},
            {"release": "rel6"}, {"release": "rel1", "x": 1},
        ]);
        let stored = |id: &str| {
            rows.iter()
                .find(|r| r["id"] == json!(id))
                .expect("row")
                .clone()
        };
        let mut activating = stored("rel5");
        activating["activating"] = json!("e1");
        let mut stale = activating.clone();
        stale["rev"] = json!(99);
        let activations = json!([
            [stored("rel7"), false],
            [activating.clone(), false],
            [stored("rel5"), true],
            [stale, true],
        ]);
        let code = format!(
            "import json, delivery_rollout as d\n\
             show(d.watching, Context(home, 'r'))\n\
             for prev, cmd in json.loads({passes:?}):\n    show(d.recorded_pass, Context(home, 'r'), prev, cmd)\n\
             for r in json.loads({completes:?}):\n    show(d.complete, Context(home, 'r'), r)\n\
             for a in json.loads({runs:?}):\n    show(d.run, Context(home, 'r'), a)\n\
             c = Context(home, 'r')\nc.actor = 'agent'\nshow(d.run, c, {{'release': 'rel1'}})\n\
             for r, reconcile in json.loads({activations:?}):\n    c = Context(home, 'r')\n    \
             r = dict(c.need('release', r['id']), **{{k: v for k, v in r.items() if k in ('activating', 'rev')}})\n    \
             show(lambda: d.activate_remote(c, r, reconcile=reconcile))\n    c.close()\n\
             c = Context(home, 'r')\nc.actor = 'agent'\nc.recheck = 10**12\n\
             before = c.db.execute('select max(seq) from events').fetchone()[0]\n\
             show(lambda: d.schedule(c))\n\
             print(json.dumps([c.recheck, [[k, i, a, json.loads(x)['body']] for k, i, a, x in c.db.execute('select kind, id, actor, data from events where seq > ? order by seq', (before,))]]))\n\
             c.close()\n",
            passes = passes.to_string(),
            completes = completes.to_string(),
            runs = runs.to_string(),
            activations = activations.to_string(),
        );
        let want = twin.python(&code);
        let mut want = want.iter();
        let mut next = || want.next().expect("python result").clone();

        let c = twin.store();
        same(show(watching(&c).map(Value::Array)), &next(), "watching");
        drop(c);
        for case in passes.as_array().expect("passes") {
            let c = twin.store();
            same(
                show(recorded_pass(&c, &case[0], &case[1]).map(Value::Bool)),
                &next(),
                &case.to_string(),
            );
        }
        for r in completes.as_array().expect("completes") {
            let c = twin.store();
            same(
                show(complete(&c, r).map(Value::Bool)),
                &next(),
                &r.to_string(),
            );
        }
        for a in runs.as_array().expect("runs") {
            let mut c = twin.store();
            same(show(run(&mut c, a)), &next(), &a.to_string());
        }
        let mut c = twin.store();
        c.actor = "agent".into();
        same(
            show(run(&mut c, &json!({"release": "rel1"}))),
            &next(),
            "denied",
        );
        drop(c);
        for case in activations.as_array().expect("activations") {
            let mut c = twin.store();
            let mut r = c
                .need("release", case[0]["id"].as_str().expect("id"))
                .expect("release");
            for k in ["activating", "rev"] {
                if let Some(v) = case[0].get(k) {
                    r[k] = v.clone();
                }
            }
            let reconcile = case[1] == json!(true);
            same(
                show(activate_remote(&mut c, &r, &Value::Null, reconcile)),
                &next(),
                &case.to_string(),
            );
        }
        let mut c = twin.store();
        c.actor = "agent".into();
        c.recheck = 1_000_000_000_000;
        let before: Option<i64> = c
            .db()
            .query_row("select max(seq) from events", [], |row| row.get(0))
            .expect("seq");
        same(
            show(schedule(&mut c).map(|_| Value::Null)),
            &next(),
            "schedule",
        );
        let mut stmt = c
            .db()
            .prepare("select kind, id, actor, data from events where seq > ? order by seq")
            .expect("events");
        let events: Vec<Value> = stmt
            .query_map([before.unwrap_or(0)], |row| {
                let data: String = row.get(3)?;
                let body = serde_json::from_str::<Value>(&data).expect("event")["body"].clone();
                Ok(json!([
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    body
                ]))
            })
            .expect("events")
            .map(|r| r.expect("event"))
            .collect();
        drop(stmt);
        let got = json!([c.recheck, events]);
        assert_eq!(got, next(), "schedule effects");
        assert!(
            !got[1].as_array().expect("events").is_empty(),
            "schedule reached run"
        );
    }

    /// `begin_restore` commits: Python and Rust each act on one of two identical releases.
    #[test]
    fn restore_matches_python() {
        let twin = Twin::new();
        let c = twin.store();
        let rollout = json!({"post_deploy": [], "rollback_objective_seconds": 600});
        let pairs = [
            ("canary", json!({"flag": {"expires": 1000}})),
            ("active", json!({"flag": {"expires": 1500}})),
            (
                "paused",
                json!({"restoring": {"start": 5, "reason": "old", "objective_seconds": 1}}),
            ),
        ];
        for (i, (state, extra)) in pairs.iter().enumerate() {
            for side in ["py", "rs"] {
                let id = format!("{side}{i}");
                store_put(
                    &c,
                    "release",
                    &id,
                    release(&id, state, rollout.clone(), extra.clone()),
                );
            }
        }
        c.commit().expect("commit");
        drop(c);
        let code = format!(
            "import delivery_rollout as d\n\
             for i in range({}):\n    c = Context(home, 'r')\n    show(d.begin_restore, c, c.need('release', 'py%d' % i), 'target down')\n",
            pairs.len()
        );
        let want = twin.python(&code);
        for (i, w) in want.iter().enumerate() {
            let mut c = twin.store();
            let r = c.need("release", &format!("rs{i}")).expect("release");
            let got = show(begin_restore(&mut c, &r, "target down"));
            let got = canonical(&got)
                .expect("json")
                .replace(&format!("rs{i}"), &format!("py{i}"));
            same(
                serde_json::from_str(&got).expect("json"),
                w,
                &format!("begin_restore {i}"),
            );
        }
        // `restored` reads the clock: give Python the clock Rust used.
        let cases = json!([
            {"id": "x"},
            {"id": "x", "restoring": {"start": 1000, "reason": "r", "objective_seconds": 60}},
            {"id": "x", "restoring": {"start": 1_767_000_000_000_i64, "reason": "r", "objective_seconds": 60}},
            {"id": "x", "restoring": {"start": 0, "reason": "r", "objective_seconds": 1_000_000_000_000_i64}},
            {"id": "x", "restoring": null},
        ]);
        let code = format!(
            "import json, delivery_rollout as d\nfor r in json.loads({:?}):\n    show(d.restored, r)\n",
            cases.to_string()
        );
        loop {
            let clock = now();
            let got: Vec<Value> = cases
                .as_array()
                .expect("cases")
                .iter()
                .map(|r| show(restored(r)))
                .collect();
            if now() != clock {
                continue;
            }
            let want = twin.python_at(&code, clock);
            for (i, (g, w)) in got.iter().zip(&want).enumerate() {
                same(g.clone(), w, &format!("restored {i}"));
            }
            assert_eq!(got.len(), want.len());
            break;
        }
    }

    /// The freshness rule for promotion samples, the restore clock and the predecessor checks
    /// that refuse before any target read, against Python on the same home.
    #[test]
    fn predecessor_and_freshness_match_python() {
        let twin = Twin::new();
        let c = twin.store();
        store_put(
            &c,
            "post_deploy",
            "e1",
            json!({"runs": [{"finished": 150}, {"finished": 120}]}),
        );
        store_put(
            &c,
            "post_deploy",
            "e2",
            json!({"runs": [{"finished": 150}, {"rule": "x"}]}),
        );
        store_put(&c, "post_deploy", "e3", json!({"runs": []}));
        let old = |state: &str, project: &str, extra: Value| {
            let mut r = json!({"project": project, "state": state, "receipt": "R",
                               "manifest": {"artifact": "A"}});
            for (k, v) in extra.as_object().expect("extra") {
                r[k] = v.clone();
            }
            r
        };
        store_put(&c, "release", "p-retired", old("retired", "p1", json!({})));
        store_put(
            &c,
            "release",
            "p-restoring",
            old("active", "p1", json!({"restoring": {"start": 1}})),
        );
        store_put(&c, "release", "p-other", old("active", "p2", json!({})));
        store_put(
            &c,
            "release",
            "p-empty",
            old("active", "p1", json!({"restoring": {}})),
        );
        c.commit().expect("commit");
        drop(c);

        let fresh = json!([
            [{"id": "e1", "exposed_at": 100}, {"at": 151}],
            [{"id": "e1", "exposed_at": 100}, {"at": 150}],
            [{"id": "e1", "exposed_at": 200}, {"at": 199}],
            [{"id": "e1", "exposed_at": 200}, {"at": 201}],
            [{"id": "e1", "exposed_at": 100}, {"at": 151.0}],
            [{"id": "e1", "exposed_at": 100}, {"at": true}],
            [{"id": "e1", "exposed_at": 100}, {"at": "151"}],
            [{"id": "e1", "exposed_at": 100}, {}],
            [{"id": "e1", "exposed_at": 100}, []],
            [{"id": "e1"}, {"at": 151}],
            [{"id": "e2", "exposed_at": 100}, {"at": 151}],
            [{"id": "e3", "exposed_at": 100.5}, {"at": 101}],
            [{"id": "e3", "exposed_at": 100.5}, {"at": 100}],
            [{"id": "none", "exposed_at": 100}, {"at": 101}],
            [{"id": "e3", "exposed_at": "100"}, {"at": 101}],
        ]);
        let clocks = json!([
            [{"flag": {"expires": 5}}, {"rollback_objective_seconds": 60}],
            [{"flag": {"expires": 5.5}}, {"rollback_objective_seconds": 60.0}],
            [{"flag": {"expires": 5}}, {}],
            // An empty flag starts the clock now (real time in a twin); only the error is compared.
            [{"flag": {}}, {}],
        ]);
        let predecessors = json!([
            {"project": "p1", "manifest": {"previous": "p-retired"}},
            {"project": "p1", "manifest": {"previous": "p-restoring"}},
            {"project": "p1", "manifest": {"previous": "p-other"}},
            {"project": "p3", "manifest": {"previous": "p-empty"}},
            {"project": "p1", "manifest": {"previous": "p-missing"}},
            {"project": "p1", "manifest": {}},
            {"manifest": {"previous": "p-other"}},
        ]);
        let code = format!(
            "import json, delivery_rollout as d\n\
             for r, sample in json.loads({fresh:?}):\n    show(d.after_checks, Context(home, 'r'), r, sample)\n\
             for r, spec in json.loads({clocks:?}):\n    show(d.progress, r, 'target down', spec)\n\
             for r in json.loads({predecessors:?}):\n    show(d.check_predecessor, Context(home, 'r'), r)\n    \
             show(d.before_install, Context(home, 'r'), r)\n",
            fresh = fresh.to_string(),
            clocks = clocks.to_string(),
            predecessors = predecessors.to_string(),
        );
        let want = twin.python(&code);
        let mut want = want.iter();
        let mut next = || want.next().expect("python result").clone();
        let mut fresh_seen = vec![];
        for case in fresh.as_array().expect("fresh") {
            let c = twin.store();
            let got = show(after_checks(&c, &case[0], &case[1]).map(|_| Value::Null));
            let w = next();
            fresh_seen.push(w["ok"].is_null() && w.get("ok").is_some());
            same(got, &w, &case.to_string());
        }
        assert!(fresh_seen.iter().any(|ok| *ok) && fresh_seen.iter().any(|ok| !ok));
        for case in clocks.as_array().expect("clocks") {
            same(
                show(progress(&case[0], "target down", &case[1])),
                &next(),
                &case.to_string(),
            );
        }
        for r in predecessors.as_array().expect("predecessors") {
            let mut c = twin.store();
            same(
                show(check_predecessor(&mut c, r).map(|_| Value::Null)),
                &next(),
                &r.to_string(),
            );
            drop(c);
            let mut c = twin.store();
            same(
                show(before_install(&mut c, r).map(|_| Value::Null)),
                &next(),
                &r.to_string(),
            );
        }
    }
}
