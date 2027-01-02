//! `engine/feedback_readiness.py`: find gaps in the path from observation to work to measured
//! product effect. Helper-only: `readiness` calls `pathway`, `proxy`, `instrumentation` and
//! `discover`.

use super::readiness_operations::{self as operations, result};
use super::readiness_outcomes::{self as outcomes, Measurements};
use super::{capabilities, standing};
use crate::py;
use mw_core::digest;
use mw_store::{Error, Store};
use serde_json::{Map, Value, json};

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn is(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

fn row(state: &str, reason: &str, owner: &str, step: &str) -> Value {
    result(state, &json!(reason), owner, step, Map::new())
}

fn with(state: &str, reason: &str, owner: &str, step: &str, evidence: &Value) -> Value {
    let evidence = match evidence {
        Value::Object(m) => m.clone(),
        _ => Map::new(),
    };
    result(state, &json!(reason), owner, step, evidence)
}

/// `pathway(c, p, need)`.
pub fn pathway(c: &Store, p: &Value, need: &Value) -> Result<Value, Error> {
    let tracker = py::get(p, "tracker", &Value::Null)?;
    if !py::truthy(tracker) {
        return Ok(row(
            "blocked",
            "tracker_required",
            "human",
            "Select the authorized tracker for this path or retain local intake only.",
        ));
    }
    let key = capabilities::key(
        py::at(p, "id")?,
        py::at(need, "id")?,
        py::at(need, "environment")?,
    )?;
    // The list the receipt's delivery went through, when the project still trusts it.
    let receipt = c.get("capability_receipt", &key)?.unwrap_or(json!({}));
    let data = py::get(&receipt, "data", &Value::Null)?;
    let data = if py::truthy(data) {
        data.clone()
    } else {
        json!({})
    };
    let seen = py::get(&data, "delivery", &Value::Null)?;
    let seen = if py::truthy(seen) {
        seen.clone()
    } else {
        json!({})
    };
    let used = py::get(&seen, "tracker", &Value::Null)?.clone();
    let tracker = if super::trackers::of(p)?.iter().any(|t| py::eq(t, &used)) {
        &used
    } else {
        tracker
    };
    let rows = operations::integration(c, p, tracker, &json!("sync"))?;
    let [sync] = &rows[..] else {
        return Err(Error::raised("ValueError"));
    };
    if !is(py::at(sync, "state")?, "ready") {
        return Ok(sync.clone());
    }
    let binding = c.get("capability", &key)?;
    let binding = match binding {
        Some(b) if py::truthy(&b) && is(py::at(py::at(&b, "source")?, "kind")?, "gateway") => b,
        _ => {
            return Ok(row(
                "unknown",
                "path_unverified",
                "agent",
                "Find an independent observer for this path. Escalate missing provider consent to its owner.",
            ));
        }
    };
    let observation = capabilities::gateway(c, &binding)?;
    if !is(py::at(&observation, "state")?, "ready") {
        return Ok(observation);
    }
    let receipt = c.need("capability_receipt", &key)?;
    let witness = py::get(py::at(&receipt, "data")?, "delivery", &Value::Null)?.clone();
    if !py::truthy(&witness) {
        return Ok(row(
            "unknown",
            "path_unverified",
            "agent",
            "Verify source correlation, tracker readback, replay and a negative control.",
        ));
    }
    let route = c.need_value("route", tracker)?;
    if !py::eq(py::at(&witness, "tracker")?, tracker)
        || !py::eq(py::at(&witness, "revision")?, py::at(&route, "rev")?)
    {
        return Ok(row(
            "partial",
            "path_changed",
            "agent",
            "Verify the current tracker and revision.",
        ));
    }
    if !py::eq(py::at(&witness, "matches")?, &json!(1))
        || !py::truthy(py::at(&witness, "deduplicated")?)
        || !py::truthy(py::at(&witness, "filtered")?)
    {
        return Ok(row(
            "blocked",
            "path_control_failed",
            "agent",
            "Investigate missed, duplicate or below-threshold issues before relying on this path.",
        ));
    }
    let source = c
        .get_value("source", py::at(&witness, "source")?)?
        .unwrap_or_else(|| json!({}));
    let t = c
        .get_value("ticket", py::get(&source, "ticket", &Value::Null)?)?
        .unwrap_or_else(|| json!({}));
    let none = Value::Null;
    let g = |d: &Value, k: &str| -> Result<Value, Error> { Ok(py::get(d, k, &none)?.clone()) };
    if !py::eq(&g(&source, "route")?, tracker)
        || !py::eq(&g(&t, "project")?, py::at(p, "id")?)
        || py::truthy(&g(&t, "dispute")?)
        || !py::eq(&g(&t, "external")?, &g(&source, "external")?)
        || !py::eq(&g(&t, "tracker_revision")?, &g(&source, "revision")?)
        || !py::eq(
            py::at(&witness, "source")?,
            &json!(hash(&json!([py::at(p, "id")?, g(&source, "external")?]))?),
        )
    {
        return Ok(row(
            "partial",
            "path_unlinked",
            "agent",
            "Trace the witnessed tracker issue to a current imported ticket in this project.",
        ));
    }
    let mut evidence = Map::new();
    evidence.insert("event".into(), py::at(&witness, "event")?.clone());
    evidence.insert("linked_ticket".into(), py::at(&t, "id")?.clone());
    evidence.insert("source".into(), py::at(&source, "id")?.clone());
    evidence.insert("tracker".into(), tracker.clone());
    evidence.insert("revision".into(), py::at(&route, "rev")?.clone());
    let Value::Object(more) = py::at(&observation, "evidence")? else {
        return Err(Error::raised("TypeError"));
    };
    for (k, v) in more {
        if evidence.contains_key(k) {
            // `f(**a, **b)` with a repeated keyword.
            return Err(Error::raised("TypeError"));
        }
        evidence.insert(k.clone(), v.clone());
    }
    Ok(result(
        "ready",
        &json!("path_observed"),
        "none",
        "Check again after a configuration change.",
        evidence,
    ))
}

/// A set of `(release, subject)` pairs.
type Population = Vec<(Value, Value)>;

/// `population(c, o, measurement)`.
pub fn population(c: &Store, o: &Value, measurement: &Value) -> Result<Population, Error> {
    let period = py::at(measurement, "standing")?;
    let (start, end) = (
        py::at(period, "start_exclusive")?,
        py::at(period, "end_inclusive")?,
    );
    let mut rows = Vec::new();
    for r in standing::rows(c, o, Some(start))? {
        if py::eq(py::at(&r, "cohort")?, py::at(o, "cohort")?)
            && !py::truthy(py::get(&r, "experiment", &Value::Null)?)
        {
            rows.push(r);
        }
    }
    let kind = if standing::numeric(o)? {
        py::at(o, "metric")?.clone()
    } else {
        rows = standing::rate_window(o, &rows, start, end)?.0;
        json!("exposure")
    };
    let mut out: Population = Vec::new();
    for r in &rows {
        if py::eq(py::at(r, "kind")?, &kind) {
            let pair = (py::at(r, "release")?.clone(), py::at(r, "subject")?.clone());
            py::hashable(&pair.0)?;
            py::hashable(&pair.1)?;
            if !out
                .iter()
                .any(|(a, b)| py::eq(a, &pair.0) && py::eq(b, &pair.1))
            {
                out.push(pair);
            }
        }
    }
    Ok(out)
}

fn contains(set: &Population, pair: &(Value, Value)) -> bool {
    set.iter()
        .any(|(a, b)| py::eq(a, &pair.0) && py::eq(b, &pair.1))
}

/// `len(a - b)`, `len(b - a)`, `len(a & b)` and `a == b`.
fn compare_sets(a: &Population, b: &Population) -> (usize, usize, usize, bool) {
    let only_a = a.iter().filter(|x| !contains(b, x)).count();
    let only_b = b.iter().filter(|x| !contains(a, x)).count();
    let both = a.len() - only_a;
    (only_a, only_b, both, only_a == 0 && only_b == 0)
}

/// `proxy(c, p, need, observe)`.
pub fn proxy(
    c: &Store,
    p: &Value,
    need: &Value,
    observe: &mut Measurements,
) -> Result<Value, Error> {
    let mut pair = Vec::new();
    for name in [py::at(need, "id")?, py::at(need, "outcome")?] {
        pair.push(c.get_value("objective", name)?.unwrap_or_else(|| json!({})));
    }
    let mut defined = true;
    for o in &pair {
        if !(py::eq(py::get(o, "project", &Value::Null)?, py::at(p, "id")?)
            && py::truthy(py::get(o, "standing", &Value::Null)?))
        {
            defined = false;
            break;
        }
    }
    if !defined {
        return Ok(row(
            "unknown",
            "proxy_undefined",
            "agent",
            "Define both standing measures with a baseline, population and harm checks.",
        ));
    }
    let (left, right) = (&pair[0], &pair[1]);
    let mut rows = Vec::new();
    for o in &pair {
        rows.push(observe.observe(c, o, None)?);
    }
    let mut revisions = Vec::new();
    for o in &pair {
        revisions.push(py::at(o, "rev")?.clone());
    }
    let mut states = Vec::new();
    for r in &rows {
        states.push(py::at(r, "state")?.clone());
    }
    let mut data = json!({"revisions": revisions, "states": []});
    data["states"] = Value::Array(states.clone());
    if states.iter().any(|s| is(s, "guardrail")) {
        return Ok(with(
            "blocked",
            "proxy_harm",
            "agent",
            "Investigate the guardrail before further optimization.",
            &data,
        ));
    }
    if !py::eq(py::at(left, "cohort")?, py::at(right, "cohort")?)
        || py::eq(py::at(left, "metric")?, py::at(right, "metric")?)
    {
        return Ok(row(
            "partial",
            "proxy_incomparable",
            "agent",
            "Identify distinct measures for the same eligible cohort.",
        ));
    }
    if !py::eq(&data["states"], &json!(["measured", "measured"])) {
        return Ok(with(
            "partial",
            "proxy_incomplete",
            "agent",
            "Check source freshness, missing exposures, denominators and maturation.",
            &data,
        ));
    }
    let a = population(c, left, &rows[0])?;
    let b = population(c, right, &rows[1])?;
    let (only_a, only_b, both, same) = compare_sets(&a, &b);
    data["only_proxy"] = json!(only_a);
    data["only_outcome"] = json!(only_b);
    data["overlap"] = json!(both);
    if a.is_empty() || !same {
        return Ok(with(
            "partial",
            "proxy_population_gap",
            "agent",
            "Compare the missing people and releases. Include abandonments and check window boundaries.",
            &data,
        ));
    }
    let mut gains = Vec::new();
    for (o, r) in pair.iter().zip(&rows) {
        gains.push(outcomes::gain(
            o,
            py::at(r, "estimate")?,
            py::at(o, "baseline")?,
        )?);
    }
    data["gains"] = Value::Array(gains.clone());
    if py::lt(&json!(0), &gains[0])? && py::le(&gains[1], &json!(0))? {
        return Ok(with(
            "blocked",
            "proxy_divergence",
            "agent",
            "The proxy improved without a better product result. Challenge it with a protected comparison.",
            &data,
        ));
    }
    Ok(with(
        "ready",
        "proxy_observed",
        "none",
        "Continue checking alignment. This observation cannot establish causation.",
        &data,
    ))
}

/// `instrumentation(c, p, need, observe)`.
pub fn instrumentation(
    c: &mut Store,
    p: &Value,
    need: &Value,
    observe: &mut Measurements,
) -> Result<Value, Error> {
    let o = c.get_value("objective", py::at(need, "id")?)?;
    let o = match o {
        Some(o)
            if py::truthy(&o)
                && py::eq(py::at(&o, "project")?, py::at(p, "id")?)
                && py::truthy(py::get(&o, "standing", &Value::Null)?) =>
        {
            o
        }
        _ => {
            return Ok(row(
                "unknown",
                "instrumentation_missing",
                "agent",
                "Propose a standing outcome for the intended population, denominator and harms.",
            ));
        }
    };
    let ours = [py::at(&o, "source")?.clone(), py::at(&o, "metric")?.clone()];
    let theirs = [
        py::at(need, "route")?.clone(),
        py::at(need, "metric")?.clone(),
    ];
    if !py::eq(&json!(ours), &json!(theirs)) {
        return Ok(row(
            "partial",
            "instrumentation_mismatch",
            "agent",
            "Trace the source and metric to this objective before trusting coverage.",
        ));
    }
    let rows = outcomes::assess(
        c,
        p,
        &json!({"kind": "objective", "id": py::at(&o, "id")?}),
        observe,
    )?;
    let [check] = &rows[..] else {
        return Err(Error::raised("ValueError"));
    };
    if is(py::at(check, "reason")?, "objective_drift") {
        return Ok(row(
            "ready",
            "instrumentation_observed",
            "none",
            "Investigate the missed target through the objective mission.",
        ));
    }
    if !is(py::at(check, "state")?, "ready") {
        // The existing objective mission owns the repair and any harm investigation.
        return Ok(py::merge(check, json!({"owner": "none"})));
    }
    Ok(check.clone())
}

/// `protected_comparisons(c, objectives, needs, observe)`: a protection requests observation. It
/// need not declare a proxy or authorize work.
pub fn protected_comparisons(
    c: &Store,
    objectives: &[(Value, Value)],
    needs: &[Value],
    observe: &mut Measurements,
) -> Result<Vec<Value>, Error> {
    let mut declared: Vec<(Value, Value)> = Vec::new();
    for n in needs {
        if is(py::at(n, "kind")?, "proxy") {
            let pair = (py::at(n, "id")?.clone(), py::at(n, "outcome")?.clone());
            py::hashable(&pair.0)?;
            py::hashable(&pair.1)?;
            declared.push(pair);
        }
    }
    let mut populations: Vec<(Value, Population)> = Vec::new();
    let lookup = |key: &Value| -> Result<Option<&Value>, Error> {
        py::hashable(key)?;
        Ok(objectives
            .iter()
            .find(|(k, _)| py::eq(k, key))
            .map(|(_, v)| v))
    };
    let mut names: Vec<&Value> = objectives.iter().map(|(k, _)| k).collect();
    let mut failed = false;
    names.sort_by(|a, b| {
        py::cmp(a, b).unwrap_or_else(|| {
            failed = true;
            std::cmp::Ordering::Equal
        })
    });
    if failed {
        return Err(Error::raised("TypeError"));
    }
    let mut out = Vec::new();
    for name in names {
        let left = lookup(name)?.ok_or_else(|| Error::raised("KeyError"))?;
        let empty = json!({});
        let none = json!([]);
        let spec = py::get(left, "standing", &empty)?;
        let mut keys = py::iterate(py::get(spec, "protect", &none)?)?;
        let mut failed = false;
        keys.sort_by(|a, b| {
            py::cmp(a, b).unwrap_or_else(|| {
                failed = true;
                std::cmp::Ordering::Equal
            })
        });
        if failed {
            return Err(Error::raised("TypeError"));
        }
        for key in keys {
            out.push(compare(
                c,
                left,
                &key,
                lookup(&key)?,
                &declared,
                &mut populations,
                observe,
            )?);
        }
    }
    Ok(out)
}

/// `compare(left, key)` inside `protected_comparisons`.
fn compare(
    c: &Store,
    left: &Value,
    key: &Value,
    right: Option<&Value>,
    declared: &[(Value, Value)],
    populations: &mut Vec<(Value, Population)>,
    observe: &mut Measurements,
) -> Result<Value, Error> {
    let id = py::at(left, "id")?;
    let mut info = json!({
        "id": id, "outcome": key,
        "declared": declared.iter().any(|(a, b)| py::eq(a, id) && py::eq(b, key)),
    });
    let right = match right {
        Some(r) if py::truthy(r) && py::truthy(py::get(r, "standing", &Value::Null)?) => Some(r),
        _ => None,
    };
    let pair: Vec<&Value> = match right {
        Some(r) => vec![left, r],
        None => vec![left],
    };
    let mut rows = Vec::new();
    for o in &pair {
        rows.push(observe.observe(c, o, None)?);
    }
    let mut revisions = Vec::new();
    for o in &pair {
        revisions.push(py::at(o, "rev")?.clone());
    }
    let mut states = Vec::new();
    for r in &rows {
        states.push(py::at(r, "state")?.clone());
    }
    info["revisions"] = Value::Array(revisions);
    info["states"] = Value::Array(states.clone());
    // Keep immediate safety evidence visible even when attribution is incomplete.
    if states.iter().any(|s| is(s, "guardrail")) {
        return Ok(py::merge(&info, json!({"state": "guardrail"})));
    }
    if !py::eq(&info["states"], &json!(["measured", "measured"])) {
        return Ok(py::merge(&info, json!({"state": "incomplete"})));
    }
    let right = right.ok_or_else(|| Error::raised("TypeError"))?;
    let mut statistics = Vec::new();
    for r in &rows {
        statistics.push(py::at(py::at(r, "standing")?, "statistic")?.clone());
    }
    info["statistics"] = Value::Array(statistics);
    info["different_sources"] = json!(!py::eq(py::at(left, "source")?, py::at(right, "source")?));
    let incomparable = py::eq(py::at(left, "metric")?, py::at(right, "metric")?)
        || {
            let mut weighted = false;
            for o in &pair {
                if py::truthy(py::get(o, "weighted", &Value::Null)?) {
                    weighted = true;
                    break;
                }
            }
            weighted
        }
        || {
            let mut differs = false;
            for k in ["cohort", "denominator", "window"] {
                if !py::eq(py::at(left, k)?, py::at(right, k)?) {
                    differs = true;
                    break;
                }
            }
            differs
        }
        || !py::eq(
            py::at(py::at(left, "standing")?, "seconds")?,
            py::at(py::at(right, "standing")?, "seconds")?,
        );
    if incomparable {
        return Ok(py::merge(&info, json!({"state": "incomparable"})));
    }
    let mut members = |o: &Value, measurement: &Value| -> Result<Population, Error> {
        let oid = py::at(o, "id")?.clone();
        py::hashable(&oid)?;
        if let Some((_, found)) = populations.iter().find(|(k, _)| py::eq(k, &oid)) {
            return Ok(found.clone());
        }
        let found = population(c, o, measurement)?;
        populations.push((oid, found.clone()));
        Ok(found)
    };
    let a = members(left, &rows[0])?;
    let b = members(right, &rows[1])?;
    let (only_a, only_b, both, same) = compare_sets(&a, &b);
    info["only_id"] = json!(only_a);
    info["only_outcome"] = json!(only_b);
    info["overlap"] = json!(both);
    if a.is_empty() || !same {
        return Ok(py::merge(&info, json!({"state": "population_gap"})));
    }
    let mut gains = Vec::new();
    for (o, r) in pair.iter().zip(&rows) {
        gains.push(outcomes::gain(
            o,
            py::at(r, "estimate")?,
            py::at(o, "baseline")?,
        )?);
    }
    let change = if py::le(&json!(0), &gains[1])? {
        "no_decline"
    } else if py::lt(&json!(0), &gains[0])? {
        "opposing"
    } else {
        "decline"
    };
    if !standing::numeric(right)? && py::le(py::at(right, "baseline")?, &json!(1))? {
        // Baseline-equivalent events in this observed group. Never convert a mean or percentile
        // to people.
        let loss = py::sub(&json!(0), &gains[1])?;
        let loss = if py::lt(&json!(0), &loss)? {
            loss
        } else {
            json!(0)
        };
        info["shortfall"] = py::mul(&loss, &json!(b.len()))?;
    }
    let mut estimates = Vec::new();
    for r in &rows {
        estimates.push(py::at(r, "estimate")?.clone());
    }
    let first = py::at(&rows[0], "standing")?;
    Ok(py::merge(
        &info,
        json!({
            "state": "measured", "relative_to_baseline": change, "estimates": estimates,
            "gains": gains, "start_exclusive": py::at(first, "start_exclusive")?,
            "end_inclusive": py::at(first, "end_inclusive")?,
        }),
    ))
}

/// `discover(c, p, observe)`.
pub fn discover(c: &mut Store, p: &Value, observe: &mut Measurements) -> Result<Value, Error> {
    let project = py::at(p, "id")?.clone();
    // `Counter` keyed by `(route, metric, disposition)`, in first-seen order.
    let mut signals: Vec<([Value; 3], i64)> = Vec::new();
    for s in c.all("signal")? {
        if !py::eq(py::get(&s, "project", &Value::Null)?, &project) {
            continue;
        }
        let key = [
            py::at(&s, "route")?.clone(),
            py::get(&s, "metric", &Value::Null)?.clone(),
            py::get(&s, "disposition", &Value::Null)?.clone(),
        ];
        for k in &key {
            py::hashable(k)?;
        }
        match signals
            .iter_mut()
            .find(|(k, _)| k.iter().zip(&key).all(|(a, b)| py::eq(a, b)))
        {
            Some((_, n)) => *n += 1,
            None => signals.push((key, 1)),
        }
    }
    let mut needs = Vec::new();
    for m in c.all("mission")? {
        if py::eq(py::at(&m, "project")?, &project) && py::truthy(py::at(&m, "active")?) {
            needs.extend(py::iterate(py::at(&m, "needs")?)?);
        }
    }
    let mut definitions: Vec<(Value, Value)> = Vec::new();
    for o in c.all("objective")? {
        if py::eq(py::at(&o, "project")?, &project) {
            let id = py::at(&o, "id")?.clone();
            py::hashable(&id)?;
            match definitions.iter_mut().find(|(k, _)| py::eq(k, &id)) {
                Some(slot) => slot.1 = o,
                None => definitions.push((id, o)),
            }
        }
    }
    let mut objectives = Vec::new();
    for (_, o) in &definitions {
        let rows = outcomes::assess(
            c,
            p,
            &json!({"kind": "objective", "id": py::at(o, "id")?}),
            observe,
        )?;
        let [check] = &rows[..] else {
            return Err(Error::raised("ValueError"));
        };
        objectives.push(json!({
            "id": py::at(o, "id")?, "revision": py::at(o, "rev")?, "metric": py::at(o, "metric")?,
            "source": py::at(o, "source")?, "denominator": py::at(o, "denominator")?,
            "state": py::at(check, "state")?, "reason": py::at(check, "reason")?,
            "next": py::at(check, "next")?,
            "standing": py::truthy(py::get(o, "standing", &Value::Null)?),
        }));
    }
    let mut known: Vec<(Value, Value)> = Vec::new();
    for o in &objectives {
        if py::truthy(&o["standing"]) {
            known.push((o["source"].clone(), o["metric"].clone()));
        }
    }
    // `most_common()`: by count, ties in first-seen order.
    let mut common: Vec<&([Value; 3], i64)> = signals.iter().collect();
    common.sort_by_key(|a| std::cmp::Reverse(a.1));
    let mut candidates = Vec::new();
    for ([route, metric, disposition], count) in &common {
        if py::truthy(metric)
            && !known
                .iter()
                .any(|(s, m)| py::eq(s, route) && py::eq(m, metric))
            && is(disposition, "observation")
        {
            let same: Vec<Value> = objectives
                .iter()
                .filter(|o| py::eq(&o["metric"], metric))
                .map(|o| o["id"].clone())
                .collect();
            candidates.push(json!({
                "route": route, "metric": metric, "events": count, "same_metric": same,
                "next": "Verify who is eligible and compare with an independent product result before adoption.",
            }));
        }
    }
    candidates.truncate(50);
    let mut instrumented = Vec::new();
    for n in &needs {
        if is(py::at(n, "kind")?, "instrumentation") {
            let found = instrumentation(c, p, n, observe)?;
            instrumented.push(merge_keywords(n, &found)?);
        }
    }
    let listed: Vec<Value> = common
        .iter()
        .take(50)
        .map(|([k, m, d], n)| json!({"route": k, "metric": m, "disposition": d, "events": n}))
        .collect();
    let mut paths = Vec::new();
    for n in &needs {
        if is(py::at(n, "kind")?, "path") {
            paths.push(n.clone());
        }
    }
    let mut comparisons = Vec::new();
    for n in &needs {
        if is(py::at(n, "kind")?, "proxy") {
            let found = proxy(c, p, n, observe)?;
            comparisons.push(merge_keywords(n, &found)?);
        }
    }
    let protected = protected_comparisons(c, &definitions, &needs, observe)?;
    let next = if objectives.is_empty() {
        "Inventory sources and propose a product outcome, denominator and harm check."
    } else {
        "Review uncovered populations and potential proxies. Validate intent before setting a target."
    };
    Ok(json!({
        "project": project, "tracker": py::get(p, "tracker", &Value::Null)?,
        "objectives": objectives, "candidates": candidates, "instrumentation": instrumented,
        "signals": listed, "truncated": signals.len() > 50, "paths": paths,
        "comparisons": comparisons, "protected_comparisons": protected, "next": next,
        "grants_execution": false,
    }))
}

/// `dict(n, **row)`: a key of `row` replaces the same key of `n` in place.
fn merge_keywords(n: &Value, row: &Value) -> Result<Value, Error> {
    let Value::Object(_) = n else {
        return Err(Error::raised("TypeError"));
    };
    Ok(py::merge(n, row.clone()))
}
