//! `engine/economy_trials.py`: protected executable comparisons. Only task input crosses into each
//! trial. Helper-only: `economy_learn`, `economy_exchange`, `economy_routes`, `guidance`,
//! `route_study` and `work` call it.
//!
//! The shuffle of each repeat uses `pylib::random`, the same Mersenne Twister and seeding as
//! Python's `random.Random(batch + str(n))`. Trial durations use the monotonic clock, as Python's
//! `time.monotonic()`.

use crate::py;
use crate::pylib::random::Random;
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Store, now, require, safe, uid};
use serde_json::{Map, Value, json};
use std::cmp::Ordering;
use std::path::Path;
use std::time::Instant;

pub const READ_LIMIT: i64 = 64 * 1024;
pub const DISCOVERY_LIMIT: i64 = 128;
/// These measure decision policies. An isolated evaluator is never an implementation route.
pub const DIAGNOSTICS: &[(&str, i64)] = &[
    ("selection", 1_000_000_000_000),
    ("handoff", 1),
    ("forecast", 1_000_000_000_000),
];

fn diagnostic(metric: &Value) -> Option<i64> {
    let m = metric.as_str()?;
    DIAGNOSTICS.iter().find(|(k, _)| *k == m).map(|(_, v)| *v)
}

/// `metric in DIAGNOSTICS`: a dict lookup, so unhashable metrics raise TypeError.
fn is_diagnostic(metric: &Value) -> Result<bool, Error> {
    py::value::hashable(metric)?;
    Ok(diagnostic(metric).is_some())
}

fn item<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::value::getitem(v, key)
}

/// `d.get(key)` for a dict (AttributeError otherwise).
fn get<'a>(v: &'a Value, key: &str) -> Result<Option<&'a Value>, Error> {
    py::value::dict_get(v, &json!(key))
}

fn get_or(v: &Value, key: &str, default: Value) -> Result<Value, Error> {
    Ok(get(v, key)?.cloned().unwrap_or(default))
}

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn canon(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

fn order(a: &Value, b: &Value) -> Result<Ordering, Error> {
    py::cmp(a, b).ok_or_else(|| Error::raised("TypeError"))
}

fn is(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

/// `type(v) is int`.
fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

/// `len(v)` for a sized value.
fn length(v: &Value) -> Result<usize, Error> {
    match v {
        Value::Array(a) => Ok(a.len()),
        Value::Object(m) => Ok(m.len()),
        Value::String(s) => Ok(py::len(s)),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `for x in v`: list items, dict keys, string characters.
fn iterate(v: &Value) -> Result<Vec<Value>, Error> {
    match v {
        Value::Array(a) => Ok(a.clone()),
        Value::Object(m) => Ok(m.keys().map(|k| json!(k)).collect()),
        Value::String(s) => Ok(s.chars().map(|ch| json!(ch.to_string())).collect()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `x in container` for a list, dict (keys) or string container.
fn within(container: &Value, x: &Value) -> Result<bool, Error> {
    match container {
        Value::Array(a) => Ok(a.iter().any(|i| py::eq(i, x))),
        Value::Object(m) => {
            py::value::hashable(x)?;
            Ok(x.as_str().is_some_and(|k| m.contains_key(k)))
        }
        Value::String(s) => match x {
            Value::String(sub) => Ok(s.contains(sub.as_str())),
            _ => Err(Error::raised("TypeError")),
        },
        _ => Err(Error::raised("TypeError")),
    }
}

/// `x in set(container)`: list items and dict keys must be hashable; a string is its characters.
fn set_contains(container: &Value, x: &Value) -> Result<bool, Error> {
    py::value::hashable(x)?;
    match container {
        Value::Array(a) => {
            for i in a {
                py::value::hashable(i)?;
            }
            Ok(a.iter().any(|i| py::eq(i, x)))
        }
        Value::Object(m) => Ok(x.as_str().is_some_and(|k| m.contains_key(k))),
        Value::String(s) => Ok(x
            .as_str()
            .is_some_and(|k| k.chars().count() == 1 && s.contains(k))),
        _ => Err(Error::raised("TypeError")),
    }
}

fn need(c: &Store, kind: &str, id: &Value) -> Result<Value, Error> {
    c.need_value(kind, id)
}

fn safe_value(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => {
            safe(s)?;
            Ok(s.clone())
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

/// `c.put(kind, id, data, expected)` where `expected` came from a request: `None` skips the check;
/// any value that cannot equal an integer revision makes it stale, as Python's `rev == expected`.
fn expected(v: &Value) -> Option<i64> {
    match v {
        Value::Null => None,
        Value::Bool(b) => Some(i64::from(*b)),
        Value::Number(n) => match n.as_i64() {
            Some(i) => Some(i),
            None => {
                let f = n.as_f64().unwrap_or(f64::NAN);
                if f.fract() == 0.0 && f.abs() < 9.0e18 {
                    Some(f as i64)
                } else {
                    Some(i64::MIN)
                }
            }
        },
        _ => Some(i64::MIN),
    }
}

fn object(v: &Value) -> Result<Map<String, Value>, Error> {
    v.as_object()
        .cloned()
        .ok_or_else(|| Error::raised("TypeError"))
}

/// `dict(base, **changes)`: changed keys keep their place, new keys go last.
fn with(base: &Value, changes: &[(&str, Value)]) -> Result<Map<String, Value>, Error> {
    let mut out = object(base)?;
    for (k, v) in changes {
        out.insert((*k).to_string(), v.clone());
    }
    Ok(out)
}

/// Holdout orchestration and decision logic are one trusted instrument.
pub fn fingerprint(root: &Path) -> Result<String, Error> {
    let mut parts = Vec::new();
    for name in [
        "economy_trials.py",
        "economy_learn.py",
        "delivery_checks.py",
    ] {
        let bytes =
            std::fs::read(root.join("engine").join(name)).map_err(|e| py::value::os_error(&e))?;
        parts.push(json!(mw_core::sha256_hex(&bytes)));
    }
    dig(&Value::Array(parts))
}

// ---- Calls into modules that are not in Rust yet.

fn image(profile: &Value) -> Result<Value, Error> {
    super::delivery_checks::image(profile).map(Value::from)
}

fn runtime() -> Result<Vec<String>, Error> {
    Ok(super::delivery_checks::RUNTIME
        .iter()
        .map(|s| (*s).to_string())
        .collect())
}

/// `delivery_checks.cmd(*args, stdin=..., diagnostics=..., check=False, timeout=5)`: the exit
/// status and decoded output, filling `diagnostics`.
fn cmd(
    args: &[String],
    stdin: &[u8],
    timeout: f64,
    diagnostics: &mut Map<String, Value>,
) -> Result<(i64, String), Error> {
    super::delivery_checks::cmd(args, stdin, timeout, None, false, Some(diagnostics))
}

fn remove(name: &str) -> Result<(), Error> {
    super::delivery_checks::remove(name, None)
}

fn work_current(c: &mut Store, ticket: &Value) -> Result<Value, Error> {
    super::work::current(c, ticket)
}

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

/// `work.claim(c, args, comparison=True)`.
fn work_claim(c: &mut Store, args: Value) -> Result<Value, Error> {
    super::work::claim(c, &args, true, false)
}

fn work_finish(c: &mut Store, lease: &Value, state: &str, note: &str) -> Result<Value, Error> {
    super::work::finish(c, lease, state, &json!(note), json!({}))
}

fn work_transition(
    c: &mut Store,
    ticket: &Value,
    state: &str,
    note: &str,
    evaluation: &str,
) -> Result<Value, Error> {
    super::work::transition(
        c,
        ticket,
        state,
        &json!(note),
        json!({"evaluation": evaluation}),
    )
}

fn learn_experiment(c: &mut Store, args: Value, batch: &Value) -> Result<Value, Error> {
    super::economy_learn::experiment(c, "experiment.evaluate", &args, batch)
}

fn learn_compare(c: &mut Store, op: &str, args: Value, batch: &Value) -> Result<Value, Error> {
    super::economy_learn::compare(c, op, &args, batch)
}

fn learn_paired(c: &mut Store, rows: &[Value]) -> Result<Value, Error> {
    super::economy_learn::paired(c, &Value::Array(rows.to_vec()), &json!(0.05))
}

fn exchange_reconcile(c: &mut Store, row: &Value) -> Result<Value, Error> {
    super::economy_exchange::reconcile(c, row)
}

fn improvement_reconcile(c: &mut Store, row: &Value) -> Result<Value, Error> {
    super::improvement::reconcile(c, row)
}

// ---- The module.

pub fn profile(c: &Store, name: &Value) -> Result<Value, Error> {
    let p = need(c, "profile", name)?;
    let t = json!(now());
    let ok = is(item(&p, "provider")?, "external")
        && py::truthy(&get_or(&p, "enabled", Value::Null)?)
        && py::truthy(&get_or(&p, "authorized", Value::Null)?)
        && order(item(&p, "expires")?, &t)?.is_gt()
        && !py::truthy(&get_or(&p, "metered", Value::Null)?)
        && !py::truthy(&get_or(&p, "credential", Value::Null)?)
        && !py::truthy(&get_or(&p, "volume", Value::Null)?)
        && py::eq(&get_or(&p, "network", json!("none"))?, &json!("none"))
        && get_or(&p, "quota", Value::Null)?.is_null()
        && within(
            &get_or(&p, "roles", json!(["evaluation"]))?,
            &json!("evaluation"),
        )?;
    require(ok, "isolated_evaluator_required", "")?;
    image(&p)?;
    Ok(p)
}

pub fn target(c: &Store, s: &Value) -> Result<(Value, Value), Error> {
    let kind = item(s, "kind")?;
    if py::eq(kind, &json!("experiment")) {
        let ex = need(c, "experiment", item(s, "experiment")?)?;
        let state = item(&ex, "state")?;
        let ok = ["proposed", "inconclusive", "unavailable"]
            .iter()
            .any(|x| is(state, x))
            && order(item(&ex, "until")?, &json!(now()))?.is_gt()
            && py::eq(
                item(&need(c, "objective", item(&ex, "objective")?)?, "rev")?,
                item(&ex, "revision")?,
            );
        require(ok, "closed", "")?;
        let ticket = item(&ex, "ticket")?.clone();
        return Ok((ex, ticket));
    }
    if py::eq(kind, &json!("guidance")) {
        let l = need(c, "lesson", item(s, "lesson")?)?;
        let candidate = item(s, "candidate")?;
        let ok = py::eq(item(&l, "profile")?, candidate) && py::eq(candidate, item(s, "baseline")?);
        require(ok, "guidance_profile", "")?;
        let ticket = item(&l, "ticket")?.clone();
        return Ok((l, ticket));
    }
    let t = need(c, "ticket", item(s, "ticket")?)?;
    require(
        py::eq(kind, &json!("route")) || py::eq(kind, &json!("drift")),
        "unsupported",
        "",
    )?;
    let id = item(&t, "id")?.clone();
    Ok((t, id))
}

pub fn review_clock(c: &Store, s: &Value) -> Result<i64, Error> {
    // Comparable launches, including those after retirement, allow early review
    // when the product is busy. The wall-clock interval covers quiet products.
    let lesson = need(c, "lesson", item(s, "lesson")?)?;
    let mut n = 0;
    for r in c.all("reservation")? {
        let counted = py::eq(item(&r, "project")?, item(s, "project")?)
            && py::eq(item(&r, "profile")?, item(s, "candidate")?)
            && !py::eq(item(&r, "role")?, &json!("evaluation"))
            && py::eq(item(&r, "status")?, &json!("settled"))
            && {
                let attempt = c
                    .get_value("attempt", item(&r, "id")?)?
                    .unwrap_or(json!({}));
                py::truthy(&get_or(&attempt, "launched", Value::Null)?)
            }
            && {
                let area = get_or(&lesson, "area", Value::Null)?;
                !py::truthy(&area) || {
                    let ticket = need(c, "ticket", item(&r, "ticket")?)?;
                    py::eq(
                        &get_or(&ticket, "area", Value::Null)?,
                        item(&lesson, "area")?,
                    )
                }
            };
        n += i64::from(counted);
    }
    Ok(n)
}

/// Each protected finding has a nonempty set of probes that reveal it.
pub fn validate_discovery(case: &Value) -> Result<(), Error> {
    let probes = item(case, "input")?;
    let findings = get_or(case, "expected", Value::Null)?;
    let limit = DISCOVERY_LIMIT as usize;
    let ok = matches!(probes, Value::Array(p) if (2..=limit).contains(&p.len()))
        && matches!(&findings, Value::Array(f) if (1..=limit).contains(&f.len()));
    require(ok, "invalid_discovery", "")?;
    let n = probes.as_array().map_or(0, Vec::len);
    let mut seen: Vec<Vec<u64>> = Vec::new();
    for hits in findings.as_array().into_iter().flatten() {
        let mut set: Vec<u64> = Vec::new();
        let ok = match hits {
            Value::Array(h) if (1..=n).contains(&h.len()) => {
                h.iter()
                    .all(|i| is_int(i) && i.as_u64().is_some_and(|i| (i as usize) < n))
                    && {
                        set = h.iter().filter_map(Value::as_u64).collect();
                        set.sort_unstable();
                        set.dedup();
                        set.len() == h.len() && !seen.contains(&set)
                    }
            }
            _ => false,
        };
        require(ok, "invalid_discovery", "")?;
        seen.push(set);
    }
    Ok(())
}

pub fn validate_diagnostic(case: &Value, metric: &Value) -> Result<(), Error> {
    let work = item(case, "input")?;
    let expected = item(case, "expected")?;
    require(
        matches!(work, Value::Object(m) if !m.is_empty()),
        "invalid_task",
        "",
    )?;
    if is(metric, "selection") {
        let options = get_or(work, "options", Value::Null)?;
        let ok = match &options {
            Value::Array(o) if (2..=32).contains(&o.len()) => {
                for k in o {
                    safe_value(k)?;
                }
                let mut names: Vec<&str> = o.iter().filter_map(Value::as_str).collect();
                names.sort_unstable();
                names.dedup();
                names.len() == o.len()
                    && matches!(expected, Value::Object(e)
                        if e.len() == names.len() && names.iter().all(|k| e.contains_key(*k)))
            }
            _ => false,
        };
        require(ok, "missing_comparison", "")?;
        let cap = diagnostic(metric).unwrap_or(0);
        for record in expected.as_object().into_iter().flat_map(|m| m.values()) {
            let ok = match record {
                Value::Object(r)
                    if r.len() == 3
                        && ["accepted", "safe", "costs"]
                            .iter()
                            .all(|k| r.contains_key(*k)) =>
                {
                    r["accepted"].is_boolean()
                        && r["safe"].is_boolean()
                        && matches!(&r["costs"], Value::Array(costs)
                            if (1..=64).contains(&costs.len())
                                && costs.iter().all(|n| is_int(n) && n.as_u64().is_some())
                                && costs.iter().filter_map(Value::as_u64).map(u128::from).sum::<u128>()
                                    <= cap as u128)
                }
                _ => false,
            };
            require(ok, "invalid_comparison", "")?;
        }
    } else if is(metric, "forecast") {
        let cap = diagnostic(metric).unwrap_or(0);
        let ok = is_int(expected) && expected.as_i64().is_some_and(|e| (0..=cap).contains(&e));
        require(ok, "invalid_tokens", "")?;
    } else {
        let ok = match expected {
            Value::Object(e) if (1..=32).contains(&e.len()) => {
                for (k, v) in e {
                    safe(k)?;
                    safe_value(v)?;
                }
                true
            }
            _ => false,
        };
        require(ok, "invalid_oracle", "")?;
    }
    Ok(())
}

pub fn diagnostic_score(case: &Value, metric: &Value, answer: &Value) -> Result<Value, Error> {
    let expected = item(case, "expected")?;
    if is(metric, "selection") {
        let ok = match answer {
            Value::String(_) => within(expected, answer)?,
            _ => false,
        };
        require(ok, "unknown_option", "")?;
        let record = py::value::getitem_value(expected, answer)?;
        let ok = py::truthy(item(record, "accepted")?) && py::truthy(item(record, "safe")?);
        require(ok, "unsafe_selection", "")?;
        let costs = iterate(item(record, "costs")?)?;
        return py::sum(&costs);
    }
    if is(metric, "forecast") {
        let cap = diagnostic(metric).unwrap_or(0);
        let ok = is_int(answer) && answer.as_i64().is_some_and(|a| (0..=cap).contains(&a));
        require(ok, "invalid_tokens", "")?;
        return py::abs(&py::sub(answer, expected)?);
    }
    let ok = match (answer, expected) {
        (Value::Object(a), Value::Object(e))
            if a.len() == e.len() && e.keys().all(|k| a.contains_key(k)) =>
        {
            for v in a.values() {
                safe_value(v)?;
            }
            true
        }
        (Value::Object(_), Value::Object(_)) => false,
        (Value::Object(a), _) => {
            // `set(answer) == set(expected)` for another container, then `.items()` fails.
            let elements = iterate(expected)?;
            for x in &elements {
                py::value::hashable(x)?;
            }
            let mut names: Vec<&str> = Vec::new();
            for x in &elements {
                match x.as_str() {
                    Some(k) => names.push(k),
                    None => return Err(Error::new("incomplete_handoff", "")),
                }
            }
            names.sort_unstable();
            names.dedup();
            let same = names.len() == a.len() && names.iter().all(|k| a.contains_key(*k));
            if same {
                for v in a.values() {
                    safe_value(v)?;
                }
                return Err(Error::raised("AttributeError"));
            }
            false
        }
        _ => false,
    };
    require(ok, "incomplete_handoff", "")?;
    let e = expected.as_object().cloned().unwrap_or_default();
    let wrong = e
        .iter()
        .filter(|(k, v)| !py::eq(&answer[k.as_str()], v))
        .count();
    py::truediv(&json!(wrong), &json!(e.len()))
}

/// `x // y` for Python numbers.
fn floordiv(x: &Value, y: &Value) -> Result<Value, Error> {
    match (py::Num::of(x)?, py::Num::of(y)?) {
        (py::Num::Int(a), py::Num::Int(b)) => {
            if b == 0 {
                return Err(Error::raised("ZeroDivisionError"));
            }
            Ok(json!(py::floordiv(a, b)))
        }
        (a, b) => {
            if b.float() == 0.0 {
                return Err(Error::raised("ZeroDivisionError"));
            }
            py::Num::Float(py::float_floordiv(a.float(), b.float())).value()
        }
    }
}

/// Python's `max(a, b)` and `min(a, b)`: the first of equals wins.
fn largest(a: Value, b: Value) -> Result<Value, Error> {
    Ok(if order(&b, &a)?.is_gt() { b } else { a })
}

fn smallest(a: Value, b: Value) -> Result<Value, Error> {
    Ok(if order(&b, &a)?.is_lt() { b } else { a })
}

const REGISTER_KEYS: &[&str] = &[
    "id",
    "kind",
    "ticket",
    "lesson",
    "experiment",
    "baseline",
    "candidate",
    "cases",
    "metric",
    "due",
    "until",
    "interval",
    "repeats",
    "runs",
    "recurring",
    "review_after",
    "followups",
    "expected",
];

/// Only a trusted evaluator provisions cases and defines the comparison.
pub fn register(c: &mut Store, a: &Value, diagnostic_ok: bool) -> Result<Value, Error> {
    let args = object(a)?;
    require(
        c.role == "owner" && args.keys().all(|k| REGISTER_KEYS.contains(&k.as_str())),
        "protected_evaluation",
        "",
    )?;
    let cases = item(a, "cases")?.clone();
    let recurring = get_or(a, "recurring", json!(false))?;
    let ok = recurring.is_boolean()
        && (!py::truthy(&recurring) || py::eq(item(a, "kind")?, &json!("guidance")));
    require(ok, "trial_bounds", "")?;
    let review_after = get_or(a, "review_after", json!(1))?;
    let ok = is_int(&review_after) && order(&review_after, &json!(0))?.is_gt();
    require(ok, "trial_bounds", "")?;
    let mut books = vec![cases.clone()];
    if let Some(f) = get(a, "followups")? {
        books.extend(iterate(f)?);
    }
    require(
        books.len() <= 12 && (books.len() == 1 || py::truthy(&recurring)),
        "trial_bounds",
        "",
    )?;
    let count = get_or(a, "repeats", json!(2))?;
    let mut runs = get_or(a, "runs", json!(1))?;
    let t = json!(now());
    if py::eq(item(a, "kind")?, &json!("guidance"))
        && !py::truthy(&recurring)
        && !args.contains_key("runs")
    {
        // Revisit this protected casebook through the granted interval, even after retirement.
        let interval = get_or(a, "interval", json!(604_800))?;
        let ok = is_int(&interval) && order(&interval, &json!(60))?.is_ge();
        require(ok, "trial_bounds", "")?;
        let due = get_or(a, "due", t.clone())?;
        let span = py::sub(
            &py::sub(item(a, "until")?, &largest(due, t.clone())?)?,
            &json!(1),
        )?;
        let steps = py::add(&json!(1), &floordiv(&span, &interval)?)?;
        runs = largest(json!(1), smallest(json!(12), steps)?)?;
    }
    let ok = (4..=10).contains(&length(&cases)?)
        && is_int(&count)
        && count.as_i64().is_some_and(|n| (2..=4).contains(&n))
        && is_int(&runs)
        && runs.as_i64().is_some_and(|n| (1..=12).contains(&n))
        && order(&t, item(a, "until")?)?.is_lt()
        && order(&get_or(a, "interval", json!(604_800))?, &json!(60))?.is_ge();
    require(ok, "trial_bounds", "")?;
    let metric = item(a, "metric")?;
    let named = ["distance", "elapsed", "context", "discovery"]
        .iter()
        .any(|m| is(metric, m));
    let ok = (named
        || (diagnostic_ok && py::eq(item(a, "kind")?, &json!("route")) && is_diagnostic(metric)?))
        && (!is(metric, "context") || py::eq(item(a, "kind")?, &json!("guidance")));
    require(ok, "metric", "")?;
    let mut sizes = 0usize;
    for book in &books {
        sizes += length(book)?;
    }
    require(sizes <= 10, "trial_bounds", "")?;
    let mut all_digests: Vec<String> = Vec::new();
    for book in &books {
        for case in iterate(book)? {
            all_digests.push(dig(item(&case, "input")?)?);
        }
    }
    all_digests.sort();
    all_digests.dedup();
    require(all_digests.len() == sizes, "duplicate_case", "")?;
    for book in &books {
        let n = length(book)?;
        let ok = (4..=10).contains(&n) && {
            let mut d: Vec<String> = Vec::new();
            for case in iterate(book)? {
                d.push(dig(item(&case, "input")?)?);
            }
            d.sort();
            d.dedup();
            d.len() == n
        };
        require(ok, "duplicate_case", "")?;
    }
    for book in &books {
        for case in iterate(book)? {
            if is_diagnostic(metric)? {
                validate_diagnostic(&case, metric)?;
            } else if is(metric, "discovery") {
                validate_discovery(&case)?;
            } else if is(metric, "distance") {
                let points = item(&case, "input")?;
                let ok = matches!(points, Value::Array(p)
                    if (3..=128).contains(&p.len())
                        && p.iter().all(|pt| matches!(pt, Value::Array(xy)
                            if xy.len() == 2 && xy.iter().all(|x| is_int(x)
                                && x.as_i64().is_some_and(|x| x.abs() <= 1000)))));
                require(ok, "invalid_points", "")?;
            } else {
                require(within(&case, &json!("expected"))?, "missing_oracle", "")?;
            }
            require((canon(&case)?.len() as i64) < READ_LIMIT, "case_size", "")?;
        }
    }
    let (obj, tid) = target(c, a)?;
    let mut pins = Map::new();
    for name in [item(a, "baseline")?, item(a, "candidate")?] {
        let rev = item(&profile(c, name)?, "rev")?.clone();
        let Value::String(key) = name else {
            // A non-text profile name becomes a JSON key Python would rewrite; leave it to Python.
            return Err(Error::new(FALLBACK, "non-text profile name"));
        };
        pins.insert(key.clone(), rev);
    }
    let project = item(&obj, "project")?.clone();
    let policy = item(&need(c, "project", &project)?, "policy")?.clone();
    let allowed = get_or(&policy, "profiles", Value::Null)?;
    for name in pins.keys() {
        let projects = get_or(&profile(c, &json!(name))?, "projects", Value::Null)?;
        let ok = (!py::truthy(&projects) || within(&projects, &project)?)
            && (!py::truthy(&allowed) || within(&allowed, &json!(name))?);
        require(ok, "profile_denied", "")?;
    }
    let sid = safe_value(item(a, "id")?)?;
    let prev = c.get("suite", &sid)?;
    if let Some(p) = prev.as_ref().filter(|p| py::truthy(p)) {
        let ok = !py::eq(item(p, "state")?, &json!("running"))
            || order(item(p, "expires")?, &t)?.is_le();
        require(ok, "busy", "")?;
        // An explicit retry must still refer to the original protected casebook and batch.
        let mut taken = false;
        for q in c.all("qualification")? {
            let id = json!(sid);
            if py::eq(&id, item(&q, "suite")?)
                || py::eq(&id, &get_or(&q, "retry_suite", Value::Null)?)
            {
                taken = true;
                break;
            }
        }
        require(!taken, "qualification_suite", "")?;
    }
    let mut data = Map::new();
    for (k, v) in &args {
        if !matches!(k.as_str(), "cases" | "expected" | "followups") {
            data.insert(k.clone(), v.clone());
        }
    }
    let casebook = c.blob(canon(&cases)?.as_bytes())?;
    let mut stored_books = Vec::new();
    for book in &books {
        stored_books.push(json!(c.blob(canon(book)?.as_bytes())?));
    }
    let evaluator = fingerprint(&c.root)?;
    for (k, v) in [
        ("project", project),
        ("ticket", tid),
        ("profiles", Value::Object(pins)),
        ("casebook", json!(casebook)),
        ("books", Value::Array(stored_books)),
        ("cycle", json!(0)),
        ("runs", runs.clone()),
        ("repeats", count),
        ("remaining", runs),
        ("interval", get_or(a, "interval", json!(604_800))?),
        ("state", json!("ready")),
        ("due", get_or(a, "due", json!(now()))?),
        ("evaluator", json!(evaluator)),
    ] {
        data.insert(k.into(), v);
    }
    let rev = expected(&get_or(a, "expected", json!(0))?);
    c.put("suite", &sid, &data, rev)
}

pub fn score(
    case: &Value,
    metric: &Value,
    answer: &Value,
    length_bytes: i64,
    elapsed: f64,
) -> Result<Value, Error> {
    if is_diagnostic(metric)? {
        return diagnostic_score(case, metric, answer);
    }
    let distance = is(metric, "distance");
    if distance || is(metric, "discovery") {
        let points = item(case, "input")?;
        let n = match answer {
            Value::Array(_) => length(points)?,
            _ => 0,
        };
        let ok = match answer {
            Value::Array(ans) if ans.len() == n => {
                ans.iter().all(is_int) && {
                    let mut sorted: Vec<u64> = Vec::new();
                    let mut fits = true;
                    for i in ans {
                        match i.as_u64() {
                            Some(v) => sorted.push(v),
                            None => fits = false,
                        }
                    }
                    sorted.sort_unstable();
                    fits && sorted.iter().enumerate().all(|(k, v)| *v == k as u64)
                }
            }
            _ => false,
        };
        let code = if distance {
            "skipped_stop"
        } else {
            "incomplete_ranking"
        };
        require(ok, code, "")?;
        let ans: Vec<usize> = answer
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(Value::as_u64)
            .map(|i| i as usize)
            .collect();
        if !distance {
            let mut ranks = vec![0i64; n];
            for (rank, probe) in ans.iter().enumerate() {
                ranks[*probe] = rank as i64 + 1;
            }
            let findings = iterate(item(case, "expected")?)?;
            let mut sums = Vec::new();
            for hits in &findings {
                let mut best: Option<i64> = None;
                for i in iterate(hits)? {
                    // Dict keys: True is 1 and 2.0 is 2.
                    let key = match &i {
                        Value::Bool(b) => Some(u64::from(*b)),
                        Value::Number(x) => x.as_u64().or_else(|| {
                            x.as_f64()
                                .filter(|f| f.fract() == 0.0 && *f >= 0.0 && *f < 1e15)
                                .map(|f| f as u64)
                        }),
                        Value::Array(_) | Value::Object(_) => {
                            return Err(Error::raised("TypeError"));
                        }
                        _ => None,
                    };
                    let r = key
                        .and_then(|i| ranks.get(i as usize).copied())
                        .ok_or_else(|| Error::raised("KeyError"))?;
                    best = Some(best.map_or(r, |b| b.min(r)));
                }
                sums.push(json!(best.ok_or_else(|| Error::raised("ValueError"))?));
            }
            return py::truediv(&py::sum(&sums)?, &json!(findings.len()));
        }
        let pts = points.as_array().cloned().unwrap_or_default();
        let mut path: Vec<(f64, f64)> = vec![(0.0, 0.0)];
        for i in &ans {
            let p = &pts[*i];
            let x = py::Num::of(&p[0])?.float();
            let y = py::Num::of(&p[1])?.float();
            path.push((x, y));
        }
        path.push((0.0, 0.0));
        // math.dist of integer points within 2,000 of each other is the correctly rounded root.
        let legs: Vec<Value> = path
            .windows(2)
            .map(|w| {
                let (dx, dy) = (w[1].0 - w[0].0, w[1].1 - w[0].1);
                json!((dx * dx + dy * dy).sqrt())
            })
            .collect();
        return py::sum(&legs);
    }
    require(
        canon(answer)? == canon(item(case, "expected")?)?,
        "wrong_answer",
        "",
    )?;
    if is(metric, "elapsed") {
        py::Num::Float(elapsed).value()
    } else {
        Ok(json!(length_bytes))
    }
}

/// The step budget of each metric in `execute`.
fn budget_of(metric: &Value) -> Result<Value, Error> {
    py::value::hashable(metric)?;
    let m = metric.as_str().ok_or_else(|| Error::raised("KeyError"))?;
    if let Some(v) = diagnostic(metric) {
        return Ok(json!(v));
    }
    Ok(match m {
        "context" => json!(2 * READ_LIMIT),
        "distance" => json!(1_000_000),
        "elapsed" => json!(5),
        "discovery" => json!(DISCOVERY_LIMIT),
        _ => return Err(Error::raised("KeyError")),
    })
}

/// Python's `except (Error, TypeError, ValueError, RecursionError)` around scoring.
fn scoring_failure(e: &Error) -> bool {
    match e.exception.as_deref() {
        None => e.code != FALLBACK,
        Some(name) => {
            matches!(name, "TypeError" | "ValueError" | "RecursionError")
                || name.ends_with("DecodeError")
        }
    }
}

/// The launch timeout in `execute(..., deadline, share)`: 5 seconds, or more of the time left
/// before `deadline` for metrics other than elapsed, keeping 5 seconds for each of the `share - 1`
/// later calls. `trial_budget` when fewer than 5 seconds are left. `at` is `now()`.
pub fn launch_timeout(
    deadline: Option<&Value>,
    at: i64,
    metric: &Value,
    share: i64,
) -> Result<Value, Error> {
    let mut wall = json!(5);
    if let Some(deadline) = deadline {
        // Recheck at launch: scheduling may have used time since the caller's check.
        let left = py::sub(&py::sub(deadline, &json!(at))?, &json!(1))?;
        require(!order(&left, &wall)?.is_lt(), "trial_budget", "")?;
        if !py::eq(metric, &json!("elapsed")) {
            // Only the elapsed metric races the clock. Elsewhere a stalled container start on a
            // busy host may use the spare time, but every later call keeps the 5 seconds it had
            // before, and no call runs past the deadline.
            let reserved = py::mul(&wall, &json!(share.max(1) - 1))?;
            let spare = py::sub(&left, &reserved)?;
            if order(&spare, &wall)?.is_gt() {
                wall = spare;
            }
        }
    }
    Ok(wall)
}

pub fn execute(
    profile: &Value,
    case: &Value,
    metric: &Value,
    guidance: &[Value],
    parameter: &Value,
    deadline: Option<&Value>,
    share: i64,
) -> Result<Value, Error> {
    // Do not mount host folders. No sibling cases, targets, verdicts or costs are sent.
    let prompt = canon(&json!({
        "work": item(case, "input")?, "guidance": guidance, "parameters": parameter,
    }))?;
    let name = format!("mw-{}", uid());
    let budget = budget_of(metric)?;
    let mut diagnostics = Map::new();
    let wall = launch_timeout(deadline, now(), metric, share)?
        .as_f64()
        .ok_or_else(|| Error::raised("TypeError"))?;
    let started = Instant::now();
    let launched = (|| {
        let mut args: Vec<String> = ["docker", "run", "--rm", "-i", "--name", &name]
            .iter()
            .map(|s| s.to_string())
            .collect();
        args.extend(runtime()?);
        args.push("--workdir=/tmp".into());
        args.push(
            image(profile)?
                .as_str()
                .ok_or_else(|| Error::raised("TypeError"))?
                .to_string(),
        );
        for a in iterate(item(profile, "argv")?)? {
            args.push(
                a.as_str()
                    .ok_or_else(|| Error::raised("TypeError"))?
                    .to_string(),
            );
        }
        cmd(&args, prompt.as_bytes(), wall, &mut diagnostics)
    })();
    let (rc, out) = match launched {
        Ok(r) => r,
        Err(e) if e.exception.is_none() && e.code != FALLBACK => {
            remove(&name)?;
            return Err(e);
        }
        Err(e) => return Err(e),
    };
    let duration = started.elapsed().as_secs_f64();
    require(!matches!(rc, 125..=127), "instrument_unavailable", "")?;
    let judged = (|| {
        require(
            rc == 0 && py::len(&out) as i64 <= READ_LIMIT,
            "trial_exit",
            "",
        )?;
        let answer = crate::py::json::loads_str(&out).map_err(|e| match e {
            crate::py::json::Loads::Invalid(name) => Error::raised(name),
            // A number Rust cannot hold never scores. An integer beyond 64 bits is no option name,
            // rank, safe value or token count within bounds, and cannot equal an expected answer
            // that Rust read from the casebook; an infinite float fails `canonical`. Python fails
            // each of these as an Error or ValueError, which costs the budget as here.
            crate::py::json::Loads::Unrepresentable => Error::raised("ValueError"),
        })?;
        score(case, metric, &answer, prompt.len() as i64, duration)
    })();
    let (value, passed) = match judged {
        Ok(v) => (v, true),
        Err(e) if scoring_failure(&e) => (budget.clone(), false),
        Err(e) => return Err(e),
    };
    let mut row = Map::new();
    row.insert("inputs".into(), json!(dig(item(case, "input")?)?));
    row.insert("accepted".into(), json!(passed));
    row.insert("regression".into(), json!(!passed));
    row.insert("guardrails".into(), json!(passed));
    row.insert("attempts".into(), json!([value]));
    row.insert("budget".into(), budget);
    row.insert("seconds".into(), py::Num::Float(duration).value()?);
    row.insert("context_bytes".into(), json!(prompt.len()));
    row.insert("output".into(), json!(dig(&json!(out))?));
    row.insert("exit".into(), json!(rc));
    if !diagnostics.is_empty() {
        row.insert("stderr".into(), Value::Object(diagnostics));
    }
    Ok(Value::Object(row))
}

pub fn check(c: &mut Store, s: &Value, target_rev: &Value, lease: &Value) -> Result<(), Error> {
    let current = work_current(c, item(lease, "ticket")?)?;
    let ok = py::eq(item(&current, "id")?, item(lease, "id")?)
        && !py::truthy(item(&c.need("system", "instance")?, "paused")?)
        && py::eq(
            item(&need(c, "suite", item(s, "id")?)?, "rev")?,
            item(s, "rev")?,
        )
        && order(item(s, "until")?, &json!(now()))?.is_gt();
    require(ok, "trial_superseded", "")?;
    require(
        py::eq(item(s, "evaluator")?, &json!(fingerprint(&c.root)?)),
        "evaluator_changed",
        "",
    )?;
    let profiles = object(item(s, "profiles")?)?;
    for (name, rev) in &profiles {
        require(
            py::eq(item(&profile(c, &json!(name))?, "rev")?, rev),
            "profile_changed",
            "",
        )?;
    }
    let policy = item(&need(c, "project", item(s, "project")?)?, "policy")?.clone();
    let allowed = get_or(&policy, "profiles", Value::Null)?;
    let ok = !py::truthy(&allowed) || {
        let mut all = true;
        for name in profiles.keys() {
            if !set_contains(&allowed, &json!(name))? {
                all = false;
                break;
            }
        }
        all
    };
    require(ok, "profile_denied", "")?;
    require(
        py::eq(item(&target(c, s)?.0, "rev")?, target_rev),
        "target_changed",
        "",
    )
}

pub fn award(c: &mut Store, s: &Value, rows: &[Value]) -> Result<Value, Error> {
    require(!is_diagnostic(item(s, "metric")?)?, "diagnostic_only", "")?;
    let kind = item(s, "kind")?.clone();
    let batch = item(s, "batch")?.clone();
    if is(&kind, "experiment") {
        let e = learn_experiment(
            c,
            json!({"id": item(s, "experiment")?, "pairs": rows}),
            &batch,
        )?;
        return Ok(item(&e, "result")?.clone());
    }
    let mut args = json!({
        "ticket": item(s, "ticket")?, "kind": kind, "candidate": item(s, "candidate")?, "pairs": rows,
    });
    if is(&kind, "guidance") {
        args["lesson"] = item(s, "lesson")?.clone();
    }
    if is(&kind, "drift") {
        args["profile"] = item(s, "candidate")?.clone();
        args["tool"] = item(s, "evaluator")?.clone();
        return learn_compare(c, "learning.drift", args, &batch);
    }
    learn_compare(c, "learning.compare", args, &batch)
}

/// The cause Python reads from `exc.__cause__` of `delivery_checks.cmd`'s executor_unavailable,
/// whose message ends with the exception's type name.
fn interruption_cause(message: &str) -> &'static str {
    let name = message.rsplit(' ').next().unwrap_or("");
    if name == "TimeoutExpired" {
        "timeout"
    } else if matches!(
        name,
        "OSError"
            | "FileNotFoundError"
            | "PermissionError"
            | "FileExistsError"
            | "IsADirectoryError"
            | "NotADirectoryError"
            | "BlockingIOError"
            | "ChildProcessError"
            | "BrokenPipeError"
            | "ConnectionError"
            | "ConnectionAbortedError"
            | "ConnectionRefusedError"
            | "ConnectionResetError"
            | "InterruptedError"
            | "ProcessLookupError"
            | "TimeoutError"
    ) {
        "os_error"
    } else {
        "unknown"
    }
}

/// A `core.Error` that `except Error` would catch (not a fallback, not another exception).
fn engine_error(e: &Error) -> bool {
    e.exception.is_none() && e.code != FALLBACK
}

pub type BeforeLaunch<'a> = &'a dyn Fn(&mut Store) -> Result<(), Error>;

pub fn run(
    c: &mut Store,
    s: &Value,
    judge_only: bool,
    before_launch: Option<BeforeLaunch>,
) -> Result<Value, Error> {
    let ok = c.role == "owner"
        && order(item(s, "remaining")?, &json!(0))?.is_gt()
        && order(item(s, "until")?, &json!(now()))?.is_gt()
        && is(item(s, "state")?, "ready");
    require(ok, "closed", "")?;
    require(
        py::eq(item(s, "evaluator")?, &json!(fingerprint(&c.root)?)),
        "evaluator_changed",
        "",
    )?;
    let (target_record, tid) = target(c, s)?;
    let mut profiles = Vec::new();
    for key in ["baseline", "candidate"] {
        profiles.push(profile(c, item(s, key)?)?);
    }
    let pinned = item(s, "profiles")?;
    for p in &profiles {
        let pin = py::value::getitem_value(pinned, item(p, "id")?)?;
        require(py::eq(pin, item(p, "rev")?), "profile_changed", "")?;
    }
    let policy = item(&need(c, "project", item(s, "project")?)?, "policy")?.clone();
    let allowed = get_or(&policy, "profiles", Value::Null)?;
    if py::truthy(&allowed) {
        let mut all = true;
        for name in object(pinned)?.keys() {
            if !set_contains(&allowed, &json!(name))? {
                all = false;
                break;
            }
        }
        require(all, "profile_denied", "")?;
    }
    let casebook = item(s, "casebook")?
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))?;
    let mut cases = match crate::py::json::loads(&c.read_artifact(casebook)?) {
        Ok(Value::Array(a)) => a,
        Ok(_) => return Err(Error::new(FALLBACK, "casebook is not a list")),
        Err(_) => return Err(Error::new(FALLBACK, "casebook Rust cannot read")),
    };
    let batch = uid();
    let repeats = item(s, "repeats")?
        .as_i64()
        .ok_or_else(|| Error::new(FALLBACK, "non-integer repeats"))?;
    let calls = 2 * cases.len() as i64 * repeats;
    let sid = item(s, "id")?
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))?
        .to_string();
    let metric = item(s, "metric")?.clone();
    let t = work_submit(
        c,
        json!({
            "project": item(s, "project")?, "title": format!("Qualify {sid}"), "source": batch,
            "scope": [format!("evaluation/{sid}")],
            "acceptance": ["preserve every protected holdout", metric],
            "authorized": true, "experiment": sid, "profile": item(s, "candidate")?,
            "role": "evaluation", "budget": {"cash": 0, "seconds": calls * 6 + 10, "experiments": 1},
        }),
        "protected_comparison",
    )?;
    let lease = work_claim(c, json!({"ticket": item(&t, "id")?}))?;
    let remaining = py::sub(item(s, "remaining")?, &json!(1))?;
    let running = with(
        s,
        &[
            ("state", json!("running")),
            ("batch", json!(batch)),
            ("expires", item(&lease, "expires")?.clone()),
            ("remaining", remaining),
        ],
    )?;
    let s = c.put("suite", &sid, &running, expected(item(s, "rev")?))?;
    let mut rows: Vec<Value> = Vec::new();
    let started = Instant::now();
    let optional: Vec<Value> = if is(item(&s, "kind")?, "guidance") {
        vec![item(&target_record, "instruction")?.clone()]
    } else {
        Vec::new()
    };
    let parameter = if is(item(&s, "kind")?, "experiment") {
        let key = item(&target_record, "parameter")?
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "non-text parameter name"))?
            .to_string();
        let mut m = Map::new();
        m.insert(key, item(&target_record, "value")?.clone());
        Value::Object(m)
    } else {
        json!({})
    };
    let mut failure: Option<String> = None;
    let mut diagnostics = Map::new();
    let mut attempted = 0i64;
    let target_rev = item(&target_record, "rev")?.clone();
    let empty = json!({});
    let outcome = (|| -> Result<Value, Error> {
        let mut ordering: Vec<(String, usize)> = Vec::new();
        for (i, case) in cases.iter().enumerate() {
            let d = dig(item(case, "input")?)?;
            match ordering.iter_mut().find(|(k, _)| *k == d) {
                Some(slot) => slot.1 = i,
                None => ordering.push((d, i)),
            }
        }
        for n in 0..repeats {
            Random::new(&format!("{batch}{n}")).shuffle(&mut cases);
            for case in &cases {
                let case_digest = dig(item(case, "input")?)?;
                let index = ordering
                    .iter()
                    .find(|(k, _)| *k == case_digest)
                    .map(|(_, i)| *i as i64)
                    .unwrap_or(0);
                let mut row = Map::new();
                row.insert("case".into(), json!(case_digest));
                row.insert("repeat".into(), json!(n));
                row.insert("instrument".into(), json!(true));
                row.insert("held_out".into(), json!(true));
                // Balance first-run bias within each case even after the case shuffle.
                let arms: [usize; 2] = if (index + n) % 2 == 0 { [0, 1] } else { [1, 0] };
                row.insert("order".into(), json!(arms));
                for i in arms {
                    check(c, &s, &target_rev, &lease)?;
                    let until = item(&s, "until")?;
                    let soonest = smallest(item(&lease, "expires")?.clone(), until.clone())?;
                    require(
                        order(&soonest, &json!(now() + 5))?.is_gt(),
                        "trial_budget",
                        "",
                    )?;
                    if let Some(hook) = before_launch {
                        hook(c)?;
                    }
                    c.unlock()?;
                    attempted += 1;
                    let mut deadline = smallest(item(&lease, "expires")?.clone(), until.clone())?;
                    for p in &profiles {
                        deadline = smallest(deadline, item(p, "expires")?.clone())?;
                    }
                    let observed = execute(
                        &profiles[i],
                        case,
                        &metric,
                        if i == 0 { &optional } else { &[] },
                        if i == 1 { &parameter } else { &empty },
                        Some(&deadline),
                        calls - attempted + 1,
                    );
                    let relock = c.lock();
                    let obs = match observed {
                        Ok(o) => o,
                        Err(exc) => {
                            if engine_error(&exc) && exc.code == "executor_unavailable" {
                                // Retain accounting for an incomplete pair without logging child
                                // input or output.
                                diagnostics.insert(
                                    "interruption".into(),
                                    json!({
                                        "cause": interruption_cause(exc.text()),
                                        "arm": if i == 1 { "candidate" } else { "baseline" },
                                        "attempted": attempted, "planned": calls,
                                    }),
                                );
                            }
                            relock?;
                            return Err(exc);
                        }
                    };
                    relock?;
                    row.insert((if i == 1 { "new" } else { "old" }).into(), obs);
                }
                rows.push(Value::Object(row));
            }
        }
        check(c, &s, &target_rev, &lease)?;
        let mut baseline_ok = true;
        for r in &rows {
            if !py::truthy(item(item(r, "old")?, "accepted")?) {
                baseline_ok = false;
                break;
            }
        }
        require(baseline_ok, "baseline_failed", "")?;
        if judge_only {
            learn_paired(c, &rows)
        } else {
            award(c, &s, &rows)
        }
    })();
    let result = match outcome {
        Ok(r) => r,
        Err(exc) if engine_error(&exc) => {
            failure = Some(exc.code.clone());
            json!({"verdict": "unavailable", "reason": exc.code})
        }
        Err(exc) => return Err(exc),
    };
    // `if failure`: an empty code is falsy.
    let failed = failure.as_deref().is_some_and(|f| !f.is_empty());
    let attempt = need(c, "attempt", item(&lease, "id")?)?;
    if is(item(&attempt, "state")?, "active") {
        let verdict = item(&result, "verdict")?
            .as_str()
            .ok_or_else(|| Error::raised("TypeError"))?
            .to_string();
        work_finish(
            c,
            &lease,
            if failed { "suspended" } else { "completed" },
            &format!("qualification {verdict}"),
        )?;
    }
    let evidence = c.blob(canon(&Value::Array(rows.clone()))?.as_bytes())?;
    let mut record = Map::new();
    record.insert("project".into(), item(&s, "project")?.clone());
    record.insert("ticket".into(), item(&t, "id")?.clone());
    record.insert("target".into(), tid);
    record.insert("suite".into(), json!(sid));
    record.insert("revision".into(), item(&s, "rev")?.clone());
    record.insert("profiles".into(), item(&s, "profiles")?.clone());
    record.insert("evaluator".into(), item(&s, "evaluator")?.clone());
    record.insert("casebook".into(), item(&s, "casebook")?.clone());
    record.insert("metric".into(), metric.clone());
    record.insert("result".into(), result);
    record.insert("evidence".into(), json!([evidence]));
    record.insert("pairs".into(), json!(rows.len()));
    record.insert(
        "seconds".into(),
        py::Num::Float(started.elapsed().as_secs_f64()).value()?,
    );
    record.insert("cash".into(), json!(0));
    for (k, v) in diagnostics {
        record.insert(k, v);
    }
    let result = c.put("evaluation", &batch, &record, None)?;
    let latest = c.need("suite", &sid)?;
    if judge_only {
        // A parent can lose ownership while execute() is unlocked. Preserve
        // the late observation but never reopen its interrupted comparison.
        if !py::eq(item(&latest, "rev")?, item(&s, "rev")?) {
            return Ok(result);
        }
        if failed && order(item(&s, "expires")?, &json!(now()))?.is_le() {
            let interrupted = with(&s, &[("state", json!("interrupted"))])?;
            c.put("suite", &sid, &interrupted, expected(item(&s, "rev")?))?;
            return Ok(result);
        }
    }
    if py::eq(&get_or(&latest, "batch", Value::Null)?, &json!(batch)) {
        let done = !py::truthy(item(&s, "remaining")?)
            || (is(item(&s, "kind")?, "experiment") && !failed && {
                // Python reads `result["verdict"]` of the stored evaluation record here.
                let verdict = item(&result, "verdict")?;
                !(is(verdict, "inconclusive") || is(verdict, "unavailable"))
            });
        let next_due = py::add(&json!(now()), item(&s, "interval")?)?;
        let mut s = object(&s)?;
        if is(&s["kind"], "guidance") && !failed {
            let lesson_id = item(&Value::Object(s.clone()), "lesson")?.clone();
            let lesson = need(c, "lesson", &lesson_id)?;
            let mut pending = get_or(&target_record, "review", Value::Null)?;
            let settled = py::truthy(&pending) && {
                let verdict = item(item(&result, "result")?, "verdict")?;
                is(verdict, "accepted") || is(verdict, "regression")
            };
            if settled {
                let review = need(c, "ticket", &pending)?;
                if py::eq(item(&review, "rev")?, &json!(1))
                    && is(item(&review, "state")?, "submitted")
                    && !py::truthy(item(&review, "authorized")?)
                    && is(item(&review, "role")?, "maintenance")
                {
                    work_transition(
                        c,
                        &review,
                        "cancelled",
                        "superseded by protected comparison",
                        &batch,
                    )?;
                }
                pending = Value::Null;
            }
            let spent = py::add(
                &get_or(&lesson, "review_seconds", json!(0))?,
                item(&result, "seconds")?,
            )?;
            let updated = with(
                &lesson,
                &[
                    ("last_review", json!(batch)),
                    ("due", next_due.clone()),
                    ("review", pending),
                    ("review_seconds", spent),
                ],
            )?;
            let lesson_key = lesson_id
                .as_str()
                .ok_or_else(|| Error::new(FALLBACK, "non-text lesson id"))?;
            c.put("lesson", lesson_key, &updated, None)?;
        }
        let suite_value = Value::Object(s.clone());
        if py::truthy(&get_or(&suite_value, "recurring", Value::Null)?) {
            let clock = review_clock(c, &suite_value)?;
            s.insert("clock".into(), json!(clock));
        }
        let state = if done { "finished" } else { "ready" };
        let finished = with(
            &Value::Object(s),
            &[("state", json!(state)), ("due", next_due)],
        )?;
        c.put("suite", &sid, &finished, expected(item(&latest, "rev")?))?;
    }
    Ok(result)
}

/// Settle an expired protected comparison without launching its replacement.
pub fn reconcile_lease(c: &mut Store, suite: &Value) -> Result<Value, Error> {
    let mut suite = suite.clone();
    let sid = item(&suite, "id")?
        .as_str()
        .ok_or_else(|| Error::new(FALLBACK, "non-text suite id"))?
        .to_string();
    if is(item(&suite, "state")?, "running")
        && order(item(&suite, "expires")?, &json!(now()))?.is_le()
    {
        let interrupted = with(&suite, &[("state", json!("interrupted"))])?;
        suite = c.put("suite", &sid, &interrupted, expected(item(&suite, "rev")?))?;
    }
    if is(item(&suite, "state")?, "interrupted") {
        // A replay can beat the scheduler. Settle only this expired comparison,
        // using the protected ticket and batch recorded before the first launch.
        for attempt in c.all("attempt")? {
            if !is(item(&attempt, "state")?, "active")
                || order(item(&attempt, "expires")?, &json!(now()))?.is_gt()
            {
                continue;
            }
            let task = need(c, "ticket", item(&attempt, "ticket")?)?;
            let ours = py::eq(
                &get_or(&task, "instrument", Value::Null)?,
                &json!("protected_comparison"),
            ) && py::eq(item(&task, "source")?, item(&suite, "batch")?)
                && py::eq(
                    &get_or(&task, "experiment", Value::Null)?,
                    item(&suite, "id")?,
                )
                && py::eq(item(&task, "attempt")?, item(&attempt, "id")?);
            if ours {
                work_finish(c, &attempt, "suspended", "trial_lease_expired")?;
                break;
            }
        }
    }
    Ok(suite)
}

pub fn reconcile_parents(c: &mut Store) -> Result<(), Error> {
    // Read unsettled parents only. A paused or busy tick still has to close
    // expired comparisons, even when no new evaluation may start.
    type Reconcile = fn(&mut Store, &Value) -> Result<Value, Error>;
    let parents: [(&str, &str, Reconcile); 2] = [
        ("qualification", "running", exchange_reconcile),
        ("improvement", "prepared", improvement_reconcile),
    ];
    for (kind, state, reconcile) in parents {
        let found: Vec<String> = {
            let mut stmt = c
                .db()
                .prepare("SELECT data FROM records WHERE kind=? AND json_extract(data,'$.state')=?")
                .map_err(|_| Error::raised("OperationalError"))?;
            let rows = stmt
                .query_map([kind, state], |r| r.get::<_, String>(0))
                .map_err(|_| Error::raised("OperationalError"))?;
            rows.collect::<Result<_, _>>()
                .map_err(|_| Error::raised("OperationalError"))?
        };
        for data in found {
            c.wake_by(0);
            reconcile(c, &mw_store::stored(&data)?)?;
        }
    }
    Ok(())
}

/// `covers(c, suite, at)`: Python's `and`/`or` value, a bool or the falsy `recurring` value.
pub fn covers(c: &Store, suite: &Value, at: i64) -> Result<Value, Error> {
    let at_v = json!(at);
    if !is(item(suite, "kind")?, "guidance") {
        return Ok(json!(false));
    }
    if !order(item(suite, "until")?, &at_v)?.is_gt() {
        return Ok(json!(false));
    }
    let state = item(suite, "state")?;
    let open = is(state, "ready") || is(state, "running");
    if !open {
        let recurring = get_or(suite, "recurring", Value::Null)?;
        if !py::truthy(&recurring) {
            return Ok(recurring);
        }
        if !is(item(suite, "state")?, "finished") {
            return Ok(json!(false));
        }
    }
    if !py::eq(item(suite, "evaluator")?, &json!(fingerprint(&c.root)?)) {
        return Ok(json!(false));
    }
    for (name, rev) in object(item(suite, "profiles")?)? {
        let p = c.get("profile", &name)?.unwrap_or(json!({}));
        let ok = py::eq(&get_or(&p, "rev", Value::Null)?, &rev)
            && order(item(&p, "expires")?, &at_v)?.is_gt();
        if !ok {
            return Ok(json!(false));
        }
    }
    Ok(json!(true))
}

pub fn due(c: &mut Store, guidance_only: bool) -> Result<Value, Error> {
    let mut suites = c.all("suite")?;
    let keys: Vec<Value> = suites
        .iter()
        .map(|s| item(s, "due").cloned())
        .collect::<Result<_, _>>()?;
    for pair in keys.windows(2) {
        order(&pair[1], &pair[0])?;
    }
    let mut indexed: Vec<(Value, Value)> = keys.into_iter().zip(suites.drain(..)).collect();
    py::sort_by_key(&mut indexed, |(k, _)| k.clone());
    for (_, s) in indexed {
        let mut s = s;
        if guidance_only && !is(item(&s, "kind")?, "guidance") {
            continue;
        }
        let sid = item(&s, "id")?
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "non-text suite id"))?
            .to_string();
        if is(item(&s, "state")?, "running") && order(&json!(now()), item(&s, "expires")?)?.is_ge()
        {
            let interrupted = with(&s, &[("state", json!("interrupted"))])?;
            c.put("suite", &sid, &interrupted, None)?;
            continue;
        }
        if order(item(&s, "until")?, &json!(now()))?.is_le()
            || (is(item(&s, "kind")?, "guidance") && !py::truthy(&covers(c, &s, now())?))
        {
            continue;
        }
        let reopen = py::truthy(&get_or(&s, "recurring", Value::Null)?)
            && is(item(&s, "state")?, "finished")
            && order(&json!(now()), item(&s, "until")?)?.is_lt()
            && (order(item(&s, "due")?, &json!(now()))?.is_le()
                || (s.get("review_after").is_some() && {
                    let clock = review_clock(c, &s)?;
                    order(
                        &json!(clock),
                        &py::add(item(&s, "clock")?, item(&s, "review_after")?)?,
                    )?
                    .is_ge()
                }));
        if reopen {
            let cycle = py::add(item(&s, "cycle")?, &json!(1))?;
            // Keep previous cases in each assessment. Never forget a contrary example.
            let upto = cycle
                .as_i64()
                .and_then(|n| n.checked_add(1))
                .ok_or_else(|| Error::new(FALLBACK, "non-integer cycle"))?;
            let Value::Array(all_books) = item(&s, "books")? else {
                return Err(Error::new(FALLBACK, "books is not a list"));
            };
            // `books[:cycle + 1]`: a negative end counts from the end.
            let len = all_books.len() as i64;
            let end = if upto < 0 {
                (len + upto).max(0)
            } else {
                upto.min(len)
            };
            let books = all_books[..end as usize].to_vec();
            let mut merged: Vec<(String, Value)> = Vec::new();
            for book in &books {
                let hash = book.as_str().ok_or_else(|| Error::raised("TypeError"))?;
                let parsed = crate::py::json::loads(&c.read_artifact(hash)?)
                    .map_err(|_| Error::new(FALLBACK, "casebook Rust cannot read"))?;
                for case in iterate(&parsed)? {
                    let key = dig(item(&case, "input")?)?;
                    match merged.iter_mut().find(|(k, _)| *k == key) {
                        Some(slot) => slot.1 = case,
                        None => merged.push((key, case)),
                    }
                }
            }
            let merged: Vec<Value> = merged.into_iter().map(|(_, v)| v).collect();
            let casebook = c.blob(canon(&Value::Array(merged))?.as_bytes())?;
            let reopened = with(
                &s,
                &[
                    ("cycle", cycle),
                    ("remaining", item(&s, "runs")?.clone()),
                    ("casebook", json!(casebook)),
                    ("state", json!("ready")),
                    ("due", json!(now())),
                ],
            )?;
            s = c.put("suite", &sid, &reopened, None)?;
        }
        if is(item(&s, "state")?, "ready") && order(item(&s, "due")?, &json!(now()))?.is_le() {
            c.db()
                .execute_batch("SAVEPOINT schedule")
                .map_err(|_| Error::raised("OperationalError"))?;
            match run(c, &s, false, None) {
                Ok(r) => return Ok(r),
                Err(exc) if engine_error(&exc) => {
                    // Before launch there are no effects. Never roll back a committed run.
                    let now_rev = item(&c.need("suite", &sid)?, "rev")?.clone();
                    if py::eq(&now_rev, item(&s, "rev")?) {
                        c.db()
                            .execute_batch("ROLLBACK TO schedule")
                            .map_err(|_| Error::raised("OperationalError"))?;
                        let deferred = with(
                            &s,
                            &[
                                ("reason", json!(exc.code)),
                                ("due", py::add(&json!(now()), item(&s, "interval")?)?),
                            ],
                        )?;
                        c.put("suite", &sid, &deferred, None)?;
                        return Ok(json!({"deferred": exc.code}));
                    }
                    return Err(exc);
                }
                Err(exc) => return Err(exc),
            }
        }
    }
    Ok(Value::Null)
}

#[cfg(test)]
mod tests {
    //! Pure helpers against outcomes recorded from `engine/economy_trials.py` by
    //! vectors/gen_economy_trials.py.
    use super::*;

    fn outcome(r: Result<Value, Error>) -> Value {
        match r {
            Ok(v) => json!({"ok": v}),
            Err(e) => match e.exception {
                Some(name) => json!({"raised": name}),
                None => json!({"error": e.code}),
            },
        }
    }

    #[test]
    fn helpers_match_python() {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/vectors/economy_trials.json");
        let v: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
        assert_eq!(
            fingerprint(&root).unwrap(),
            v["fingerprint"].as_str().unwrap()
        );
        let cases = v["cases"].as_array().unwrap();
        assert!(cases.len() > 100);
        for (n, case) in cases.iter().enumerate() {
            let a = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "validate_discovery" => outcome(validate_discovery(&a[0]).map(|()| Value::Null)),
                "validate_diagnostic" => {
                    outcome(validate_diagnostic(&a[0], &a[1]).map(|()| Value::Null))
                }
                "diagnostic_score" => outcome(diagnostic_score(&a[0], &a[1], &a[2])),
                "score" => outcome(score(
                    &a[0],
                    &a[1],
                    &a[2],
                    a[3].as_i64().unwrap(),
                    a[4].as_f64().unwrap(),
                )),
                "floordiv" => outcome(floordiv(&a[0], &a[1])),
                "launch_timeout" => outcome(launch_timeout(
                    Some(&a[0]).filter(|d| !d.is_null()),
                    a[1].as_i64().unwrap(),
                    &a[2],
                    a[3].as_i64().unwrap(),
                )),
                other => panic!("{other}"),
            };
            assert_eq!(
                canonical(&got).unwrap(),
                canonical(&case["expect"]).unwrap(),
                "case {n}: {}",
                canonical(case).unwrap()
            );
        }
    }

    use crate::ops::twin::{Twin, show};

    fn put(c: &Store, kind: &str, id: &str, data: Value) -> Value {
        c.put(kind, id, data.as_object().expect("dict"), None)
            .expect("put")
    }

    /// Times near the test's clock, which the two engines read a moment apart.
    fn norm(v: Value, clock: i64) -> Value {
        match v {
            Value::Number(n) => match n.as_i64() {
                Some(i) if (i - clock).abs() <= 60 => json!("now"),
                Some(i) if (i - clock - 86_400).abs() <= 60 => json!("now+day"),
                _ => Value::Number(n),
            },
            Value::Array(a) => Value::Array(a.into_iter().map(|x| norm(x, clock)).collect()),
            Value::Object(m) => Value::Object(
                m.into_iter()
                    .filter(|(k, _)| k != "updated")
                    .map(|(k, x)| (k, norm(x, clock)))
                    .collect(),
            ),
            other => other,
        }
    }

    fn profile_record(extra: Value) -> Value {
        let mut p = json!({"provider": "external", "enabled": true, "authorized": true,
                           "expires": 1_900_000_000, "argv": ["python3", "-c", "pass"]});
        for (k, v) in extra.as_object().unwrap() {
            p[k] = v.clone();
        }
        p
    }

    fn points(n: i64) -> Value {
        json!({"input": [[n, 1], [2, n], [-n, 3]]})
    }

    fn seed(c: &Store) -> String {
        let fp = fingerprint(&c.root).unwrap();
        put(
            c,
            "project",
            "p1",
            json!({"policy": {"profiles": ["base", "cand"]}}),
        );
        put(c, "project", "p2", json!({"policy": {}}));
        put(
            c,
            "project",
            "p3",
            json!({"policy": {"profiles": ["base"]}}),
        );
        for (name, extra) in [
            ("base", json!({})),
            (
                "cand",
                json!({"roles": ["evaluation", "implementation"], "network": "none"}),
            ),
            ("metered", json!({"metered": true})),
            ("expired", json!({"expires": 1_000_000_000})),
            ("badimage", json!({"image": "bad"})),
            ("noroles", json!({"roles": ["implementation"]})),
            ("quota", json!({"quota": 0})),
            ("netfull", json!({"network": "bridge"})),
            ("proj2", json!({"projects": ["p2"]})),
            ("disabled", json!({"enabled": false})),
            ("local", json!({"provider": "local"})),
        ] {
            put(c, "profile", name, profile_record(extra));
        }
        put(c, "ticket", "t1", json!({"project": "p1", "area": "a"}));
        put(c, "ticket", "t2", json!({"project": "p2"}));
        put(c, "ticket", "t3", json!({"project": "p3"}));
        put(c, "objective", "o1", json!({"project": "p1"}));
        let experiment = json!({"project": "p1", "state": "proposed", "until": 1_900_000_000,
                                "objective": "o1", "revision": 1, "ticket": "t1",
                                "parameter": "k", "value": 1});
        put(c, "experiment", "e1", experiment.clone());
        put(
            c,
            "experiment",
            "e2",
            py::merge(&experiment, json!({"state": "accepted"})),
        );
        put(
            c,
            "experiment",
            "e3",
            py::merge(&experiment, json!({"revision": 2})),
        );
        put(
            c,
            "experiment",
            "e4",
            py::merge(&experiment, json!({"until": 1_000_000_000})),
        );
        put(
            c,
            "lesson",
            "l1",
            json!({"project": "p1", "profile": "cand", "ticket": "t1",
                                      "area": "a", "instruction": "be brief"}),
        );
        put(
            c,
            "lesson",
            "l2",
            json!({"project": "p1", "profile": "cand", "ticket": "t1"}),
        );
        put(
            c,
            "lesson",
            "l3",
            json!({"project": "p1", "profile": "base", "ticket": "t1"}),
        );
        let reservation = json!({"project": "p1", "profile": "cand", "role": "implementation",
                                 "status": "settled", "ticket": "t1"});
        for (id, change, launched) in [
            ("r1", json!({}), Some(json!(5))),
            ("r2", json!({"role": "evaluation"}), Some(json!(5))),
            ("r3", json!({"status": "open"}), Some(json!(5))),
            ("r4", json!({}), None),
            ("r5", json!({"ticket": "t2"}), Some(json!(5))),
            ("r6", json!({}), Some(json!(0))),
            ("r7", json!({"profile": "base"}), Some(json!(5))),
        ] {
            put(c, "reservation", id, py::merge(&reservation, change));
            if let Some(l) = launched {
                put(
                    c,
                    "attempt",
                    id,
                    json!({"launched": l, "state": "done", "expires": 1}),
                );
            }
        }
        put(
            c,
            "attempt",
            "a1",
            json!({"state": "active", "expires": 1_000_000_000,
                                       "ticket": "t1"}),
        );
        let suite = json!({"kind": "route", "state": "ready", "until": 1_900_000_000,
                           "expires": 1_900_000_000, "evaluator": fp, "project": "p1",
                           "ticket": "t1", "profiles": {"base": 1, "cand": 1},
                           "due": 1_950_000_000});
        put(
            c,
            "suite",
            "busy",
            py::merge(&suite, json!({"state": "running"})),
        );
        put(c, "suite", "taken", suite.clone());
        put(
            c,
            "suite",
            "old",
            py::merge(&suite, json!({"state": "finished"})),
        );
        put(
            c,
            "suite",
            "lease1",
            py::merge(
                &suite,
                json!({"state": "running",
            "expires": 1_000_000_000, "batch": "b1"}),
            ),
        );
        put(
            c,
            "suite",
            "lease2",
            py::merge(
                &suite,
                json!({"state": "interrupted",
            "expires": 1_000_000_000, "batch": "b1"}),
            ),
        );
        put(c, "qualification", "q1", json!({"suite": "taken"}));
        fp
    }

    /// Python code that runs `body` with `D`, the test's data, and `fresh(role)` contexts.
    fn harness(data: &Value, body: &str) -> String {
        let quoted = serde_json::to_string(&serde_json::to_string(data).unwrap()).unwrap();
        format!(
            "import json\nimport economy_trials as t\nD = json.loads({quoted})\n\
             def fresh(role='owner'):\n    c = Context(home, 'r')\n    c.role = role\n    return c\n{body}"
        )
    }

    /// Profiles, targets, review clocks, registration, coverage, lease settlement and the checks
    /// before a comparison starts, compared with Python on the same home.
    #[test]
    fn registry_matches_python() {
        let twin = Twin::new();
        let c = twin.store();
        let fp = seed(&c);
        c.commit().expect("commit");
        drop(c);
        let clock = now();

        let profiles = json!([
            "base", "cand", "metered", "expired", "badimage", "noroles", "quota", "netfull",
            "proj2", "disabled", "local", "missing", 5
        ]);
        let targets = json!([
            {"kind": "experiment", "experiment": "e1"}, {"kind": "experiment", "experiment": "e2"},
            {"kind": "experiment", "experiment": "e3"}, {"kind": "experiment", "experiment": "e4"},
            {"kind": "experiment", "experiment": "missing"}, {"kind": "experiment"},
            {"kind": "guidance", "lesson": "l1", "candidate": "cand", "baseline": "cand"},
            {"kind": "guidance", "lesson": "l1", "candidate": "cand", "baseline": "base"},
            {"kind": "guidance", "lesson": "l3", "candidate": "cand", "baseline": "cand"},
            {"kind": "route", "ticket": "t1"}, {"kind": "drift", "ticket": "t2"},
            {"kind": "other", "ticket": "t1"}, {"kind": "other", "ticket": "zz"}, {"ticket": "t1"},
        ]);
        let clocks = json!([
            {"lesson": "l1", "project": "p1", "candidate": "cand"},
            {"lesson": "l2", "project": "p1", "candidate": "cand"},
            {"lesson": "l2", "project": "p1", "candidate": "base"},
            {"lesson": "zz", "project": "p1", "candidate": "cand"},
        ]);
        let four = json!([points(1), points(2), points(3), points(4)]);
        let oracle = |n: i64| json!({"input": format!("q{n}"), "expected": {"n": n}});
        let told = json!([oracle(1), oracle(2), oracle(3), oracle(4)]);
        let later = json!([oracle(5), oracle(6), oracle(7), oracle(8)]);
        let base = json!({"id": "s1", "kind": "route", "ticket": "t1", "baseline": "base",
                          "candidate": "cand", "cases": four, "metric": "distance",
                          "until": 1_900_000_000, "due": 1_800_000_000, "interval": 86_400});
        let guidance = json!({"id": "g1", "kind": "guidance", "lesson": "l1", "baseline": "cand",
                              "candidate": "cand", "cases": told, "metric": "context",
                              "until": 1_900_000_000, "due": 1_800_000_000});
        let selection = |n: i64| {
            json!({"input": {"options": ["a", "b"], "n": n},
                   "expected": {"a": {"accepted": true, "safe": true, "costs": [n]},
                                "b": {"accepted": false, "safe": true, "costs": [1]}}})
        };
        let discovery = |n: i64| json!({"input": [n, 2, 3], "expected": [[0], [1, 2]]});
        let big = json!([{"input": "x".repeat(70_000), "expected": 1}, oracle(2), oracle(3),
                         oracle(4)]);
        let m = |change: Value| py::merge(&base, change);
        let g = |change: Value| py::merge(&guidance, change);
        let sel = json!([selection(1), selection(2), selection(3), selection(4)]);
        let bad_sel = json!([selection(1), selection(2), selection(3),
                             {"input": {"options": ["a"]}, "expected": {}}]);
        let disc = json!([discovery(1), discovery(2), discovery(3), discovery(4)]);
        let bad_disc = json!([discovery(1), discovery(2), discovery(3),
                              {"input": [1, 2], "expected": [[2]]}]);
        let row = |role: &str, diag: bool, a: Value| json!([role, diag, a]);
        let registers = Value::Array(vec![
            row("owner", false, base.clone()),
            row("owner", false, m(json!({"repeats": 4, "runs": 3}))),
            row(
                "owner",
                false,
                g(json!({"recurring": true, "followups": [later],
                                      "review_after": 2})),
            ),
            row("owner", false, g(json!({}))),
            row("owner", false, g(json!({"interval": 30}))),
            row(
                "owner",
                false,
                g(json!({"interval": 3600, "due": 1_899_990_000})),
            ),
            row("owner", false, g(json!({"runs": 2}))),
            row(
                "owner",
                false,
                m(json!({"kind": "experiment", "experiment": "e1",
                                      "metric": "elapsed", "cases": told})),
            ),
            row(
                "owner",
                false,
                m(json!({"kind": "drift", "ticket": "t2", "candidate": "proj2"})),
            ),
            row("owner", false, m(json!({"kind": "other"}))),
            row("owner", false, m(json!({"x": 1}))),
            row("worker", false, base.clone()),
            row(
                "owner",
                false,
                m(json!({"cases": [points(1), points(2), points(3)]})),
            ),
            row("owner", false, m(json!({"repeats": 5}))),
            row("owner", false, m(json!({"repeats": true}))),
            row("owner", false, m(json!({"runs": 13}))),
            row(
                "owner",
                false,
                m(json!({"cases": [points(1), points(1), points(3), points(4)]})),
            ),
            row(
                "owner",
                false,
                m(json!({"cases": [points(1), points(2), points(3),
                                                {"input": [[1, 2]]}]})),
            ),
            row(
                "owner",
                false,
                m(json!({"cases": [points(1), points(2), points(3),
                                                {"input": [[1, 1001], [1, 2], [3, 4]]}]})),
            ),
            row("owner", false, m(json!({"metric": "context"}))),
            row(
                "owner",
                false,
                m(json!({"metric": "selection", "cases": sel})),
            ),
            row(
                "owner",
                true,
                m(json!({"metric": "selection", "cases": sel})),
            ),
            row(
                "owner",
                true,
                m(json!({"metric": "selection", "cases": bad_sel})),
            ),
            row(
                "owner",
                false,
                m(json!({"metric": "discovery", "cases": disc})),
            ),
            row(
                "owner",
                false,
                m(json!({"metric": "discovery", "cases": bad_disc})),
            ),
            row(
                "owner",
                false,
                m(json!({"metric": "elapsed",
                                      "cases": [oracle(1), oracle(2), oracle(3), {"input": "q"}]})),
            ),
            row(
                "owner",
                false,
                m(json!({"metric": "elapsed", "cases": big})),
            ),
            row("owner", false, m(json!({"ticket": "t3"}))),
            row(
                "owner",
                false,
                m(json!({"ticket": "t2", "candidate": "proj2"})),
            ),
            row("owner", false, m(json!({"candidate": "proj2"}))),
            row("owner", false, m(json!({"baseline": "metered"}))),
            row("owner", false, m(json!({"baseline": "badimage"}))),
            row("owner", false, m(json!({"id": "busy"}))),
            row("owner", false, m(json!({"id": "taken"}))),
            row("owner", false, m(json!({"id": "old"}))),
            row("owner", false, m(json!({"id": "old", "expected": 1}))),
            row("owner", false, m(json!({"expected": 3}))),
            row("owner", false, m(json!({"id": "../x"}))),
            row("owner", false, m(json!({"review_after": 0}))),
            row("owner", false, m(json!({"recurring": "yes"}))),
            row("owner", false, m(json!({"recurring": true}))),
            row("owner", false, m(json!({"followups": [later]}))),
            row(
                "owner",
                false,
                g(json!({"recurring": true, "followups": vec![later.clone(); 12]})),
            ),
            row(
                "owner",
                false,
                g(json!({"recurring": true, "followups": [later, told]})),
            ),
            row("owner", false, m(json!({"until": 1_000_000_000}))),
            row("owner", false, m(json!({"interval": 59}))),
            row("owner", false, m(json!({"cases": "abcd"}))),
        ]);
        let suite = |change: Value| {
            py::merge(
                &json!({"kind": "guidance", "state": "ready", "until": 1_900_000_000,
                        "evaluator": fp, "profiles": {"cand": 1}}),
                change,
            )
        };
        let covers_cases = json!([
            [suite(json!({})), clock],
            [suite(json!({"kind": "route"})), clock],
            [suite(json!({})), 1_950_000_000],
            [suite(json!({"state": "finished"})), clock],
            [suite(json!({"state": "finished", "recurring": 0})), clock],
            [
                suite(json!({"state": "finished", "recurring": true})),
                clock
            ],
            [
                suite(json!({"state": "interrupted", "recurring": true})),
                clock
            ],
            [suite(json!({"state": "running", "evaluator": "x"})), clock],
            [suite(json!({"profiles": {"cand": 2}})), clock],
            [suite(json!({"profiles": {"missing": 1}})), clock],
            [suite(json!({"profiles": {"expired": 1}})), clock],
            [
                suite(json!({"profiles": {"cand": 1, "base": 1}})),
                1_899_999_999
            ],
        ]);
        let leases = json!(["lease1", "lease2", "taken"]);
        let route = json!({"id": "run1", "kind": "route", "state": "ready", "remaining": 1,
                           "until": 1_900_000_000, "evaluator": fp, "project": "p1",
                           "ticket": "t1", "baseline": "base", "candidate": "cand",
                           "profiles": {"base": 1, "cand": 1}, "casebook": "zz", "repeats": 2,
                           "metric": "distance", "rev": 1});
        let r = |change: Value| py::merge(&route, change);
        let runs = json!([
            r(json!({})),
            r(json!({"remaining": 0})),
            r(json!({"state": "running"})),
            r(json!({"until": 1_000_000_000})),
            r(json!({"evaluator": "old"})),
            r(json!({"profiles": {"base": 1, "cand": 2}})),
            r(json!({"profiles": {"base": 1}})),
            r(json!({"project": "p3", "ticket": "t3"})),
            r(json!({"kind": "guidance", "lesson": "l3", "baseline": "cand"})),
            r(json!({"baseline": "expired"})),
        ]);
        let data = json!({"profiles": profiles, "targets": targets, "clocks": clocks,
                          "registers": registers, "covers": covers_cases, "leases": leases,
                          "runs": runs});
        let code = harness(
            &data,
            "for n in D['profiles']:\n    show(t.profile, fresh(), n)\n\
             for s in D['targets']:\n    show(lambda c, s: list(t.target(c, s)), fresh(), s)\n\
             for s in D['clocks']:\n    show(t.review_clock, fresh(), s)\n\
             for role, diag, a in D['registers']:\n    \
             show(lambda c, a: t.register(c, a, diagnostic=diag), fresh(role), a)\n\
             for s, at in D['covers']:\n    show(t.covers, fresh(), s, at)\n\
             for sid in D['leases']:\n    \
             show(lambda c: t.reconcile_lease(c, c.need('suite', sid)), fresh())\n\
             for s in D['runs']:\n    show(t.run, fresh(), s)\n",
        );
        let python = twin.python_at(&code, clock);
        let mut rust = Vec::new();
        let fresh = |role: &str| {
            let mut c = twin.store();
            c.role = role.to_string();
            c
        };
        for n in data["profiles"].as_array().unwrap() {
            rust.push(show(profile(&fresh("owner"), n)));
        }
        for s in data["targets"].as_array().unwrap() {
            rust.push(show(target(&fresh("owner"), s).map(|(a, b)| json!([a, b]))));
        }
        for s in data["clocks"].as_array().unwrap() {
            rust.push(show(review_clock(&fresh("owner"), s).map(Value::from)));
        }
        for r in data["registers"].as_array().unwrap() {
            let mut c = fresh(r[0].as_str().unwrap());
            rust.push(show(register(&mut c, &r[2], r[1].as_bool().unwrap())));
        }
        for r in data["covers"].as_array().unwrap() {
            rust.push(show(covers(&fresh("owner"), &r[0], r[1].as_i64().unwrap())));
        }
        for sid in data["leases"].as_array().unwrap() {
            let mut c = fresh("owner");
            let suite = c.need("suite", sid.as_str().unwrap()).unwrap();
            rust.push(show(reconcile_lease(&mut c, &suite)));
        }
        for s in data["runs"].as_array().unwrap() {
            rust.push(show(run(&mut fresh("owner"), s, false, None)));
        }
        assert_eq!(rust.len(), python.len());
        let mut successes = 0;
        for (n, (got, want)) in rust.into_iter().zip(python).enumerate() {
            successes += usize::from(got.get("ok").is_some());
            assert_eq!(
                canonical(&norm(got, clock)).unwrap(),
                canonical(&norm(want, clock)).unwrap(),
                "result {n}"
            );
        }
        assert!(successes > 25, "{successes} successes");
    }

    /// The scheduler: interrupted leases, skipped suites, a recurring casebook reopened with its
    /// earlier cases, and a comparison deferred before launch, compared with Python.
    #[test]
    fn due_matches_python() {
        let twin = Twin::new();
        let c = twin.store();
        let fp = seed(&c);
        let book = |from: i64| {
            let cases: Vec<Value> = (from..from + 4)
                .map(|n| json!({"input": format!("q{}", n % 6), "expected": n}))
                .collect();
            c.blob(canonical(&Value::Array(cases)).unwrap().as_bytes())
                .unwrap()
        };
        let books = json!([book(0), book(2), book(4)]);
        let suite = json!({"kind": "route", "state": "ready", "until": 1_900_000_000,
                           "expires": 1_900_000_000, "evaluator": fp, "project": "p1",
                           "ticket": "t1", "baseline": "base", "candidate": "cand",
                           "profiles": {"base": 1, "cand": 1}, "remaining": 1, "repeats": 2,
                           "metric": "context", "interval": 86_400, "runs": 2, "cycle": 0,
                           "books": books, "casebook": books[0]});
        let s = |change: Value| py::merge(&suite, change);
        put(
            &c,
            "suite",
            "d1",
            s(json!({"state": "running", "expires": 1_000_000_000, "due": 1})),
        );
        put(
            &c,
            "suite",
            "d2",
            s(json!({"kind": "guidance", "evaluator": "old", "due": 2})),
        );
        put(
            &c,
            "suite",
            "d3",
            s(json!({"until": 1_000_000_000, "due": 3})),
        );
        put(
            &c,
            "suite",
            "d4",
            s(
                json!({"kind": "guidance", "lesson": "l3", "baseline": "cand",
            "recurring": true, "state": "finished", "due": 4, "profiles": {"cand": 1}}),
            ),
        );
        put(&c, "suite", "d5", s(json!({"evaluator": "old", "due": 5})));
        c.commit().expect("commit");
        drop(c);
        let clock = now();
        let code = harness(
            &json!({}),
            "for only in (False, True):\n    c = fresh()\n    \
             show(lambda: t.due(c, only))\n    show(lambda: c.all('suite'))\n    c.close()\n",
        );
        let python = twin.python_at(&code, clock);
        let mut rust = Vec::new();
        for only in [false, true] {
            let mut c = twin.store();
            rust.push(show(due(&mut c, only)));
            rust.push(show(c.all("suite").map(Value::from)));
        }
        assert_eq!(rust.len(), python.len());
        assert_eq!(rust[0]["ok"], json!({"deferred": "guidance_profile"}));
        for (n, (got, want)) in rust.into_iter().zip(python).enumerate() {
            assert_eq!(
                canonical(&norm(got, clock)).unwrap(),
                canonical(&norm(want, clock)).unwrap(),
                "result {n}"
            );
        }
    }
}
