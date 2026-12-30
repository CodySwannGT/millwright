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

fn delivery_command_plan(_policy: &Value) -> Result<Value, Error> {
    Err(crate::pending("delivery.command_plan"))
}

fn delivery_bind_commands(
    _c: &mut Store,
    _project: &Value,
    _ticket: &Value,
    _files: &Value,
    _spec: &mut Value,
) -> Result<(), Error> {
    Err(crate::pending("delivery.bind_commands"))
}

type Preflight = (Value, Value, Value, Value, Value, Value);

fn delivery_preflight(_c: &mut Store, _cand: &Value) -> Result<Preflight, Error> {
    Err(crate::pending("delivery.preflight"))
}

fn assurance_changed(cand: &Value) -> Result<Value, Error> {
    Ok(crate::ops::assurance::changed(cand)?.map_or(Value::Null, |paths| serde_json::json!(paths)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn modes_match_assurance() {
        let source = std::fs::read_to_string(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../engine/assurance.py"
        ))
        .expect("assurance.py");
        assert!(source.contains(r#"MODES = ("blocking", "periodic", "post_deploy")"#));
    }

    #[test]
    fn bounded_is_exact_about_types() {
        assert!(bounded(&json!(1), 1) && bounded(&json!(0.5), 1) && bounded(&json!(0), 1));
        assert!(
            !bounded(&json!(true), 1) && !bounded(&json!(1.0001), 1) && !bounded(&json!(-1), 1)
        );
        assert!(!bounded(&json!("1"), 1) && !bounded(&json!(u64::MAX), 86400));
    }

    use crate::ops::twin::{Twin, show, timeless};

    fn put(c: &Store, kind: &str, id: &str, data: Value) {
        c.put(kind, id, data.as_object().expect("dict"), None)
            .expect("put");
    }

    fn choice(mode: &str, risk: Value, uncertainty: Value, seconds: Value) -> Value {
        json!({"mode": mode, "risk": risk, "uncertainty": uncertainty, "seconds": seconds})
    }

    /// Score three decisions for each trial. Never lose the first unsuccessful sample on retry.
    #[test]
    fn observations_match_the_reviewed_reader() {
        let twin = Twin::new();
        let c = twin.store();
        let log = c.blob(b"controlled measurement").expect("log");
        let mut cases = vec![];
        let choices = json!({"block":{}, "post":{}, "period":{}});
        let checks = json!({"block":{"live":"blocking"},
             "post":{"live":"post_deploy"}, "period":{"live":"periodic"}});
        let effective = json!({"block":"blocking", "post":"post_deploy", "period":"periodic"});
        for (n, key) in [
            "healthy",
            "retry",
            "later_failed",
            "first_wrong_pins",
            "moved_ticket",
            "wrong_run",
            "wrong_trial",
            "manifest_pins",
            "wrong_attestation_run",
            "unretained_log",
            "post_artifact",
            "wrong_post_project",
            "post_prior",
            "evidence_rc",
            "expired_trial",
            "other_deployment",
            "empty_report",
            "cached",
            "incomplete",
            "late_only",
            "no_tests",
            "rc_float",
            "no_evidence",
            "prior_partial",
            "zero_rc",
            "tests_not_list",
            "post_runs_not_list",
        ]
        .iter()
        .enumerate()
        {
            let candidate = format!("C{n}");
            let release = format!("L{n}");
            let run = format!("R{n}");
            let tags = json!({"repo":"abc"});
            let mut trial = json!({"project":"p1","state":"matched", "scope":"s",
                "run":run});
            let row = json!({"project":"p1","candidate":candidate, "ticket":"T", "key":"K",
                 "tier":"fast","scope":"s","choices":choices,"checks":checks,"effective":effective,
                 "pins":tags,"project_revision":5});
            let mut block = json!({"rule":"block","state":"passed","rc":0,"observed":1,
                 "missing":[],"elapsed":4,"log_ref":log});
            let mut post = block.clone();
            post["rule"] = json!("post");
            post["release"] = json!(release);
            post["artifact"] = json!("a");
            let mut periodic = block.clone();
            periodic["rule"] = json!("period");
            periodic["release"] = json!(release);
            periodic["pins"] = tags.clone();
            let mut prior = json!({"rule":"period","release":release,"state":"unavailable"});
            let manifest = json!({"project":"p1","candidate":candidate,"ticket":"T",
                 "pins":tags,"artifact":"a","run":run,"verifier":c.instance});
            let mut live = json!({"id":release, "project":"p1","manifest":manifest});
            let mut proof = json!({"candidate":candidate,"project":"p1","ticket":"T","id":run,
                 "run":run,"state":"passed","key":"K","verifier":c.instance, "passed":true,
                 "manifest":manifest,"evidence":[log]});
            let mut postrow = json!({"id":release,"project":"p1","artifact":"a","runs":[post]});
            let mut steps = vec![periodic.clone()];
            match *key {
                "retry" => steps.insert(0, prior),
                "later_failed" => {
                    steps[0]["state"] = json!("failed");
                    steps[0]["rc"] = json!(1);
                    steps.insert(0, prior);
                }
                "first_wrong_pins" => {
                    prior["pins"] = json!({"repo":"other"});
                    steps.insert(0, prior);
                }
                "other_deployment" => {
                    prior["release"] = json!("another");
                    steps.insert(0, prior);
                }
                "moved_ticket" => proof["ticket"] = json!("T2"),
                "wrong_run" => proof["run"] = json!("Rother"),
                "wrong_trial" => trial["project"] = json!("p2"),
                "expired_trial" => trial["state"] = json!("superseded"),
                "manifest_pins" => proof["manifest"]["pins"] = json!({}),
                "wrong_attestation_run" => live["manifest"]["run"] = json!("other"),
                "unretained_log" => proof["evidence"] = json!([]),
                "post_artifact" => postrow["runs"][0]["artifact"] = json!("other"),
                "wrong_post_project" => postrow["project"] = json!("p2"),
                "post_prior" => {
                    let mut other = post.clone();
                    other["release"] = json!("unrelated");
                    postrow["runs"] = json!([other, post]);
                }
                "evidence_rc" => block["rc"] = json!(false),
                "empty_report" => block["observed"] = json!(0),
                "cached" => block["cached"] = json!(true),
                "incomplete" => postrow["runs"][0]["missing"] = json!(["test"]),
                "late_only" => steps.clear(),
                "rc_float" => block["rc"] = json!(0.0),
                "no_evidence" => block["evidence"] = json!(null),
                "prior_partial" => postrow["runs"] = json!([{}, post]),
                "post_runs_not_list" => postrow["runs"] = json!("x"),
                "zero_rc" => {
                    block["state"] = json!("failed");
                    block["rc"] = json!(0);
                }
                _ => (),
            }
            proof["tests"] = match *key {
                "no_tests" => json!([]),
                "tests_not_list" => block.clone(),
                _ => json!([block]),
            };
            put(&c, "prediction_trial", &candidate, trial);
            put(&c, "verification", &run, proof);
            put(&c, "post_deploy", &release, postrow);
            let traces = json!([{"check":"period","revision":5,"state":"done","runs":steps}]);
            cases.push(json!([key, row, run, live, traces]));
        }
        c.commit().expect("commit");
        drop(c);
        let code = format!(
            "import check_placement, json\n\
             def result(c,row,run,live,traces):\n    return list(check_placement.evaluate(c,row,{{run:live}},traces,{{(live['id'],'period'):'E'}}))\n\
             for key,row,run,live,traces in json.loads(r'''{}'''):\n    show(result,Context(home, 'r'),row,run,live,traces)",
            serde_json::to_string(&cases).expect("cases")
        );
        let python = twin.python(&code);
        assert_eq!(python.len(), cases.len());
        let c = twin.store();
        let mut differences = vec![];
        let expected = [
            "PPP", "PUP", "PUP", "PUP", "SSS", "SSS", "SSS", "SSS", "SSS", "UPP", "PPU", "PPU",
            "PPU", "UPP", "SSS", "PPP", "UPP", "CPP", "PPU", "PNP", "NPP", "UPP", "UPP", "PPU",
            "UPP", "UPP", "PPU",
        ];
        assert_eq!(expected.len(), cases.len());
        for ((case, want), states) in cases.iter().zip(python).zip(expected) {
            let mut rel = Keyed::default();
            let mut esc = Keyed::default();
            rel.insert(case[2].clone(), case[3].clone())
                .expect("release");
            esc.insert(json!([case[3]["id"], "period"]), json!("E"))
                .expect("escape");
            let traces = case[4].as_array().expect("traces");
            let got = show(evaluate(&c, &case[1], &rel, traces, &esc).map(Value::Array));
            let results = want["ok"]
                .as_array()
                .expect("Python evaluated every forecast");
            assert_eq!(results.len(), 3);
            let code = |item: &Value| match item["state"].as_str().expect("state") {
                "passed" => 'P',
                "unavailable" => 'U',
                "superseded" => 'S',
                "cached" => 'C',
                "unobserved" => 'N',
                _ => '?',
            };
            assert_eq!(
                results.iter().map(code).collect::<String>(),
                states,
                "{}",
                case[0]
            );
            assert_eq!(results[1]["check"], "period");
            assert_eq!(
                results[1]["escape"],
                if states == "SSS" {
                    Value::Null
                } else {
                    json!("E")
                }
            );
            assert!(
                results
                    .iter()
                    .all(|item| item["release"].is_null() == (states == "SSS"))
            );
            if got != want {
                let summary = |v: &Value| {
                    v["ok"].as_array().map(|rows| {
                        rows.iter()
                            .map(|r| json!([r["state"], r["escape"]]))
                            .collect::<Vec<_>>()
                    })
                };
                differences.push(json!([case[0], summary(&want), summary(&got)]));
            }
        }
        assert!(differences.is_empty(), "{}", json!(differences));
    }

    /// A project with sealed forecasts in every evaluation state, compared with Python.
    #[test]
    fn calibration_matches_python() {
        let twin = Twin::new();
        let c = twin.store();
        let log = c.blob(b"log").expect("blob");
        let instance = c.instance.clone();
        put(&c, "project", "p1", json!({"name": "p1"}));
        put(&c, "project", "p2", json!({"name": "p2"}));
        let checks = json!({"unit": {"live": "blocking", "allowed": ["blocking"]},
                            "lint": {"live": "post_deploy", "allowed": ["blocking", "post_deploy"]},
                            "e2e": {"live": "periodic", "allowed": ["blocking", "periodic"]}});
        let choices = json!({
            "unit": choice("blocking", json!(0.2), json!(0.1), json!(30)),
            "lint": choice("post_deploy", json!(0.005), json!(0.5), json!(10)),
            "e2e": choice("periodic", json!(1), json!(0), json!(100.5)),
        });
        let effective = json!({"unit": "blocking", "lint": "post_deploy", "e2e": "blocking"});
        for (cid, tier) in [
            ("cand1", json!("fast")),
            ("cand2", json!(null)),
            ("cand3", json!("fast")),
            ("cand4", json!("slow")),
            ("cand5", json!(null)),
            ("cand6", json!("fast")),
        ] {
            put(
                &c,
                "check_prediction",
                cid,
                json!({
                    "project": "p1", "candidate": cid, "ticket":"T", "scope": format!("S-{cid}"), "key": "K1",
                    "project_revision": 3, "pins": {"repo": "abc"}, "tier": tier, "checks": checks,
                    "choices": choices, "effective": effective,
                }),
            );
        }
        for (cid, run, state) in [
            ("cand1", "run1", "matched"),
            ("cand3", "run3", "superseded"),
            ("cand4", "run4", "matched"),
            ("cand5", "run5", "matched"),
            ("cand6", "run6", "matched"),
        ] {
            put(
                &c,
                "prediction_trial",
                cid,
                json!({"project": "p1", "scope": format!("S-{cid}"),
                                                     "run": run, "state": state}),
            );
        }
        let test = |rule: &str, state: &str, rc: Value, extra: Value| {
            py::merge(
                &json!({"rule": rule, "state": state, "rc": rc, "log_ref": log}),
                extra,
            )
        };
        let artifact = json!({"run":"run1","verifier":instance,"ticket":"T","candidate":"cand1","project":"p1","pins":{"repo":"abc"},"artifact":"art1"});
        put(
            &c,
            "verification",
            "run1",
            json!({
                "state": "passed", "passed": true, "candidate": "cand1", "key": "K1", "verifier": instance,
                "project": "p1", "ticket":"T", "run":"run1","manifest":artifact, "evidence":[log],
                "tests": [test("unit", "passed", json!(0), json!({"evidence": {"observed": 3, "missing": [], "elapsed": 12.5}}))],
            }),
        );
        put(
            &c,
            "verification",
            "run4",
            json!({"state":"interrupted","passed":false,"key":"K1","project":"p1","run":"run4","verifier":instance,"ticket":"T","candidate":"cand4"}),
        );
        put(
            &c,
            "verification",
            "run5",
            json!({
                "state": "passed", "passed": true, "candidate": "cand5", "key": "other", "verifier": instance,
                "project":"p1","ticket":"T","run":"run5","manifest":{"artifact":"art5"}, "tests": [],
            }),
        );
        put(
            &c,
            "verification",
            "run6",
            json!({
                "state": "failed", "passed": false, "candidate": "cand6", "key": "K1", "verifier": instance,
                "project": "p1","run":"run6","ticket":"T","evidence":[log],"manifest":{"project":"p1","ticket":"T","candidate":"cand6","pins":{"repo":"abc"},"artifact": "art6"},
                "tests": [test("unit", "failed", json!(126), json!({"elapsed": 3}))],
            }),
        );
        put(
            &c,
            "release",
            "rel1",
            json!({"project": "p1", "manifest": artifact}),
        );
        put(
            &c,
            "release",
            "rel0",
            json!({"project": "p1", "manifest": {"run": null}}),
        );
        put(
            &c,
            "post_deploy",
            "rel1",
            json!({"artifact": "art1","project":"p1", "runs": [
                test("lint", "failed", json!(1), json!({"release": "rel1", "artifact":"art1","evidence": {"elapsed": 4}})),
            ]}),
        );
        put(
            &c,
            "assurance_trace",
            "t2",
            json!({"project": "p1", "check": "e2e", "revision": 3,
            "state": "done", "started": 9, "runs": [
                test("e2e", "passed", json!(0), json!({"release": "rel1", "pins": {"repo": "abc"}, "cached": true})),
            ]}),
        );
        put(
            &c,
            "assurance_trace",
            "t1",
            json!({"project": "p1", "check": "e2e", "revision": 3,
            "state": "done", "started": 5, "runs": [
                test("e2e", "passed", json!(0), json!({"release": "rel1", "pins": {"repo": "abc"},
                     "observed": 2, "missing": [], "elapsed": 7})),
            ]}),
        );
        put(
            &c,
            "escape",
            "e1",
            json!({"project": "p1", "release": "rel1", "check": "lint"}),
        );
        put(
            &c,
            "escape",
            "e2",
            json!({"project": "p1", "release": "rel1", "check": "lint"}),
        );
        for id in ["cand1", "cand2", "candX"] {
            put(&c, "proof", id, json!({"project": "p1"}));
        }
        c.commit().expect("commit");
        drop(c);

        let cases = [
            json!({"project": "p1"}),
            json!({"project": "p2"}),
            json!({"project": "nope"}),
            json!({"project": "p1", "x": 1}),
            json!({}),
            json!({"project": ["p1"]}),
        ];
        let code = format!(
            "import check_placement\nfor a in {}:\n    show(check_placement.calibration, Context(home, 'r'), a)",
            serde_json::to_string(&cases).expect("cases")
        );
        let python = twin.python(&code);
        for (a, want) in cases.iter().zip(&python) {
            let mut c = twin.store();
            let got = show(calibration(&mut c, a));
            assert_eq!(
                canonical(&got).expect("json"),
                canonical(want).expect("json"),
                "{a}"
            );
        }
        let summary = &python[0]["ok"]["summary"];
        assert_eq!(
            summary["measured"],
            json!(3),
            "the fixture exercises measured outcomes"
        );
    }

    /// Sealed predictions, trial binding and duplicate detection, compared with Python.
    #[test]
    fn sealed_predictions_match_python() {
        let twin = Twin::new();
        let c = twin.store();
        let plan = json!({"candidate": "cand1", "scope": "S1", "key": "K1", "project": "p1",
                          "checks": {"unit": {"allowed": ["blocking", "periodic"]}}});
        put(
            &c,
            "candidate",
            "cand1",
            json!({"project": "p1", "attempt": "a1", "pins": {"r": "1"}, "source_tree": "T"}),
        );
        put(
            &c,
            "candidate",
            "cand2",
            json!({"project": "p1", "attempt": "a1", "pins": {"r": "2"}}),
        );
        put(
            &c,
            "candidate",
            "cand3",
            json!({"project": "p1", "attempt": "a1", "pins": {"r": "3"}, "source_tree": "T"}),
        );
        put(
            &c,
            "candidate",
            "cand4",
            json!({"project": "p1", "attempt": "a1", "pins": {"r": "4"}}),
        );
        put(
            &c,
            "check_baseline",
            "b4",
            json!({"project": "p1", "pins": {"r": "4"}}),
        );
        put(&c, "proof", "cand1", json!({"project": "p1"}));
        let sealed = py::merge(
            &plan,
            json!({"choices": {"unit": choice("periodic", json!(0), json!(1), json!(5))},
            "effective": {"unit": "periodic"}, "actor": "owner", "role": "owner", "recorded": 1}),
        );
        put(&c, "check_prediction", "cand1", sealed);
        c.commit().expect("commit");
        drop(c);

        let predictions = [
            json!({"candidate": "cand1"}),
            json!({"candidate": "cand1", "scope": "S1", "choices": {"unit": choice("periodic", json!(0), json!(1), json!(5))}}),
            json!({"candidate": "cand1", "scope": "S1", "choices": {"unit": choice("blocking", json!(0), json!(1), json!(5))}}),
            json!({"candidate": "cand1", "scope": "S2", "choices": {}}),
            json!({"candidate": "missing"}),
            json!({"candidate": "cand1", "scope": "S1"}),
            json!({"other": 1}),
        ];
        let candidates = ["cand1", "cand2", "cand3", "cand4"];
        let runs = [
            (
                json!({"candidate": "cand1", "key": "K1", "project": "p1", "run": "r1"}),
                json!(null),
            ),
            (
                json!({"candidate": "cand1", "key": "K2", "project": "p1", "run": "r1"}),
                json!({"run": "r0"}),
            ),
            (
                json!({"candidate": "cand2", "key": "K1", "project": "p1", "run": "r2"}),
                json!(null),
            ),
            (json!({"key": "K1"}), json!(null)),
        ];
        let code = format!(
            "import check_placement\n\
             for a in {}:\n    show(check_placement.predict, Context(home, 'r'), a)\n\
             for cid in {}:\n    c = Context(home, 'r')\n    show(check_placement.duplicate, c, c.need('candidate', cid))\n\
             for run, old in {}:\n    c = Context(home, 'r')\n    show(lambda: check_placement.bind(c, run, old))\n    \
             show(lambda: c.get('prediction_trial', run.get('candidate')))\n    c.close()\n\
             c = Context(home, 'r')\nc.role = 'worker'\nshow(check_placement.returned, c, {{'attempt': 'a1', 'id': 'x'}}, {{}})\n\
             show(check_placement.validate, {{'a': {{'mode': 'blocking', 'risk': True, 'uncertainty': 0, 'seconds': 0}}}}, {{'a': 1}})\n\
             show(check_placement.validate, [], {{}})\n\
             show(check_placement.record, Context(home, 'r'), {}, {{'unit': {{'mode': 'periodic', 'risk': 0.5, 'uncertainty': 0.25, 'seconds': 86400}}}})\n",
            serde_json::to_string(&predictions).expect("json"),
            serde_json::to_string(&candidates).expect("json"),
            serde_json::to_string(&runs)
                .expect("json")
                .replace("null", "None"),
            serde_json::to_string(&py::merge(&plan, json!({"candidate": "cand9"}))).expect("json"),
        );
        let python = twin.python(&code);
        let mut want = python.iter();
        let mut check = |got: Value, label: &str| {
            let want = want.next().expect("python result");
            let (got, want) = (timeless_ok(got), timeless_ok(want.clone()));
            assert_eq!(
                canonical(&got).expect("json"),
                canonical(&want).expect("json"),
                "{label}"
            );
        };
        for a in &predictions {
            let mut c = twin.store();
            check(show(predict(&mut c, a)), &a.to_string());
        }
        for cid in candidates {
            let c = twin.store();
            let cand = c.need("candidate", cid).expect("candidate");
            check(show(duplicate(&c, &cand).map(Value::Bool)), cid);
        }
        for (run, old) in &runs {
            let mut c = twin.store();
            check(
                show(bind(&mut c, run, old).map(|_| Value::Null)),
                &run.to_string(),
            );
            check(
                show(
                    c.get_id(
                        "prediction_trial",
                        run.get("candidate").unwrap_or(&Value::Null),
                    )
                    .map(|v| v.unwrap_or(Value::Null)),
                ),
                "trial",
            );
        }
        let mut c = twin.store();
        c.role = "worker".into();
        check(
            show(returned(
                &mut c,
                &json!({"attempt": "a1", "id": "x"}),
                &json!({}),
            )),
            "returned",
        );
        check(
            show(
                validate(
                    &json!({"a": choice("blocking", json!(true), json!(0), json!(0))}),
                    &json!({"a": 1}),
                )
                .map(|_| Value::Null),
            ),
            "validate",
        );
        check(
            show(validate(&json!([]), &json!({})).map(|_| Value::Null)),
            "validate list",
        );
        drop(c);
        let mut c = twin.store();
        check(
            show(record(
                &mut c,
                &py::merge(&plan, json!({"candidate": "cand9"})),
                &json!({"unit": choice("periodic", json!(0.5), json!(0.25), json!(86400))}),
            )),
            "record",
        );
    }

    fn timeless_ok(mut v: Value) -> Value {
        if let Some(ok) = v.get_mut("ok") {
            *ok = timeless(ok.take());
        }
        v
    }
}

#[cfg(test)]
mod measured_tests {
    use super::*;
    use crate::ops::twin::{Twin, show};

    /// Zero, negative, bool, float and too-wide counts and exit codes give the same credit as Python.
    #[test]
    fn measured_matches_python_at_the_integer_edges() {
        let twin = Twin::new();
        let c = twin.store();
        let log = c.blob(b"log").expect("blob");
        let values = [
            json!(0),
            json!(1),
            json!(-1),
            json!(true),
            json!(false),
            json!(1.0),
            json!(18446744073709551615u64),
            json!(125),
            json!(null),
        ];
        let mut cases = Vec::new();
        for v in &values {
            cases.push(json!({"log_ref": log, "state": "passed", "rc": 0,
                              "evidence": {"observed": v, "missing": [], "elapsed": 3}}));
            cases.push(json!({"log_ref": log, "state": "failed", "rc": v, "elapsed": 4}));
        }
        let rust: Vec<Value> = cases
            .iter()
            .map(|o| show(measured(&c, Some(o)).map(|(s, v)| json!([s, v]))))
            .collect();
        // Python opens the home next; release this request's write lock first.
        c.commit().expect("commit");
        drop(c);
        let python = twin.python(&format!(
            "import json, check_placement\nc = Context(home, 'twin-request')\n\
             for o in json.loads({:?}):\n    show(lambda: list(check_placement.measured(c, o)))",
            serde_json::to_string(&cases).expect("json")
        ));
        assert_eq!(rust, python);
    }
}
