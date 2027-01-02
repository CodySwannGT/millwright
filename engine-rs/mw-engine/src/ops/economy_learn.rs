//! Port of `engine/economy_learn.py`: versioned denominators, scoped trials and reversible local
//! interventions. Python registers these operations under `economy` (`economy.handle` falls
//! through to `economy_learn.handle` for every operation of `ECONOMY_LEARN`); Rust gives them their
//! own owner so they are served, and proven, on their own.
//!
//! Three paths reach an operation through `c.call` after an effect outside the database, where a
//! fallback to Python would repeat that effect: `learning.report` submits a follow-up ticket after
//! its browser runs, `learning.receive` after `openssl`, and a scheduled or requested trial of an
//! experiment (`learning.run`, `learning.scan`) may revise its ticket after the trial's processes.
//! Each such operation checks first that the operation it would call is served in Rust (`needs`)
//! and goes to Python before any effect otherwise, so `OWNER.calls` stays empty and the other
//! operations are served now (as `signals.rs` does). `discover_reviews` calls `ticket.submit` only
//! after database writes, so `learning.scan` falls back there naturally when a lesson is due.
//!
//! `experiment.reverse` with a reason that is not text goes to Python before `delivery.rollback`,
//! whose Rust port takes the reason as text.

use super::Owner;
use super::{economy, economy_exchange, economy_trials, standing};
use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Store, now, require, uid};
use serde_json::{Map, Value, json};
use std::cmp::Ordering;

pub const OWNER: Owner = Owner {
    module: "economy_learn",
    ops: &[
        "learning.publisher",
        "learning.pin",
        "learning.approve",
        "learning.export",
        "learning.qualify",
        "learning.register",
        "learning.run",
        "objective.set",
        "objective.record",
        "objective.result",
        "experiment.start",
        "experiment.evaluate",
        "experiment.expose",
        "experiment.reverse",
        "learning.scan",
        "learning.add",
        "learning.compare",
        "learning.drift",
        "learning.report",
        "learning.status",
        "learning.sharing",
        "learning.identity",
        "learning.propose",
        "learning.trust",
        "learning.receive",
    ],
    // `ticket.submit` and `ticket.revise` are reached with `crate::call`; every path that could
    // reach one after an external effect checks `needs` first (see the module header), so listing
    // them here would only keep every operation with Python.
    calls: &[],
    handle,
};

/// The operations of `ECONOMY_EXCHANGE`, which `handle` passes to `economy_exchange`.
const EXCHANGE: &[&str] = &[
    "learning.publisher",
    "learning.pin",
    "learning.approve",
    "learning.export",
    "learning.qualify",
];

// ---- Python semantics used throughout.

fn at<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::at(v, key)
}

/// `d.get(key)`: None when missing, AttributeError when `d` is not a dict.
fn get<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    Ok(py::get_opt(v, key)?.unwrap_or(&Value::Null))
}

/// `d.get(key, default)`.
fn get_or(v: &Value, key: &str, default: Value) -> Result<Value, Error> {
    Ok(py::get_opt(v, key)?.cloned().unwrap_or(default))
}

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn canon(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

/// `v == "text"`.
fn is(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

/// `v in (names...)`.
fn one_of(v: &Value, names: &[&str]) -> bool {
    names.iter().any(|n| is(v, n))
}

fn order(a: &Value, b: &Value) -> Result<Ordering, Error> {
    py::ordering(a, b)
}

fn lt(a: &Value, b: &Value) -> Result<bool, Error> {
    Ok(order(a, b)? == Ordering::Less)
}

fn le(a: &Value, b: &Value) -> Result<bool, Error> {
    Ok(order(a, b)? != Ordering::Greater)
}

fn gt(a: &Value, b: &Value) -> Result<bool, Error> {
    Ok(order(a, b)? == Ordering::Greater)
}

fn ge(a: &Value, b: &Value) -> Result<bool, Error> {
    Ok(order(a, b)? != Ordering::Less)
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

fn object(v: &Value) -> Result<&Map<String, Value>, Error> {
    v.as_object().ok_or_else(|| Error::raised("TypeError"))
}

/// A record id passed to `c.put`: every caller here passes a string; others stay with Python.
fn key_text(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => Ok(s.clone()),
        _ => Err(Error::new(FALLBACK, "non-text record id")),
    }
}

/// `c.put(kind, id, data, expected)`: `None` skips the check, otherwise `rev == expected`.
fn put(
    c: &Store,
    kind: &str,
    id: &Value,
    data: &Map<String, Value>,
    expected: &Value,
) -> Result<Value, Error> {
    let id = key_text(id)?;
    require(c.in_transaction(), "unlocked", "")?;
    if expected.is_null() {
        return c.put(kind, &id, data, None);
    }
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

/// `c.get(kind, id)` for any JSON id.
fn lookup(c: &Store, kind: &str, id: &Value) -> Result<Option<Value>, Error> {
    py::context_get(c, kind, id)
}

/// `c.get(kind, id, {})`.
fn lookup_or_empty(c: &Store, kind: &str, id: &Value) -> Result<Value, Error> {
    Ok(lookup(c, kind, id)?.unwrap_or_else(py::dict))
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

/// `len(x)`.
fn length(v: &Value) -> Result<usize, Error> {
    match v {
        Value::Array(a) => Ok(a.len()),
        Value::Object(m) => Ok(m.len()),
        Value::String(s) => Ok(s.chars().count()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `x in d` for a dict or a list (a tuple literal compares by `==`).
fn member(container: &Value, x: &Value) -> Result<bool, Error> {
    py::within(container, x)
}

/// A hashable value as a set or dict key: equal Python values (1, 1.0, True) give equal keys.
fn hkey(v: &Value) -> Result<String, Error> {
    py::hashable(v)?;
    Ok(match v {
        Value::Bool(b) => format!("n{}", u8::from(*b)),
        Value::Number(n) => match (n.as_i64(), n.as_u64(), n.as_f64()) {
            (Some(i), _, _) => format!("n{i}"),
            (None, Some(u), _) => format!("n{u}"),
            (_, _, Some(f)) if f.fract() == 0.0 && f.abs() < 9.2e18 => format!("n{}", f as i64),
            (_, _, Some(f)) => format!("f{}", py::float_repr(f)),
            _ => "?".into(),
        },
        Value::String(s) => format!("s{s}"),
        Value::Null => "None".into(),
        _ => unreachable!("hashable"),
    })
}

/// A tuple key of hashable values.
fn tuple_key(parts: &[&Value]) -> Result<String, Error> {
    let mut out = String::new();
    for p in parts {
        let k = hkey(p)?;
        out.push_str(&format!("{}:{k}", k.len()));
    }
    Ok(out)
}

/// An insertion-ordered set of hashable keys.
#[derive(Default, Clone)]
struct Keys(Vec<String>);

impl Keys {
    fn add(&mut self, k: String) {
        if !self.0.contains(&k) {
            self.0.push(k);
        }
    }
    fn has(&self, k: &str) -> bool {
        self.0.iter().any(|x| x == k)
    }
    fn minus(&self, other: &Keys) -> Keys {
        Keys(self.0.iter().filter(|k| !other.has(k)).cloned().collect())
    }
    fn same(&self, other: &Keys) -> bool {
        self.0.len() == other.0.len() && self.0.iter().all(|k| other.has(k))
    }
    fn len(&self) -> usize {
        self.0.len()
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

/// `dict(collections.Counter(values))`, as JSON: string keys only (others stay with Python).
fn counter(values: Vec<Value>) -> Result<Value, Error> {
    let mut out = Map::new();
    for v in values {
        py::hashable(&v)?;
        let Value::String(k) = v else {
            return Err(Error::new(FALLBACK, "non-text counter key"));
        };
        let n = out.get(&k).and_then(Value::as_i64).unwrap_or(0);
        out.insert(k, json!(n + 1));
    }
    Ok(Value::Object(out))
}

/// `max(items or [0])` for a list of values.
fn max_or_zero(items: Vec<Value>) -> Result<Value, Error> {
    if items.is_empty() {
        return Ok(json!(0));
    }
    Ok(py::extreme(items.iter(), true)?.clone())
}

/// `sum(...)` of booleans, as an int.
fn count(items: impl IntoIterator<Item = bool>) -> Value {
    json!(items.into_iter().filter(|b| *b).count())
}

/// Every operation in `ops` is served in Rust, or the request goes to Python now, before any
/// effect outside the database.
fn needs(ops: &[&str]) -> Result<(), Error> {
    for op in ops {
        if !super::served(op) {
            return Err(crate::unserved(op));
        }
    }
    Ok(())
}

// ---- Calls into modules that are not in Rust yet.

/// `work.submit(c, args, instrument=...)`.
fn work_submit(c: &mut Store, args: Value, instrument: &str) -> Result<Value, Error> {
    super::work::submit(
        c,
        &args,
        &super::work::Submit {
            instrument: json!(instrument),
            ..Default::default()
        },
    )
}

/// `work.blockers(c, t, admit)`: the reasons `t` cannot be claimed now.
fn work_blockers(c: &mut Store, t: &Value, admit: bool) -> Result<Value, Error> {
    let reasons = super::work::blockers(c, t, admit, &json!("local"), false, None)?;
    Ok(json!(reasons))
}

/// `delivery.rollback(c, r, reason)`. A reason Rust cannot pass as text goes to Python before
/// the rollback's first effect.
fn delivery_rollback(c: &mut Store, r: &Value, reason: &Value) -> Result<Value, Error> {
    let Some(reason) = reason.as_str() else {
        return Err(Error::new(FALLBACK, "rollback reason is not text"));
    };
    super::delivery::rollback(c, r, reason, false)
}

/// `delivery.heads(project)`.
fn delivery_heads(project: &Value) -> Result<Value, Error> {
    super::delivery::heads(project)
}

/// `delivery.production(c, r)`.
fn delivery_production(c: &mut Store, r: &Value) -> Result<Value, Error> {
    super::delivery::production(c, r, false)
}

/// `readiness.reconcile(c, project, create=False, only={oid})`.
fn readiness_reconcile(c: &mut Store, project: &Value, oid: &str) -> Result<(), Error> {
    super::readiness::reconcile(c, project, false, Some(&[json!(oid)]), false, None)?;
    Ok(())
}

/// `observations = readiness_outcomes.measurements(c); result = observations(o)`, then
/// `readiness.reconcile(c, project, only={oid}, ingest=True, observations=observations)` and
/// `protect_exposure(c, o["project"])`.
fn standing_record(c: &mut Store, o: &Value, oid: &str) -> Result<Value, Error> {
    let mut observations = super::readiness_outcomes::Measurements::new(None);
    let result = observations.observe(c, o, None)?;
    let project = c.need_value("project", at(o, "project")?)?;
    super::readiness::reconcile(
        c,
        &project,
        true,
        Some(&[json!(oid)]),
        true,
        Some(&mut observations),
    )?;
    protect_exposure(c, at(o, "project")?)?;
    Ok(result)
}

// ---- The module.

/// `identity(x)`: `(x["release"], x["subject"])`.
fn identity(x: &Value) -> Result<String, Error> {
    let release = at(x, "release")?;
    let subject = at(x, "subject")?;
    tuple_key(&[release, subject])
}

/// `outcome(c, o, experiment=None, *, history=False, as_of=None)`.
pub fn outcome(
    c: &Store,
    o: &Value,
    experiment: Option<&Value>,
    history: bool,
    as_of: Option<&Value>,
) -> Result<Value, Error> {
    // Trials keep their own release lifetime. Expiring a monitoring window must
    // never erase an attributed guardrail violation or a late refund.
    let experiment = experiment.filter(|e| !e.is_null());
    let at_v = match as_of.filter(|v| !v.is_null()) {
        Some(v) => v.clone(),
        None => json!(now()),
    };
    let rolling = if experiment.is_some_and(py::truthy) || history {
        Value::Null
    } else {
        get(o, "standing")?.clone()
    };
    let rolled = py::truthy(&rolling);
    let end = py::sub(&at_v, at(o, "window")?)?;
    let start = if rolled {
        py::sub(&end, at(&rolling, "seconds")?)?
    } else {
        Value::Null
    };

    // Attribute at the subject, treatment and release boundary. Keep prior
    // corrections useful even if they arrive after the attribution window.
    let wanted = match experiment {
        None => Value::Null,
        Some(e) if py::truthy(e) => at(e, "id")?.clone(),
        Some(e) => e.clone(),
    };
    let mut rows = Vec::new();
    for x in standing::rows(c, o, Some(&start))? {
        if !py::eq(at(&x, "cohort")?, at(o, "cohort")?) {
            continue;
        }
        if !py::eq(get(&x, "experiment")?, &wanted) {
            continue;
        }
        if let Some(e) = experiment.filter(|e| py::truthy(e))
            && !(py::eq(at(&x, "release")?, at(e, "release")?)
                && ge(at(&x, "at")?, at(e, "started")?)?)
        {
            continue;
        }
        rows.push(x);
    }
    if standing::numeric(o)? {
        let result = super::outcome_samples::summarize(o, &rows, &at_v)?;
        return if rolled {
            standing::annotate(o, &result, &start, &end)
        } else {
            Ok(result)
        };
    }
    let guardrails = at(o, "guardrails")?;
    let mut safety: Vec<(String, Value)> = Vec::new();
    let mut immediate = Vec::new();
    let mut next_close = None;
    if rolled {
        for r in &rows {
            if member(guardrails, at(r, "kind")?)? && gt(at(r, "at")?, &start)? {
                let h = at(r, "hash")?;
                let k = hkey(h)?;
                if !safety.iter().any(|(x, _)| *x == k) {
                    safety.push((k, h.clone()));
                }
            }
        }
        let (chosen, counts, next) = standing::rate_window(o, &rows, &start, &end)?;
        rows = chosen;
        immediate = counts;
        next_close = next;
    }

    let mut eligible = Keys::default();
    let mut orphan = Keys::default();
    for r in &rows {
        if is(at(r, "kind")?, "eligible") {
            eligible.add(identity(r)?);
        }
    }
    for r in &rows {
        if is(at(r, "kind")?, "exposure") {
            orphan.add(identity(r)?);
        }
    }
    let orphan = orphan.minus(&eligible);
    let mut exposure: Vec<(String, Value)> = Vec::new();
    for row in &rows {
        let key = identity(row)?;
        if is(at(row, "kind")?, "exposure") && eligible.has(&key) {
            let a = at(row, "at")?;
            let b = exposure
                .iter()
                .find(|(k, _)| *k == key)
                .map(|(_, v)| v.clone())
                .unwrap_or_else(|| a.clone());
            let least = if lt(&b, a)? { b } else { a.clone() };
            match exposure.iter_mut().find(|(k, _)| *k == key) {
                Some(slot) => slot.1 = least,
                None => exposure.push((key, least)),
            }
        }
    }
    let exposed = |k: &str| exposure.iter().find(|(x, _)| x == k).map(|(_, v)| v);
    let mut initial = Vec::new();
    for r in &rows {
        if exposed(&identity(r)?).is_some() {
            initial.push(r.clone());
        }
    }
    let mut observed = Vec::new();
    for r in &initial {
        let first = exposed(&identity(r)?).ok_or_else(|| Error::raised("KeyError"))?;
        if ge(at(r, "at")?, first)? {
            observed.push(r.clone());
        }
    }
    let window = at(o, "window")?;
    let mut numerator = Keys::default();
    for r in &observed {
        if !py::eq(at(r, "kind")?, at(o, "metric")?) {
            continue;
        }
        let inside = !py::truthy(window) || {
            let first = exposed(&identity(r)?).ok_or_else(|| Error::raised("KeyError"))?;
            le(at(r, "at")?, &py::add(first, window)?)?
        };
        if inside {
            numerator.add(identity(r)?);
        }
    }
    let mut refunds = Keys::default();
    for r in &observed {
        if is(at(r, "kind")?, "refund") {
            refunds.add(identity(r)?);
        }
    }
    let numerator = numerator.minus(&refunds);
    let mut capacity = Vec::new();
    for r in &initial {
        if py::eq(at(r, "kind")?, at(o, "denominator")?) {
            capacity.push(r.clone());
        }
    }
    let mut covered = Keys::default();
    for r in &capacity {
        covered.add(identity(r)?);
    }
    let denom = if py::truthy(get(o, "weighted")?) {
        let mut amounts = Vec::new();
        for r in &capacity {
            amounts.push(at(r, "amount")?.clone());
        }
        py::sum(amounts.iter())?
    } else {
        json!(covered.len())
    };
    // Trial safety signals apply from the start, even when the matching exposure is missing.
    let votes = if py::truthy(get(o, "standing")?) {
        &rows
    } else {
        &observed
    };
    let mut guard: Vec<(Value, Value)> = Vec::new();
    if rolled {
        for (k, n) in immediate {
            guard.push((k, json!(n)));
        }
    } else {
        for k in py::iterate(guardrails)? {
            let mut seen = Keys::default();
            for r in votes {
                if py::eq(at(r, "kind")?, &k) {
                    seen.add(identity(r)?);
                }
            }
            let n = json!(seen.len());
            py::hashable(&k)?;
            match guard.iter_mut().find(|(x, _)| py::eq(x, &k)) {
                Some(slot) => slot.1 = n,
                None => guard.push((k, n)),
            }
        }
    }
    let mut danger = false;
    for (k, n) in &guard {
        let limit = py::value::getitem_value(guardrails, k)?;
        if gt(n, limit)? {
            danger = true;
            break;
        }
    }
    let mut material = Vec::new();
    for x in &observed {
        if !is(at(x, "kind")?, "click") {
            material.push(at(x, "at")?.clone());
        }
    }
    let freshness = get_or(o, "freshness", json!(86400))?;
    let mut healthy = !material.is_empty() && {
        let latest = py::extreme(material.iter(), true)?;
        le(&py::sub(&at_v, latest)?, &freshness)?
    };
    if rolled {
        healthy = !exposure.is_empty() && {
            let latest = py::extreme(exposure.iter().map(|(_, v)| v), true)?;
            le(&py::sub(&end, latest)?, &freshness)?
        };
    }
    let mut exposure_keys = Keys::default();
    for (k, _) in &exposure {
        exposure_keys.add(k.clone());
    }
    let adequate = orphan.len() == 0
        && ge(&json!(exposure.len()), at(o, "min_sample")?)?
        && gt(&denom, &json!(0))?
        && healthy
        && exposure_keys.same(&eligible)
        && eligible.same(&covered)
        && {
            let mut all = true;
            for (_, stamp) in &exposure {
                if !le(&py::add(stamp, window)?, &at_v)? {
                    all = false;
                    break;
                }
            }
            all
        };
    let mut result = Map::new();
    result.insert("revision".into(), at(o, "rev")?.clone());
    result.insert("source".into(), at(o, "source")?.clone());
    result.insert("cohort".into(), at(o, "cohort")?.clone());
    result.insert("events".into(), json!(rows.len()));
    result.insert(
        "direction".into(),
        get_or(o, "direction", json!("maximize"))?,
    );
    result.insert("eligible".into(), json!(eligible.len()));
    result.insert("orphan_exposures".into(), json!(orphan.len()));
    result.insert(
        "missing_exposure".into(),
        json!(eligible.minus(&exposure_keys).len()),
    );
    result.insert(
        "missing_denominator".into(),
        json!(exposure_keys.minus(&covered).len()),
    );
    let period = if material.is_empty() {
        Value::Null
    } else {
        json!([
            py::extreme(material.iter(), false)?,
            py::extreme(material.iter(), true)?
        ])
    };
    result.insert("period".into(), period);
    let complete_after = if exposure.is_empty() {
        Value::Null
    } else {
        py::add(py::extreme(exposure.iter().map(|(_, v)| v), true)?, window)?
    };
    result.insert("complete_after".into(), complete_after);
    let mut hashes = Vec::new();
    for r in &rows {
        hashes.push(at(r, "hash")?.clone());
    }
    result.insert(
        "population_digest".into(),
        json!(dig(&Value::Array(sorted(hashes)?))?),
    );
    let mut guards = Map::new();
    for (k, n) in &guard {
        let Value::String(k) = k else {
            return Err(Error::new(FALLBACK, "non-text guardrail key"));
        };
        guards.insert(k.clone(), n.clone());
    }
    result.insert("guards".into(), Value::Object(guards));
    result.insert("exposure".into(), json!(exposure.len()));
    result.insert("denominator".into(), denom.clone());
    result.insert("numerator".into(), json!(numerator.len()));
    let estimate = if py::truthy(&denom) {
        py::truediv(&json!(numerator.len()), &denom)?
    } else {
        Value::Null
    };
    result.insert("estimate".into(), estimate);
    result.insert("fresh".into(), json!(healthy));
    let state = if danger {
        "guardrail"
    } else if adequate {
        "measured"
    } else {
        "insufficient"
    };
    result.insert("state".into(), json!(state));
    if rolled {
        result.insert("next_close".into(), next_close.unwrap_or(Value::Null));
        if !safety.is_empty() {
            for r in &rows {
                let h = at(r, "hash")?;
                let k = hkey(h)?;
                if !safety.iter().any(|(x, _)| *x == k) {
                    safety.push((k, h.clone()));
                }
            }
            let all: Vec<Value> = safety.into_iter().map(|(_, v)| v).collect();
            result.insert(
                "population_digest".into(),
                json!(dig(&Value::Array(sorted(all)?))?),
            );
        }
        return standing::annotate(o, &Value::Object(result), &start, &end);
    }
    Ok(Value::Object(result))
}

/// `objective_coverage(c, project)`: current objectives use indexed windows and exclude
/// treatment cohorts.
pub fn objective_coverage(c: &Store, project: &Value) -> Result<Value, Error> {
    let t = json!(now());
    let mut results = Vec::new();
    for o in c.all("objective")? {
        if py::eq(at(&o, "project")?, project) {
            results.push(outcome(c, &o, None, false, Some(&t))?);
        }
    }
    let mut measured = 0usize;
    for r in &results {
        if is(at(r, "state")?, "measured") {
            measured += 1;
        }
    }
    let mut missing = 0usize;
    for r in &results {
        if !py::truthy(at(r, "events")?) {
            missing += 1;
        }
    }
    let mut guardrail = 0usize;
    for r in &results {
        if is(at(r, "state")?, "guardrail") {
            guardrail += 1;
        }
    }
    let mut stale = 0usize;
    for r in &results {
        if py::truthy(at(r, "period")?) && !py::truthy(at(r, "fresh")?) {
            stale += 1;
        }
    }
    let state = if missing == results.len() {
        "unknown"
    } else if measured == results.len() {
        "ready"
    } else {
        "partial"
    };
    Ok(json!({
        "defined": results.len(), "measured": measured, "missing": missing,
        "guardrail": guardrail, "stale": stale, "state": state,
    }))
}

/// `gain(o, value, baseline)`.
pub fn gain(o: &Value, value: &Value, baseline: &Value) -> Result<Value, Error> {
    if is(&get_or(o, "direction", json!("maximize"))?, "maximize") {
        py::sub(value, baseline)
    } else {
        py::sub(baseline, value)
    }
}

fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

fn is_number(v: &Value) -> bool {
    matches!(v, Value::Number(_))
}

/// `o_valid(o)`.
pub fn o_valid(o: &Value) -> Result<bool, Error> {
    let numeric = economy::numeric;
    let direction = get_or(o, "direction", json!("maximize"))?;
    let mut ok = py::eq(&direction, &json!("maximize")) || py::eq(&direction, &json!("minimize"));
    if ok {
        for k in ["baseline", "window", "min_sample"] {
            if !numeric(at(o, k)?) {
                ok = false;
                break;
            }
        }
    }
    ok = ok
        && is_int(at(o, "min_sample")?)
        && is_int(at(o, "window")?)
        && numeric(&get_or(o, "freshness", json!(86400))?)
        && numeric(&get_or(o, "target", json!(0))?);
    ok = ok && at(o, "guardrails")?.is_object();
    if ok {
        for n in object(at(o, "guardrails")?)?.values() {
            if !numeric(n) {
                ok = false;
                break;
            }
        }
    }
    if ok {
        for k in ["cohort", "metric", "source", "denominator"] {
            let good = match at(o, k)? {
                Value::String(s) => !py::strip(s).is_empty(),
                _ => false,
            };
            if !good {
                ok = false;
                break;
            }
        }
    }
    if !ok {
        return Ok(false);
    }
    let metric = at(o, "metric")?;
    if one_of(metric, &["eligible", "exposure", "refund", "click"])
        || py::eq(metric, at(o, "denominator")?)
    {
        return Ok(false);
    }
    let g = get(o, "grant")?;
    if !py::truthy(g) {
        return Ok(true);
    }
    grant_valid(g)
}

/// The `and` chain of `o_valid` over a present grant.
fn grant_valid(g: &Value) -> Result<bool, Error> {
    let trials = get(g, "trials")?;
    if !(is_int(trials) && lt(&json!(0), trials)? && le(trials, &json!(256))?) {
        return Ok(false);
    }
    let plateau = get_or(g, "plateau", json!(1))?;
    if !(is_int(&plateau) && gt(&get_or(g, "plateau", json!(1))?, &json!(0))?) {
        return Ok(false);
    }
    if !is_int(get(g, "until")?) {
        return Ok(false);
    }
    for k in ["investigate", "change", "expose", "adopt", "proactive"] {
        if !get_or(g, k, json!(false))?.is_boolean() {
            return Ok(false);
        }
    }
    let exposing = !py::truthy(get(g, "expose")?)
        || (member(g, &json!("max_percent"))? && py::truthy(get(g, "change")?));
    if !exposing {
        return Ok(false);
    }
    let percent = get_or(g, "max_percent", json!(1))?;
    if !is_int(&percent) {
        return Ok(false);
    }
    let percent = get_or(g, "max_percent", json!(1))?;
    if !(lt(&json!(0), &percent)? && le(&percent, &json!(100))?) {
        return Ok(false);
    }
    if !gt(&get_or(g, "minimum", json!(0.05))?, &json!(0))? {
        return Ok(false);
    }
    if !py::truthy(get(g, "scope")?) {
        return Ok(false);
    }
    let parameters = get(g, "parameters")?;
    if !parameters.is_object() {
        return Ok(false);
    }
    for bounds in object(at(g, "parameters")?)?.values() {
        let Value::Array(items) = bounds else {
            return Ok(false);
        };
        if items.len() != 2 {
            return Ok(false);
        }
        for n in items {
            let finite = is_number(n) && n.as_f64().is_some_and(f64::is_finite);
            if !finite {
                return Ok(false);
            }
        }
        if !le(&items[0], &items[1])? {
            return Ok(false);
        }
    }
    Ok(true)
}

/// `objective(c, op, a)`.
pub fn objective(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    let oid = safe(at(a, "id")?)?;
    if op == "objective.set" {
        c.need_value("project", at(a, "project")?)?;
        let keys = [
            "baseline",
            "metric",
            "cohort",
            "denominator",
            "source",
            "window",
            "min_sample",
            "guardrails",
            "privacy",
            "stop",
        ];
        let complete = keys
            .iter()
            .all(|k| object(a).is_ok_and(|m| m.contains_key(*k)))
            && ge(at(a, "window")?, &json!(0))?
            && gt(at(a, "min_sample")?, &json!(0))?;
        require(complete, "incomplete_objective", "")?;
        require(o_valid(a)?, "invalid_objective", "")?;
        let prior = c.get("objective", &oid)?;
        require(
            match &prior {
                Some(p) if py::truthy(p) => py::eq(at(p, "project")?, at(a, "project")?),
                _ => true,
            },
            "wrong_project",
            "",
        )?;
        if object(a)?.contains_key("standing") {
            standing::validate(c, a)?;
        }
        standing::index(c)?;
        let o = put(
            c,
            "objective",
            &json!(oid),
            object(a)?,
            &get_or(a, "expected", json!(0))?,
        )?;
        let prior_standing = match &prior {
            Some(p) if py::truthy(p) => get(p, "standing")?.clone(),
            _ => Value::Null,
        };
        if py::truthy(get(&o, "standing")?) || py::truthy(&prior_standing) {
            standing::watch(c, at(&o, "project")?)?;
            let project = c.need_value("project", at(&o, "project")?)?;
            readiness_reconcile(c, &project, &oid)?;
        }
        let rev = at(&o, "rev")?.clone();
        let definition = with(&o, &[("revision", rev.clone())])?;
        c.put(
            "definition",
            &format!("{oid}-{}", py::str(&rev)),
            &definition,
            None,
        )?;
        return super::knowledge::curate(c, "objective", &o, None);
    }
    let mut o = c.need("objective", &oid)?;
    let trial = if get(a, "experiment")?.is_null() {
        None
    } else {
        Some(c.need("experiment", &safe(at(a, "experiment")?)?)?)
    };
    if let Some(t) = trial.as_ref().filter(|t| py::truthy(t)) {
        let revision = get_or(a, "revision", at(&o, "rev")?.clone())?;
        require(
            is(at(t, "objective")?, &oid)
                && py::eq(at(t, "revision")?, &revision)
                && py::truthy(get(t, "release")?),
            "wrong_experiment",
            "",
        )?;
    }
    let trial = trial.filter(py::truthy);
    if op == "objective.result" {
        if let Some(revision) = py::get_opt(a, "revision")?
            && !py::eq(revision, at(&o, "rev")?)
        {
            let d = c.need("definition", &format!("{oid}-{}", py::str(revision)))?;
            let rev = at(&d, "revision")?.clone();
            o = Value::Object(with(&d, &[("rev", rev), ("id", json!(oid))])?);
        }
        let t = json!(now());
        let mut result = outcome(c, &o, trial.as_ref(), false, Some(&t))?;
        if py::truthy(get(a, "history")?) && py::truthy(get(&o, "standing")?) && trial.is_none() {
            let history = outcome(c, &o, None, true, Some(&t))?;
            if let Value::Object(m) = &mut result {
                m.insert("history".into(), history);
            } else {
                return Err(Error::raised("TypeError"));
            }
        }
        if let Some(seen) = c.get("objective_reading", &oid)?.filter(py::truthy)
            && py::eq(at(&seen, "revision")?, at(&o, "rev")?)
            && trial.is_none()
        {
            let mut shown = Map::new();
            for k in [
                "state",
                "reason",
                "at",
                "complete",
                "gaps",
                "newest_could_not_start",
            ] {
                if let Some(v) = seen.get(k) {
                    shown.insert(k.into(), v.clone());
                }
            }
            if let Value::Object(m) = &mut result {
                m.insert("observation".into(), Value::Object(shown));
            } else {
                return Err(Error::raised("TypeError"));
            }
        }
        return Ok(result);
    }
    require(
        py::eq(at(a, "revision")?, at(&o, "rev")?),
        "stale_objective",
        "",
    )?;
    if py::get_opt(a, "observation")?.is_some_and(|v| !v.is_null()) {
        require(trial.is_none(), "measurement_schema", "")?;
        observed(c, &o, at(a, "observation")?, at(a, "events")?)?;
    }
    for row in py::iterate(at(a, "events")?)? {
        record_row(c, &o, &oid, &row, a, trial.as_ref())?;
    }
    let result = if py::truthy(get(&o, "standing")?) && trial.is_none() {
        standing_record(c, &o, &oid)?
    } else {
        outcome(c, &o, trial.as_ref(), false, None)?
    };
    if let Some(t) = &trial
        && one_of(at(t, "state")?, &["canary", "adopted"])
    {
        if is(at(&result, "state")?, "guardrail") {
            reverse(c, t, &json!("guardrail"))?;
        } else if is(at(t, "state")?, "adopted") && is(at(&result, "state")?, "measured") && {
            let g = gain(&o, at(&result, "estimate")?, at(&o, "baseline")?)?;
            let minimum = get_or(at(&o, "grant")?, "minimum", json!(0.05))?;
            lt(&g, &minimum)?
        } {
            reverse(c, t, &json!("benefit reversed"))?;
        }
    }
    Ok(result)
}

/// One row of `objective.record`.
fn record_row(
    c: &Store,
    o: &Value,
    oid: &str,
    row: &Value,
    a: &Value,
    trial: Option<&Value>,
) -> Result<(), Error> {
    const FIELDS: &[&str] = &[
        "id", "subject", "cohort", "kind", "at", "release", "amount", "source",
    ];
    let mut ok = true;
    for k in py::iterate(row)? {
        py::hashable(&k)?;
        if !k.as_str().is_some_and(|k| FIELDS.contains(&k)) {
            ok = false;
        }
    }
    if ok {
        // `row["kind"] in {"eligible", ..., o["denominator"], o["metric"], *o["guardrails"]}`.
        let kind = at(row, "kind")?;
        let mut kinds: Vec<Value> = ["eligible", "exposure", "refund", "click"]
            .iter()
            .map(|s| json!(s))
            .collect();
        kinds.push(at(o, "denominator")?.clone());
        kinds.push(at(o, "metric")?.clone());
        kinds.extend(py::iterate(at(o, "guardrails")?)?);
        for k in &kinds {
            py::hashable(k)?;
        }
        py::hashable(kind)?;
        ok = kinds.iter().any(|k| py::eq(k, kind));
    }
    ok = ok && py::eq(at(row, "source")?, at(o, "source")?);
    ok = ok && is_int(at(row, "at")?) && {
        let t = at(row, "at")?;
        le(&json!(0), t)? && le(t, &json!(now()))?
    };
    ok = ok && {
        let amount = get_or(row, "amount", json!(1))?;
        is_number(&amount)
            && le(&json!(0), &amount)?
            && le(&get_or(row, "amount", json!(1))?, &json!(1u64 << 53))?
    };
    require(ok, "measurement_schema", "")?;
    safe(at(row, "subject")?)?;
    safe(at(row, "release")?)?;
    safe(at(row, "id")?)?;
    safe(at(row, "cohort")?)?;
    if let Some(t) = trial {
        require(
            py::eq(at(row, "release")?, at(t, "release")?)
                && ge(at(row, "at")?, at(t, "started")?)?
                && py::eq(at(row, "cohort")?, at(t, "cohort")?),
            "unattributed_measurement",
            "",
        )?;
    }
    let key = dig(&json!([
        oid,
        at(o, "rev")?,
        at(row, "source")?,
        at(row, "id")?
    ]))?;
    let prior = c.get("measurement", &key)?;
    let experiment = get(a, "experiment")?.clone();
    if let Some(p) = prior.as_ref().filter(|p| py::truthy(p)) {
        require(
            py::eq(at(p, "hash")?, &json!(dig(row)?)) && py::eq(get(p, "experiment")?, &experiment),
            "measurement_conflict",
            "",
        )?;
        return Ok(());
    }
    let subject = json!(dig(&json!([
        c.instance,
        at(o, "project")?,
        at(row, "subject")?
    ]))?);
    standing::check_event(c, o, row, &experiment, &subject)?;
    let data = with(
        row,
        &[
            ("subject", subject),
            ("hash", json!(dig(row)?)),
            ("objective", json!(oid)),
            ("experiment", experiment),
            ("revision", at(o, "rev")?.clone()),
            ("amount", get_or(row, "amount", json!(1))?),
        ],
    )?;
    c.put("measurement", &key, &data, None)?;
    Ok(())
}

/// `observed(c, o, seen, events)`: keep how the last reading of the source went. One that failed
/// or missed something must not look like a quiet time.
fn observed(c: &mut Store, o: &Value, seen: &Value, events: &Value) -> Result<(), Error> {
    let fields = |state: &str| -> Option<&'static [&'static str]> {
        match state {
            "complete" => Some(&[]),
            "gap" => Some(&["after", "before"]),
            "failed" => Some(&["reason"]),
            _ => None,
        }
    };
    let Some(m) = seen.as_object() else {
        return Err(Error::new("measurement_schema", ""));
    };
    let state = m.get("state").unwrap_or(&Value::Null);
    py::hashable(state)?;
    let Some(extra) = state.as_str().and_then(fields) else {
        return Err(Error::new("measurement_schema", ""));
    };
    let state = state.as_str().unwrap_or_default();
    let failed = state == "failed";
    let needed: Vec<&str> = std::iter::once("state")
        .chain(extra.iter().copied())
        .collect();
    let fits = needed.iter().all(|k| m.contains_key(*k))
        && m.keys()
            .all(|k| needed.contains(&k.as_str()) || (!failed && k == "newest_could_not_start"))
        && !(failed && py::truthy(events));
    require(fits, "measurement_schema", "")?;
    for (name, v) in m {
        if name != "state" {
            safe(&json!(py::str(v)))?;
        }
    }
    let before = c
        .get("objective_reading", &py::str(at(o, "id")?))?
        .unwrap_or_else(|| json!({}));
    let before = if py::eq(get(&before, "revision")?, at(o, "rev")?) {
        before
    } else {
        json!({})
    };
    let mut gaps = py::iterate(py::get_opt(&before, "gaps")?.unwrap_or(&json!([])))?;
    if state == "gap" {
        gaps.push(json!({"after": m["after"], "before": m["before"], "at": now()}));
        let cut = gaps.len().saturating_sub(20);
        gaps.drain(..cut);
    }
    let complete = if state == "complete" {
        json!(now())
    } else {
        get(&before, "complete")?.clone()
    };
    let mut data = m.clone();
    data.insert("project".into(), at(o, "project")?.clone());
    data.insert("revision".into(), at(o, "rev")?.clone());
    data.insert("at".into(), json!(now()));
    data.insert("gaps".into(), Value::Array(gaps));
    data.insert("complete".into(), complete);
    c.put("objective_reading", &py::str(at(o, "id")?), &data, None)?;
    Ok(())
}

/// `protect_exposure(c, project)`: withdraw affected live trials on observed breaches. Unknowns
/// block increases.
pub fn protect_exposure(c: &mut Store, project: &Value) -> Result<(), Error> {
    let deployment = lookup_or_empty(c, "deployment", project)?;
    let pending = get(&deployment, "pending")?;
    let current = if py::truthy(pending) {
        pending.clone()
    } else {
        get(&deployment, "active")?.clone()
    };
    let release = lookup_or_empty(c, "release", &current)?;
    let manifest = get_or(&release, "manifest", py::dict())?;
    let ticket = lookup_or_empty(c, "ticket", get(&manifest, "ticket")?)?;
    let trial = lookup_or_empty(c, "experiment", get(&ticket, "experiment")?)?;
    if !py::truthy(&trial)
        || !one_of(get(&trial, "state")?, &["canary", "adopted"])
        || !py::eq(get(&trial, "release")?, get(&release, "id")?)
    {
        return Ok(());
    }
    let o = c.need_value("objective", at(&trial, "objective")?)?;
    if py::truthy(get(&o, "standing")?) && py::eq(at(&o, "rev")?, at(&trial, "revision")?) {
        if is(
            at(&outcome(c, &o, None, false, None)?, "state")?,
            "guardrail",
        ) {
            reverse(c, &trial, &json!("guardrail"))?;
        } else {
            let status = standing::blocked(c, &o, |other| outcome(c, other, None, false, None))?;
            if status.is_some_and(|s| one_of(&s, &["drift", "guardrail"])) {
                reverse(c, &trial, &json!("protected_objective"))?;
            }
        }
    }
    Ok(())
}

/// `paired(c, rows, minimum=0.05)`.
pub fn paired(c: &Store, rows: &Value, minimum: &Value) -> Result<Value, Error> {
    score_pairs(c, rows, minimum, true)
}

/// `replay_score(c, rows)`: compare previously observed outcomes without conferring holdout
/// credit.
pub fn replay_score(c: &Store, rows: &Value) -> Result<Value, Error> {
    score_pairs(c, rows, &json!(0.05), false)
}

/// `_score_pairs(c, rows, minimum, *, held_out)`.
fn score_pairs(c: &Store, rows: &Value, minimum: &Value, held_out: bool) -> Result<Value, Error> {
    let n_rows = if c.role == "owner" { length(rows)? } else { 0 };
    require(
        c.role == "owner" && (1..=5000).contains(&n_rows),
        "protected_evaluation",
        "",
    )?;
    let items = py::iterate(rows)?;
    // Positive gain means less cost per successful result. Unsuccessful work counts against the arm.
    for r in &items {
        if !py::truthy(get(r, "instrument")?)
            || get(r, "old")?.is_null()
            || get(r, "new")?.is_null()
        {
            return Ok(json!({"verdict": "unavailable", "n": n_rows}));
        }
    }
    let mut pairs = Keys::default();
    for r in &items {
        pairs.add(tuple_key(&[at(r, "case")?, at(r, "repeat")?])?);
    }
    require(pairs.len() == n_rows, "duplicate_case", "")?;
    // `gains`: a defaultdict keyed by case, in first-seen order.
    let mut gains: Vec<(String, Vec<Value>)> = Vec::new();
    let mut broken = false;
    let mut costs = [json!(0.0), json!(0.0)];
    let mut ok = [0i64, 0i64];
    for r in &items {
        let (old, new) = (at(r, "old")?, at(r, "new")?);
        let comparable = at(r, "held_out")? == &Value::Bool(held_out)
            && py::eq(at(old, "budget")?, at(new, "budget")?)
            && gt(at(old, "budget")?, &json!(0))?
            && get(old, "guardrails")? == &Value::Bool(true)
            && py::eq(at(old, "inputs")?, at(new, "inputs")?)
            && py::truthy(at(old, "inputs")?)
            && py::eq(at(old, "inputs")?, at(r, "case")?);
        require(comparable, "incomparable", "")?;
        let mut dollars = Vec::new();
        for (i, run) in [old, new].into_iter().enumerate() {
            require(
                at(run, "accepted")?.is_boolean()
                    && at(run, "regression")?.is_boolean()
                    && py::truthy(at(run, "attempts")?),
                "invalid_trial",
                "",
            )?;
            let attempts = py::iterate(at(run, "attempts")?)?;
            let expense = py::sum(attempts.iter())?;
            let mut nonnegative = true;
            for x in &attempts {
                if !ge(x, &json!(0))? {
                    nonnegative = false;
                    break;
                }
            }
            let within = nonnegative
                && le(&expense, at(run, "budget")?)?
                && expense.as_f64().is_some_and(f64::is_finite);
            require(within, "trial_budget", "")?;
            costs[i] = py::add(&costs[i], &expense)?;
            ok[i] += i64::from(at(run, "accepted")? == &Value::Bool(true));
            dollars.push(if py::truthy(at(run, "accepted")?) {
                expense
            } else {
                at(run, "budget")?.clone()
            });
        }
        broken |= py::truthy(at(new, "regression")?)
            || !py::truthy(get(new, "guardrails")?)
            || (py::truthy(at(old, "accepted")?) && !py::truthy(at(new, "accepted")?));
        let tiny = json!(1e-9);
        let floor = if gt(&tiny, &dollars[0])? {
            tiny
        } else {
            dollars[0].clone()
        };
        let g = py::truediv(&py::sub(&dollars[0], &dollars[1])?, &floor)?;
        let case = tuple_key(&[at(r, "case")?])?;
        match gains.iter_mut().find(|(k, _)| *k == case) {
            Some(slot) => slot.1.push(g),
            None => gains.push((case, vec![g])),
        }
    }
    let n = n_rows;
    // Correlated repetitions must not inflate the number of independent draws.
    let mut independent = Vec::new();
    for (_, v) in &gains {
        independent.push(py::mean(v.iter())?);
    }
    let delta = py::mean(independent.iter())?;
    let m = independent.len();
    let margin = if m > 1 {
        let s = crate::pylib::statistics::stdev(&independent)?;
        let s = s.as_f64().ok_or_else(|| Error::raised("TypeError"))?;
        json!(2.0 * s / (m as f64).sqrt())
    } else {
        json!(1)
    };
    let mut verdict = if broken { "regression" } else { "inconclusive" };
    if !broken && n >= 8 {
        let mut cases = Keys::default();
        for r in &items {
            cases.add(tuple_key(&[at(r, "case")?])?);
        }
        let shortest = gains.iter().map(|(_, v)| v.len()).min().unwrap_or(0);
        if cases.len() >= 4 && shortest >= 2 {
            let accept = ge(&py::sub(&delta, &margin)?, minimum)? && ok[1] != 0 && {
                let mine = py::truediv(&costs[1], &json!(ok[1]))?;
                let theirs = py::truediv(&costs[0], &json!(ok[0].max(1)))?;
                le(&mine, &theirs)?
            };
            if accept {
                verdict = "accepted";
            }
            // `-minimum` (a zero's sign cannot change a strict comparison).
            let negated = py::sub(&json!(0), minimum)?;
            if lt(&py::add(&delta, &margin)?, &negated)? {
                verdict = "regression";
            }
        }
    }
    let mut per = Vec::new();
    for (v, k) in costs.iter().zip(ok) {
        per.push(if k != 0 {
            py::truediv(v, &json!(k))?
        } else {
            Value::Null
        });
    }
    let evidence = c.blob(canon(rows)?.as_bytes())?;
    Ok(json!({
        "n": n,
        "accepted": ok,
        "totals": costs,
        "independent_cases": m,
        "relative_gain": delta,
        "approx_margin": margin,
        "verdict": verdict,
        "cost_per_acceptance": per,
        "evidence": [evidence],
        "evaluator": c.actor,
    }))
}

/// `propose(c, o, parameter, value)`.
pub fn propose(c: &mut Store, o: &Value, parameter: &Value, value: &Value) -> Result<Value, Error> {
    let g = get_or(o, "grant", py::dict())?;
    let delegated =
        py::truthy(get(&g, "investigate")?) && gt(&get_or(&g, "until", json!(0))?, &json!(now()))?;
    require(delegated, "delegation_required", "")?;
    let bounds = match py::value::dict_get(at(&g, "parameters")?, parameter)? {
        Some(v) => v.clone(),
        None => json!([1, 0]),
    };
    let pair = py::iterate(&bounds)?;
    if pair.len() != 2 {
        return Err(Error::raised("ValueError"));
    }
    let (low, high) = (&pair[0], &pair[1]);
    let committed = le(low, value)?
        && le(value, high)?
        && !member(&get_or(&g, "protected", json!([]))?, parameter)?;
    require(committed, "protected_commitment", "")?;
    let key = dig(&json!([at(o, "id")?, at(o, "rev")?, parameter, value]))?;
    if c.get("experiment", &key)?.is_some_and(|e| py::truthy(&e)) {
        return c.need("experiment", &key);
    }
    let mut prior = Vec::new();
    for e in c.all("experiment")? {
        if py::eq(at(&e, "objective")?, at(o, "id")?) && py::eq(at(&e, "revision")?, at(o, "rev")?)
        {
            prior.push(e);
        }
    }
    require(
        lt(&json!(prior.len()), at(&g, "trials")?)?,
        "trial_limit",
        "",
    )?;
    if member(&g, &json!("plateau"))? {
        let mut failures = 0usize;
        for e in &prior {
            if one_of(
                at(e, "state")?,
                &["regression", "inconclusive", "withdrawn"],
            ) {
                failures += 1;
            }
        }
        require(lt(&json!(failures), at(&g, "plateau")?)?, "plateau", "")?;
    }
    let current = outcome(c, o, None, false, None)?;
    let blocker = standing::experiment_blocker(c, o, Some(&current))?;
    if let Some(code) = blocker {
        return Err(Error::new(code, ""));
    }
    require(!is(at(&current, "state")?, "guardrail"), "guardrail", "")?;
    if member(o, &json!("target"))? && is(at(&current, "state")?, "measured") {
        let g = gain(o, at(&current, "estimate")?, at(o, "target")?)?;
        require(lt(&g, &json!(0))?, "objective_met", "")?;
    }
    let mut plans = Vec::new();
    for x in py::iterate(&get_or(&g, "plans", json!([]))?)? {
        if py::eq(at(&x, "parameter")?, parameter) && py::eq(at(&x, "value")?, value) {
            plans.push(x);
        }
    }
    require(plans.len() <= 1, "ambiguous_plan", "")?;
    let edits = if !plans.is_empty() && py::truthy(get(&g, "change")?) {
        at(&plans[0], "edits")?.clone()
    } else {
        json!([])
    };
    let title = format!(
        "Evaluate {} at {} for {}",
        py::str(parameter),
        py::str(value),
        py::str(at(o, "id")?)
    );
    let args = json!({
        "project": at(o, "project")?,
        "title": title,
        "scope": at(&g, "scope")?,
        "acceptance": [at(o, "metric")?, format!("preserve {}", py::str(at(o, "guardrails")?))],
        "risk": "low",
        "experiment": key,
        "canary": true,
        "edits": edits,
        "authorized": false,
        "budget": {"cash": 0, "experiments": 1},
    });
    let t = work_submit(c, args, "objective_observation")?;
    let plan = if py::truthy(at(&t, "edits")?) {
        json!(dig(at(&t, "edits")?)?)
    } else {
        Value::Null
    };
    let data = json!({
        "project": at(o, "project")?,
        "objective": at(o, "id")?,
        "revision": at(o, "rev")?,
        "parameter": parameter,
        "value": value,
        "plan": plan,
        "state": "proposed",
        "ticket": at(&t, "id")?,
        "cohort": at(o, "cohort")?,
        "until": at(&g, "until")?,
    });
    c.put("experiment", &key, object(&data)?, None)
}

/// `reverse(c, e, reason)`.
pub fn reverse(c: &mut Store, e: &Value, reason: &Value) -> Result<Value, Error> {
    let data = with(
        e,
        &[
            ("state", json!("withdrawn")),
            ("percent", json!(0)),
            ("reason", reason.clone()),
        ],
    )?;
    let withdrawn = put(c, "experiment", at(e, "id")?, &data, &Value::Null)?;
    if py::truthy(get(e, "release")?) {
        let deployment = c.need_value("deployment", at(e, "project")?)?;
        let r = c.need_value("release", at(e, "release")?)?;
        let pending = get(&deployment, "pending")?;
        let current = if py::truthy(pending) {
            pending
        } else {
            get(&deployment, "active")?
        };
        if py::eq(at(&r, "id")?, current)
            && one_of(at(&r, "state")?, &["canary", "paused", "active"])
        {
            delivery_rollback(c, &r, reason)?;
        }
    }
    Ok(withdrawn)
}

/// `grant(c, e)`: the objective and its grant, while the delegation stands.
pub fn grant(c: &Store, e: &Value) -> Result<(Value, Value), Error> {
    let o = c.need_value("objective", at(e, "objective")?)?;
    require(
        py::eq(at(e, "revision")?, at(&o, "rev")?) && gt(at(e, "until")?, &json!(now()))?,
        "stale_objective",
        "",
    )?;
    let g = at(&o, "grant")?.clone();
    Ok((o, g))
}

/// `proof(c, e, t)`.
pub fn proof(c: &Store, e: &Value, t: &Value) -> Result<(), Error> {
    require(
        py::truthy(get(e, "evaluation")?) && py::eq(at(e, "ticket")?, at(t, "id")?),
        "protected_evaluation",
        "",
    )?;
    let plan = get(e, "plan")?;
    require(
        py::truthy(plan)
            && py::eq(at(e, "plan")?, &json!(dig(get(t, "edits")?)?))
            && !py::truthy(get(t, "checkpoint")?)
            && is(get(t, "profile")?, "offline")
            && !py::truthy(get(t, "profiles")?),
        "unqualified_plan",
        "",
    )?;
    let ev = c.need_value("evaluation", at(e, "evaluation")?)?;
    require(
        py::eq(at(&ev, "target")?, at(e, "ticket")?)
            && is(at(at(&ev, "result")?, "verdict")?, "accepted")
            && py::eq(
                at(&ev, "evaluator")?,
                &json!(economy_trials::fingerprint(&c.root)?),
            ),
        "stale_evaluation",
        "",
    )?;
    let suite = c.need_value("suite", at(&ev, "suite")?)?;
    require(
        py::eq(at(&suite, "batch")?, at(&ev, "id")?) && gt(at(&suite, "until")?, &json!(now()))?,
        "stale_evaluation",
        "",
    )?;
    let profiles = at(&ev, "profiles")?;
    let Value::Object(profiles) = profiles else {
        return Err(Error::raised("AttributeError"));
    };
    for (profile, rev) in profiles {
        let p = economy_trials::profile(c, &json!(profile))?;
        require(py::eq(at(&p, "rev")?, rev), "profile_changed", "")?;
    }
    let mut objects = vec![at(&ev, "casebook")?.clone()];
    objects.extend(py::iterate(at(&ev, "evidence")?)?);
    for h in objects {
        match h {
            Value::String(s) => {
                c.read_artifact(&s)?;
            }
            _ => return Err(Error::raised("TypeError")),
        }
    }
    Ok(())
}

/// `authorize_change(c, t)`: check the delegation before a lease or a write, as well as when
/// exposing.
pub fn authorize_change(c: &Store, t: &Value) -> Result<(Value, Value), Error> {
    let e = c.need_value("experiment", at(t, "experiment")?)?;
    let (o, g) = grant(c, &e)?;
    if let Some(code) = standing::experiment_blocker(c, &o, None)? {
        return Err(Error::new(code, ""));
    }
    proof(c, &e, t)?;
    let observing = is(at(t, "state")?, "observing")
        && is(at(&e, "state")?, "canary")
        && py::truthy(get(&e, "release")?)
        && py::eq(at(&e, "release")?, get(t, "release")?);
    let allowed = (is(at(&e, "state")?, "accepted") || observing)
        && py::truthy(get(&g, "change")?)
        && py::truthy(get(&g, "expose")?)
        && py::eq(at(t, "scope")?, at(&g, "scope")?)
        && py::truthy(get(t, "canary")?)
        && py::eq(at(&e, "project")?, at(t, "project")?)
        && py::truthy(get(
            &lookup_or_empty(c, "deployment", at(t, "project")?)?,
            "active",
        )?);
    require(allowed, "exposure_denied", "")?;
    Ok((e, g))
}

/// `bind_canary(c, r, t)`. Like Python, it lowers `r["flag"]["expires"]` in the caller's release.
pub fn bind_canary(c: &Store, r: &mut Value, t: &Value) -> Result<Value, Error> {
    let (e, g) = authorize_change(c, t)?;
    let manifest = at(r, "manifest")?;
    require(
        py::eq(at(manifest, "ticket")?, at(&e, "ticket")?)
            && py::truthy(get(manifest, "previous")?),
        "exposure_denied",
        "",
    )?;
    let percent = {
        let (a, b) = (at(r, "exposure")?, at(&g, "max_percent")?);
        if lt(b, a)? { b.clone() } else { a.clone() }
    };
    let expires = {
        let (a, b) = (at(at(r, "flag")?, "expires")?, at(&e, "until")?);
        if lt(b, a)? { b.clone() } else { a.clone() }
    };
    match r.get_mut("flag") {
        Some(Value::Object(flag)) => {
            flag.insert("expires".into(), expires);
        }
        _ => return Err(Error::raised("TypeError")),
    }
    let started = with(
        &e,
        &[
            ("state", json!("canary")),
            ("started", json!(now())),
            ("percent", percent.clone()),
            ("release", at(r, "id")?.clone()),
        ],
    )?;
    put(c, "experiment", at(&e, "id")?, &started, &Value::Null)?;
    let release = with(r, &[("exposure", percent)])?;
    put(c, "release", at(r, "id")?, &release, &Value::Null)
}

/// `healthy(c, r, t, sample)`.
pub fn healthy(c: &Store, r: &Value, t: &Value, sample: &Value) -> Result<Value, Error> {
    let e = c.need_value("experiment", at(t, "experiment")?)?;
    grant(c, &e)?;
    proof(c, &e, t)?;
    require(
        py::eq(get(&e, "release")?, at(r, "id")?)
            && one_of(at(&e, "state")?, &["canary", "adopted"]),
        "stale_release",
        "",
    )?;
    let health = json!({"event": at(sample, "event")?, "at": now()});
    put(
        c,
        "experiment",
        at(&e, "id")?,
        &with(&e, &[("health", health)])?,
        &Value::Null,
    )?;
    let release = with(
        r,
        &[
            ("state", json!("canary")),
            ("reason", json!("technical checks passed")),
        ],
    )?;
    put(c, "release", at(r, "id")?, &release, &Value::Null)
}

/// `experiment(c, op, a, evaluation=None)`.
pub fn experiment(c: &mut Store, op: &str, a: &Value, evaluation: &Value) -> Result<Value, Error> {
    if op == "experiment.start" {
        let o = c.need_value("objective", at(a, "id")?)?;
        require(
            py::eq(at(&o, "rev")?, at(a, "revision")?),
            "stale_objective",
            "",
        )?;
        return propose(c, &o, at(a, "parameter")?, at(a, "value")?);
    }
    let e = c.need_value("experiment", at(a, "id")?)?;
    if op == "experiment.reverse" {
        return reverse(c, &e, at(a, "reason")?);
    }
    let (o, g) = grant(c, &e)?;
    if op == "experiment.evaluate" {
        if let Some(code) = standing::experiment_blocker(c, &o, None)? {
            return Err(Error::new(code, ""));
        }
        require(
            one_of(
                at(&e, "state")?,
                &["proposed", "inconclusive", "unavailable"],
            ),
            "closed",
            "",
        )?;
        let minimum = get_or(&g, "minimum", json!(0.05))?;
        let result = paired(c, at(a, "pairs")?, &minimum)?;
        let mut state = at(&result, "verdict")?.clone();
        // Imported evidence is diagnostic. Only our pinned controller can confer authority.
        if is(&state, "accepted") {
            if !py::truthy(evaluation) {
                state = json!("inconclusive");
            } else {
                let t = c.need_value("ticket", at(&e, "ticket")?)?;
                if py::eq(at(&t, "rev")?, &json!(1))
                    && py::truthy(get(&t, "edits")?)
                    && py::truthy(get(&g, "change")?)
                    && py::truthy(get(&g, "expose")?)
                {
                    let args = json!({
                        "ticket": at(&t, "id")?, "expected": at(&t, "rev")?,
                        "changes": {"authorized": true},
                    });
                    crate::call(c, "ticket.revise", &args)?;
                }
            }
        }
        let data = with(
            &e,
            &[
                ("result", result),
                ("state", state),
                ("evaluation", evaluation.clone()),
            ],
        )?;
        return put(c, "experiment", at(&e, "id")?, &data, &Value::Null);
    }
    require(
        py::eq(at(&e, "rev")?, at(a, "expected")?),
        "stale_revision",
        "",
    )?;
    let allowed = py::truthy(get(&g, "expose")?)
        && one_of(at(&e, "state")?, &["canary", "adopted"])
        && py::eq(at(a, "cohort")?, at(&o, "cohort")?)
        && is_int(at(a, "percent")?)
        && lt(&json!(0), at(a, "percent")?)?
        && le(at(a, "percent")?, at(&g, "max_percent")?)?;
    require(allowed, "exposure_denied", "")?;
    let percent = at(a, "percent")?;
    let t = c.need_value("ticket", at(&e, "ticket")?)?;
    let r = c.need_value("release", at(&e, "release")?)?;
    proof(c, &e, &t)?;
    let current = is(at(&r, "state")?, "canary")
        && gt(at(at(&r, "flag")?, "expires")?, &json!(now()))?
        && py::eq(
            at(&c.need_value("deployment", at(&t, "project")?)?, "pending")?,
            at(&r, "id")?,
        )
        && py::eq(get(&t, "release")?, at(&r, "id")?)
        && is(at(&t, "state")?, "observing");
    require(current, "stale_release", "")?;
    let result = outcome(c, &o, Some(&e), false, None)?;
    require(!is(at(&result, "state")?, "guardrail"), "guardrail", "")?;
    let increasing = gt(percent, at(&e, "percent")?)?;
    if increasing {
        if let Some(code) = standing::experiment_blocker(c, &o, None)? {
            return Err(Error::new(code, ""));
        }
        let adopt = py::truthy(get(&g, "adopt")?)
            && py::truthy(get(&e, "health")?)
            && le(
                &py::sub(&json!(now()), at(at(&e, "health")?, "at")?)?,
                &get_or(&o, "freshness", json!(86400))?,
            )?
            && is(at(&result, "state")?, "measured")
            && ge(
                &gain(&o, at(&result, "estimate")?, at(&o, "baseline")?)?,
                &get_or(&g, "minimum", json!(0.05))?,
            )?;
        require(adopt, "adoption_denied", "")?;
        let fresh = !py::truthy(&work_blockers(c, &t, false)?)
            && py::eq(
                &super::knowledge::pins(c, &t, None)?,
                at(at(&r, "manifest")?, "intent")?,
            )
            && py::eq(
                &delivery_heads(&c.need_value("project", at(&r, "project")?)?)?,
                at(at(&r, "manifest")?, "pins")?,
            )
            && py::eq(&delivery_production(c, &r)?, at(&r, "receipt")?);
        require(fresh, "stale_candidate", "")?;
    }
    put(
        c,
        "release",
        at(&r, "id")?,
        &with(&r, &[("exposure", percent.clone())])?,
        &Value::Null,
    )?;
    let state = if increasing {
        json!("adopted")
    } else {
        at(&e, "state")?.clone()
    };
    let health = if increasing {
        Value::Null
    } else {
        get(&e, "health")?.clone()
    };
    let data = with(
        &e,
        &[
            ("percent", percent.clone()),
            ("decision", result),
            ("state", state),
            ("actor", json!(c.actor)),
            ("health", health),
        ],
    )?;
    put(c, "experiment", at(&e, "id")?, &data, at(a, "expected")?)
}

/// `discover_reviews(c)`.
pub fn discover_reviews(c: &mut Store) -> Result<(), Error> {
    let mut covered_ids = Keys::default();
    for s in c.all("suite")? {
        if py::truthy(&economy_trials::covers(c, &s, now())?) {
            covered_ids.add(hkey(at(&s, "lesson")?)?);
        }
    }
    for l in c.all("lesson")? {
        let covered = covered_ids.has(&hkey(at(&l, "id")?)?);
        if le(at(&l, "due")?, &json!(now()))?
            && py::truthy(at(&l, "active")?)
            && !py::truthy(get(&l, "review")?)
            && !covered
        {
            let args = json!({
                "project": at(&l, "project")?,
                "title": format!("Test removal of guidance {}", text(at(&l, "id")?)?),
                "source": dig(&json!([at(&l, "id")?, at(&l, "rev")?]))?,
                "role": "maintenance",
                "scope": ["intelligence/**"],
                "acceptance": [at(&l, "case")?],
                "authorized": false,
            });
            let t = crate::call(c, "ticket.submit", &args)?;
            let reviewed = with(&l, &[("review", at(&t, "id")?.clone())])?;
            put(c, "lesson", at(&l, "id")?, &reviewed, &Value::Null)?;
        }
    }
    Ok(())
}

/// `"text" + x`: TypeError unless `x` is a string.
fn text(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

/// `review_guidance(c)`, from the scheduler's tick.
pub fn review_guidance(c: &mut Store) -> Result<(), Error> {
    let system = c.need("system", "instance")?;
    if py::truthy(at(&system, "paused")?) || !py::truthy(at(&system, "autonomous")?) {
        return Ok(());
    }
    for t in c.all("ticket")? {
        if is(get(&t, "kind")?, "incident") && !py::truthy(&work_blockers(c, &t, true)?) {
            return Ok(());
        }
    }
    discover_reviews(c)?;
    economy_trials::due(c, true)?;
    Ok(())
}

/// A trial of an experiment may revise its ticket (`ticket.revise`) after the trial's
/// processes; keep such requests with Python until that operation is in Rust.
fn experiment_trials_need_revise(c: &Store) -> Result<(), Error> {
    for s in c.all("suite")? {
        if is(get(&s, "kind")?, "experiment") {
            return needs(&["ticket.revise"]);
        }
    }
    Ok(())
}

/// `maintain(c)`.
pub fn maintain(c: &mut Store) -> Result<Value, Error> {
    economy_trials::reconcile_parents(c)?;
    let mut groups: Vec<(String, Value)> = Vec::new();
    for x in c.all("reservation")? {
        if !is(at(&x, "status")?, "settled") {
            continue;
        }
        let key = tuple_key(&[at(&x, "profile")?, at(&x, "comparable")?])?;
        match groups.iter_mut().find(|(k, _)| *k == key) {
            Some(slot) => slot.1 = x,
            None => groups.push((key, x)),
        }
    }
    for (_, x) in &groups {
        economy::calibrate(c, x)?;
    }
    for choice in c.all("choice")? {
        super::economy_routes::monitor(c, &choice)?;
    }
    discover_reviews(c)?;
    for e in c.all("experiment")? {
        let withdrawn = is(at(&e, "state")?, "withdrawn");
        if py::truthy(get(&e, "release")?)
            && !withdrawn
            && is(
                at(&c.need_value("release", at(&e, "release")?)?, "state")?,
                "withdrawn",
            )
        {
            reverse(c, &e, &json!("technical rollback"))?;
        } else if !withdrawn
            && (le(at(&e, "until")?, &json!(now()))?
                || !py::eq(
                    at(&c.need_value("objective", at(&e, "objective")?)?, "rev")?,
                    at(&e, "revision")?,
                ))
        {
            reverse(c, &e, &json!("expired"))?;
        }
    }
    for o in c.all("objective")? {
        let g = get_or(&o, "grant", py::dict())?;
        if !(py::truthy(get(&g, "proactive")?)
            && gt(&get_or(&g, "until", json!(0))?, &json!(now()))?)
        {
            continue;
        }
        if standing::experiment_blocker(c, &o, None)?.is_some() {
            continue;
        }
        let Value::Object(parameters) = at(&g, "parameters")? else {
            return Err(Error::raised("AttributeError"));
        };
        for (name, bounds) in parameters {
            let pair = py::iterate(bounds)?;
            if pair.len() != 2 {
                return Err(Error::raised("ValueError"));
            }
            for value in &pair {
                if let Err(e) = propose(c, &o, &json!(name), value) {
                    let tolerated = py::is_error(&e)
                        && [
                            "protected_commitment",
                            "trial_limit",
                            "delegation_required",
                            "plateau",
                            "guardrail",
                            "objective_met",
                            "observation_required",
                            "protected_objective",
                        ]
                        .contains(&e.code.as_str());
                    if !tolerated {
                        return Err(e);
                    }
                }
            }
        }
    }
    let lessons = c.all("lesson")?.len();
    let experiments = c.all("experiment")?.len();
    let evaluation = economy_trials::due(c, false)?;
    Ok(json!({"lessons": lessons, "experiments": experiments, "evaluation": evaluation}))
}

/// `compare(c, op, a, evaluation=None)`.
pub fn compare(c: &mut Store, op: &str, a: &Value, evaluation: &Value) -> Result<Value, Error> {
    let t = c.need_value("ticket", at(a, "ticket")?)?;
    let class = economy::class(&t)?;
    let key = dig(&json!([
        class,
        get_or(&t, "role", json!("implementation"))?
    ]))?;
    let mut r = paired(c, at(a, "pairs")?, &json!(0.05))?;
    let accepted = is(at(&r, "verdict")?, "accepted") && !evaluation.is_null();
    if let Value::Object(m) = &mut r {
        m.insert("evaluation".into(), evaluation.clone());
        m.insert("protected".into(), json!(py::truthy(evaluation)));
    }
    let failed = is(at(&r, "verdict")?, "regression");
    if op == "learning.drift" {
        let ident = dig(&json!([at(a, "profile")?, economy::class(&t)?]))?;
        if failed || accepted {
            let p = c.need_value("profile", at(a, "profile")?)?;
            let data = json!({
                "project": at(&t, "project")?, "profile": at(a, "profile")?, "revision": at(&p, "rev")?,
                "tool": at(a, "tool")?, "model": get(&p, "model")?, "effort": get(&p, "effort")?,
                "active": failed, "result": r,
            });
            c.put("restriction", &ident, object(&data)?, None)?;
        }
    } else if is(at(a, "kind")?, "route") {
        let incumbent = get(&lookup_or_empty(c, "choice", &json!(key))?, "profile")?.clone();
        let replace = accepted
            || (failed && (incumbent.is_null() || py::eq(&incumbent, at(a, "candidate")?)));
        if replace {
            let candidate = at(a, "candidate")?;
            let profile = c.need_value("profile", candidate)?;
            let mut data = Map::new();
            data.insert(
                "profile".into(),
                if accepted {
                    candidate.clone()
                } else {
                    Value::Null
                },
            );
            data.insert("revision".into(), at(&profile, "rev")?.clone());
            data.insert("result".into(), r.clone());
            if accepted {
                let mut found = None;
                for s in c.all("suite")? {
                    if py::eq(get(&s, "batch")?, evaluation) {
                        found = Some(s);
                        break;
                    }
                }
                let suite = found.ok_or_else(|| Error::raised("StopIteration"))?;
                require(
                    !py::eq(at(&suite, "baseline")?, candidate),
                    "same_method",
                    "",
                )?;
                let stage = json!({
                    "project": at(&t, "project")?, "baseline": at(&suite, "baseline")?,
                    "comparable": economy::class(&t)?, "pins": at(&suite, "profiles")?,
                    "evaluation": evaluation, "stage": "pilot",
                });
                let week = json!(now() + 7 * 86400);
                let until = at(&suite, "until")?;
                let until = if lt(until, &week)? {
                    until.clone()
                } else {
                    week
                };
                data.insert("until".into(), until);
                for (k, v) in object(&stage)? {
                    data.insert(k.clone(), v.clone());
                }
            } else {
                data.insert("until".into(), json!(now()));
            }
            c.put("choice", &key, &data, None)?;
        }
    } else if is(at(a, "kind")?, "guidance") {
        let l = c.need_value("lesson", at(a, "lesson")?)?;
        require(py::eq(at(&l, "project")?, at(&t, "project")?), "scope", "")?;
        let revision = at(&c.need_value("profile", at(&l, "profile")?)?, "rev")?.clone();
        if py::truthy(evaluation) {
            let pairs = py::iterate(at(a, "pairs")?)?;
            let mut changed = 0usize;
            for row in &pairs {
                if !py::eq(
                    at(at(row, "old")?, "output")?,
                    at(at(row, "new")?, "output")?,
                ) {
                    changed += 1;
                }
            }
            let mut saved = Vec::new();
            for row in &pairs {
                saved.push(py::sub(
                    at(at(row, "old")?, "context_bytes")?,
                    at(at(row, "new")?, "context_bytes")?,
                )?);
            }
            let saved = py::sum(saved.iter())?;
            let mut without = 0usize;
            for row in &pairs {
                if !py::truthy(at(at(row, "new")?, "accepted")?) {
                    without += 1;
                }
            }
            if let Value::Object(m) = &mut r {
                m.insert(
                    "measured".into(),
                    json!({"paired_outputs_changed": changed, "bytes_saved": saved,
                           "failures_without": without}),
                );
            }
        }
        if !py::eq(get(&l, "acknowledged_revision")?, &revision)
            && is(at(&r, "verdict")?, "accepted")
        {
            if let Value::Object(m) = &mut r {
                m.insert("verdict".into(), json!("unobserved"));
            }
        } else if !evaluation.is_null() {
            let active = if accepted {
                json!(false)
            } else if failed {
                json!(true)
            } else {
                at(&l, "active")?.clone()
            };
            let decision = if accepted {
                "retire"
            } else if failed && !py::truthy(at(&l, "active")?) {
                "restore"
            } else if failed {
                "retain"
            } else {
                "unchanged"
            };
            let contrary = if failed {
                r.clone()
            } else {
                get(&l, "contrary")?.clone()
            };
            let decisions = py::add(&get_or(&l, "decisions", json!(0))?, &json!(1))?;
            let data = with(
                &l,
                &[
                    ("active", active),
                    ("assessment", r.clone()),
                    ("decision", json!(decision)),
                    ("decisions", decisions),
                    ("contrary", contrary),
                    ("due", json!(now() + 604800)),
                    ("review", Value::Null),
                ],
            )?;
            put(c, "lesson", at(&l, "id")?, &data, &Value::Null)?;
        }
    } else {
        return Err(Error::new("unsupported", ""));
    }
    let data = py::merge(
        &r,
        json!({
            "ticket": at(&t, "id")?,
            "kind": get_or(a, "kind", json!("drift"))?,
            "candidate": get(a, "candidate")?,
        }),
    );
    c.put("trial", &uid(), object(&data)?, None)
}

/// The synthetic cases a proposal may carry, in Python's dict order.
const CASES: &[(&str, &str)] = &[
    (
        "routing",
        "Shorten a synthetic tour while visiting every assigned stop",
    ),
    (
        "pagination",
        "Check that a failed continuation leaves the prior cursor intact",
    ),
    (
        "timeout",
        "Repeat a synthetic request after losing its receipt",
    ),
    (
        "contradiction",
        "Report overlapping incompatible decision ranges",
    ),
];

/// `topic in cases`: a dict lookup, so unhashable topics raise TypeError.
fn case_of(topic: &Value) -> Result<Option<&'static str>, Error> {
    py::hashable(topic)?;
    Ok(topic
        .as_str()
        .and_then(|t| CASES.iter().find(|(k, _)| *k == t).map(|(_, v)| *v)))
}

/// `re.fullmatch("-----BEGIN PUBLIC KEY-----\n[A-Za-z0-9+/=]+\n-----END PUBLIC KEY-----\n", s)`.
fn public_key_text(v: &Value) -> Result<bool, Error> {
    let Value::String(s) = v else {
        return Err(Error::raised("TypeError"));
    };
    let body = s
        .strip_prefix("-----BEGIN PUBLIC KEY-----\n")
        .and_then(|r| r.strip_suffix("\n-----END PUBLIC KEY-----\n"));
    Ok(body.is_some_and(|b| {
        !b.is_empty()
            && b.bytes()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'+' | b'/' | b'='))
    }))
}

fn strings(args: &[&str]) -> Vec<String> {
    args.iter().map(|s| (*s).to_string()).collect()
}

/// `delivery_checks.cmd(*args)` with its defaults (60 s, checked).
fn cmd(args: &[&str], check: bool) -> Result<(i64, String), Error> {
    super::delivery_checks::cmd(&strings(args), b"", 60.0, None, check, None)
}

/// `upstream(c, op, a)`: generic synthetic proposals signed with a local key.
pub fn upstream(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    if op == "learning.receive" {
        // Openssl runs before the follow-up ticket is submitted.
        needs(&["ticket.submit"])?;
    }
    let key = c.home.join("keys").join("proposals.pem");
    let name = key.to_string_lossy().into_owned();
    if !key.exists() {
        cmd(
            &["openssl", "genpkey", "-algorithm", "ed25519", "-out", &name],
            true,
        )?;
    }
    let public = cmd(&["openssl", "pkey", "-in", &name, "-pubout"], true)?.1;
    if op == "learning.identity" {
        return Ok(json!({"public": public}));
    }
    if op == "learning.trust" {
        let given = at(a, "public")?;
        let id = dig(given)?;
        require(
            !c.get("publisher", &id)?.is_some_and(|p| py::truthy(&p)),
            "publisher_key",
            "",
        )?;
        require(public_key_text(at(a, "public")?)?, "invalid_public", "")?;
        let data = json!({"public": at(a, "public")?});
        return c.put("contributor", &dig(at(a, "public")?)?, object(&data)?, None);
    }
    if op == "learning.sharing" {
        let data = json!({"enabled": at(a, "enabled")? == &Value::Bool(true)});
        return put(
            c,
            "preference",
            &json!("sharing"),
            object(&data)?,
            &get_or(a, "expected", json!(0))?,
        );
    }
    if op == "learning.propose" {
        let sharing = c.get("preference", "sharing")?.unwrap_or_else(py::dict);
        let mut allowed = py::truthy(get(&sharing, "enabled")?);
        allowed = allowed && object(a)?.len() == 1 && object(a)?.contains_key("topic");
        allowed = allowed && case_of(at(a, "topic")?)?.is_some();
        require(allowed, "sharing_denied", "")?;
        let topic = at(a, "topic")?;
        let case = case_of(topic)?.unwrap_or_default();
        let payload = json!({"topic": topic, "case": case, "schema": 1});
        let raw = economy_exchange::sign_with(&key, canon(&payload)?.as_bytes(), None)?;
        return Ok(json!({
            "payload": payload,
            "signature": economy_exchange::b64encode(&raw),
            "public": public,
        }));
    }
    require(op == "learning.receive", "unsupported", "")?;
    let p = at(a, "proposal")?;
    c.need("contributor", &dig(at(p, "public")?)?)?;
    let data = at(p, "payload")?;
    let topic = get(data, "topic")?.clone();
    let trusted = match case_of(&topic)? {
        Some(case) => py::eq(
            data,
            &json!({"topic": at(data, "topic")?, "case": case, "schema": 1}),
        ),
        None => false,
    };
    require(trusted, "untrusted_payload", "")?;
    verify_proposal(p, data)?;
    let ident = dig(&json!([data, at(a, "project")?]))?;
    if c.get("proposal", &ident)?.is_some_and(|x| py::truthy(&x)) {
        return c.need("proposal", &ident);
    }
    let args = json!({
        "project": at(a, "project")?,
        "title": at(data, "case")?,
        "scope": ["engine/**"],
        "acceptance": [format!("independently reproduce {}", text(at(data, "topic")?)?)],
        "authorized": false,
    });
    let t = crate::call(c, "ticket.submit", &args)?;
    let record = json!({
        "ticket": at(&t, "id")?, "state": "untrusted", "payload": data,
        "contributor": dig(at(p, "public")?)?,
    });
    c.put("proposal", &ident, object(&record)?, None)
}

/// The signature check of `learning.receive`, in a private temporary folder.
fn verify_proposal(p: &Value, data: &Value) -> Result<(), Error> {
    let dir = super::delivery_checks::gettempdir()?.join(economy_exchange::temp_name());
    {
        use std::os::unix::fs::DirBuilderExt;
        std::fs::DirBuilder::new()
            .mode(0o700)
            .create(&dir)
            .map_err(|e| py::value::os_error(&e))?;
    }
    let result = (|| -> Result<(), Error> {
        let (public, signature, message) = (dir.join("pub"), dir.join("sig"), dir.join("msg"));
        let text = at(p, "public")?;
        let Value::String(text) = text else {
            return Err(Error::raised("TypeError"));
        };
        std::fs::write(&public, text).map_err(|e| py::value::os_error(&e))?;
        let raw = economy_exchange::b64decode_strict(at(p, "signature")?)?;
        std::fs::write(&signature, &raw).map_err(|e| py::value::os_error(&e))?;
        std::fs::write(&message, canon(data)?).map_err(|e| py::value::os_error(&e))?;
        let path = |p: &std::path::Path| p.to_string_lossy().into_owned();
        let (rc, _) = cmd(
            &[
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
            ],
            false,
        )?;
        require(rc == 0, "bad_signature", "")
    })();
    let _ = std::fs::remove_dir_all(&dir);
    result
}

/// `learning.add`: optional guidance for a profile.
fn add(c: &Store, a: &Value) -> Result<Value, Error> {
    const FIELDS: &[&str] = &[
        "id",
        "ticket",
        "profile",
        "instruction",
        "case",
        "due",
        "area",
        "shared",
    ];
    let t = c.need_value("ticket", at(a, "ticket")?)?;
    require(c.role == "owner", "denied", "")?;
    require(
        object(a)?.keys().all(|k| FIELDS.contains(&k.as_str())),
        "invalid_lesson",
        "",
    )?;
    let mut a = a.clone();
    if object(&a)?.contains_key("shared") {
        let catalog = super::guidance::shared(c)?;
        let ok = !object(&a)?.contains_key("instruction") && {
            let name = safe(at(&a, "shared")?)?;
            member(&catalog, &json!(name))?
        };
        require(ok, "invalid_lesson", "")?;
        let instruction = py::value::getitem_value(&catalog, at(&a, "shared")?)?.clone();
        if let Value::Object(m) = &mut a {
            m.insert("instruction".into(), instruction);
        }
    }
    let ok = match get(&a, "instruction")? {
        Value::String(s) => !s.is_empty() && s.len() <= 4096,
        _ => false,
    } && py::truthy(get(&a, "case")?)
        && is_int(get(&a, "due")?)
        && lookup(c, "profile", at(&a, "profile")?)?.is_some_and(|p| py::truthy(&p));
    require(ok, "invalid_lesson", "")?;
    let mut record = Map::new();
    for k in [
        "ticket",
        "profile",
        "instruction",
        "case",
        "due",
        "area",
        "shared",
    ] {
        if let Some(v) = object(&a)?.get(k) {
            record.insert(k.into(), v.clone());
        }
    }
    let recurrence = dig(&json!([
        at(&t, "project")?,
        at(&a, "profile")?,
        get(&a, "area")?,
        at(&a, "case")?
    ]))?;
    let id = safe(at(&a, "id")?)?;
    let data = py::merge(
        &Value::Object(record),
        json!({
            "project": at(&t, "project")?, "active": true, "uses": 0, "recurrence": recurrence,
            "created": now(), "deliveries": 0, "acknowledged": 0, "bytes": 0,
        }),
    );
    c.put("lesson", &id, object(&data)?, Some(0))
}

/// `learning.status`: outcome and telemetry coverage.
fn status(c: &Store, a: &Value) -> Result<Value, Error> {
    let mut attempts = Vec::new();
    for x in c.all("reservation")? {
        if py::eq(at(&x, "project")?, at(a, "project")?) {
            attempts.push(x);
        }
    }
    let mut tickets = Vec::new();
    for x in c.all("ticket")? {
        if py::eq(at(&x, "project")?, at(a, "project")?) {
            tickets.push(x);
        }
    }
    let start = now();
    let mut incidents = Vec::new();
    for x in c.all("incident")? {
        if py::eq(get(&x, "project")?, at(a, "project")?) {
            incidents.push(x);
        }
    }
    let mut escapes: Vec<(String, Value)> = Vec::new();
    let mut escape = |v: &Value| -> Result<(), Error> {
        let k = hkey(v)?;
        if !escapes.iter().any(|(x, _)| *x == k) {
            escapes.push((k, v.clone()));
        }
        Ok(())
    };
    for x in &incidents {
        let t = get(x, "ticket")?;
        if py::truthy(t) {
            escape(t)?;
        }
    }
    for t in &tickets {
        if lookup(c, "correction", at(t, "id")?)?.is_some_and(|x| py::truthy(&x)) {
            escape(at(t, "id")?)?;
        }
    }
    let mut schedule = Vec::new();
    for x in c.all("schedule")? {
        if ge(&get_or(&x, "time", json!(0))?, &json!(start - 86400))? {
            schedule.push(x);
        }
    }
    let mut environments = Vec::new();
    for x in c.all("environment")? {
        if py::eq(get(&x, "project")?, at(a, "project")?) {
            environments.push(x);
        }
    }
    let mut evaluations = Vec::new();
    for x in c.all("evaluation")? {
        if py::eq(get(&x, "project")?, at(a, "project")?) {
            evaluations.push(x);
        }
    }
    let current_policy = dig(at(&c.need_value("project", at(a, "project")?)?, "policy")?)?;
    let mut baseline = Vec::new();
    for env in &environments {
        if is(at(env, "state")?, "ready") {
            baseline.push(env.clone());
        }
    }
    let mut queue = Vec::new();
    for t in &tickets {
        if one_of(
            at(t, "state")?,
            &["submitted", "ready", "refined", "repair", "waiting"],
        ) {
            queue.push(t.clone());
        }
    }
    let mut submitted: Vec<(String, Value)> = Vec::new();
    for t in &tickets {
        if py::truthy(get(t, "created")?) {
            let k = hkey(at(t, "id")?)?;
            let created = at(t, "created")?.clone();
            match submitted.iter_mut().find(|(x, _)| *x == k) {
                Some(slot) => slot.1 = created,
                None => submitted.push((k, created)),
            }
        }
    }
    let mut first: Vec<(String, Value)> = Vec::new();
    for r in &attempts {
        let k = hkey(at(r, "ticket")?)?;
        let at_r = at(r, "at")?;
        let current = first
            .iter()
            .find(|(x, _)| *x == k)
            .map(|(_, v)| v.clone())
            .unwrap_or_else(|| at_r.clone());
        let least = if lt(at_r, &current)? {
            at_r.clone()
        } else {
            current
        };
        match first.iter_mut().find(|(x, _)| *x == k) {
            Some(slot) => slot.1 = least,
            None => first.push((k, least)),
        }
    }
    // `first.keys() & submitted.keys()` is a set; only its median is reported.
    let mut waits = Vec::new();
    for (k, v) in &first {
        if let Some((_, s)) = submitted.iter().find(|(x, _)| x == k) {
            waits.push(py::sub(v, s)?);
        }
    }

    let mut out = Map::new();
    let mut oldest = Vec::new();
    for t in &queue {
        oldest.push(py::sub(&json!(start), at(t, "updated")?)?);
    }
    let median = if waits.is_empty() {
        Value::Null
    } else {
        py::median(&waits)?
    };
    out.insert(
        "queue".into(),
        json!({"count": queue.len(), "oldest_seconds": max_or_zero(oldest)?,
               "admitted": waits.len(), "median_initial_wait": median}),
    );
    let mut attested = Vec::new();
    for x in &baseline {
        attested.push(py::truthy(get(x, "attestation")?));
    }
    let mut drift = Vec::new();
    for x in &baseline {
        let plan = get_or(x, "plan", py::dict())?;
        if !py::eq(get(&plan, "policy")?, &json!(current_policy)) {
            drift.push(at(x, "id")?.clone());
        }
    }
    let mut kinds = Vec::new();
    for x in &baseline {
        kinds.push(get_or(x, "baseline", json!("unknown"))?);
    }
    out.insert(
        "environment_fidelity".into(),
        json!({"ready": baseline.len(), "attested": count(attested), "policy_drift": drift,
               "baselines": counter(kinds)?}),
    );
    let mut equivalent = Vec::new();
    for x in &attempts {
        equivalent.push(get_or(x, "equivalent", json!(0))?);
    }
    out.insert(
        "api_equivalent_subtotal".into(),
        py::sum(equivalent.iter())?,
    );
    let mut unpriced = Vec::new();
    for x in &attempts {
        unpriced.push(py::truthy(get(x, "unpriced")?));
    }
    out.insert("unpriced_attempts".into(), count(unpriced));
    let mut unconfirmed = Vec::new();
    for x in &attempts {
        let metered = at(x, "metered")?;
        unconfirmed.push(if py::truthy(metered) {
            json!(!member(&get_or(x, "actual", py::dict())?, &json!("cash"))?)
        } else {
            metered.clone()
        });
    }
    out.insert("unconfirmed_cash".into(), py::sum(unconfirmed.iter())?);
    let mut seconds = Vec::new();
    for x in &evaluations {
        seconds.push(at(x, "seconds")?.clone());
    }
    out.insert("evaluation_seconds".into(), py::sum(seconds.iter())?);
    let mut verdicts = Vec::new();
    for x in &evaluations {
        verdicts.push(at(at(x, "result")?, "verdict")?.clone());
    }
    out.insert("evaluation_verdicts".into(), counter(verdicts)?);
    let mut failures = Vec::new();
    for x in &evaluations {
        if is(at(at(x, "result")?, "verdict")?, "unavailable") {
            failures.push(at(x, "id")?.clone());
        }
    }
    out.insert("evaluation_failures".into(), json!(failures));
    let mut throughput = Vec::new();
    for day in 0..7i64 {
        let (lo, hi) = (start - (day + 1) * 86400, start - day * 86400);
        let mut done = Vec::new();
        for t in &tickets {
            done.push(
                is(at(t, "state")?, "completed")
                    && lt(&json!(lo), at(t, "updated")?)?
                    && le(at(t, "updated")?, &json!(hi))?,
            );
        }
        throughput.push(json!({"start": lo, "end": hi, "completed": count(done)}));
    }
    out.insert("throughput".into(), json!(throughput));
    let escaped = sorted(escapes.into_iter().map(|(_, v)| v).collect())?;
    out.insert("escaped_tickets".into(), json!(escaped));
    let mut interrupted = Vec::new();
    for x in &attempts {
        let observed = get_or(x, "observed", py::dict())?;
        interrupted.push(one_of(
            get(&observed, "outcome")?,
            &["interrupted", "suspended", "cancelled"],
        ));
    }
    out.insert("interrupted".into(), count(interrupted));
    let mut states = Vec::new();
    for x in &environments {
        states.push(at(x, "state")?.clone());
    }
    out.insert("environment_states".into(), counter(states)?);
    let mut stages = Vec::new();
    for x in &schedule {
        stages.push(at(x, "stage")?.clone());
    }
    out.insert("scheduler_last_day".into(), counter(stages)?);
    let mut restrictions = Vec::new();
    for x in c.all("restriction")? {
        if py::eq(get(&x, "project")?, at(a, "project")?) && py::truthy(at(&x, "active")?) {
            restrictions.push(x);
        }
    }
    out.insert("restrictions".into(), json!(restrictions));
    let mut ticket_states = Vec::new();
    for x in &tickets {
        ticket_states.push(at(x, "state")?.clone());
    }
    out.insert("states".into(), counter(ticket_states)?);
    let mut blocked = Vec::new();
    for x in &tickets {
        blocked.push(one_of(at(x, "state")?, &["waiting", "suspended"]));
    }
    out.insert("blocked".into(), count(blocked));
    let mut ages = Vec::new();
    for t in &tickets {
        if is(at(t, "state")?, "submitted") && py::truthy(get(t, "created")?) {
            ages.push(py::sub(&json!(now()), at(t, "created")?)?);
        }
    }
    out.insert("seconds_since_oldest_submission".into(), max_or_zero(ages)?);
    out.insert(
        "objective_coverage".into(),
        objective_coverage(c, at(a, "project")?)?,
    );
    let mut missing = 0usize;
    for x in &evaluations {
        if is(at(at(x, "result")?, "verdict")?, "unavailable") {
            missing += 1;
        }
    }
    for x in c.all("trial")? {
        if is(at(&x, "verdict")?, "unavailable") {
            let mut any = false;
            for t in &tickets {
                if py::eq(at(t, "id")?, at(&x, "ticket")?) {
                    any = true;
                    break;
                }
            }
            if any {
                missing += 1;
            }
        }
    }
    out.insert("missing_instruments".into(), json!(missing));
    let mut incident_count = 0usize;
    for x in c.all("incident")? {
        if py::eq(get(&x, "project")?, at(a, "project")?) {
            incident_count += 1;
        }
    }
    out.insert("incidents".into(), json!(incident_count));
    let mut closed = Vec::new();
    for x in &tickets {
        closed.push(is(at(x, "state")?, "completed"));
    }
    out.insert("closed".into(), count(closed));
    out.insert("attempts".into(), json!(attempts.len()));
    let mut distinct = Keys::default();
    for x in &attempts {
        distinct.add(hkey(at(x, "ticket")?)?);
    }
    out.insert(
        "retries".into(),
        json!(attempts.len() as i64 - distinct.len() as i64),
    );
    let mut occupancy = Vec::new();
    for x in &attempts {
        occupancy.push(at(at(x, "debit")?, "seconds")?.clone());
    }
    out.insert("occupancy".into(), py::sum(occupancy.iter())?);
    let mut cash = Vec::new();
    for x in &attempts {
        cash.push(at(at(x, "debit")?, "cash")?.clone());
    }
    out.insert("cash".into(), py::sum(cash.iter())?);
    let mut corrections = Vec::new();
    for t in &tickets {
        corrections.push(lookup(c, "correction", at(t, "id")?)?.is_some_and(|x| py::truthy(&x)));
    }
    out.insert("corrections".into(), count(corrections));
    let mut usage = Vec::new();
    for x in &attempts {
        usage.push(!is(get(x, "coverage")?, "reported"));
    }
    out.insert("usage_missing".into(), count(usage));
    Ok(Value::Object(out))
}

/// `handle(c, op, a)`.
pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    if EXCHANGE.contains(&op) {
        return economy_exchange::handle(c, op, a);
    }
    if op == "learning.register" {
        return economy_trials::register(c, a, false);
    }
    if op == "learning.run" {
        require(
            object(a)?.len() == 1 && object(a)?.contains_key("id"),
            "protected_evaluation",
            "",
        )?;
        let suite = c.need_value("suite", at(a, "id")?)?;
        if is(get(&suite, "kind")?, "experiment") {
            needs(&["ticket.revise"])?;
        }
        return economy_trials::run(c, &suite, false, None);
    }
    if op.starts_with("objective.") {
        return objective(c, op, a);
    }
    if op.starts_with("experiment.") {
        return experiment(c, op, a, &Value::Null);
    }
    match op {
        "learning.add" => add(c, a),
        "learning.compare" | "learning.drift" => compare(c, op, a, &Value::Null),
        "learning.scan" => {
            experiment_trials_need_revise(c)?;
            maintain(c)
        }
        "learning.report" => {
            // The follow-up ticket is submitted after the browser runs.
            needs(&["ticket.submit"])?;
            super::economy_report::report(c, a)
        }
        "learning.status" => status(c, a),
        _ => upstream(c, op, a),
    }
}
