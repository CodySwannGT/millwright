//! Port of `engine/improvement.py`: local, evidence-linked interventions. Observation never grants
//! execution authority.
//!
//! Calls into `work`, not in Rust yet, are `pending`: `work.CLAIMABLE` with `work.blockers`
//! (`improvement.run`, before a trial is launched). `improvement.run` reaches them after `_source`
//! has refreshed the metric store (`observations.sqlite`, a cache derived from the journal that
//! Python's run refreshes to the same state), and before any process is launched.
//! `random.Random(p["id"]).shuffle` uses `pylib::random`, Python's Mersenne Twister and seeding.

use super::Owner;
use super::{economy, economy_learn, economy_trials as trials, metric_store, metrics};
use crate::py;
use crate::pylib::random::Random;
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Store, now, require};
use serde_json::{Map, Value, json};
use std::cmp::Ordering;

pub const OWNER: Owner = Owner {
    module: "improvement",
    ops: &[
        "improvement.next",
        "improvement.plan",
        "improvement.run",
        "improvement.withdraw",
    ],
    calls: &[],
    handle,
};

/// Components can overlap. Compare like units within one component; never add these aggregates or
/// equate occupancy, queue latency and paid compute.
pub const SIGNALS: &[&str] = &[
    "queue.initial_seconds",
    "queue.block_seconds",
    "attempt.slot_seconds",
    "attempt.retry",
    "verification.seconds",
    "verification.passed",
    "worker.launch_seconds",
    "check.seconds",
    "quality.review_seconds",
    "quality.false_positives",
    "cost.cash_usd",
    "cost.equivalent_usd",
    "ci.queue_seconds",
    "ci.job_seconds",
    "ci.span_seconds",
    "ci.retry",
    "review.wait_seconds",
    "review.author_seconds",
    "worker.blocked_seconds",
    "worker.resume_seconds",
    "ticket.created",
    "worker.checkout_seconds",
    "billing.unassigned_usd",
    "intervention.rescue",
    "intervention.missed",
    "service.failed",
    "service.rework",
    "quality.uncovered",
    "delivery.verified",
    "release.verified",
    "release.recovered",
    "release.human_assisted",
    "outcome.accepted",
    "incident.opened",
    "delivery.escape",
    "control.detected",
    "intervention.answer",
];

pub const FAIL_ON_ZERO: &[&str] = &[
    "release.verified",
    "control.detected",
    "verification.passed",
    "outcome.accepted",
];
pub const FAIL_ON_POSITIVE: &[&str] = &[
    "release.recovered",
    "release.human_assisted",
    "intervention.missed",
    "intervention.rescue",
    "delivery.escape",
    "incident.opened",
    "service.failed",
    "service.rework",
    "quality.uncovered",
];

// ---- Python semantics used throughout.

fn at<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::at(v, key)
}

fn get<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    Ok(py::get_opt(v, key)?.unwrap_or(&Value::Null))
}

fn get_or(v: &Value, key: &str, default: Value) -> Result<Value, Error> {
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

fn order(a: &Value, b: &Value) -> Result<Ordering, Error> {
    py::ordering(a, b)
}

fn le(a: &Value, b: &Value) -> Result<bool, Error> {
    Ok(order(a, b)? != Ordering::Greater)
}

fn gt(a: &Value, b: &Value) -> Result<bool, Error> {
    Ok(order(a, b)? == Ordering::Greater)
}

fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

fn object(v: &Value) -> Result<&Map<String, Value>, Error> {
    v.as_object().ok_or_else(|| Error::raised("TypeError"))
}

/// `dict(base, **changes)`.
fn with(base: &Value, changes: &[(&str, Value)]) -> Result<Map<String, Value>, Error> {
    let mut out = object(base)?.clone();
    for (k, v) in changes {
        out.insert((*k).to_string(), v.clone());
    }
    Ok(out)
}

fn key_text(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => Ok(s.clone()),
        _ => Err(Error::new(FALLBACK, "non-text record id")),
    }
}

/// `c.put(kind, id, data, expected)` with a stored revision (`rev == expected`).
fn put(
    c: &Store,
    kind: &str,
    id: &Value,
    data: &Map<String, Value>,
    expected: Option<&Value>,
) -> Result<Value, Error> {
    let id = key_text(id)?;
    let Some(expected) = expected else {
        return c.put(kind, &id, data, None);
    };
    require(c.in_transaction(), "unlocked", "")?;
    let rev = match c.get(kind, &id)? {
        Some(v) => get_or(&v, "rev", json!(0))?,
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
    c.put(kind, &id, data, Some(rev))
}

/// `core.safe(s)` for a value of any type.
fn safe(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => {
            mw_store::safe(s)?;
            Ok(s.clone())
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

/// `c.get(kind, id, {})` for any JSON id.
fn lookup_or_empty(c: &Store, kind: &str, id: &Value) -> Result<Value, Error> {
    Ok(py::context_get(c, kind, id)?.unwrap_or_else(py::dict))
}

fn list_len(v: &Value) -> Result<usize, Error> {
    match v {
        Value::Array(a) => Ok(a.len()),
        Value::Object(m) => Ok(m.len()),
        Value::String(s) => Ok(s.chars().count()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `sorted(values)`: TypeError when Python could not compare two of them.
fn sorted(values: Vec<Value>) -> Result<Vec<Value>, Error> {
    let mut out = values;
    let mut failure = None;
    out.sort_by(|a, b| match order(a, b) {
        Ok(o) => o,
        Err(e) => {
            failure.get_or_insert(e);
            Ordering::Equal
        }
    });
    match failure {
        Some(e) => Err(e),
        None => Ok(out),
    }
}

/// `json.loads(bytes)`.
fn loads(bytes: &[u8]) -> Result<Value, Error> {
    py::json::loads(bytes).map_err(|e| match e {
        py::json::Loads::Invalid(name) => Error::raised(name),
        py::json::Loads::Unrepresentable => Error::new(FALLBACK, "JSON outside Rust's exact range"),
    })
}

/// `c.read(h)`.
fn read(c: &Store, h: &Value) -> Result<Vec<u8>, Error> {
    match h {
        Value::String(s) => c.read_artifact(s),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `except (Error, OSError, ValueError, sqlite3.Error)`.
fn caught(e: &Error) -> bool {
    py::is_error(e)
        || py::raised(e, "OSError")
        || py::raised(e, "ValueError")
        || matches!(
            e.exception.as_deref(),
            Some(
                "OperationalError"
                    | "IntegrityError"
                    | "ProgrammingError"
                    | "DatabaseError"
                    | "InterfaceError"
                    | "DataError"
                    | "InternalError"
                    | "NotSupportedError"
            )
        )
}

/// A SQLite value as Python's sqlite3 returns it.
fn sql_value(v: rusqlite::types::ValueRef) -> Result<Value, Error> {
    use rusqlite::types::ValueRef;
    Ok(match v {
        ValueRef::Null => Value::Null,
        ValueRef::Integer(i) => json!(i),
        ValueRef::Real(f) => serde_json::Number::from_f64(f)
            .map(Value::Number)
            .ok_or_else(|| Error::new(FALLBACK, "non-finite SQLite value"))?,
        ValueRef::Text(t) => json!(String::from_utf8_lossy(t)),
        ValueRef::Blob(_) => return Err(Error::new(FALLBACK, "SQLite blob")),
    })
}

/// `ready_work()` in `_slice`: whether any authorized, claimable ticket has no blocker.
fn ready_work(c: &mut Store) -> Result<bool, Error> {
    let claimable = canon(&json!(super::work::CLAIMABLE))?;
    let rows: Vec<String> = {
        let mut stmt = c
            .db()
            .prepare(
                "SELECT data FROM records WHERE kind='ticket' AND
             json_extract(data,'$.state') IN (SELECT value FROM json_each(?))
             AND json_extract(data,'$.authorized')=1",
            )
            .map_err(py::sql_error)?;
        let found = stmt
            .query_map([&claimable], |r| r.get::<_, String>(0))
            .map_err(py::sql_error)?;
        found.collect::<Result<_, _>>().map_err(py::sql_error)?
    };
    for row in rows {
        let t = mw_store::stored(&row)?;
        if super::work::blockers(c, &t, true, &json!("local"), false, None)?.is_empty() {
            return Ok(true);
        }
    }
    Ok(false)
}

// ---- The module.

/// `_brief(c, p)`.
fn brief(c: &Store, p: &Value) -> Result<Value, Error> {
    let mut state = at(p, "state")?.clone();
    let mut reason = get(p, "reason")?.clone();
    let t = json!(now());
    if is(&state, "prepared") {
        let s = lookup_or_empty(c, "suite", at(p, "id")?)?;
        if is(get(&s, "state")?, "running") {
            state = json!(if le(at(&s, "expires")?, &t)? {
                "interrupted"
            } else {
                "running"
            });
        } else if !py::eq(get(&s, "rev")?, at(p, "suite_revision")?)
            || !is(get(&s, "state")?, "prepared")
        {
            state = json!("superseded");
        } else if le(at(at(p, "grant")?, "until")?, &t)? {
            state = json!("expired");
        }
    }
    if is(&state, "pilot") {
        let choice = lookup_or_empty(c, "choice", at(p, "route")?)?;
        if !py::eq(get(&choice, "evaluation")?, at(p, "evaluation")?) {
            state = json!("superseded");
        } else if py::truthy(get(&choice, "profile")?) && le(at(&choice, "until")?, &t)? {
            state = json!("expired");
        } else {
            state = at(&choice, "stage")?.clone();
            reason = get(&choice, "reason")?.clone();
        }
    }
    let grant = at(p, "grant")?;
    let batches = list_len(at(p, "batches")?)?;
    let prepared = is(&state, "prepared");
    let remaining = if prepared {
        py::sub(at(p, "count")?, &json!(batches))?
    } else {
        json!(0)
    };
    let next = if prepared {
        json!("improvement.run")
    } else if ["pilot", "observing", "adopted"]
        .iter()
        .any(|s| is(&state, s))
    {
        json!("cost.routes")
    } else {
        Value::Null
    };
    Ok(json!({
        "id": at(p, "id")?,
        "rev": at(p, "rev")?,
        "updated": at(p, "updated")?,
        "state": state,
        "reason": reason,
        "metric": at(p, "metric")?,
        "ref": at(p, "ref")?,
        "score": at(p, "score")?,
        "minimum": at(p, "minimum")?,
        "baseline": at(p, "baseline")?,
        "candidate": at(p, "candidate")?,
        "pilot_permitted": at(grant, "pilot")?,
        "max_seconds": at(p, "ceiling")?,
        "protected_verdict": get(p, "verdict")?,
        "completed": batches,
        "cases": at(p, "count")?,
        "seconds": at(p, "seconds")?,
        "remaining_cases": remaining,
        "automatic": at(grant, "automatic")?,
        "until": at(grant, "until")?,
        "result": get(p, "summary")?,
        "evaluation": get(p, "evaluation")?,
        "next": next,
    }))
}

/// `_next(c, a)`: inspect outcomes, costs, uncertainty and resumable trials.
fn next(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let project = safe(at(a, "project")?)?;
    c.need("project", &project)?;
    let since = get_or(a, "since", json!(0))?;
    let ok = object(a)?.keys().all(|k| k == "project" || k == "since")
        && is_int(&since)
        && le(&json!(0), &since)?
        && le(&since, &json!(now()))?;
    require(ok, "invalid_range", "")?;
    let since = since
        .as_i64()
        .ok_or_else(|| Error::new(FALLBACK, "integer outside 64 bits"))?;
    let system = c.need("system", "instance")?;
    let names: Vec<String> = SIGNALS.iter().map(|s| (*s).to_string()).collect();
    let (groups, truncated, complete) = metrics::recent_by_metric(c, &project, &names, since, 50)?;
    let catalog = metrics::catalog();
    // Correlation only. Repeating a check on an identical tree may be required,
    // even on the same ticket. Keep pointers for independent diagnosis.
    let mut repeated: Vec<(Value, Vec<Value>)> = Vec::new();
    if let Some(group) = groups.get("verification.seconds") {
        for x in py::iterate(group)? {
            let tags = at(&x, "tags")?;
            if py::truthy(get(tags, "ticket")?)
                && py::truthy(get(tags, "tree")?)
                && !at(&x, "amount")?.is_null()
            {
                let key = json!([at(tags, "ticket")?, at(tags, "tree")?]);
                py::hashable(at(tags, "ticket")?)?;
                py::hashable(at(tags, "tree")?)?;
                match repeated.iter_mut().find(|(k, _)| py::eq(k, &key)) {
                    Some(slot) => slot.1.push(x),
                    None => repeated.push((key, vec![x])),
                }
            }
        }
    }
    let mut recurring = Vec::new();
    for (_, rs) in &repeated {
        if rs.len() > 1 {
            let mut amounts = Vec::new();
            for r in rs {
                amounts.push(at(r, "amount")?.clone());
            }
            recurring.push(json!({
                "observed": rs.len(),
                "seconds": py::sum(amounts.iter())?,
                "refs": [at(&rs[0], "ref")?, at(&rs[rs.len() - 1], "ref")?],
            }));
        }
    }
    let mut keys = Vec::new();
    for r in &recurring {
        keys.push(py::sub(&json!(0), at(r, "seconds")?)?);
    }
    let mut indexed: Vec<(Value, Value)> = keys.into_iter().zip(recurring).collect();
    py::sort_by_key(&mut indexed, |(k, _)| k.clone());
    let recurring: Vec<Value> = indexed.into_iter().take(4).map(|(_, v)| v).collect();
    let mut signals = Vec::new();
    for (name, group) in &groups {
        let group = py::iterate(group)?;
        let mut known = Vec::new();
        for x in &group {
            if !at(x, "amount")?.is_null() {
                known.push(x.clone());
            }
        }
        let invert = FAIL_ON_ZERO.contains(&name.as_str());
        let mut worst: Option<&Value> = None;
        for x in &known {
            worst = Some(match worst {
                None => x,
                Some(w) => {
                    let o = order(at(x, "amount")?, at(w, "amount")?)?;
                    let better = if invert {
                        o == Ordering::Less
                    } else {
                        o == Ordering::Greater
                    };
                    if better { x } else { w }
                }
            });
        }
        let unit = catalog
            .get(name)
            .and_then(|v| v.get(0))
            .cloned()
            .ok_or_else(|| Error::raised("KeyError"))?;
        let sum = if known.is_empty() {
            Value::Null
        } else {
            let mut amounts = Vec::new();
            for x in &known {
                amounts.push(at(x, "amount")?.clone());
            }
            py::sum(amounts.iter())?
        };
        let mut times = Vec::new();
        for x in &group {
            times.push(at(x, "at")?.clone());
        }
        let latest = py::extreme(times.iter(), true)?.clone();
        let extreme = match worst {
            Some(w) => at(w, "amount")?.clone(),
            None => Value::Null,
        };
        let pointer = match worst {
            Some(w) => w,
            None => group.first().ok_or_else(|| Error::raised("IndexError"))?,
        };
        signals.push(json!({
            "metric": name,
            "unit": unit,
            "bounded_sample": truncated.contains(name),
            "observed": known.len(),
            "missing": group.len() - known.len(),
            "sum": sum,
            "latest": latest,
            "extreme": extreme,
            "ref": at(pointer, "ref")?,
        }));
    }
    // Totals in seconds, dollars and counts are incomparable.
    let mut keyed = Vec::new();
    for s in signals {
        let name = at(&s, "metric")?.as_str().unwrap_or_default().to_string();
        let value = at(&s, "extreme")?;
        let adverse = !value.is_null()
            && ((gt(value, &json!(0))? && FAIL_ON_POSITIVE.contains(&name.as_str()))
                || (py::eq(value, &json!(0)) && FAIL_ON_ZERO.contains(&name.as_str())));
        let latest = py::sub(&json!(0), at(&s, "latest")?)?;
        keyed.push((json!([!adverse, latest, name]), s));
    }
    py::sort_by_key(&mut keyed, |(k, _)| k.clone());
    let signals: Vec<Value> = keyed.into_iter().map(|(_, s)| s).collect();
    let rows: Vec<String> = {
        let mut stmt = c
            .db()
            .prepare(
                "SELECT data FROM records WHERE kind='improvement' AND json_extract(data,'$.project')=?
           ORDER BY (json_extract(data,'$.state')='prepared') DESC, rowid DESC LIMIT 8",
            )
            .map_err(py::sql_error)?;
        let found = stmt
            .query_map([&project], |r| r.get::<_, String>(0))
            .map_err(py::sql_error)?;
        found.collect::<Result<_, _>>().map_err(py::sql_error)?
    };
    let mut history = Vec::new();
    for row in rows {
        history.push(brief(c, &mw_store::stored(&row)?)?);
    }
    let mut objectives = Vec::new();
    for o in c.all("objective")? {
        if is(at(&o, "project")?, &project) {
            objectives.push(json!({
                "id": at(&o, "id")?, "revision": at(&o, "rev")?,
                "direction": get_or(&o, "direction", json!("maximize"))?,
                "target": get(&o, "target")?, "metric": at(&o, "metric")?,
                "min_sample": at(&o, "min_sample")?,
            }));
        }
    }
    objectives.truncate(8);
    let policy = economy::policy(c, &json!(project))?;
    let ceilings = py::iterate(at(&policy, "ceilings")?)?;
    let mut remaining = Map::new();
    for k in ["cash", "seconds", "experiments"] {
        let path = format!("$.debit.{k}");
        let used: Vec<Value> = c
            .db()
            .query_row(
                "SELECT coalesce(sum(json_extract(data,?)),0),
            coalesce(sum(CASE WHEN json_extract(data,'$.project')=? THEN json_extract(data,?) END),0)
            FROM records WHERE kind='reservation'",
                rusqlite::params![path, project, path],
                |r| Ok([sql_value(r.get_ref(0)?), sql_value(r.get_ref(1)?)]),
            )
            .map_err(py::sql_error)?
            .into_iter()
            .collect::<Result<_, _>>()?;
        let mut least: Option<Value> = None;
        for (cap, spent) in ceilings.iter().zip(&used) {
            let left = py::sub(py::value::getitem(cap, k)?, spent)?;
            least = Some(match least {
                Some(m) if !py::lt(&left, &m)? => m,
                _ => left,
            });
        }
        let least = least.ok_or_else(|| Error::raised("ValueError"))?;
        let value = if gt(&least, &json!(0))? {
            least
        } else {
            json!(0)
        };
        remaining.insert(k.into(), value);
    }
    let effort = super::prospective::report(c, &json!(project), None)?;
    let mut prospective = Map::new();
    for k in ["started", "measured", "scored", "states"] {
        prospective.insert(k.into(), at(&effort, k)?.clone());
    }
    let as_of = now();
    let recent = super::feedback::coverage(c, &json!(project), &json!(20))?;
    let independent = super::outcome_evidence::summary(c, &project, since, None)?;
    let any_prepared = history.iter().any(|p| is(&p["state"], "prepared"));
    let next = if any_prepared {
        "improvement.run"
    } else if !signals.is_empty() {
        "metrics.explain"
    } else {
        "metrics.status"
    };
    Ok(json!({
        "project": project,
        "since": since,
        "as_of": as_of,
        "signals": signals,
        "bounded_sample": !truncated.is_empty(),
        "projection_complete": complete,
        "repeated_tree_checks": recurring,
        "objectives": objectives,
        "prospective": prospective,
        "recent_implementation": recent,
        "independent": independent,
        "interventions": history,
        "paused": at(&system, "paused")?,
        "autonomous": at(&system, "autonomous")?,
        "unreserved": remaining,
        "grants_execution": false,
        "next": next,
        "limits": "Observed totals overlap. Inspect comparable cases before attributing cause or savings.",
    }))
}

/// `_fingerprint()`: the trial instrument and this module.
fn fingerprint(c: &Store) -> Result<String, Error> {
    let bytes = std::fs::read(c.root.join("engine").join("improvement.py"))
        .map_err(|e| py::value::os_error(&e))?;
    dig(&json!([
        trials::fingerprint(&c.root)?,
        mw_core::sha256_hex(&bytes)
    ]))
}

/// `_source(c, a)`: the controller's own observation behind a plan, if the feed is complete.
fn source(c: &Store, a: &Value) -> Result<Option<String>, Error> {
    let project = key_text(at(a, "project")?)?;
    let metric = key_text(at(a, "metric")?)?;
    if !metrics::feed_gaps(c, &project, &metric)?.is_empty() {
        return Ok(None);
    }
    let opened = metric_store::opened(c, &json!(metrics::definition()))?;
    let progress = &opened.progress;
    require(
        py::truthy(at(progress, "complete")?),
        "metrics_incomplete",
        "",
    )?;
    let params = [
        py::sql_param(at(a, "project")?)?,
        rusqlite::types::Value::Text(safe(at(a, "ref")?)?),
        rusqlite::types::Value::Text(safe(at(a, "metric")?)?),
        py::sql_param(at(progress, "detail_since")?)?,
    ];
    let row: Option<rusqlite::types::Value> = opened
        .db
        .query_row(
            "SELECT hash FROM facts WHERE origin='' AND project=? AND ref=?
            AND metric=? AND amount IS NOT NULL AND at>=?",
            rusqlite::params_from_iter(params),
            |r| r.get(0),
        )
        .map(Some)
        .or_else(|e| match e {
            rusqlite::Error::QueryReturnedNoRows => Ok(None),
            e => Err(py::sql_error(e)),
        })?;
    match row {
        None => Ok(None),
        Some(rusqlite::types::Value::Text(h)) => Ok(Some(h)),
        Some(_) => Err(Error::new(FALLBACK, "non-text fact hash")),
    }
}

fn source_value(c: &Store, a: &Value) -> Result<Value, Error> {
    Ok(source(c, a)?.map_or(Value::Null, Value::String))
}

/// `_plan(c, a)`: preview or bind a protected route comparison.
fn plan(c: &mut Store, a: &Value) -> Result<Value, Error> {
    const FIELDS: &[&str] = &[
        "project",
        "ticket",
        "metric",
        "ref",
        "hypothesis",
        "baseline",
        "candidate",
        "score",
        "cases",
        "grant",
        "repeats",
        "minimum",
        "approve",
    ];
    let args = object(a)?;
    require(
        args.keys().all(|k| FIELDS.contains(&k.as_str())),
        "protected_evaluation",
        "",
    )?;
    let ticket = c.need("ticket", &safe(at(a, "ticket")?)?)?;
    let project = c.need("project", &safe(at(a, "project")?)?)?;
    require(
        py::eq(at(&ticket, "project")?, at(&project, "id")?),
        "scope",
        "",
    )?;
    let g = at(a, "grant")?;
    let grant_ok = match g {
        Value::Object(m) => {
            let names = ["automatic", "pilot", "until", "seconds"];
            m.len() == names.len()
                && names.iter().all(|k| m.contains_key(*k))
                && at(g, "automatic")?.is_boolean()
                && at(g, "pilot")?.is_boolean()
                && is_int(at(g, "until")?)
                && gt(at(g, "until")?, &json!(now()))?
                && is_int(at(g, "seconds")?)
                && gt(at(g, "seconds")?, &json!(0))?
        }
        _ => false,
    };
    require(grant_ok, "invalid_grant", "")?;
    let score = at(a, "score")?;
    let mut scores = vec!["elapsed", "distance", "discovery"];
    scores.extend(trials::DIAGNOSTICS.iter().map(|(k, _)| *k));
    require(
        scores.iter().any(|s| py::eq(score, &json!(s)))
            && !py::eq(at(a, "baseline")?, at(a, "candidate")?),
        "invalid_trial",
        "",
    )?;
    let hypothesis_ok = match at(a, "hypothesis")? {
        Value::String(h) => !py::strip(h).is_empty() && h.len() <= 512,
        _ => false,
    };
    require(hypothesis_ok, "invalid_hypothesis", "")?;
    let cases = at(a, "cases")?.clone();
    let repeats = get_or(a, "repeats", json!(2))?;
    let minimum = get_or(a, "minimum", json!(0.05))?;
    let bounds_ok = match &cases {
        Value::Array(items) => {
            (4..=10).contains(&items.len())
                && is_int(&repeats)
                && le(&json!(2), &repeats)?
                && le(&repeats, &json!(4))?
                && matches!(minimum, Value::Number(_))
                && le(&json!(0.05), &minimum)?
                && le(&minimum, &json!(1))?
        }
        _ => false,
    };
    require(bounds_ok, "trial_bounds", "")?;
    let Value::Array(cases) = cases else {
        unreachable!("checked")
    };
    let repeats_n = repeats.as_i64().unwrap_or(0);
    let score_text = score.as_str().unwrap_or_default().to_string();
    let diagnostic = trials::DIAGNOSTICS.iter().any(|(k, _)| *k == score_text);
    require(
        !diagnostic || !py::truthy(at(g, "pilot")?),
        "diagnostic_only",
        "",
    )?;
    let mut controls = Map::new();
    for case in &cases {
        let ok = match case {
            Value::Object(m) => {
                m.keys()
                    .all(|k| ["input", "expected", "max_extra_seconds"].contains(&k.as_str()))
                    && m.contains_key("input")
                    && (score_text == "distance" || m.contains_key("expected"))
            }
            _ => false,
        };
        require(ok, "invalid_case", "")?;
        if diagnostic {
            trials::validate_diagnostic(case, score)?;
        }
        if score_text == "discovery" {
            trials::validate_discovery(case)?;
        }
        if let Some(limit) = case.get("max_extra_seconds") {
            require(
                score_text == "elapsed"
                    && matches!(limit, Value::Number(_))
                    && le(&json!(0), limit)?
                    && le(limit, &json!(5))?,
                "invalid_guardrail",
                "",
            )?;
            controls.insert(dig(at(case, "input")?)?, limit.clone());
        }
    }
    require(cases.len() - controls.len() >= 4, "trial_bounds", "")?;
    let mut inputs: Vec<String> = Vec::new();
    for case in &cases {
        let d = dig(at(case, "input")?)?;
        if !inputs.contains(&d) {
            inputs.push(d);
        }
    }
    require(inputs.len() == cases.len(), "duplicate_case", "")?;
    let ceiling = (12 * repeats_n + 10) * cases.len() as i64;
    require(le(&json!(ceiling), at(g, "seconds")?)?, "trial_budget", "")?;
    let metric = safe(at(a, "metric")?)?;
    let fact = source(c, a)?;
    require(
        fact.as_deref().is_some_and(|f| !f.is_empty()),
        "observation_required",
        "",
    )?;
    let fact = fact.unwrap_or_default();
    let mut methods = Vec::new();
    for k in ["baseline", "candidate"] {
        methods.push(trials::profile(c, &json!(safe(at(a, k)?)?))?);
    }
    let mut pins = Map::new();
    for p in &methods {
        pins.insert(key_text(at(p, "id")?)?, at(p, "rev")?.clone());
    }
    let comparable = economy::class(&ticket)?;
    let route = dig(&json!([comparable, at(&ticket, "role")?]))?;
    // Changing the hypothesis text, order, time limit or grant does not buy another run.
    let mut cases = cases;
    if score_text == "discovery" {
        // The order of findings or their detecting probes is immaterial.
        let mut out = Vec::new();
        for case in &cases {
            let mut groups = Vec::new();
            for hits in py::iterate(at(case, "expected")?)? {
                groups.push(Value::Array(sorted(py::iterate(&hits)?)?));
            }
            out.push(Value::Object(with(
                case,
                &[("expected", Value::Array(sorted(groups)?))],
            )?));
        }
        cases = out;
    }
    let mut keyed = Vec::new();
    for case in cases {
        keyed.push((dig(&case)?, case));
    }
    keyed.sort_by(|x, y| x.0.cmp(&y.0));
    let cases: Vec<Value> = keyed.into_iter().map(|(_, v)| v).collect();
    let mut method_pins = Vec::new();
    for p in &methods {
        method_pins.push(json!([at(p, "id")?, at(p, "rev")?]));
    }
    let ident = dig(&json!([
        at(&project, "id")?,
        at(&project, "rev")?,
        comparable,
        fact,
        score,
        method_pins,
        cases,
        fingerprint(c)?
    ]))?;
    if let Some(old) = c.get("improvement", &ident)?.filter(py::truthy) {
        return Ok(py::merge(&brief(c, &old)?, json!({"duplicate": true})));
    }
    let plan = json!({
        "project": at(&project, "id")?,
        "policy": at(&project, "rev")?,
        "ticket": at(&ticket, "id")?,
        "ticket_revision": at(&ticket, "rev")?,
        "route": route,
        "metric": metric,
        "ref": at(a, "ref")?,
        "observation": fact,
        "hypothesis": at(a, "hypothesis")?,
        "minimum": minimum,
        "evaluator": fingerprint(c)?,
        "controls": controls,
        "profiles": pins,
        "score": score,
        "baseline": at(a, "baseline")?,
        "candidate": at(a, "candidate")?,
        "count": cases.len(),
        "repeats": repeats,
        "ceiling": ceiling,
        "cash": 0,
        "grant": g,
    });
    let approval = dig(&json!([c.instance, ident, plan]))?;
    if !args.contains_key("approve") {
        return Ok(json!({
            "preview": true,
            "digest": approval,
            "id": ident,
            "grant": g,
            "cash": 0,
            "max_seconds": ceiling,
            "comparisons": cases.len() as i64 * repeats_n,
            "minimum": minimum,
            "control_cases": controls.len(),
        }));
    }
    require(
        py::eq(at(a, "approve")?, &json!(approval)),
        "plan_changed",
        "",
    )?;
    let request = json!({
        "id": ident, "kind": "route", "ticket": at(&ticket, "id")?, "cases": cases,
        "metric": score, "baseline": at(a, "baseline")?, "candidate": at(a, "candidate")?,
        "until": at(g, "until")?, "repeats": repeats, "runs": cases.len(),
    });
    let suite = trials::register(c, &request, diagnostic)?;
    // Prepared suites are deliberately invisible to ordinary learning.scan and learning.run.
    let prepared = with(&suite, &[("state", json!("prepared"))])?;
    let suite = put(
        c,
        "suite",
        &json!(ident),
        &prepared,
        Some(at(&suite, "rev")?),
    )?;
    let bound = with(
        &plan,
        &[
            ("state", json!("prepared")),
            ("suite_revision", at(&suite, "rev")?.clone()),
            ("book", at(&suite, "casebook")?.clone()),
            ("batches", json!([])),
            ("seconds", json!(0)),
        ],
    )?;
    let plan = put(c, "improvement", &json!(ident), &bound, Some(&json!(0)))?;
    brief(c, &plan)
}

/// `_judge(c, p, suite)`: only controller-scored outputs enter the decision. Repetitions share
/// one case.
fn judge(c: &mut Store, p: &mut Map<String, Value>, suite: &Value) -> Result<(), Error> {
    let pv = Value::Object(p.clone());
    let mut rows = Vec::new();
    let mut last = Value::Null;
    for eid in py::iterate(at(&pv, "batches")?)? {
        let ev = c.need_value("evaluation", &eid)?;
        require(
            py::eq(at(&ev, "suite")?, at(&pv, "id")?)
                && py::eq(at(&ev, "evaluator")?, &json!(trials::fingerprint(&c.root)?))
                && py::eq(at(&ev, "profiles")?, at(&pv, "profiles")?)
                && py::eq(at(&ev, "pairs")?, at(&pv, "repeats")?),
            "stale_evaluation",
            "",
        )?;
        let evidence = py::iterate(at(&ev, "evidence")?)?;
        let first = evidence
            .first()
            .ok_or_else(|| Error::raised("IndexError"))?;
        rows.extend(py::iterate(&loads(&read(c, first)?)?)?);
        last = ev;
    }
    let controls = at(&pv, "controls")?;
    let mut measured = Vec::new();
    for r in rows {
        if !py::within(controls, at(&r, "case")?)? {
            measured.push(r);
        }
    }
    let result = economy_learn::paired(c, &Value::Array(measured.clone()), at(&pv, "minimum")?)?;
    let mut summary = Map::new();
    for k in [
        "relative_gain",
        "approx_margin",
        "independent_cases",
        "cost_per_acceptance",
    ] {
        summary.insert(k.into(), at(&result, k)?.clone());
    }
    p.insert("summary".into(), Value::Object(summary));
    let verdict = at(&result, "verdict")?.clone();
    p.insert("state".into(), verdict.clone());
    p.insert("verdict".into(), verdict);
    p.insert("reason".into(), get(&result, "reason")?.clone());
    let pv = Value::Object(p.clone());
    if is(at(&pv, "state")?, "accepted") && py::truthy(at(at(&pv, "grant")?, "pilot")?) {
        // Pilot authority is local, limited to the registered class and revocable.
        // Never replace a choice made by another intervention.
        let active = lookup_or_empty(c, "choice", at(&pv, "route")?)?;
        if py::truthy(get(&active, "profile")?) && gt(at(&active, "until")?, &json!(now()))? {
            p.insert("reason".into(), json!("preexisting_choice"));
            return Ok(());
        }
        let eid = dig(at(&pv, "batches")?)?;
        let marked = with(suite, &[("batch", json!(eid))])?;
        let suite = put(
            c,
            "suite",
            at(suite, "id")?,
            &marked,
            Some(at(suite, "rev")?),
        )?;
        if last.is_null() {
            return Err(Error::raised("UnboundLocalError"));
        }
        let data = json!({
            "project": at(&pv, "project")?,
            "target": at(&pv, "ticket")?,
            "ticket": at(&last, "ticket")?,
            "suite": at(&pv, "id")?,
            "revision": at(&suite, "rev")?,
            "profiles": at(&pv, "profiles")?,
            "evaluator": at(&suite, "evaluator")?,
            "casebook": at(&pv, "book")?,
            "metric": at(&suite, "metric")?,
            "result": result,
            "evidence": at(&result, "evidence")?,
            "pairs": measured.len(),
            "components": at(&pv, "batches")?,
            "seconds": 0,
            "cash": 0,
        });
        put(
            c,
            "evaluation",
            &json!(eid),
            object(&data)?,
            Some(&json!(0)),
        )?;
        trials::award(c, &suite, &measured)?;
        p.insert("state".into(), json!("pilot"));
        p.insert("evaluation".into(), json!(eid));
    }
    Ok(())
}

/// `_stop(c, p, reason)`.
fn stop(c: &Store, p: &Value, reason: &Value) -> Result<Value, Error> {
    let s = py::context_get(c, "suite", at(p, "id")?)?;
    if let Some(s) = s.filter(py::truthy)
        && py::eq(at(&s, "rev")?, at(p, "suite_revision")?)
    {
        let finished = with(&s, &[("state", json!("finished")), ("remaining", json!(0))])?;
        put(c, "suite", at(p, "id")?, &finished, Some(at(&s, "rev")?))?;
    }
    let stopped = with(
        p,
        &[("state", json!("unavailable")), ("reason", reason.clone())],
    )?;
    let p = put(
        c,
        "improvement",
        at(p, "id")?,
        &stopped,
        Some(at(p, "rev")?),
    )?;
    brief(c, &p)
}

/// `reconcile(c, p)`: a slice commits one running revision before releasing the writer lock.
pub fn reconcile(c: &mut Store, p: &Value) -> Result<Value, Error> {
    let s = py::context_get(c, "suite", at(p, "id")?)?;
    let Some(s) = s.filter(py::truthy) else {
        return Ok(p.clone());
    };
    if !is(at(p, "state")?, "prepared") {
        return Ok(p.clone());
    }
    // A previous learning scan may already have written the interruption.
    let delta = py::sub(at(&s, "rev")?, at(p, "suite_revision")?)?;
    let state = at(&s, "state")?;
    let expected = (is(state, "running") && py::eq(&delta, &json!(1)))
        || (is(state, "interrupted") && py::eq(&delta, &json!(2)));
    if !expected {
        return Ok(p.clone());
    }
    let s = trials::reconcile_lease(c, &s)?;
    if !is(at(&s, "state")?, "interrupted") {
        return Ok(p.clone());
    }
    let closed = with(
        p,
        &[
            ("state", json!("unavailable")),
            ("reason", json!("unconfirmed_attempt")),
        ],
    )?;
    put(c, "improvement", at(p, "id")?, &closed, Some(at(p, "rev")?))
}

/// `_slice(c, p, automatic=False)`: one complete paired case.
fn slice(c: &mut Store, p: &Value, automatic: bool) -> Result<Value, Error> {
    require(is(at(p, "state")?, "prepared"), "closed", "")?;
    let current = reconcile(c, p)?;
    if !py::eq(at(&current, "rev")?, at(p, "rev")?) {
        return brief(c, &current);
    }
    let s = c.need_value("suite", at(p, "id")?)?;
    require(
        !is(at(&s, "state")?, "running") || le(at(&s, "expires")?, &json!(now()))?,
        "busy",
        "",
    )?;
    if !py::eq(at(&s, "rev")?, at(p, "suite_revision")?) || !is(at(&s, "state")?, "prepared") {
        return stop(c, p, &json!("stale_suite"));
    }
    if le(at(at(p, "grant")?, "until")?, &json!(now() + 5))? {
        return stop(c, p, &json!("expired"));
    }
    let system = c.need("system", "instance")?;
    require(!py::truthy(at(&system, "paused")?), "paused", "")?;
    let target = c.need_value("ticket", at(p, "ticket")?)?;
    if !py::eq(
        at(p, "policy")?,
        at(&c.need_value("project", at(p, "project")?)?, "rev")?,
    ) || !py::eq(at(p, "ticket_revision")?, at(&target, "rev")?)
        || !is(at(p, "evaluator")?, &fingerprint(c)?)
    {
        return stop(c, p, &json!("environment_changed"));
    }
    if !py::eq(&source_value(c, p)?, at(p, "observation")?) {
        return stop(c, p, &json!("observation_changed"));
    }
    if ready_work(c)? {
        return Err(Error::new("competing_work", ""));
    }
    let system_rev = at(&system, "rev")?.clone();
    let (project, policy) = (at(p, "project")?.clone(), at(p, "policy")?.clone());
    let before_launch = |c: &mut Store| -> Result<(), Error> {
        // Each program releases the controller lock. Never carry old authority
        // into the next invocation, including the other arm of a pair.
        let current = c.need("system", "instance")?;
        require(
            py::eq(at(&current, "rev")?, &system_rev)
                && (!automatic || py::truthy(at(&current, "autonomous")?)),
            "automation_changed",
            "",
        )?;
        require(
            py::eq(at(&c.need_value("project", &project)?, "rev")?, &policy),
            "environment_changed",
            "",
        )?;
        require(!ready_work(c)?, "competing_work", "")
    };
    // Every slice runs a complete paired case, settles its actual reservation,
    // and releases the slot. A replacement session starts from the next case.
    let mut cases = py::iterate(&loads(&read(c, at(p, "book")?)?)?)?;
    let seed = at(p, "id")?
        .as_str()
        .ok_or_else(|| Error::new(FALLBACK, "non-text improvement id"))?;
    Random::new(seed).shuffle(&mut cases);
    let done = list_len(at(p, "batches")?)?;
    let case = cases
        .get(done)
        .cloned()
        .ok_or_else(|| Error::raised("IndexError"))?;
    let selected = c.blob(canon(&json!([case]))?.as_bytes())?;
    let ready = with(
        &s,
        &[("casebook", json!(selected)), ("state", json!("ready"))],
    )?;
    let ev = trials::run(c, &Value::Object(ready), true, Some(&before_launch))?;
    let latest = c.need_value("improvement", at(p, "id")?)?;
    let current = reconcile(c, &latest)?;
    if !py::eq(at(&current, "rev")?, at(p, "rev")?) {
        return brief(c, &current);
    }
    let s = c.need_value("suite", at(p, "id")?)?;
    require(
        py::eq(get(&s, "batch")?, at(&ev, "id")?),
        "stale_evaluation",
        "",
    )?;
    let mut p = object(p)?.clone();
    match p.get_mut("batches") {
        Some(Value::Array(b)) => b.push(at(&ev, "id")?.clone()),
        _ => return Err(Error::raised("AttributeError")),
    }
    let seconds = py::add(&p["seconds"], at(&ev, "seconds")?)?;
    p.insert("seconds".into(), seconds);
    let result = at(&ev, "result")?;
    let verdict = at(result, "verdict")?;
    if is(verdict, "unavailable") {
        p.insert("state".into(), json!("unavailable"));
        p.insert(
            "reason".into(),
            get_or(result, "reason", json!("missing_evidence"))?,
        );
    } else if is(verdict, "regression") {
        p.insert("state".into(), json!("regression"));
        p.insert("verdict".into(), json!("regression"));
        p.insert("reason".into(), json!("protected_case"));
    } else if let Some(limit) = case.get("max_extra_seconds")
        && {
            let evidence = py::iterate(at(&ev, "evidence")?)?;
            let first = evidence
                .first()
                .ok_or_else(|| Error::raised("IndexError"))?;
            let mut over = false;
            for row in py::iterate(&loads(&read(c, first)?)?)? {
                let extra = py::sub(
                    at(at(&row, "new")?, "seconds")?,
                    at(at(&row, "old")?, "seconds")?,
                )?;
                if gt(&extra, limit)? {
                    over = true;
                    break;
                }
            }
            over
        }
    {
        p.insert("state".into(), json!("regression"));
        p.insert("verdict".into(), json!("regression"));
        p.insert("reason".into(), json!("control_failed"));
    } else if le(
        at(at(&Value::Object(p.clone()), "grant")?, "until")?,
        &json!(now()),
    )? || !is(&p["evaluator"], &fingerprint(c)?)
        || !py::eq(at(&c.need("system", "instance")?, "rev")?, &system_rev)
    {
        p.insert("state".into(), json!("unavailable"));
        p.insert("reason".into(), json!("environment_changed"));
    } else {
        // A failing read after an execution cannot erase its actual cost.
        match source_value(c, &Value::Object(p.clone())) {
            Ok(fact) => {
                if !py::eq(&fact, &p["observation"]) {
                    p.insert("state".into(), json!("unavailable"));
                    p.insert("reason".into(), json!("observation_changed"));
                }
            }
            Err(e) if caught(&e) => {
                p.insert("state".into(), json!("unavailable"));
                p.insert("reason".into(), json!("missing_evidence"));
            }
            Err(e) => return Err(e),
        }
    }
    let complete = list_len(&p["batches"])? == cases.len();
    let state = if complete || !is(&p["state"], "prepared") {
        "finished"
    } else {
        "prepared"
    };
    let finished = with(
        &s,
        &[("state", json!(state)), ("casebook", p["book"].clone())],
    )?;
    let s = put(
        c,
        "suite",
        &p["id"].clone(),
        &finished,
        Some(at(&s, "rev")?),
    )?;
    p.insert("suite_revision".into(), at(&s, "rev")?.clone());
    if complete && is(&p["state"], "prepared") {
        judge(c, &mut p, &s)?;
    }
    let rev = p["rev"].clone();
    let id = p["id"].clone();
    let p = put(c, "improvement", &id, &p, Some(&rev))?;
    brief(c, &p)
}

/// `_withdraw(c, p)`.
fn withdraw(c: &Store, p: &Value) -> Result<Value, Error> {
    if is(at(p, "state")?, "pilot") {
        let choice = c.need_value("choice", at(p, "route")?)?;
        require(
            py::eq(get(&choice, "evaluation")?, at(p, "evaluation")?),
            "superseded",
            "",
        )?;
        if py::truthy(get(&choice, "profile")?) {
            let reverted = with(
                &choice,
                &[
                    ("profile", Value::Null),
                    ("stage", json!("reverted")),
                    ("reason", json!("withdrawn")),
                ],
            )?;
            put(
                c,
                "choice",
                at(p, "route")?,
                &reverted,
                Some(at(&choice, "rev")?),
            )?;
        }
    } else {
        require(is(at(p, "state")?, "prepared"), "closed", "")?;
        let suite = c.need_value("suite", at(p, "id")?)?;
        require(
            !is(at(&suite, "state")?, "running") || le(at(&suite, "expires")?, &json!(now()))?,
            "busy",
            "",
        )?;
        if py::eq(at(&suite, "rev")?, at(p, "suite_revision")?) {
            let finished = with(
                &suite,
                &[("state", json!("finished")), ("remaining", json!(0))],
            )?;
            put(
                c,
                "suite",
                at(p, "id")?,
                &finished,
                Some(at(&suite, "rev")?),
            )?;
        }
    }
    let withdrawn = with(p, &[("state", json!("withdrawn"))])?;
    let p = put(
        c,
        "improvement",
        at(p, "id")?,
        &withdrawn,
        Some(at(p, "rev")?),
    )?;
    brief(c, &p)
}

/// `due(c)`: at most one bounded evaluation slice per minute, only on an idle autonomous tick.
/// `None` where Python returns None.
pub fn due(c: &mut Store) -> Result<Option<Value>, Error> {
    let system = c.need("system", "instance")?;
    let clock = c.get("improvement_clock", "idle")?.unwrap_or_else(py::dict);
    if !py::truthy(at(&system, "autonomous")?)
        || py::truthy(at(&system, "paused")?)
        || gt(&get_or(&clock, "due", json!(0))?, &json!(now()))?
    {
        return Ok(None);
    }
    let row: Option<String> = c
        .db()
        .query_row(
            "SELECT data FROM records WHERE kind='improvement'
        AND json_extract(data,'$.state')='prepared' AND json_extract(data,'$.grant.automatic')=1
        ORDER BY rowid LIMIT 1",
            [],
            |r| r.get(0),
        )
        .map(Some)
        .or_else(|e| match e {
            rusqlite::Error::QueryReturnedNoRows => Ok(None),
            e => Err(py::sql_error(e)),
        })?;
    let Some(row) = row else {
        return Ok(None);
    };
    let p = mw_store::stored(&row)?;
    // Trials commit their launch before releasing the controller lock. Preserve
    // earlier scheduler work if a precondition fails before the first launch.
    c.checkpoint()?;
    let tick = |c: &Store| {
        let mut m = Map::new();
        m.insert("due".into(), json!(now() + 60));
        c.put("improvement_clock", "idle", &m, None)
    };
    let attempt = (|| -> Result<Value, Error> {
        tick(c)?;
        slice(c, &p, true)
    })();
    match attempt {
        Ok(v) => Ok(Some(v)),
        Err(e) if caught(&e) => {
            c.rollback();
            c.lock()?;
            let reason = if py::is_error(&e) {
                e.code.clone()
            } else {
                "instrument_unavailable".to_string()
            };
            tick(c)?;
            let current = c.need_value("improvement", at(&p, "id")?)?;
            if py::eq(at(&current, "rev")?, at(&p, "rev")?)
                && !["competing_work", "busy", "paused"].contains(&reason.as_str())
            {
                stop(c, &current, &json!(reason))?;
            }
            Ok(None)
        }
        Err(e) => Err(e),
    }
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    if op == "improvement.next" {
        return next(c, a);
    }
    require(c.role == "owner", "denied", "")?;
    if op == "improvement.plan" {
        return plan(c, a);
    }
    let args = object(a)?;
    let ok = args.len() == 2
        && args.contains_key("id")
        && args.contains_key("expected")
        && is_int(at(a, "expected")?);
    require(ok, "protected_evaluation", "")?;
    let p = c.need("improvement", &safe(at(a, "id")?)?)?;
    require(
        py::eq(at(&p, "rev")?, at(a, "expected")?),
        "stale_revision",
        "",
    )?;
    if op == "improvement.run" {
        slice(c, &p, false)
    } else {
        withdraw(c, &p)
    }
}
