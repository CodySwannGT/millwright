//! `engine/check_placement.py`: prospective, shadow-only decisions. No prediction is an input to
//! check or release selection. A helper module: `assurance` owns `check.predict` and
//! `check.calibration`, `delivery` calls `bind` and `worker_transfer` calls `advertised` and
//! `returned`.
//!
//! Dependency: `rusqlite` (=0.44.0, the version mw-store binds) for its direct SQL queries.

use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Store, now, require};
use rusqlite::OptionalExtension;
use serde_json::{Map, Value, json};

/// `assurance.MODES`. A copy until `assurance` is ported; a test keeps it equal.
pub const MODES: [&str; 3] = ["blocking", "periodic", "post_deploy"];

fn hashed(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn canon(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

/// A Python value bound as an sqlite3 parameter.
pub(crate) fn param(v: &Value) -> Result<rusqlite::types::Value, Error> {
    use rusqlite::types::Value as Sql;
    Ok(match v {
        Value::Null => Sql::Null,
        Value::Bool(b) => Sql::Integer(i64::from(*b)),
        Value::Number(n) => match (n.as_i64(), n.as_f64()) {
            (Some(i), _) => Sql::Integer(i),
            (None, Some(f)) if !n.is_u64() => Sql::Real(f),
            _ => return Err(Error::raised("OverflowError")),
        },
        Value::String(s) => Sql::Text(s.clone()),
        _ => return Err(Error::raised("ProgrammingError")),
    })
}

fn sql(e: rusqlite::Error) -> Error {
    Error::new("storage", e.to_string())
}

/// Use the actual ticket's command selection, without running checks or exposing arguments.
pub fn advertised(c: &mut Store, project: &Value, ticket: &Value) -> Result<Value, Error> {
    let mut spec = delivery_command_plan(py::item(project, "policy")?)?;
    // File contents affect document check arguments, never the control's identity.
    if let Err(exc) = delivery_bind_commands(c, project, ticket, &json!({}), &mut spec) {
        if !py::is_error(&exc) {
            return Err(exc);
        }
        c.event(
            "prediction.unavailable",
            &py::str(py::item(ticket, "id")?),
            &json!({"reason": exc.code}),
        )?;
        return Ok(json!([]));
    }
    let mut ids: Vec<Value> = py::item(&spec, "commands")?
        .as_array()
        .ok_or_else(|| Error::raised("TypeError"))?
        .iter()
        .map(|cmd| py::item(cmd, "id").cloned())
        .collect::<Result<_, _>>()?;
    sorted(&mut ids)?;
    Ok(Value::Array(ids))
}

/// `sorted(values)` for keys Python can order; anything else goes to Python.
fn sorted(values: &mut [Value]) -> Result<(), Error> {
    let strings = values.iter().all(Value::is_string);
    let numbers = values.iter().all(|v| v.is_number() || v.is_boolean());
    require(strings || numbers, FALLBACK, "unordered values")?;
    py::sort_by_key(values, Value::clone);
    Ok(())
}

/// Reject an already tested tree even under a fresh commit or different ticket.
pub fn duplicate(c: &Store, cand: &Value) -> Result<bool, Error> {
    let project = param(py::item(cand, "project")?)?;
    let pins = rusqlite::types::Value::Text(canon(py::item(cand, "pins")?)?);
    let existing: Option<i64> = c
        .db()
        .query_row(
            "SELECT 1 FROM records a WHERE a.kind='candidate' AND json_extract(a.data,'$.project')=? \
             AND (a.id=? OR json_extract(a.data,'$.source_tree')=? OR json_extract(a.data,'$.pins')=?) \
             AND EXISTS (SELECT 1 FROM records b WHERE b.kind IN ('proof','check_prediction') AND b.id=a.id) LIMIT 1",
            rusqlite::params![
                project,
                param(py::item(cand, "id")?)?,
                param(cand.get("source_tree").unwrap_or(&Value::Null))?,
                pins,
            ],
            |r| r.get(0),
        )
        .optional()
        .map_err(sql)?;
    if existing.is_some() {
        return Ok(true);
    }
    let baseline: Option<i64> = c
        .db()
        .query_row(
            "SELECT 1 FROM records WHERE kind='check_baseline' AND json_extract(data,'$.project')=? \
             AND json_extract(data,'$.pins')=? LIMIT 1",
            rusqlite::params![project, pins],
            |r| r.get(0),
        )
        .optional()
        .map_err(sql)?;
    Ok(baseline.is_some())
}

pub fn preview(c: &mut Store, cand: &Value) -> Result<Value, Error> {
    require(!duplicate(c, cand)?, "results_known", "")?;
    let (t, p, spec, manifest, _, key) = delivery_preflight(c, cand)?;
    let attempt = c.need_id("attempt", py::item(cand, "attempt")?)?;
    let profile = py::item(py::item(&attempt, "route")?, "profile")?.clone();
    let impact = if assurance_changed(cand)?.is_null() {
        "unknown"
    } else {
        "known"
    };
    let empty = json!({});
    let placement = py::get(&spec, "assurance", &empty)?;
    let rollout = py::get(&manifest, "rollout", &empty)?;
    let mut checks = Map::new();
    // The live plan already covers companion acceptance, uncertainty, debt, obligations and escapes.
    // Only an earlier check can be proposed within that limit. Record every veto for evaluation.
    let mut commands: Vec<Value> = list(py::item(&spec, "commands")?)?.to_vec();
    commands.extend(
        list(py::get_or(&spec, "deferred", &json!([])))?
            .iter()
            .cloned(),
    );
    let none = json!([]);
    for cmd in &commands {
        let rule = py::item(cmd, "id")?;
        let Some(rule_key) = rule.as_str() else {
            return Err(Error::new(FALLBACK, "non-text check id"));
        };
        let mut live = "blocking";
        let mut allowed = vec![json!(live)];
        if py::contains(py::get(placement, "deferred", &none)?, rule) {
            live = if py::contains(py::get(rollout, "post_deploy", &none)?, rule) {
                "post_deploy"
            } else {
                "periodic"
            };
            if impact == "known" && !py::truthy(py::get_or(&spec, "conflicts", &Value::Null)) {
                let keys = cmd
                    .as_object()
                    .ok_or_else(|| Error::raised("AttributeError"))?;
                if py::truthy(rollout)
                    && !py::truthy(py::get_or(cmd, "builtin", &Value::Null))
                    && !keys.contains_key("components")
                    && !keys.contains_key("compare_paths")
                {
                    allowed.push(json!("post_deploy"));
                }
                if live == "periodic" {
                    allowed.push(json!("periodic"));
                }
            }
        }
        let default = json!(["default_blocking"]);
        let reasons = py::get(py::get(placement, "reasons", &empty)?, rule_key, &default)?;
        checks.insert(
            rule_key.to_string(),
            json!({"live": live, "allowed": allowed, "command": hashed(cmd)?, "reasons": reasons}),
        );
    }
    require(!checks.is_empty(), "no_predictable_checks", "")?;
    let scope = json!({
        "project": py::item(&p, "id")?, "project_revision": py::item(&p, "rev")?,
        "ticket": py::item(&t, "id")?, "attempt": py::item(cand, "attempt")?,
        "candidate": py::item(cand, "id")?, "pins": py::item(cand, "pins")?,
        "tree": cand.get("source_tree").cloned().unwrap_or(Value::Null), "key": key,
        "profile": profile, "checks": checks.clone(), "impact": impact,
        "risk": t.get("risk").cloned().unwrap_or(Value::Null),
        "tier": placement.get("tier").cloned().unwrap_or(Value::Null),
        "approval": placement.get("approval").cloned().unwrap_or(Value::Null),
        "mode": "shadow", "version": 1,
    });
    let sealed = hashed(&scope)?;
    Ok(py::merge(&scope, json!({"scope": sealed})))
}

fn list(v: &Value) -> Result<&Vec<Value>, Error> {
    v.as_array()
        .ok_or_else(|| Error::new(FALLBACK, "iterable other than a list"))
}

/// `type(n) in (int, float) and 0 <= n <= maximum`.
pub fn bounded(n: &Value, maximum: i64) -> bool {
    match n {
        Value::Number(x) => match (x.as_i64(), x.as_u64(), x.as_f64()) {
            (Some(i), _, _) => 0 <= i && i <= maximum,
            (None, Some(_), _) => false,
            (_, _, Some(f)) => 0.0 <= f && f <= maximum as f64,
            _ => false,
        },
        _ => false,
    }
}

pub fn validate(choices: &Value, checks: &Value) -> Result<(), Error> {
    let same_keys = match (choices, checks) {
        (Value::Object(a), Value::Object(b)) => {
            a.len() == b.len() && a.keys().all(|k| b.contains_key(k))
        }
        (Value::Object(_), _) => return Err(Error::raised("AttributeError")),
        _ => false,
    };
    require(same_keys, "prediction_coverage", "")?;
    for item in choices.as_object().into_iter().flat_map(Map::values) {
        let ok = item.as_object().is_some_and(|m| {
            m.len() == 4
                && ["mode", "risk", "uncertainty", "seconds"]
                    .iter()
                    .all(|k| m.contains_key(*k))
                && MODES.iter().any(|mode| py::eq(&m["mode"], &json!(mode)))
                && bounded(&m["risk"], 1)
                && bounded(&m["uncertainty"], 1)
                && bounded(&m["seconds"], 86400)
        });
        require(ok, "invalid_prediction", "")?;
    }
    Ok(())
}

pub fn record(c: &mut Store, plan: &Value, choices: &Value) -> Result<Value, Error> {
    validate(choices, py::item(plan, "checks")?)?;
    let mut effective = Map::new();
    for (rule, item) in choices.as_object().into_iter().flatten() {
        let mode = py::item(item, "mode")?;
        let allowed = py::item(py::item(py::item(plan, "checks")?, rule)?, "allowed")?;
        let chosen = if py::contains(allowed, mode) {
            mode.clone()
        } else {
            json!("blocking")
        };
        effective.insert(rule.clone(), chosen);
    }
    let data = py::merge(
        plan,
        json!({"choices": choices, "effective": effective, "actor": c.actor, "role": c.role, "recorded": now()}),
    );
    let id = py::item(plan, "candidate")?
        .as_str()
        .ok_or_else(|| Error::new(FALLBACK, "non-text candidate"))?
        .to_string();
    c.put(
        "check_prediction",
        &id,
        data.as_object().expect("dict"),
        Some(0),
    )
}

/// One optional preview, then one immutable proposal bound to those exact inputs.
pub fn predict(c: &mut Store, a: &Value) -> Result<Value, Error> {
    require(c.role == c.actor && c.actor == "owner", "denied", "")?;
    let keys: Vec<&str> = a
        .as_object()
        .map(|m| m.keys().map(String::as_str).collect())
        .unwrap_or_default();
    let mut sorted_keys = keys.clone();
    sorted_keys.sort();
    require(
        sorted_keys == ["candidate"] || sorted_keys == ["candidate", "choices", "scope"],
        "invalid_prediction",
        "",
    )?;
    let cand = c.need_id("candidate", &a["candidate"])?;
    let previous = c.get_id("check_prediction", py::item(&cand, "id")?)?;
    if let Some(previous) = previous.filter(py::truthy) {
        if a.get("choices").is_some() {
            let sealed = py::eq(py::item(&previous, "actor")?, &json!(c.actor))
                && py::eq(py::item(&previous, "role")?, &json!(c.role))
                && py::eq(py::item(&previous, "scope")?, &a["scope"])
                && canon(py::item(&previous, "choices")?)? == canon(&a["choices"])?;
            require(sealed, "prediction_sealed", "")?;
        }
        return Ok(previous);
    }
    let plan = preview(c, &cand)?;
    if a.get("choices").is_none() {
        return Ok(plan);
    }
    require(
        py::eq(py::item(&plan, "scope")?, &a["scope"]),
        "prediction_changed",
        "",
    )?;
    record(c, &plan, &a["choices"])
}

/// Called only after worker.return has accepted this exact lease, patch and returned tree.
pub fn returned(c: &mut Store, cand: &Value, choices: &Value) -> Result<Value, Error> {
    let allowed = c.role == "worker" && {
        let attempt = c.need_id("attempt", py::item(cand, "attempt")?)?;
        py::eq(py::item(&attempt, "worker")?, &json!(c.actor))
    };
    require(allowed, "denied", "")?;
    let outcome = preview(c, cand).and_then(|plan| record(c, &plan, choices));
    match outcome {
        Ok(_) => Ok(json!("recorded")),
        Err(exc) if py::is_error(&exc) => {
            // The recommendation is optional. Never lose the submitted patch on a bad forecast.
            c.event(
                "prediction.rejected",
                &py::str(py::item(cand, "id")?),
                &json!({"reason": exc.code}),
            )?;
            Ok(json!("rejected"))
        }
        Err(exc) => Err(exc),
    }
}

/// Pin the first run before the writer unlocks. A fresh retry cannot improve the score.
pub fn bind(c: &mut Store, run: &Value, old: &Value) -> Result<(), Error> {
    let cid = py::item(run, "candidate")?;
    let row = c.get_id("check_prediction", cid)?;
    if let Some(row) = row.filter(py::truthy)
        && !c
            .get_id("prediction_trial", cid)?
            .as_ref()
            .is_some_and(py::truthy)
    {
        let same = !py::truthy(old)
            && py::eq(py::item(&row, "key")?, py::item(run, "key")?)
            && py::eq(py::item(&row, "project")?, py::item(run, "project")?);
        let data = json!({
            "project": py::item(run, "project")?, "scope": py::item(&row, "scope")?,
            "run": py::item(run, "run")?, "state": if same { "matched" } else { "superseded" },
        });
        let id = cid
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "non-text candidate"))?;
        c.put(
            "prediction_trial",
            id,
            data.as_object().expect("dict"),
            Some(0),
        )?;
    }
    Ok(())
}

pub fn rows(c: &Store, kind: &str, project: &Value) -> Result<Vec<Value>, Error> {
    let mut stmt = c
        .db()
        .prepare(
            "SELECT data FROM records WHERE kind=? AND json_extract(data,'$.project')=? ORDER BY rowid",
        )
        .map_err(sql)?;
    let found = stmt
        .query_map(rusqlite::params![kind, param(project)?], |r| {
            r.get::<_, String>(0)
        })
        .map_err(sql)?;
    found
        .map(|raw| mw_store::stored(&raw.map_err(sql)?))
        .collect()
}

/// A reused pass, an incomplete adapter and a broken evidence reference earn no credit.
pub fn measured(c: &Store, observation: Option<&Value>) -> Result<(&'static str, Value), Error> {
    let Some(observation) = observation else {
        return Ok(("unobserved", Value::Null));
    };
    let get = |v: &Value, k: &str| -> Result<Value, Error> {
        match v {
            Value::Object(m) => Ok(m.get(k).cloned().unwrap_or(Value::Null)),
            _ => Err(Error::raised("AttributeError")),
        }
    };
    if !observation.is_object() {
        return Ok(("unavailable", Value::Null));
    }
    if py::truthy(&get(observation, "cached")?) {
        return Ok(("cached", Value::Null));
    }
    let readable = match observation.get("log_ref") {
        Some(Value::String(h)) => c.read_artifact(h).is_ok(),
        _ => false,
    };
    if !readable {
        return Ok(("unavailable", Value::Null));
    }
    let state = get(observation, "state")?;
    let evidence = observation.get("evidence").unwrap_or(observation);
    if !evidence.is_object() {
        return Ok(("unavailable", Value::Null));
    }
    let mut seconds = get(evidence, "elapsed")?;
    if !bounded(&seconds, 86400) {
        seconds = Value::Null;
    }
    let rc = get(observation, "rc")?;
    let observed = get(evidence, "observed")?;
    // `type(x) is int and x > 0`: serde_json also calls 0 a u64, so only integers beyond i64 count
    // through the u64 branch.
    let positive_int = |v: &Value| v.as_i64().map_or_else(|| v.is_u64(), |i| i > 0);
    if state == json!("passed")
        && rc.as_u64() == Some(0)
        && positive_int(&observed)
        && py::eq(&get(evidence, "missing")?, &json!([]))
    {
        return Ok(("passed", seconds));
    }
    if state == json!("failed")
        && positive_int(&rc)
        && ![125, 126, 127].iter().any(|n| rc == json!(n))
    {
        return Ok(("failed", seconds));
    }
    Ok(("unavailable", Value::Null))
}

/// Preserve order even when the first matching check is incomplete.
/// None means no observation. An empty object is an unavailable observation.
fn first(runs: &Value, rule: &str, identity: &[(&str, &Value)]) -> Option<Value> {
    let Some(runs) = runs.as_array() else {
        return Some(json!({}));
    };
    for test in runs {
        let name = py::get_or(test, "rule", &Value::Null);
        if !test.is_object() || !py::truthy(name) {
            return Some(json!({}));
        }
        if name == rule {
            if identity
                .iter()
                .any(|(key, value)| !py::eq(py::get_or(test, key, &Value::Null), value))
            {
                return Some(json!({}));
            }
            return Some(test.clone());
        }
    }
    None
}

fn matches(
    c: &Store,
    row: &Value,
    trial: &Value,
    proof: &Value,
    release: &Value,
) -> Result<bool, Error> {
    let field = |value: &Value, key: &str, expected: &Value| {
        py::eq(py::get_or(value, key, &Value::Null), expected)
    };
    if !field(trial, "state", &json!("matched"))
        || !field(trial, "scope", py::item(row, "scope")?)
        || !field(trial, "project", py::item(row, "project")?)
        || !field(trial, "id", py::item(row, "candidate")?)
        || !field(proof, "id", py::item(trial, "run")?)
        || !field(proof, "run", py::item(trial, "run")?)
        || !field(proof, "key", py::item(row, "key")?)
        || !field(proof, "verifier", &json!(c.instance))
    {
        return Ok(false);
    }
    for k in ["candidate", "ticket", "project"] {
        if !field(proof, k, py::item(row, k)?) {
            return Ok(false);
        }
    }
    if !py::truthy(py::get_or(proof, "tests", &Value::Null)) && !py::truthy(release) {
        return Ok(true);
    }
    let manifest = py::get_or(proof, "manifest", &Value::Null);
    let identity = ["candidate", "project", "ticket", "pins"];
    if !manifest.is_object() {
        return Ok(false);
    }
    for k in identity {
        if !field(manifest, k, py::item(row, k)?) {
            return Ok(false);
        }
    }
    if py::truthy(release) {
        let signed = py::item(release, "manifest")?;
        if proof.get("passed") != Some(&Value::Bool(true))
            || !field(signed, "run", py::item(trial, "run")?)
            || !field(signed, "verifier", &json!(c.instance))
            || !py::truthy(py::get_or(manifest, "artifact", &Value::Null))
        {
            return Ok(false);
        }
        for k in identity.into_iter().chain(["artifact"]) {
            if !field(signed, k, py::item(manifest, k)?) {
                return Ok(false);
            }
        }
    }
    Ok(true)
}

pub fn observation(
    c: &Store,
    row: &Value,
    rule: &str,
    proof: &Value,
    release: &Value,
    traces: &[Value],
) -> Result<Option<Value>, Error> {
    let rule_v = json!(rule);
    let live = py::item(py::item(py::item(row, "checks")?, rule)?, "live")?;
    if live == "blocking" {
        let test = first(py::get_or(proof, "tests", &json!([])), rule, &[]);
        if let Some(item) = test.as_ref().filter(|it| py::truthy(it)) {
            let log = py::get_or(item, "log_ref", &Value::Null);
            if !proof
                .get("evidence")
                .and_then(Value::as_array)
                .is_some_and(|a| a.iter().any(|h| py::eq(h, log)))
            {
                return Ok(Some(json!({})));
            }
        }
        return Ok(test);
    }
    if !py::truthy(release) || !py::truthy(py::item(proof, "passed")?) {
        return Ok(None);
    }
    let release_id = py::item(release, "id")?;
    if py::eq(live, &json!("post_deploy")) {
        let result = c.get_id("post_deploy", release_id)?.unwrap_or(json!({}));
        if !py::truthy(&result) {
            return Ok(None);
        }
        let artifact = py::item(py::item(proof, "manifest")?, "artifact")?;
        // Python's `or` chain reads row["project"] only after the release matches.
        let field =
            |key: &str, value: &Value| py::eq(py::get_or(&result, key, &Value::Null), value);
        if !field("id", release_id)
            || !field("project", py::item(row, "project")?)
            || !field("artifact", artifact)
        {
            return Ok(Some(json!({})));
        }
        return Ok(first(
            py::get_or(&result, "runs", &Value::Null),
            rule,
            &[("release", release_id), ("artifact", artifact)],
        ));
    }
    // Only a direct observation of these pins using this original check is comparable.
    for trace in traces {
        if !py::eq(py::item(trace, "check")?, &rule_v)
            || !py::eq(
                py::item(trace, "revision")?,
                py::item(row, "project_revision")?,
            )
            || py::eq(py::item(trace, "state")?, &json!("running"))
            || py::eq(
                py::get_or(trace, "outcome", &Value::Null),
                &json!("superseded"),
            )
        {
            continue;
        }
        for test in list(py::item(trace, "runs")?)? {
            if py::eq(py::item(test, "release")?, release_id) {
                let same = py::eq(
                    py::get_or(test, "pins", &Value::Null),
                    py::item(row, "pins")?,
                );
                return Ok(Some(if same { test.clone() } else { json!({}) }));
            }
        }
    }
    Ok(None)
}

/// A Python dict keyed by hashable JSON values: the last equal key wins, unhashable keys raise.
#[derive(Default)]
pub(crate) struct Keyed(Vec<(Value, Value)>);

impl Keyed {
    pub(crate) fn insert(&mut self, key: Value, value: Value) -> Result<(), Error> {
        hashable(&key)?;
        match self.0.iter_mut().find(|(k, _)| py::eq(k, &key)) {
            Some(slot) => slot.1 = value,
            None => self.0.push((key, value)),
        }
        Ok(())
    }
    pub(crate) fn get(&self, key: &Value) -> Result<Option<&Value>, Error> {
        hashable(key)?;
        Ok(self.0.iter().find(|(k, _)| py::eq(k, key)).map(|(_, v)| v))
    }
    pub(crate) fn len(&self) -> usize {
        self.0.len()
    }
}

fn hashable(v: &Value) -> Result<(), Error> {
    match v {
        Value::Object(_) => Err(Error::raised("TypeError")),
        Value::Array(items) => items.iter().try_for_each(hashable_item),
        _ => Ok(()),
    }
}

/// A tuple key's members: lists inside a tuple are unhashable too.
fn hashable_item(v: &Value) -> Result<(), Error> {
    match v {
        Value::Object(_) | Value::Array(_) => Err(Error::raised("TypeError")),
        _ => Ok(()),
    }
}

pub(crate) fn evaluate(
    c: &Store,
    row: &Value,
    releases: &Keyed,
    traces: &[Value],
    escapes: &Keyed,
) -> Result<Vec<Value>, Error> {
    let trial = c
        .get_id("prediction_trial", py::item(row, "candidate")?)?
        .unwrap_or(json!({}));
    let run = py::get_or(&trial, "run", &Value::Null).clone();
    let proof = if py::truthy(&run) {
        c.get_id("verification", &run)?
    } else {
        None
    };
    // `releases.get(run)`: a list or dict run is unhashable.
    if run.is_array() || run.is_object() {
        return Err(Error::raised("TypeError"));
    }
    let mut release = releases.get(&run)?.cloned().unwrap_or(Value::Null);
    let mut reason = None;
    if py::eq(
        py::get_or(&trial, "state", &Value::Null),
        &json!("superseded"),
    ) {
        reason = Some("superseded");
    } else if !proof.as_ref().is_some_and(py::truthy) {
        reason = Some("unobserved");
    } else {
        let p = proof.as_ref().expect("proof");
        if !matches(c, row, &trial, p, &release)? {
            reason = Some("superseded");
        } else {
            let state = py::item(p, "state")?;
            if state == "interrupted" || state == "unavailable" {
                reason = Some("unavailable");
            }
        }
    }
    if reason.is_some() {
        release = Value::Null;
    }
    let choices = py::item(row, "choices")?
        .as_object()
        .ok_or_else(|| Error::raised("AttributeError"))?;
    let mut rules: Vec<(&String, &Value)> = choices.iter().collect();
    rules.sort_by(|a, b| a.0.cmp(b.0));
    let mut out = Vec::new();
    for (rule, item) in rules {
        let (state, seconds) = match reason {
            Some(reason) => (reason, Value::Null),
            None => {
                let seen = observation(
                    c,
                    row,
                    rule,
                    proof.as_ref().expect("proof"),
                    &release,
                    traces,
                )?;
                measured(c, seen.as_ref())?
            }
        };
        let rid = if py::truthy(&release) {
            py::get_or(&release, "id", &Value::Null).clone()
        } else {
            Value::Null
        };
        let escape = escapes
            .get(&json!([rid, rule]))?
            .cloned()
            .unwrap_or(Value::Null);
        out.push(json!({
            "candidate": py::item(row, "candidate")?, "check": rule, "tier": py::item(row, "tier")?,
            "run": run, "release": rid, "forecast": item,
            "effective": py::item(py::item(row, "effective")?, rule)?,
            "live": py::item(py::item(py::item(row, "checks")?, rule)?, "live")?,
            "state": state, "seconds": seconds, "escape": escape,
        }));
    }
    Ok(out)
}

fn number(v: &Value) -> Result<f64, Error> {
    match v {
        Value::Number(n) => n.as_f64().ok_or_else(|| Error::raised("TypeError")),
        Value::Bool(b) => Ok(f64::from(u8::from(*b))),
        _ => Err(Error::raised("TypeError")),
    }
}

fn forecast<'a>(x: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::item(py::item(x, "forecast")?, key)
}

fn state_is(x: &Value, state: &str) -> Result<bool, Error> {
    Ok(py::eq(py::item(x, "state")?, &json!(state)))
}

/// Reliability bins use all sealed choices in the bin as the coverage denominator.
pub fn by_risk(items: &[Value]) -> Result<Value, Error> {
    let mut result = Vec::new();
    let bins = [
        (json!(0), json!(0.01)),
        (json!(0.01), json!(0.1)),
        (json!(0.1), json!(0.5)),
        (json!(0.5), json!(1)),
    ];
    for (lower, upper) in bins {
        let (lo, up) = (number(&lower)?, number(&upper)?);
        let mut group = Vec::new();
        for x in items {
            let risk = number(forecast(x, "risk")?)?;
            if lo <= risk && (risk < up || up == 1.0) {
                group.push(x.clone());
            }
        }
        if !group.is_empty() {
            let counts = summarize(&group)?;
            let mut row = json!({"lower": lower, "upper": upper});
            for k in [
                "checks",
                "measured",
                "predicted_failure",
                "failure_rate",
                "brier",
                "proposed_misses",
            ] {
                row[k] = counts[k].clone();
            }
            result.push(row);
        }
    }
    Ok(Value::Array(result))
}

fn mean(values: &[Value]) -> Result<Value, Error> {
    if values.is_empty() {
        return Ok(Value::Null);
    }
    let total = py::sum(values).map_err(|_| Error::new(FALLBACK, "sum outside 64 bits"))?;
    Ok(json!(number(&total)? / values.len() as f64))
}

/// `a - b` for Python numbers: integers stay exact, anything else is a float.
fn minus(a: &Value, b: &Value) -> Result<Value, Error> {
    match (a.as_i64(), b.as_i64()) {
        (Some(x), Some(y)) if !a.is_f64() && !b.is_f64() => x
            .checked_sub(y)
            .map(|d| json!(d))
            .ok_or_else(|| Error::new(FALLBACK, "integer outside 64 bits")),
        _ => Ok(json!(number(a)? - number(b)?)),
    }
}

pub fn summarize(items: &[Value]) -> Result<Value, Error> {
    let mut observed = Vec::new();
    for x in items {
        if state_is(x, "passed")? || state_is(x, "failed")? {
            observed.push(x);
        }
    }
    let mut failures = Vec::new();
    let mut timed = Vec::new();
    let mut proposed = Vec::new();
    for x in &observed {
        if state_is(x, "failed")? {
            failures.push(*x);
        }
        if !py::item(x, "seconds")?.is_null() {
            timed.push(*x);
        }
        if !py::eq(forecast(x, "mode")?, &json!("blocking")) {
            proposed.push(*x);
        }
    }
    let mut protected = 0;
    for x in &failures {
        if !py::eq(py::item(x, "live")?, &json!("blocking"))
            && py::eq(forecast(x, "mode")?, &json!("blocking"))
        {
            protected += 1;
        }
    }
    let missed = |x: &Value, mode: &Value| -> Result<bool, Error> {
        Ok(!py::eq(mode, &json!("blocking")) && state_is(x, "failed")?)
    };
    let count =
        |test: &dyn Fn(&Value) -> Result<bool, Error>, xs: &[&Value]| -> Result<i64, Error> {
            let mut n = 0;
            for x in xs {
                n += i64::from(test(x)?);
            }
            Ok(n)
        };
    let all: Vec<&Value> = items.iter().collect();
    let mut misses = Vec::new();
    for x in &proposed {
        if state_is(x, "failed")? {
            let candidate = py::item(x, "candidate")?;
            hashable_item(candidate)?;
            if !misses.iter().any(|m| py::eq(m, candidate)) {
                misses.push(candidate.clone());
            }
        }
    }
    let collect = |xs: &[&Value],
                   f: &dyn Fn(&Value) -> Result<Value, Error>|
     -> Result<Vec<Value>, Error> { xs.iter().map(|x| f(x)).collect() };
    let risks = collect(&observed, &|x| forecast(x, "risk").cloned())?;
    let uncertainty = collect(&observed, &|x| forecast(x, "uncertainty").cloned())?;
    let failed = collect(&observed, &|x| Ok(json!(i64::from(state_is(x, "failed")?))))?;
    let brier = collect(&observed, &|x| {
        let d = minus(
            forecast(x, "risk")?,
            &json!(i64::from(state_is(x, "failed")?)),
        )?;
        Ok(match d.as_i64() {
            Some(i) if !d.is_f64() => json!(i * i),
            _ => json!(number(&d)?.powf(2.0)),
        })
    })?;
    let estimated = collect(&timed, &|x| forecast(x, "seconds").cloned())?;
    let seconds = collect(&timed, &|x| py::item(x, "seconds").cloned())?;
    let errors = collect(&timed, &|x| {
        let d = minus(forecast(x, "seconds")?, py::item(x, "seconds")?)?;
        Ok(match d.as_i64() {
            Some(i) if !d.is_f64() => json!(i.abs()),
            _ => json!(number(&d)?.abs()),
        })
    })?;
    Ok(json!({
        "checks": items.len(), "measured": observed.len(), "failed": failures.len(),
        "proposed_deferrals": proposed.len(), "stricter_failures": protected,
        "unobserved": count(&|x| state_is(x, "unobserved"), &all)?,
        "superseded": count(&|x| state_is(x, "superseded"), &all)?,
        "unavailable": count(&|x| state_is(x, "unavailable"), &all)?,
        "cached": count(&|x| state_is(x, "cached"), &all)?,
        "vetoed": count(&|x| Ok(!py::eq(py::item(x, "effective")?, forecast(x, "mode")?)), &all)?,
        "proposed_misses": count(&|x| missed(x, forecast(x, "mode")?), &observed)?,
        "eligible_misses": count(&|x| missed(x, py::item(x, "effective")?), &observed)?,
        "escapes": count(&|x| Ok(!py::item(x, "escape")?.is_null()), &all)?,
        "missed_escapes": count(&|x| Ok(!py::item(x, "escape")?.is_null()
            && !py::eq(forecast(x, "mode")?, &json!("blocking"))), &all)?,
        "candidates_with_misses": misses.len(),
        "predicted_failure": mean(&risks)?, "uncertainty": mean(&uncertainty)?,
        "failure_rate": mean(&failed)?, "brier": mean(&brier)?,
        "timed": timed.len(), "estimated_seconds": mean(&estimated)?,
        "measured_seconds": mean(&seconds)?, "mean_absolute_seconds_error": mean(&errors)?,
    }))
}

pub fn calibration(c: &mut Store, a: &Value) -> Result<Value, Error> {
    require(c.role == c.actor && c.actor == "owner", "denied", "")?;
    let only_project = a
        .as_object()
        .is_some_and(|m| m.len() == 1 && m.contains_key("project"));
    require(only_project, "invalid_prediction", "")?;
    let project = py::item(&c.need_id("project", &a["project"])?, "id")?.clone();
    let predictions = rows(c, "check_prediction", &project)?;
    let mut releases = Keyed::default();
    let mut traces = Vec::new();
    if !predictions.is_empty() {
        for r in rows(c, "release", &project)? {
            let run = py::get_or(py::item(&r, "manifest")?, "run", &Value::Null).clone();
            if py::truthy(&run) {
                let key = py::item(py::item(&r, "manifest")?, "run")?.clone();
                if key.is_array() {
                    return Err(Error::raised("TypeError"));
                }
                releases.insert(key, r)?;
            }
        }
        traces = rows(c, "assurance_trace", &project)?;
        let mut keys = Vec::new();
        for t in &traces {
            keys.push(py::item(t, "started")?.clone());
        }
        sorted(&mut keys)?;
        py::sort_by_key(&mut traces, |t| t["started"].clone());
    }
    let mut escapes = Keyed::default();
    for r in rows(c, "escape", &project)? {
        let key = json!([py::item(&r, "release")?, py::item(&r, "check")?]);
        escapes.insert(key, py::item(&r, "id")?.clone())?;
    }
    let mut items = Vec::new();
    for entry in &predictions {
        items.extend(evaluate(c, entry, &releases, &traces, &escapes)?);
    }
    let (attempted, paired): (i64, i64) = c
        .db()
        .query_row(
            "SELECT count(*),count(s.id) FROM records v LEFT JOIN records s \
             ON s.kind='prediction_trial' AND s.id=v.id \
             WHERE v.kind='proof' AND json_extract(v.data,'$.project')=?",
            rusqlite::params![param(&project)?],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .map_err(sql)?;
    let mut tiers_seen: Vec<String> = Vec::new();
    for x in &items {
        let tier = py::item(x, "tier")?;
        let name = if py::truthy(tier) {
            tier.as_str()
                .ok_or_else(|| Error::new(FALLBACK, "non-text tier"))?
                .to_string()
        } else {
            "default".to_string()
        };
        if !tiers_seen.contains(&name) {
            tiers_seen.push(name);
        }
    }
    tiers_seen.sort();
    let mut tiers = Map::new();
    for tier in tiers_seen {
        let group: Vec<Value> = items
            .iter()
            .filter(|x| {
                let t = &x["tier"];
                (if py::truthy(t) {
                    t.as_str()
                } else {
                    Some("default")
                }) == Some(tier.as_str())
            })
            .cloned()
            .collect();
        tiers.insert(tier, summarize(&group)?);
    }
    Ok(json!({
        "project": project, "mode": "shadow", "live_changes": false, "grants_execution": false,
        "candidates": predictions.len(),
        "coverage": {"attempted": attempted, "predicted": paired, "project_escapes": escapes.len()},
        "summary": summarize(&items)?, "calibration": by_risk(&items)?, "checks": items, "tiers": tiers,
    }))
}

// Calls into modules that are not ported yet.

fn delivery_command_plan(policy: &Value) -> Result<Value, Error> {
    super::delivery::command_plan(policy)
}

fn delivery_bind_commands(
    c: &mut Store,
    project: &Value,
    ticket: &Value,
    files: &Value,
    spec: &mut Value,
) -> Result<(), Error> {
    super::delivery::bind_commands(c, project, ticket, files, spec)
}

fn delivery_preflight(c: &mut Store, cand: &Value) -> Result<super::delivery::Preflight, Error> {
    super::delivery::preflight(c, cand, true)
}

fn assurance_changed(cand: &Value) -> Result<Value, Error> {
    Ok(crate::ops::assurance::changed(cand)?.map_or(Value::Null, |paths| serde_json::json!(paths)))
}
