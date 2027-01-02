//! Port of `engine/economy_routes.py`: matched observational diagnostics and probation for
//! protected routing wins.
//!
//! A row represents one opportunity, assigned to the first route. Later recovery attempts are costs
//! of that decision even when performed by another provider. Observational history can reject a
//! policy. It cannot confer routing authority. Helper-only (no operations). `economy_trials` is not
//! ported yet: `fingerprint` is `pending`.

use crate::py;
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store, now, require};
use serde_json::{Map, Value, json};
use std::cmp::Ordering;

/// `d[key]`: KeyError when missing, TypeError when `d` cannot be subscripted by a string.
fn item<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    match d {
        Value::Object(m) => m.get(key).ok_or_else(|| Error::raised("KeyError")),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `d.get(key, default)`; AttributeError when `d` is not a dict.
fn get<'a>(d: &'a Value, key: &str, default: &'a Value) -> Result<&'a Value, Error> {
    match d {
        Value::Object(m) => Ok(m.get(key).unwrap_or(default)),
        _ => Err(Error::raised("AttributeError")),
    }
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// `a OP b` for Python values Python can order; TypeError otherwise.
fn order(a: &Value, b: &Value) -> Result<Ordering, Error> {
    py::cmp(a, b).ok_or_else(|| Error::raised("TypeError"))
}

/// `c.get(kind, id, ...)` for an ID Python would bind to SQLite: text, or None matching nothing.
fn lookup(c: &Store, kind: &str, id: &Value) -> Result<Option<Value>, Error> {
    match id {
        Value::String(s) => c.get(kind, s),
        Value::Null => Ok(None),
        _ => Err(Error::new(FALLBACK, "non-text record key")),
    }
}

/// `c.need(kind, id)` for an ID taken from data.
fn need(c: &Store, kind: &str, id: &Value) -> Result<Value, Error> {
    match id {
        Value::String(s) => c.need(kind, s),
        Value::Null => Err(Error::new("missing", format!("{kind} None not found"))),
        _ => Err(Error::new(FALLBACK, "non-text record key")),
    }
}

/// An insertion-ordered dict keyed by Python values (strings in practice).
#[derive(Debug, Default)]
struct Groups<T> {
    keys: Vec<Value>,
    values: Vec<T>,
}

impl<T> Groups<T> {
    fn index(&self, key: &Value) -> Option<usize> {
        self.keys.iter().position(|k| py::eq(k, key))
    }

    fn entry(&mut self, key: &Value, make: impl FnOnce() -> T) -> &mut T {
        let i = match self.index(key) {
            Some(i) => i,
            None => {
                self.keys.push(key.clone());
                self.values.push(make());
                self.values.len() - 1
            }
        };
        &mut self.values[i]
    }
}

/// `episodes(reservations, tickets, corrections, incidents)`, materialized.
pub fn episodes(
    reservations: &[Value],
    tickets: &Map<String, Value>,
    corrections: &[Value],
    incidents: &[Value],
) -> Result<Vec<Value>, Error> {
    let mut grouped: Groups<Vec<&Value>> = Groups::default();
    for r in reservations {
        grouped.entry(item(r, "ticket")?, Vec::new).push(r);
    }
    let mut out = Vec::new();
    for (tid, group) in grouped.keys.iter().zip(grouped.values.iter_mut()) {
        // Settlement can reorder storage rows. Prefer the monotonic ticket revision.
        for x in group.iter() {
            item(x, "ticket_revision")?;
            item(x, "at")?;
        }
        py::sort_by_key(group, |x| json!([x["ticket_revision"], x["at"]]));
        let first = group[0];
        let t = match tid {
            Value::String(s) => tickets.get(s).ok_or_else(|| Error::raised("KeyError"))?,
            _ => return Err(Error::raised("KeyError")),
        };
        let adverse =
            py::contains(&json!(corrections), tid) || py::contains(&json!(incidents), tid);
        // A review request and a completed release have different endpoints.
        // Keep every debit, but never match either review outcome to release work.
        let review = py::truthy(get(t, "review_target", &Value::Null)?);
        let complete = !review && item(t, "state")? == "completed" && !adverse;
        let pending = review
            || (!adverse
                && !py::contains(
                    &json!(["completed", "cancelled", "rejected", "suspended"]),
                    item(t, "state")?,
                ));
        let mut known = true;
        for r in group.iter() {
            if !(get(r, "coverage", &Value::Null)? == "reported"
                && !py::truthy(get(r, "unpriced", &Value::Null)?))
            {
                known = false;
                break;
            }
        }
        let mut repairs: Groups<Value> = Groups::default();
        for attempt in &group[1..] {
            if !py::eq(item(attempt, "profile")?, item(first, "profile")?) {
                let slot = repairs.entry(item(attempt, "profile")?, || json!(0.0));
                *slot = py::add(slot, get(attempt, "equivalent", &json!(0))?)?;
            }
        }
        let settings = get(first, "settings", &Value::Null)?;
        let mut confirmed = py::truthy(settings);
        if confirmed {
            let empty = json!({});
            let all = get(first, "settings", &empty)?;
            let Value::Object(all) = all else {
                return Err(Error::raised("AttributeError"));
            };
            for s in all.values() {
                if !py::contains(&json!(["default", "confirmed"]), item(s, "status")?) {
                    confirmed = false;
                    break;
                }
            }
        }
        // `len(group) == 1 and first.get("unused_claim", False) and not adverse`.
        let unused = if group.len() != 1 {
            json!(false)
        } else {
            let claim = get(first, "unused_claim", &Value::Bool(false))?;
            if py::truthy(claim) {
                json!(!adverse)
            } else {
                claim.clone()
            }
        };
        let field = |key: &str| -> Result<Vec<Value>, Error> {
            group
                .iter()
                .map(|x| Ok(item(item(x, "debit")?, key)?.clone()))
                .collect()
        };
        let equivalents = group
            .iter()
            .map(|x| Ok(get(x, "equivalent", &json!(0))?.clone()))
            .collect::<Result<Vec<_>, Error>>()?;
        let mut tokens = Vec::new();
        for x in group.iter() {
            let empty = json!({});
            match get(x, "usage", &empty)? {
                Value::Object(m) => tokens.push(py::sum(m.values())?),
                _ => return Err(Error::raised("AttributeError")),
            }
        }
        let mut repaired = Map::new();
        for (k, v) in repairs.keys.iter().zip(&repairs.values) {
            repaired.insert(py::str(k), v.clone());
        }
        let mut row = Map::new();
        row.insert("ticket".into(), tid.clone());
        row.insert("profile".into(), item(first, "profile")?.clone());
        row.insert("revision".into(), item(first, "profile_revision")?.clone());
        row.insert("comparable".into(), item(first, "comparable")?.clone());
        row.insert(
            "stratum".into(),
            if review {
                Value::Null
            } else {
                get(first, "stratum", &Value::Null)?.clone()
            },
        );
        row.insert("attempts".into(), json!(group.len()));
        row.insert("started".into(), item(first, "at")?.clone());
        row.insert("peers".into(), get(first, "peers", &Value::Null)?.clone());
        row.insert(
            "slot".into(),
            get(first, "slot_elapsed", &Value::Null)?.clone(),
        );
        row.insert("confirmed".into(), json!(confirmed));
        row.insert(
            "sequence".into(),
            json!(
                group
                    .iter()
                    .map(|x| item(x, "profile").cloned())
                    .collect::<Result<Vec<_>, _>>()?
            ),
        );
        row.insert(
            "revisions".into(),
            json!(
                group
                    .iter()
                    .map(|x| Ok(json!([item(x, "profile")?, item(x, "profile_revision")?])))
                    .collect::<Result<Vec<_>, Error>>()?
            ),
        );
        row.insert("unused".into(), unused);
        row.insert(
            "first_cost".into(),
            get(first, "equivalent", &json!(0))?.clone(),
        );
        row.insert("cost".into(), py::sum(&equivalents)?);
        row.insert("seconds".into(), py::sum(&field("seconds")?)?);
        row.insert("cash".into(), py::sum(&field("cash")?)?);
        row.insert("quota".into(), py::sum(&field("quota")?)?);
        row.insert("tokens".into(), py::sum(&tokens)?);
        row.insert("accepted".into(), json!(complete));
        row.insert("pending".into(), json!(pending));
        row.insert("known".into(), json!(known));
        row.insert("corrected".into(), json!(adverse));
        row.insert(
            "choice".into(),
            get(first, "choice_evaluation", &Value::Null)?.clone(),
        );
        row.insert("inherited".into(), json!(!repaired.is_empty()));
        row.insert("repairs".into(), Value::Object(repaired));
        out.push(Value::Object(row));
    }
    Ok(out)
}

/// `history(c, project, ledger=None)`.
pub fn history(c: &Store, project: &Value, ledger: Option<&[Value]>) -> Result<Vec<Value>, Error> {
    let mut tickets = Map::new();
    for t in c.all("ticket")? {
        if py::eq(item(&t, "project")?, project) {
            let id = item(&t, "id")?;
            tickets.insert(py::str(id), t.clone());
        }
    }
    let all;
    let source = match ledger {
        Some(l) => l,
        None => {
            all = c.all("reservation")?;
            &all
        }
    };
    let mut reservations = Vec::new();
    for r in source {
        if py::eq(item(r, "project")?, project) {
            reservations.push(r.clone());
        }
    }
    let corrections = c
        .all("correction")?
        .iter()
        .map(|r| item(r, "id").cloned())
        .collect::<Result<Vec<_>, _>>()?;
    let incidents = c
        .all("incident")?
        .iter()
        .map(|r| Ok(get(r, "ticket", &Value::Null)?.clone()))
        .collect::<Result<Vec<_>, Error>>()?;
    episodes(&reservations, &tickets, &corrections, &incidents)
}

/// Estimate costs under the same mix of observed pre-assignment strata.
///
/// Restrict to common support. Equalize the populations with overlap weights. Do not impute
/// incomplete usage or a final outcome for open work.
pub fn compare(rows: &[Value], left: &Value, right: &Value, windows: bool) -> Result<Value, Error> {
    require(!py::eq(left, right), "same_method", "")?;
    let mut result = matched(rows, &[left.clone(), right.clone()], windows)?;
    let mut decision = if py::truthy(&result["overlap"]) {
        "uncertain"
    } else {
        "no_overlap"
    };
    let interval = |arm: &Value| -> Result<Value, Error> {
        let arms = item(&result, "arms")?;
        let arm = item(arms, &py::str(arm))?;
        Ok(get(arm, "cost_interval", &Value::Null)?.clone())
    };
    let (baseline, candidate) = (interval(left)?, interval(right)?);
    if py::truthy(&baseline) && py::truthy(&candidate) {
        if order(&candidate[0], &baseline[1])? == Ordering::Greater {
            decision = "cost_regression";
        } else if order(&candidate[1], &baseline[0])? == Ordering::Less {
            decision = "paired_trial_required";
        }
    }
    result["status"] = json!(decision);
    Ok(result)
}

/// Describe the time support behind each matched stratum without changing its weight.
fn reservation_windows(
    overlap: &[(Value, Vec<Vec<&Value>>)],
    weights: &[i64],
) -> Result<Value, Error> {
    let mut counts = json!({});
    for k in ["overlapping", "single_time", "disjoint", "unknown"] {
        counts[k] = json!({"strata": 0, "matched_per_arm": 0});
    }
    for ((_, groups), weight) in overlap.iter().zip(weights) {
        let periods: Vec<Vec<Value>> = groups
            .iter()
            .map(|group| {
                group
                    .iter()
                    .map(|row| Ok(get(row, "started", &Value::Null)?.clone()))
                    .collect::<Result<Vec<_>, Error>>()
            })
            .collect::<Result<_, _>>()?;
        let unknown = periods
            .iter()
            .flatten()
            .any(|at| !(at.as_i64().is_some_and(|i| i >= 0) || at.is_u64()));
        let kind = if unknown {
            "unknown"
        } else {
            let mins = periods
                .iter()
                .map(|p| py::extreme(p, false))
                .collect::<Result<Vec<_>, _>>()?;
            let maxs = periods
                .iter()
                .map(|p| py::extreme(p, true))
                .collect::<Result<Vec<_>, _>>()?;
            let start = py::extreme(mins, true)?;
            let end = py::extreme(maxs, false)?;
            match order(start, end)? {
                Ordering::Less => "overlapping",
                Ordering::Equal => "single_time",
                Ordering::Greater => "disjoint",
            }
        };
        let strata = counts[kind]["strata"].as_i64().unwrap_or_default();
        counts[kind]["strata"] = json!(strata + 1);
        let arm = counts[kind]["matched_per_arm"].as_i64().unwrap_or_default();
        counts[kind]["matched_per_arm"] = json!(arm + weight);
    }
    Ok(counts)
}

/// `_matched(rows, arms, windows=...)`.
pub fn matched(rows: &[Value], arms: &[Value], windows: bool) -> Result<Value, Error> {
    // stratum -> one list of rows per arm, in first-seen order.
    let mut strata: Groups<Vec<Vec<&Value>>> = Groups::default();
    let mut totals = Map::new();
    let mut samples: Groups<Vec<&Value>> = Groups::default();
    for row in rows {
        samples.entry(item(row, "profile")?, Vec::new).push(row);
    }
    let sums = |sample: &[&Value], key: &str| -> Result<Value, Error> {
        let values = sample
            .iter()
            .map(|r| item(r, key).cloned())
            .collect::<Result<Vec<_>, _>>()?;
        py::sum(&values)
    };
    for (a, name) in arms.iter().enumerate() {
        let sample: Vec<&Value> = samples.entry(name, Vec::new).clone();
        for r in &sample {
            let stratum = item(r, "stratum")?;
            if py::truthy(stratum) {
                strata.entry(stratum, || vec![Vec::new(); arms.len()])[a].push(r);
            }
        }
        let accepted = sums(&sample, "accepted")?;
        let known = sums(&sample, "known")?;
        let n = json!(sample.len());
        let retries = sample
            .iter()
            .map(|r| py::sub(item(r, "attempts")?, &json!(1)))
            .collect::<Result<Vec<_>, _>>()?;
        totals.insert(
            py::str(name),
            json!({
                "tickets": n, "accepted": accepted, "unknown": py::sub(&n, &known)?,
                "corrected": sums(&sample, "corrected")?, "pending": sums(&sample, "pending")?,
                "retries": py::sum(&retries)?, "inherited": sums(&sample, "inherited")?,
                "measured_first": sums(&sample, "first_cost")?,
                "measured_total": sums(&sample, "cost")?,
            }),
        );
    }
    let overlap: Vec<(Value, Vec<Vec<&Value>>)> = strata
        .keys
        .iter()
        .zip(&strata.values)
        .filter(|(_, s)| s.iter().all(|g| !g.is_empty()))
        .map(|(k, s)| (k.clone(), s.clone()))
        .collect();
    let weights: Vec<i64> = overlap
        .iter()
        .map(|(_, s)| s.iter().map(Vec::len).min().unwrap_or(0) as i64)
        .collect();
    let support: i64 = weights.iter().sum();
    let mut evidence: Vec<Value> = Vec::new();
    for (a, name) in arms.iter().enumerate() {
        let key = py::str(name);
        let matched: Vec<&Value> = overlap
            .iter()
            .flat_map(|(_, s)| s[a].iter().copied())
            .collect();
        let result = totals
            .get_mut(&key)
            .ok_or_else(|| Error::raised("KeyError"))?;
        let tickets = result["tickets"].as_i64().unwrap_or_default();
        result["unmatched"] = json!(tickets - matched.len() as i64);
        result["matched"] = json!(matched.len());
        if support == 0 {
            continue;
        }
        let average = |field: &str| -> Result<Value, Error> {
            let mut terms = Vec::new();
            for ((_, s), w) in overlap.iter().zip(&weights) {
                let values = s[a]
                    .iter()
                    .map(|row| item(row, field).cloned())
                    .collect::<Result<Vec<_>, _>>()?;
                terms.push(py::mul(&json!(w), &py::mean(&values)?)?);
            }
            py::truediv(&py::sum(&terms)?, &json!(support))
        };
        let pending = average("pending")?;
        let rate = average("accepted")?;
        for r in &matched {
            evidence.push(item(r, "ticket")?.clone());
        }
        let updates = json!({
            "observed_acceptance": rate, "unresolved_fraction": pending,
            "unknown_fraction": py::sub(&json!(1), &average("known")?)?,
            "seconds": average("seconds")?, "cash_committed": average("cash")?,
            "quota": average("quota")?, "measured_first_per_task": average("first_cost")?,
            "measured_per_task": average("cost")?, "cost_per_acceptance": null,
            "cost_interval": null,
        });
        let mut known_all = true;
        for r in &matched {
            if !py::truthy(item(r, "known")?) {
                known_all = false;
                break;
            }
        }
        let mut ratio_interval = None;
        if py::truthy(&rate) && !py::truthy(&pending) && known_all {
            let ratio = py::truediv(&average("cost")?, &rate)?;
            let mut interval = None;
            // Delta-method standard error of the ratio, clustered by ticket.
            if overlap.iter().all(|(_, s)| s[a].len() > 1) {
                let mut variance = json!(0);
                for ((_, s), w) in overlap.iter().zip(&weights) {
                    let residual = s[a]
                        .iter()
                        .map(|r| py::sub(item(r, "cost")?, &py::mul(&ratio, item(r, "accepted")?)?))
                        .collect::<Result<Vec<_>, _>>()?;
                    let n = residual.len() as i64;
                    let center = py::mean(&residual)?;
                    let squares = residual
                        .iter()
                        .map(|x| square(&py::sub(x, &center)?))
                        .collect::<Result<Vec<_>, _>>()?;
                    let share = square(&py::truediv(&json!(w), &json!(support))?)?;
                    let term =
                        py::truediv(&py::mul(&share, &py::sum(&squares)?)?, &json!(n * (n - 1)))?;
                    variance = py::add(&variance, &term)?;
                }
                let root = py::Num::of(&variance)?.float().sqrt();
                let margin = py::truediv(&py::Num::Float(2.0 * root).value()?, &rate)?;
                let low = py::sub(&ratio, &margin)?;
                let low = if order(&low, &json!(0))? == Ordering::Greater {
                    low
                } else {
                    json!(0)
                };
                interval = Some(json!([low, py::add(&ratio, &margin)?]));
            }
            ratio_interval = Some((ratio, interval));
        }
        if let (Value::Object(r), Value::Object(u)) = (&mut *result, updates) {
            for (k, v) in u {
                r.insert(k, v);
            }
        }
        if let Some((ratio, interval)) = ratio_interval {
            result["cost_per_acceptance"] = ratio;
            if let Some(i) = interval {
                result["cost_interval"] = i;
            }
        }
    }
    py::sort_by_key(&mut evidence, Value::clone);
    let mut report = json!({
        "arms": totals, "matched_per_arm": support, "strata": strata.keys.len(),
        "overlap": overlap.len(), "evidence": evidence, "unit": "USD API equivalent at frozen rates",
    });
    if windows {
        report["reservation_windows"] = reservation_windows(&overlap, &weights)?;
    }
    Ok(report)
}

/// `x ** 2`.
fn square(x: &Value) -> Result<Value, Error> {
    py::mul(x, x)
}

/// Charge for repeatable excess occupancy only after an out-of-sample check.
pub fn time_floors(rows: &[Value], profiles: &Map<String, Value>) -> Result<Value, Error> {
    let mut pins = Map::new();
    for (name, p) in profiles {
        pins.insert(name.clone(), item(p, "rev")?.clone());
    }
    let pins = Value::Object(pins);
    let mut samples: Vec<(String, Vec<&Value>)> =
        profiles.keys().map(|n| (n.clone(), Vec::new())).collect();
    for row in rows {
        if !py::eq(item(row, "peers")?, &pins) {
            continue;
        }
        let slot = item(row, "slot")?;
        if !py::truthy(item(row, "accepted")?)
            || !py::truthy(item(row, "known")?)
            || !py::truthy(item(row, "confirmed")?)
            || !py::eq(item(row, "attempts")?, &json!(1))
            || !py::truthy(slot)
            || order(slot, &json!(0))? != Ordering::Greater
        {
            return Ok(json!({}));
        }
        let profile = item(row, "profile")?;
        let group = samples
            .iter_mut()
            .find(|(n, _)| profile.as_str() == Some(n.as_str()))
            .ok_or_else(|| Error::raised("KeyError"))?;
        group.1.push(row);
    }
    if samples.iter().any(|(_, g)| g.len() < 4) {
        return Ok(json!({}));
    }
    // Split at a shared time boundary. A later task on one arm must never
    // supply training data for an earlier holdout on another arm.
    let mut latest = Vec::new();
    for (_, group) in &samples {
        let started = group
            .iter()
            .map(|r| item(r, "started"))
            .collect::<Result<Vec<_>, _>>()?;
        latest.push(py::extreme(started, true)?.clone());
    }
    let cutoff = py::extreme(&latest, false)?.clone();
    let mut forecasts = Map::new();
    for (name, group) in &samples {
        let (mut train, mut test) = (Vec::new(), Vec::new());
        for r in group {
            if order(item(r, "started")?, &cutoff)? == Ordering::Less {
                train.push(item(r, "slot")?.clone());
            }
        }
        for r in group {
            if order(item(r, "started")?, &cutoff)? != Ordering::Less {
                test.push(item(r, "slot")?.clone());
            }
        }
        if train.len() < 3 || test.is_empty() {
            return Ok(json!({}));
        }
        let prior = get(&profiles[name], "expected_seconds", &json!(60))?.clone();
        let estimate = py::median(&train)?;
        let values: Vec<Value> = train.iter().chain(&test).cloned().collect();
        let error = test
            .iter()
            .map(|v| py::abs(&py::sub(v, &estimate)?))
            .collect::<Result<Vec<_>, _>>()?;
        let prior_error = test
            .iter()
            .map(|v| py::abs(&py::sub(v, &prior)?))
            .collect::<Result<Vec<_>, _>>()?;
        let forecast = json!({
            "prior": prior, "estimate": estimate,
            "range": [py::extreme(&values, false)?, py::extreme(&values, true)?],
            "training": train.len(), "held_out": test.len(), "cutoff": cutoff,
            "error": py::mean(&error)?, "prior_error": py::mean(&prior_error)?,
        });
        forecasts.insert(name.clone(), forecast);
    }
    // Penalize only a dominated profile. Do not reward a faster, more
    // expensive rival or change ranking among unsupported alternatives.
    let group_of = |name: &str| -> Result<&Vec<&Value>, Error> {
        samples
            .iter()
            .find(|(n, _)| n == name)
            .map(|(_, g)| g)
            .ok_or_else(|| Error::raised("KeyError"))
    };
    let dominates = |fast: &str, slow: &str| -> Result<bool, Error> {
        let (a, b) = (
            forecasts
                .get(fast)
                .ok_or_else(|| Error::raised("KeyError"))?,
            forecasts
                .get(slow)
                .ok_or_else(|| Error::raised("KeyError"))?,
        );
        if order(&a["range"][1], &b["range"][0])? != Ordering::Less
            || order(&a["error"], &a["prior_error"])? != Ordering::Less
            || order(&b["error"], &b["prior_error"])? != Ordering::Less
        {
            return Ok(false);
        }
        for k in ["cost", "cash", "quota"] {
            let fast_values = group_of(fast)?
                .iter()
                .map(|r| item(r, k))
                .collect::<Result<Vec<_>, _>>()?;
            let slow_values = group_of(slow)?
                .iter()
                .map(|r| item(r, k))
                .collect::<Result<Vec<_>, _>>()?;
            let most = py::extreme(fast_values, true)?;
            let least = py::extreme(slow_values, false)?;
            if order(most, least)? == Ordering::Greater {
                return Ok(false);
            }
        }
        for k in ["quality", "acceptance"] {
            let one = json!(1);
            let x = get(&profiles[fast], k, &one)?;
            let y = get(&profiles[slow], k, &one)?;
            if order(x, y)? == Ordering::Less {
                return Ok(false);
            }
        }
        Ok(true)
    };
    let mut keys = Vec::new();
    for (_, group) in &samples {
        for r in group {
            keys.push(json!([
                item(r, "ticket")?,
                item(r, "started")?,
                item(r, "slot")?,
                item(r, "cost")?,
                item(r, "cash")?,
                item(r, "quota")?
            ]));
        }
    }
    py::sort_by_key(&mut keys, Value::clone);
    let evidence = hash(&Value::Array(keys))?;
    let mut floors = Map::new();
    for (name, slow) in &forecasts {
        let mut better = Vec::new();
        for k in profiles.keys() {
            if dominates(k, name)? {
                better.push(k.clone());
            }
        }
        // A third arm could inherit the lead. Every alternative must
        // independently dominate before pushing the current arm down.
        if !better.is_empty() && better.len() == profiles.len() - 1 {
            let mut reference = &better[0];
            for k in &better[1..] {
                let key = |n: &String| json!([forecasts[n]["estimate"], n]);
                if order(&key(k), &key(reference))? == Ordering::Less {
                    reference = k;
                }
            }
            let fast = &forecasts[reference];
            let floor = py::sub(
                &py::add(&fast["prior"], &slow["estimate"])?,
                &fast["estimate"],
            )?;
            floors.insert(
                name.clone(),
                json!({
                    "reference": reference, "baseline": fast, "observed": slow,
                    "evidence": evidence, "floor": floor,
                }),
            );
        }
    }
    Ok(Value::Object(floors))
}

/// `economy_trials.fingerprint()`.
fn fingerprint(c: &Store) -> Result<Value, Error> {
    super::economy_trials::fingerprint(&c.root).map(Value::from)
}

/// Only charge for a demonstrated disadvantage. Never confer a new preference.
#[allow(clippy::too_many_arguments)]
pub fn adjustments(
    c: &Store,
    project: &Value,
    ledger: Option<&[Value]>,
    stratum: &Value,
    priors: &Map<String, Value>,
    reverted: Option<&Value>,
    profiles: Option<&Map<String, Value>>,
) -> Result<(Value, Value), Error> {
    let none = || Ok((json!({}), json!({})));
    let mut pins = Map::new();
    for name in priors.keys() {
        pins.insert(
            name.clone(),
            item(&c.need("profile", name)?, "rev")?.clone(),
        );
    }
    if let Some(reverted) = reverted.filter(|r| py::truthy(r)) {
        let evaluation =
            lookup(c, "evaluation", item(reverted, "evaluation")?)?.unwrap_or(json!({}));
        if !py::eq(item(reverted, "pins")?, &Value::Object(pins.clone()))
            || order(item(reverted, "until")?, &json!(now()))? != Ordering::Greater
            || !py::eq(
                get(&evaluation, "evaluator", &Value::Null)?,
                &fingerprint(c)?,
            )
        {
            return none();
        }
    }
    let mut rows = Vec::new();
    for r in history(c, project, ledger)? {
        let pin = match item(&r, "profile")? {
            Value::String(p) => pins.get(p).cloned().unwrap_or(Value::Null),
            _ => Value::Null,
        };
        if py::eq(item(&r, "stratum")?, stratum)
            && !py::truthy(item(&r, "unused")?)
            && py::eq(&pin, item(&r, "revision")?)
        {
            rows.push(r);
        }
    }
    // A repair might have used another authorized profile. Do not silently
    // drop the difficult tickets if that repair path has since changed.
    for row in &rows {
        let Value::Array(revisions) = item(row, "revisions")? else {
            return Err(Error::raised("TypeError"));
        };
        for pair in revisions.iter().skip(1) {
            let (name, revision) = (&pair[0], &pair[1]);
            let key = py::str(name);
            if !pins.contains_key(&key) {
                let profile = lookup(c, "profile", name)?.unwrap_or(json!({}));
                pins.insert(key.clone(), get(&profile, "rev", &Value::Null)?.clone());
            }
            if !py::eq(&pins[&key], revision) {
                return none();
            }
        }
    }
    let arms_list: Vec<Value> = priors.keys().map(|k| json!(k)).collect();
    let result = matched(&rows, &arms_list, false)?;
    let arms = item(&result, "arms")?
        .as_object()
        .cloned()
        .unwrap_or_default();
    // Require at least as many separate tickets per arm as independent cases
    // in a protected comparison. No unsupported alternative can benefit.
    if order(&result["matched_per_arm"], &json!(4))? == Ordering::Less
        || arms
            .values()
            .any(|a| !py::truthy(a.get("cost_interval").unwrap_or(&Value::Null)))
    {
        return none();
    }
    // A rival's own repair reports must not buy it a better ranking outside
    // the costs observed on its independent starts. Keep every actual in the
    // ledger and comparison. Sum by ticket so splitting a repair cannot help.
    let mut direct: Groups<Value> = Groups::default();
    for row in &rows {
        let name = item(row, "profile")?;
        let first = item(row, "first_cost")?.clone();
        let slot = direct.entry(name, || json!(0.0));
        if order(&first, slot)? == Ordering::Greater {
            *slot = first;
        }
    }
    for row in &rows {
        let Value::Object(repairs) = item(row, "repairs")? else {
            return Err(Error::raised("AttributeError"));
        };
        for (name, cost) in repairs {
            if arms.contains_key(name) {
                let slot = direct.entry(&json!(name), || json!(0.0));
                if order(cost, slot)? == Ordering::Greater {
                    return none();
                }
            }
        }
    }
    let mut reference: Option<&String> = None;
    for k in arms.keys() {
        let key = |n: &String| json!([arms[n]["cost_interval"][1], priors[n], n]);
        match reference {
            None => reference = Some(k),
            Some(r) if order(&key(k), &key(r))? == Ordering::Less => reference = Some(k),
            _ => {}
        }
    }
    let Some(reference) = reference else {
        return Err(Error::raised("ValueError"));
    };
    if let Some(reverted) = reverted.filter(|r| py::truthy(r))
        && !py::eq(&json!(reference), item(reverted, "baseline")?)
    {
        return none();
    }
    let upper = arms[reference]["cost_interval"][1].clone();
    let mut floors = Map::new();
    let mut keys = Vec::new();
    for r in &rows {
        keys.push(json!([
            item(r, "ticket")?,
            item(r, "accepted")?,
            item(r, "cost")?
        ]));
    }
    py::sort_by_key(&mut keys, Value::clone);
    let evidence = hash(&Value::Array(keys))?;
    for (name, arm) in &arms {
        let gap = py::sub(&arm["cost_interval"][0], &upper)?;
        if order(&gap, &json!(0))? == Ordering::Greater {
            // Preserve any existing disadvantage. Do not count it twice.
            floors.insert(
                name.clone(),
                json!({
                    "reference": reference, "reference_interval": arms[reference]["cost_interval"],
                    "interval": arm["cost_interval"], "cost_per_acceptance": arm["cost_per_acceptance"],
                    "matched_per_arm": result["matched_per_arm"], "prior": priors[name],
                    "floor": py::add(&priors[reference], &gap)?, "evidence": evidence,
                }),
            );
        }
    }
    let times = match profiles {
        Some(p) if !p.is_empty() => time_floors(&rows, p)?,
        _ => json!({}),
    };
    Ok((Value::Object(floors), times))
}

/// `report(c, project, baseline, candidate, comparable=None)`.
pub fn report(
    c: &Store,
    project: &Value,
    baseline: &Value,
    candidate: &Value,
    comparable: &Value,
) -> Result<Value, Error> {
    need(c, "project", project)?;
    let mut revisions: Vec<(Value, Value)> = Vec::new();
    for name in [baseline, candidate] {
        let rev = item(&need(c, "profile", name)?, "rev")?.clone();
        match revisions.iter_mut().find(|(n, _)| py::eq(n, name)) {
            Some(slot) => slot.1 = rev,
            None => revisions.push((name.clone(), rev)),
        }
    }
    let mut rows = Vec::new();
    for r in history(c, project, None)? {
        let profile = item(&r, "profile")?;
        let pin = revisions
            .iter()
            .find(|(n, _)| py::eq(n, profile))
            .map_or(Value::Null, |(_, v)| v.clone());
        if py::eq(&pin, item(&r, "revision")?)
            && (!py::truthy(comparable) || py::eq(item(&r, "comparable")?, comparable))
        {
            rows.push(r);
        }
    }
    compare(&rows, baseline, candidate, true)
}

/// Limit a newly selected route to one independently observed pilot.
pub fn monitor(c: &Store, choice: &Value) -> Result<Value, Error> {
    let baseline = get(choice, "baseline", &Value::Null)?;
    let profile = get(choice, "profile", &Value::Null)?;
    if !py::truthy(baseline) || !py::truthy(profile) {
        return Ok(choice.clone());
    }
    let mut rows = Vec::new();
    for r in history(c, item(choice, "project")?, None)? {
        if py::eq(item(&r, "comparable")?, item(choice, "comparable")?) {
            rows.push(r);
        }
    }
    let mut selected = Vec::new();
    for r in &rows {
        if py::eq(item(r, "choice")?, item(choice, "evaluation")?) {
            selected.push(r.clone());
        }
    }
    let mut revisions = Map::new();
    for name in [baseline, profile] {
        let rev = item(&need(c, "profile", name)?, "rev")?.clone();
        revisions.insert(py::str(name), rev);
    }
    let mut pinned = Vec::new();
    for r in &rows {
        let pin = match item(r, "profile")? {
            Value::String(p) => revisions.get(p).cloned().unwrap_or(Value::Null),
            _ => Value::Null,
        };
        if py::eq(&pin, item(r, "revision")?) {
            pinned.push(r.clone());
        }
    }
    let matched = compare(&pinned, baseline, profile, false)?;
    let evaluation = lookup(c, "evaluation", item(choice, "evaluation")?)?.unwrap_or(json!({}));
    let mut reason = Value::Null;
    if !py::eq(
        get(&evaluation, "evaluator", &Value::Null)?,
        &fingerprint(c)?,
    ) {
        reason = json!("changed_evaluator");
    } else if !py::eq(&Value::Object(revisions), item(choice, "pins")?) {
        reason = json!("changed_profile");
    } else if selected.iter().any(|r| py::truthy(&r["corrected"])) {
        reason = json!("delayed_defect");
    } else if selected
        .iter()
        .any(|r| !py::truthy(&r["pending"]) && !py::truthy(&r["accepted"]))
    {
        reason = json!("failed_delivery");
    } else if matched["status"] == "cost_regression" {
        reason = json!("cost_regression");
    } else if order(&json!(now()), item(choice, "until")?)? != Ordering::Less {
        reason = json!("expired");
    }
    let stage = if py::truthy(&reason) {
        "reverted"
    } else if !selected.is_empty()
        && selected
            .iter()
            .all(|r| py::truthy(&r["accepted"]) && py::truthy(&r["known"]))
    {
        "adopted"
    } else if !selected.is_empty() {
        "observing"
    } else {
        "pilot"
    };
    let watched: Vec<Value> = selected.iter().map(|r| r["ticket"].clone()).collect();
    let changes = json!({
        "stage": stage, "reason": reason,
        "profile": if py::truthy(&reason) { Value::Null } else { profile.clone() },
        "comparison": matched, "watched": watched,
    });
    let Value::Object(changes) = changes else {
        unreachable!()
    };
    let differs = changes
        .iter()
        .any(|(k, v)| !py::eq(get(choice, k, &Value::Null).unwrap_or(&Value::Null), v));
    if differs {
        let Value::String(id) = item(choice, "id")? else {
            return Err(Error::new(FALLBACK, "non-text record key"));
        };
        let merged = py::merge(choice, Value::Object(changes));
        let rev = item(choice, "rev")?
            .as_i64()
            .ok_or_else(|| Error::new(FALLBACK, "non-integer revision"))?;
        let Value::Object(data) = merged else {
            unreachable!()
        };
        return c.put("choice", id, &data, Some(rev));
    }
    Ok(choice.clone())
}
