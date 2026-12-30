//! Port of `engine/worker_capacity.py`: owner-only, non-actuating comparison of one busy worker
//! and a qualified spare.
//!
//! Calls into modules that are not in Rust yet are `pending`: `agents.qualified`, `ops_health`
//! (`pressure`, `limits`) and `delivery` (`heads`, `git`). `invoke` keeps `worker.capacity` with
//! Python for now; `compare` is proven against vectors recorded with Python.

use super::Owner;
use super::{delivery_inputs, economy, work, worker_chunks};
use crate::py;
use crate::pylib::statistics;
use mw_core::digest;
use mw_store::{Error, Store, now, require, safe, uid};
use serde_json::{Map, Value, json};

pub const OWNER: Owner = Owner {
    module: "worker_capacity",
    ops: &["worker.capacity"],
    calls: &[],
    handle,
};

fn at<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::at(v, key)
}

fn get(v: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get_opt(v, key)?.cloned().unwrap_or(Value::Null))
}

fn eq(a: &Value, b: &Value) -> bool {
    py::eq(a, b)
}

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn text(v: &Value) -> Result<&str, Error> {
    match v {
        Value::String(x) => {
            safe(x)?;
            Ok(x)
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

fn delivery_heads(_p: &Value) -> Result<Value, Error> {
    Err(crate::pending("delivery.heads"))
}

fn delivery_git(_root: &Value, _args: &[Value], _data: Option<&[u8]>) -> Result<Vec<u8>, Error> {
    Err(crate::pending("delivery.git"))
}

/// `number(n, low=0)`: a bounded measurement.
pub fn number(n: &Value, low: i64) -> Result<i64, Error> {
    let ok = match n {
        Value::Number(x) => x
            .as_i64()
            .is_some_and(|i| low <= i && i <= 1_000_000_000_000_000),
        _ => false,
    };
    require(ok, "invalid_measurement", "")?;
    Ok(n.as_i64().unwrap_or(0))
}

fn reason(r: &str) -> Value {
    json!({"reason": r})
}

/// `compare(rows)`: apply the improvement evaluator's paired margin to verified batch time.
///
/// Observations are supplied by the operator. They never grant dispatch rights or earn held-out
/// evaluation credit. Charge failed attempts and setup in full.
pub fn compare(rows: &Value) -> Result<Value, Error> {
    let ok = matches!(rows, Value::Array(r) if r.len() <= 200);
    require(ok, "invalid_measurement", "")?;
    // `defaultdict(dict)`, keyed by case in first-seen order.
    let mut cases: Vec<(String, Map<String, Value>)> = Vec::new();
    let mut limits: Vec<(String, (i64, i64))> = Vec::new();
    let mut spend = [0i64, 0];
    let mut elapsed = [0i64, 0];
    let mut accepted = 0i64;
    for row in py::iterate(rows)? {
        let case = text(at(&row, "case")?)?.to_string();
        let first = at(&row, "first")?.clone();
        let valid = match first.as_str() {
            Some(f @ ("one" | "two")) => {
                let i = match cases.iter().position(|(k, _)| *k == case) {
                    Some(i) => i,
                    None => {
                        cases.push((case.clone(), Map::new()));
                        cases.len() - 1
                    }
                };
                !cases[i].1.contains_key(f)
            }
            _ => false,
        };
        require(valid, "duplicate_case", "")?;
        let (old, new) = (at(&row, "one")?.clone(), at(&row, "two")?.clone());
        if get(&row, "guards")? != Value::Bool(true)
            || get(&row, "regression")? != Value::Bool(false)
        {
            return Ok(reason("unsafe_comparison"));
        }
        let cap = number(at(&row, "budget_micros")?, 0)?;
        let config = (number(at(&row, "jobs")?, 2)?, cap);
        let known = match limits.iter().find(|(k, _)| *k == case) {
            Some((_, v)) => *v,
            None => {
                limits.push((case.clone(), config));
                config
            }
        };
        if known != config {
            return Ok(reason("unmatched_limits"));
        }
        for (i, run) in [&old, &new].into_iter().enumerate() {
            let first_ms = number(at(run, "first_ms")?, 1)?;
            require(
                first_ms <= number(at(run, "elapsed_ms")?, 1)?,
                "invalid_measurement",
                "",
            )?;
            if number(at(run, "cost_micros")?, 0)? > cap {
                return Ok(reason("over_budget"));
            }
            spend[i] += number(at(run, "cost_micros")?, 0)?;
            elapsed[i] += number(at(run, "elapsed_ms")?, 0)?;
        }
        if number(at(&old, "accepted")?, 1)? != number(at(&new, "accepted")?, 1)?
            || number(at(&old, "accepted")?, 1)? != number(at(&row, "jobs")?, 2)?
        {
            return Ok(reason("incomplete_results"));
        }
        if number(at(&new, "first_ms")?, 1)? > number(at(&old, "first_ms")?, 1)? {
            return Ok(reason("first_result_slower"));
        }
        let ratio = py::truediv(at(&new, "elapsed_ms")?, at(&old, "elapsed_ms")?)?;
        let gain = py::sub(&json!(1), &ratio)?;
        let i = cases
            .iter()
            .position(|(k, _)| *k == case)
            .unwrap_or_default();
        cases[i]
            .1
            .insert(first.as_str().unwrap_or_default().to_string(), gain);
        accepted += number(at(&old, "accepted")?, 1)?;
    }
    let mut report = json!({"cases": cases.len(), "accepted_per_arm": accepted,
                            "costs_micros": spend, "elapsed_ms": elapsed});
    if cases.len() < 4 || cases.iter().any(|(_, pair)| pair.len() != 2) {
        report["reason"] = json!("insufficient_pairs");
        return Ok(report);
    }
    // Treat each distinct input as one draw, even when order is reversed.
    let mut gains = Vec::new();
    for (_, pair) in &cases {
        gains.push(py::mean(pair.values())?);
    }
    let average = py::mean(gains.iter())?;
    let deviation = statistics::stdev(&gains)?;
    let root = (gains.len() as f64).powf(0.5);
    let lower = py::sub(
        &average,
        &py::truediv(&py::mul(&json!(2), &deviation)?, &json!(root))?,
    )?;
    // The same number of verified jobs ran in each arm. Compare total time
    // per accepted job too, so many short cases cannot hide one slow batch.
    let verdict = if spend[1] > spend[0] {
        "higher_cost"
    } else if py::lt(&lower, &json!(0.05))? {
        "weak_gain"
    } else if 100 * elapsed[1] > 95 * elapsed[0] {
        "weak_total_gain"
    } else {
        "measured_gain"
    };
    let total = py::truediv(&json!(elapsed[0] - elapsed[1]), &json!(elapsed[0]))?;
    report["reason"] = json!(verdict);
    report["relative_gain"] = average;
    report["lower"] = lower;
    report["total_gain"] = total;
    Ok(report)
}

/// `worker(c, project, ticket, name)`: the fingerprint of a qualified, bound worker.
pub fn worker(c: &mut Store, project: &Value, ticket: &Value, name: &str) -> Result<Value, Error> {
    let row = c.need("worker", name)?;
    work::agents_qualified(c, &json!(name))?;
    if name != "local" {
        let workers = py::get_default(at(project, "policy")?, "workers", &json!([]))?.clone();
        let ok = py::within(&workers, &json!(name))?
            && py::within(at(&row, "roles")?, at(ticket, "role")?)?;
        require(ok, "worker_scope", "")?;
        let mut bound = false;
        for b in c.all("binding")? {
            if eq(at(&b, "worker")?, &json!(name))
                && eq(at(&b, "generation")?, at(&row, "generation")?)
                && py::lt(&json!(now()), at(&b, "expires")?)?
            {
                bound = true;
                break;
            }
        }
        require(bound, "worker_binding_missing", "")?;
    }
    Ok(at(&row, "fingerprint")?.clone())
}

pub fn observe(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let primary = text(at(a, "primary")?)?.to_string();
    let spare = text(at(a, "spare")?)?.to_string();
    require(primary != spare && spare != "local", "worker_scope", "")?;
    let ticket = c.need("ticket", text(at(a, "ticket")?)?)?;
    let expected = at(a, "expected")?;
    let ok = matches!(expected, Value::Number(n) if n.is_i64() || n.is_u64())
        && eq(at(&ticket, "rev")?, expected);
    require(ok, "stale_revision", "")?;
    let ok =
        eq(at(&ticket, "profile")?, &json!("offline")) && !py::truthy(&get(&ticket, "checkpoint")?);
    require(ok, "requires_fresh_offline_job", "")?;
    let p = c.need_value("project", at(&ticket, "project")?)?;
    let mut fingerprints = Vec::new();
    for key in [&primary, &spare] {
        fingerprints.push(worker(c, &p, &ticket, key)?);
    }
    let limits = worker_chunks::ops_health_limits(c, &json!({}))?;
    let pressure = worker_chunks::ops_health_pressure(c, &limits)?;
    require(
        !py::truthy(at(&pressure, "alerts")?),
        "storage_pressure",
        "",
    )?;
    let reasons = work::blockers(c, &ticket, true, &json!(spare), false, None)?;
    if let Some(first) = reasons.first() {
        return Err(Error::new(first, ""));
    }
    // A spare cannot relieve a system slot limit, a conflict or CI backpressure.
    require(
        work::blockers(c, &ticket, true, &json!(primary), false, None)? == ["worker_busy"],
        "no_worker_bottleneck",
        "",
    )?;
    let mut active = Vec::new();
    for x in c.all("attempt")? {
        if eq(at(&x, "worker")?, &json!(primary)) && eq(at(&x, "state")?, &json!("active")) {
            active.push(x);
        }
    }
    let mut current = !active.is_empty();
    if current {
        for x in &active {
            let lease = work::current(c, at(x, "ticket")?)?;
            if !eq(at(&lease, "id")?, at(x, "id")?) {
                current = false;
                break;
            }
        }
    }
    require(current, "stale_attempt", "")?;
    let mut running = false;
    for r in c.all("proof")? {
        if eq(at(&r, "state")?, &json!("running")) {
            running = true;
            break;
        }
    }
    require(!running, "verification_busy", "")?;
    let pins = delivery_heads(&p)?;
    let limit = worker_chunks::ceiling(&p, at(a, "mib")?)?;
    // Like explain, simulate the real reservation and roll back all writes.
    exec(c, "SAVEPOINT worker_capacity")?;
    let simulated = (|| -> Result<(Value, i64), Error> {
        let route = economy::reserve(c, &ticket, &uid())?;
        require(
            eq(at(&route, "provider")?, &json!("offline")),
            "route_unavailable",
            "",
        )?;
        let mut rows = Vec::new();
        let mut git = delivery_git;
        delivery_inputs::entries(&p, &pins, &mut git, &mut |_, row| {
            rows.push(row);
            Ok(())
        })?;
        let size = worker_chunks::preflight(&rows, limit, at(at(&route, "limits")?, "storage")?)?;
        Ok((route, size))
    })();
    exec(c, "ROLLBACK TO worker_capacity")?;
    exec(c, "RELEASE worker_capacity")?;
    let (route, size) = simulated?;
    let scope = dig(&json!([
        c.instance,
        at(&p, "id")?,
        at(&p, "rev")?,
        pins,
        at(&ticket, "role")?,
        at(&ticket, "profile")?,
        limit,
        primary,
        spare,
        fingerprints,
        at(&route, "profile")?,
        at(&route, "profile_revision")?,
        at(&route, "policy_digest")?,
        at(&ticket, "budget")?,
    ]))?;
    let mut ids = Vec::new();
    for x in &active {
        ids.push(at(x, "id")?.clone());
    }
    py::sort_by_key(&mut ids, Value::clone);
    let queue = dig(&json!([
        scope,
        at(&ticket, "id")?,
        at(&ticket, "rev")?,
        ids
    ]))?;
    Ok(json!({"at": now(), "queue": queue, "scope": scope, "source_bytes": size}))
}

fn exec(c: &Store, sql: &str) -> Result<(), Error> {
    c.db().execute_batch(sql).map_err(py::sql_error)
}

pub fn handle(c: &mut Store, _op: &str, a: &Value) -> Result<Value, Error> {
    require(c.role == "owner", "denied", "")?;
    let mut result = json!({"action": "keep", "preview": true, "authority": false});
    let sample = match observe(c, a) {
        Ok(v) => v,
        Err(error) if py::is_error(&error) => {
            result["reason"] = json!(error.code);
            return Ok(result);
        }
        Err(error) => return Err(error),
    };
    result["sample"] = sample.clone();
    let prior = get(a, "prior")?;
    let prior = if py::truthy(&prior) { prior } else { json!({}) };
    let ok = eq(&get(&prior, "queue")?, at(&sample, "queue")?)
        && matches!(get(&prior, "at")?, Value::Number(n) if n.is_i64() || n.is_u64())
        && {
            let age = py::sub(at(&sample, "at")?, at(&prior, "at")?)?;
            py::le(&json!(60), &age)? && py::lt(&age, &json!(300))?
        };
    if !ok {
        result["reason"] = json!("observe_again");
        return Ok(result);
    }
    let study = get(a, "study")?;
    let study = if py::truthy(&study) { study } else { json!({}) };
    let ok = eq(&get(&study, "scope")?, at(&sample, "scope")?)
        && matches!(get(&study, "at")?, Value::Number(n) if n.is_i64() || n.is_u64())
        && {
            let age = py::sub(at(&sample, "at")?, at(&study, "at")?)?;
            py::le(&json!(0), &age)? && py::lt(&age, &json!(86400))?
        };
    if !ok {
        result["reason"] = json!("need_matched_study");
        return Ok(result);
    }
    let pairs = py::get_opt(&study, "pairs")?.cloned().unwrap_or(json!([]));
    let verdict = compare(&pairs)?;
    if eq(at(&verdict, "reason")?, &json!("measured_gain")) {
        result["action"] = json!("review_one_worker_trial");
    }
    Ok(py::merge(&result, verdict))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// `row(...)` of the recording script: one paired run of a case.
    #[derive(Clone)]
    struct Row {
        f1: Value,
        f2: i64,
        c1: i64,
        c2: i64,
        acc: i64,
        jobs: i64,
        budget: Value,
        guards: Value,
        regression: Value,
    }

    impl Default for Row {
        fn default() -> Self {
            Row {
                f1: json!(10),
                f2: 8,
                c1: 100,
                c2: 90,
                acc: 2,
                jobs: 2,
                budget: json!(1000),
                guards: json!(true),
                regression: json!(false),
            }
        }
    }

    fn row(case: Value, first: &str, e1: i64, e2: Value, r: Row) -> Value {
        json!({"case": case, "first": first, "guards": r.guards, "regression": r.regression,
               "budget_micros": r.budget, "jobs": r.jobs,
               "one": {"first_ms": r.f1, "elapsed_ms": e1, "cost_micros": r.c1, "accepted": r.acc},
               "two": {"first_ms": r.f2, "elapsed_ms": e2, "cost_micros": r.c2, "accepted": r.acc}})
    }

    fn plain(case: &str, first: &str, e1: i64, e2: i64) -> Value {
        row(json!(case), first, e1, json!(e2), Row::default())
    }

    fn with(first: &str, r: Row) -> Value {
        row(json!("a"), first, 100, json!(50), r)
    }

    fn pairs(spec: &[(i64, i64)], r: Row) -> Vec<Value> {
        let mut rows = Vec::new();
        for (i, (e1, e2)) in spec.iter().enumerate() {
            for f in ["one", "two"] {
                rows.push(row(json!(format!("c{i}")), f, *e1, json!(*e2), r.clone()));
            }
        }
        rows
    }

    fn cases() -> Vec<(&'static str, Value)> {
        let d = Row::default;
        let mut good = Vec::new();
        for (i, (a, b)) in [(1000, 700), (900, 650), (1100, 800), (1000, 720)]
            .into_iter()
            .enumerate()
        {
            good.push(plain(&format!("c{i}"), "one", a, b));
            good.push(plain(&format!("c{i}"), "two", a + 10, b + 5));
        }
        let mut weak = Vec::new();
        for (i, es) in [(990, 600), (1000, 400), (980, 990), (950, 1000)]
            .into_iter()
            .enumerate()
        {
            weak.push(plain(&format!("c{i}"), "one", 1000, es.0));
            weak.push(plain(&format!("c{i}"), "two", 1000, es.1));
        }
        let mut unpaired = good[..7].to_vec();
        unpaired.push(plain("c9", "one", 1000, 700));
        vec![
            ("measured", json!(good.clone())),
            ("weak", json!(weak)),
            (
                "weak_total",
                json!(pairs(
                    &[(100, 50), (100, 50), (100, 50), (10000, 9900)],
                    d()
                )),
            ),
            (
                "higher_cost",
                json!(pairs(&[(1000, 700); 4], Row { c2: 120, ..d() })),
            ),
            ("insufficient", json!(good[..6].to_vec())),
            ("unpaired", json!(unpaired)),
            (
                "unsafe",
                json!([with(
                    "one",
                    Row {
                        guards: json!(false),
                        ..d()
                    }
                )]),
            ),
            (
                "regression",
                json!([with(
                    "one",
                    Row {
                        regression: Value::Null,
                        ..d()
                    }
                )]),
            ),
            (
                "unmatched",
                json!([
                    with("one", d()),
                    with(
                        "two",
                        Row {
                            jobs: 3,
                            acc: 3,
                            ..d()
                        }
                    )
                ]),
            ),
            (
                "unmatched_budget",
                json!([
                    with("one", d()),
                    with(
                        "two",
                        Row {
                            budget: json!(999),
                            ..d()
                        }
                    )
                ]),
            ),
            ("over", json!([with("one", Row { c1: 2000, ..d() })])),
            ("over_second", json!([with("one", Row { c2: 1001, ..d() })])),
            ("incomplete", json!([with("one", Row { acc: 1, ..d() })])),
            (
                "incomplete_jobs",
                json!([with("one", Row { acc: 3, ..d() })]),
            ),
            ("slower", json!([with("one", Row { f2: 11, ..d() })])),
            ("dup", json!([with("one", d()), with("one", d())])),
            ("badfirst", json!([with("three", d())])),
            (
                "badnum",
                json!([with(
                    "one",
                    Row {
                        f1: json!(0),
                        ..d()
                    }
                )]),
            ),
            (
                "boolnum",
                json!([with(
                    "one",
                    Row {
                        budget: json!(true),
                        ..d()
                    }
                )]),
            ),
            (
                "floatnum",
                json!([row(json!("a"), "one", 100, json!(50.0), d())]),
            ),
            (
                "firstgt",
                json!([with(
                    "one",
                    Row {
                        f1: json!(200),
                        ..d()
                    }
                )]),
            ),
            ("notlist", json!("x")),
            ("empty", json!([])),
            (
                "badcase",
                json!([row(json!(5), "one", 100, json!(50), d())]),
            ),
            (
                "unsafe_case",
                json!([row(json!("../a"), "one", 100, json!(50), d())]),
            ),
            (
                "jobs1",
                json!([with(
                    "one",
                    Row {
                        jobs: 1,
                        acc: 1,
                        ..d()
                    }
                )]),
            ),
            ("too_many", json!(vec![with("one", d()); 201])),
        ]
    }

    #[test]
    fn compare_matches_python() {
        // Recorded with Python 3.14: worker_capacity.compare(rows), as {"ok": result} or
        // {"err": code}.
        let expected: &[(&str, &str)] = &[
            (
                "measured",
                r#"{"ok":{"cases":4,"accepted_per_arm":16,"costs_micros":[800,720],"elapsed_ms":[8040,5760],"reason":"measured_gain","relative_gain":0.28370725266764873,"lower":0.27177902741614784,"total_gain":0.2835820895522388}}"#,
            ),
            (
                "weak",
                r#"{"ok":{"cases":4,"accepted_per_arm":16,"costs_micros":[800,720],"elapsed_ms":[8000,6910],"reason":"weak_gain","relative_gain":0.13625,"lower":-0.0035340596539295277,"total_gain":0.13625}}"#,
            ),
            (
                "weak_total",
                r#"{"ok":{"cases":4,"accepted_per_arm":16,"costs_micros":[800,720],"elapsed_ms":[20600,20100],"reason":"weak_total_gain","relative_gain":0.3775,"lower":0.1325,"total_gain":0.024271844660194174}}"#,
            ),
            (
                "higher_cost",
                r#"{"ok":{"cases":4,"accepted_per_arm":16,"costs_micros":[800,960],"elapsed_ms":[8000,5600],"reason":"higher_cost","relative_gain":0.30000000000000004,"lower":0.30000000000000004,"total_gain":0.3}}"#,
            ),
            (
                "insufficient",
                r#"{"ok":{"cases":3,"accepted_per_arm":12,"costs_micros":[600,540],"elapsed_ms":[6030,4315],"reason":"insufficient_pairs"}}"#,
            ),
            (
                "unpaired",
                r#"{"ok":{"cases":5,"accepted_per_arm":16,"costs_micros":[800,720],"elapsed_ms":[8030,5735],"reason":"insufficient_pairs"}}"#,
            ),
            ("unsafe", r#"{"ok":{"reason":"unsafe_comparison"}}"#),
            ("regression", r#"{"ok":{"reason":"unsafe_comparison"}}"#),
            ("unmatched", r#"{"ok":{"reason":"unmatched_limits"}}"#),
            (
                "unmatched_budget",
                r#"{"ok":{"reason":"unmatched_limits"}}"#,
            ),
            ("over", r#"{"ok":{"reason":"over_budget"}}"#),
            ("over_second", r#"{"ok":{"reason":"over_budget"}}"#),
            ("incomplete", r#"{"ok":{"reason":"incomplete_results"}}"#),
            (
                "incomplete_jobs",
                r#"{"ok":{"reason":"incomplete_results"}}"#,
            ),
            ("slower", r#"{"ok":{"reason":"first_result_slower"}}"#),
            ("dup", r#"{"err":"duplicate_case"}"#),
            ("badfirst", r#"{"err":"duplicate_case"}"#),
            ("badnum", r#"{"err":"invalid_measurement"}"#),
            ("boolnum", r#"{"err":"invalid_measurement"}"#),
            ("floatnum", r#"{"err":"invalid_measurement"}"#),
            ("firstgt", r#"{"err":"invalid_measurement"}"#),
            ("notlist", r#"{"err":"invalid_measurement"}"#),
            (
                "empty",
                r#"{"ok":{"cases":0,"accepted_per_arm":0,"costs_micros":[0,0],"elapsed_ms":[0,0],"reason":"insufficient_pairs"}}"#,
            ),
            ("badcase", r#"{"err":"invalid_id"}"#),
            ("unsafe_case", r#"{"err":"invalid_id"}"#),
            ("jobs1", r#"{"err":"invalid_measurement"}"#),
            ("too_many", r#"{"err":"invalid_measurement"}"#),
        ];
        let cases = cases();
        assert_eq!(cases.len(), expected.len());
        for ((name, rows), (key, want)) in cases.iter().zip(expected) {
            assert_eq!(name, key);
            let got = match compare(rows) {
                Ok(v) => json!({"ok": v}),
                Err(e) => json!({"err": e.code}),
            };
            let want: Value = serde_json::from_str(want).unwrap();
            assert_eq!(got, want, "{name}");
        }
    }

    #[test]
    fn number_bounds() {
        assert_eq!(
            number(&json!(1_000_000_000_000_000i64), 0).unwrap(),
            1_000_000_000_000_000
        );
        for bad in [
            json!(1_000_000_000_000_001i64),
            json!(-1),
            json!(1.0),
            json!(true),
            json!("1"),
        ] {
            assert_eq!(number(&bad, 0).unwrap_err().code, "invalid_measurement");
        }
        assert_eq!(
            number(&json!(1), 2).unwrap_err().code,
            "invalid_measurement"
        );
    }
}
