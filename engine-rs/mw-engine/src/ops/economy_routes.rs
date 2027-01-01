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

#[cfg(test)]
mod tests {
    //! Vectors recorded from `engine/economy_routes.py` under Python 3.14.
    use super::*;
    use mw_core::canonical;

    fn outcome(r: Result<Value, Error>) -> Value {
        match r {
            Ok(v) => json!({"ok": v}),
            Err(e) => match e.exception {
                Some(name) => json!({"raised": name}),
                None => json!({"error": e.code}),
            },
        }
    }

    fn same(rust: Result<Value, Error>, python: &Value, what: &str) {
        assert_eq!(
            canonical(&outcome(rust)).unwrap(),
            canonical(python).unwrap(),
            "{what}"
        );
    }

    fn vectors() -> Value {
        serde_json::from_str(VECTORS).unwrap()
    }

    fn list(v: &Value) -> Vec<Value> {
        v.as_array().unwrap().clone()
    }

    #[test]
    fn episodes_group_attempts_by_ticket() {
        for (i, case) in vectors()["episodes"].as_array().unwrap().iter().enumerate() {
            let tickets = case[1].as_object().unwrap();
            let got = episodes(&list(&case[0]), tickets, &list(&case[2]), &list(&case[3]))
                .map(Value::from);
            same(got, &case[4], &format!("episodes {i}"));
        }
    }

    #[test]
    fn compare_matches_strata_and_intervals() {
        let mut statuses = Vec::new();
        for (i, case) in vectors()["compare"].as_array().unwrap().iter().enumerate() {
            let windows = case[1].as_bool().unwrap();
            let right = if i == 8 { json!("a") } else { json!("b") };
            let got = compare(&list(&case[0]), &json!("a"), &right, windows);
            statuses.push(case[2]["ok"]["status"].clone());
            same(got, &case[2], &format!("compare {i}"));
        }
        for status in [
            "uncertain",
            "cost_regression",
            "paired_trial_required",
            "no_overlap",
        ] {
            assert!(statuses.contains(&json!(status)), "{status}");
        }
        for case in vectors()["matched"].as_array().unwrap() {
            let got = matched(&list(&case[0]), &list(&case[1]), true);
            same(got, &case[2], "matched");
        }
    }

    #[test]
    fn time_floors_charge_only_dominated_profiles() {
        let mut charged = 0;
        for (i, case) in vectors()["time_floors"]
            .as_array()
            .unwrap()
            .iter()
            .enumerate()
        {
            let got = time_floors(&list(&case[0]), case[1].as_object().unwrap());
            if case[2]["ok"].as_object().is_some_and(|m| !m.is_empty()) {
                charged += 1;
            }
            same(got, &case[2], &format!("time_floors {i}"));
        }
        assert!(charged >= 2);
    }

    const VECTORS: &str = r#"{"compare":[[[{"accepted":true,"attempts":2,"cash":0.25,"corrected":false,"cost":0.2,"first_cost":0.2,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.47224524357611664,"seconds":390,"started":150,"stratum":"s0","ticket":"t001"},{"accepted":true,"attempts":1,"cash":1,"corrected":false,"cost":1.2,"first_cost":1.2,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.762280082457942,"seconds":222,"started":150,"stratum":"s0","ticket":"t002"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":1.059,"first_cost":1.059,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.9014274576114836,"seconds":303,"started":200,"stratum":"s0","ticket":"t003"},{"accepted":true,"attempts":3,"cash":0,"corrected":false,"cost":0.08237,"first_cost":0.08237,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.9690406502940995,"seconds":352,"started":150,"stratum":"s0","ticket":"t004"},{"accepted":true,"attempts":3,"cash":0,"corrected":false,"cost":0.09,"first_cost":0.09,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.34570041470875246,"seconds":284,"started":150,"stratum":"s0","ticket":"t005"},{"accepted":false,"attempts":1,"cash":1,"corrected":false,"cost":0.3672,"first_cost":0.3672,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.9221885624698875,"seconds":214,"started":100,"stratum":"s0","ticket":"t006"},{"accepted":true,"attempts":3,"cash":1,"corrected":false,"cost":0.32,"first_cost":0.32,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.9732522570430618,"seconds":459,"started":300,"stratum":"s1","ticket":"t007"},{"accepted":true,"attempts":2,"cash":0.25,"corrected":false,"cost":1.4078,"first_cost":1.4078,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.5875806061435594,"seconds":156,"started":200,"stratum":"s1","ticket":"t008"},{"accepted":true,"attempts":2,"cash":0,"corrected":false,"cost":1.27699,"first_cost":1.27699,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.7437306552931983,"seconds":246,"started":100,"stratum":"s1","ticket":"t009"},{"accepted":true,"attempts":1,"cash":0.25,"corrected":false,"cost":0.65,"first_cost":0.65,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.6637578048439807,"seconds":45,"started":300,"stratum":"s1","ticket":"t010"},{"accepted":true,"attempts":1,"cash":1,"corrected":false,"cost":1.17874,"first_cost":1.17874,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.029574963966907064,"seconds":251,"started":300,"stratum":"s1","ticket":"t011"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.49737,"first_cost":0.49737,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.16859429703830597,"seconds":332,"started":151,"stratum":"s1","ticket":"t012"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.0,"seconds":60,"started":100,"stratum":"only-a","ticket":"lonely"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.0,"seconds":60,"started":100,"stratum":null,"ticket":"nostratum"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"c","quota":0.0,"seconds":60,"started":100,"stratum":"s0","ticket":"other"}],true,{"ok":{"arms":{"a":{"accepted":7,"cash_committed":0.4166666666666667,"corrected":0,"cost_interval":[0.44671045950368776,1.3745528738296455],"cost_per_acceptance":0.9106316666666666,"inherited":0,"matched":6,"measured_first":5.9637899999999995,"measured_first_per_task":0.9106316666666666,"measured_per_task":0.9106316666666666,"measured_total":5.9637899999999995,"observed_acceptance":1.0,"pending":0,"quota":0.7400860503542269,"retries":5,"seconds":296.0,"tickets":7,"unknown":0,"unknown_fraction":0.0,"unmatched":1,"unresolved_fraction":0.0},"b":{"accepted":6,"cash_committed":0.375,"corrected":0,"cost_interval":[0.15110641162003813,0.9951655883799616],"cost_per_acceptance":0.5731359999999999,"inherited":0,"matched":6,"measured_first":3.36568,"measured_first_per_task":0.4776133333333333,"measured_per_task":0.4776133333333333,"measured_total":3.36568,"observed_acceptance":0.8333333333333334,"pending":0,"quota":0.5164761155536556,"retries":4,"seconds":246.33333333333334,"tickets":7,"unknown":0,"unknown_fraction":0.0,"unmatched":1,"unresolved_fraction":0.0}},"evidence":["t001","t002","t003","t004","t005","t006","t007","t008","t009","t010","t011","t012"],"matched_per_arm":6,"overlap":2,"reservation_windows":{"disjoint":{"matched_per_arm":0,"strata":0},"overlapping":{"matched_per_arm":3,"strata":1},"single_time":{"matched_per_arm":3,"strata":1},"unknown":{"matched_per_arm":0,"strata":0}},"status":"uncertain","strata":3,"unit":"USD API equivalent at frozen rates"}}],[[{"accepted":true,"attempts":3,"cash":0,"corrected":false,"cost":1.4,"first_cost":1.4,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.7359699890685233,"seconds":428,"started":300,"stratum":"s0","ticket":"t001"},{"accepted":true,"attempts":2,"cash":1,"corrected":false,"cost":1.288,"first_cost":1.288,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.15838287025480557,"seconds":298,"started":100,"stratum":"s0","ticket":"t002"},{"accepted":true,"attempts":1,"cash":0.25,"corrected":false,"cost":0.97578,"first_cost":0.97578,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.901207797496947,"seconds":258,"started":150,"stratum":"s0","ticket":"t003"},{"accepted":true,"attempts":1,"cash":1,"corrected":false,"cost":2.889,"first_cost":2.889,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.1644884240665313,"seconds":457,"started":150,"stratum":"s0","ticket":"t004"},{"accepted":true,"attempts":3,"cash":1,"corrected":false,"cost":2.0,"first_cost":2.0,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.5102238458372012,"seconds":70,"started":200,"stratum":"s0","ticket":"t005"},{"accepted":true,"attempts":2,"cash":0.25,"corrected":false,"cost":5.14,"first_cost":5.14,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.7344016918939777,"seconds":408,"started":150,"stratum":"s0","ticket":"t006"},{"accepted":true,"attempts":2,"cash":0.25,"corrected":false,"cost":1.195,"first_cost":1.195,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.7151508982374535,"seconds":83,"started":151,"stratum":"s1","ticket":"t007"},{"accepted":true,"attempts":2,"cash":1,"corrected":false,"cost":1.0,"first_cost":1.0,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.8315244897918123,"seconds":257,"started":151,"stratum":"s1","ticket":"t008"},{"accepted":true,"attempts":3,"cash":1,"corrected":false,"cost":1.0094,"first_cost":1.0094,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.7258852043772521,"seconds":180,"started":151,"stratum":"s1","ticket":"t009"},{"accepted":true,"attempts":3,"cash":1,"corrected":false,"cost":5.4974,"first_cost":5.4974,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.83502639953844,"seconds":418,"started":300,"stratum":"s1","ticket":"t010"},{"accepted":true,"attempts":3,"cash":1,"corrected":false,"cost":2.194,"first_cost":2.194,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.20781847453792723,"seconds":160,"started":151,"stratum":"s1","ticket":"t011"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":2.90784,"first_cost":2.90784,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.9076536209513208,"seconds":372,"started":300,"stratum":"s1","ticket":"t012"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.0,"seconds":60,"started":100,"stratum":"only-a","ticket":"lonely"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.0,"seconds":60,"started":100,"stratum":null,"ticket":"nostratum"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"c","quota":0.0,"seconds":60,"started":100,"stratum":"s0","ticket":"other"}],false,{"ok":{"arms":{"a":{"accepted":7,"cash_committed":0.5833333333333334,"corrected":0,"cost_interval":[1.0027755898512605,1.286617743482073],"cost_per_acceptance":1.1446966666666667,"inherited":0,"matched":6,"measured_first":7.36818,"measured_first_per_task":1.1446966666666667,"measured_per_task":1.1446966666666667,"measured_total":7.36818,"observed_acceptance":1.0,"pending":0,"quota":0.6780202082044656,"retries":7,"seconds":250.66666666666666,"tickets":7,"unknown":0,"unknown_fraction":0.0,"unmatched":1,"unresolved_fraction":0.0},"b":{"accepted":7,"cash_committed":0.7083333333333334,"corrected":0,"cost_interval":[2.0668126078193056,4.809267392180693],"cost_per_acceptance":3.4380399999999995,"inherited":0,"matched":6,"measured_first":21.128239999999998,"measured_first_per_task":3.4380399999999995,"measured_per_task":3.4380399999999995,"measured_total":21.128239999999998,"observed_acceptance":1.0,"pending":0,"quota":0.5599354094708997,"retries":7,"seconds":314.1666666666667,"tickets":7,"unknown":0,"unknown_fraction":0.0,"unmatched":1,"unresolved_fraction":0.0}},"evidence":["t001","t002","t003","t004","t005","t006","t007","t008","t009","t010","t011","t012"],"matched_per_arm":6,"overlap":2,"status":"cost_regression","strata":3,"unit":"USD API equivalent at frozen rates"}}],[[{"accepted":true,"attempts":1,"cash":1,"corrected":false,"cost":0.39505,"first_cost":0.39505,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.06552885923981311,"seconds":321,"started":150,"stratum":"s0","ticket":"t001"},{"accepted":true,"attempts":3,"cash":1,"corrected":false,"cost":1.3678,"first_cost":1.3678,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.47026350752244794,"seconds":99,"started":200,"stratum":"s0","ticket":"t002"},{"accepted":true,"attempts":1,"cash":1,"corrected":false,"cost":0.74,"first_cost":0.74,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.3899367208872129,"seconds":445,"started":200,"stratum":"s0","ticket":"t003"},{"accepted":true,"attempts":2,"cash":0,"corrected":false,"cost":0.1,"first_cost":0.1,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.8235705112332644,"seconds":155,"started":100,"stratum":"s0","ticket":"t004"},{"accepted":true,"attempts":2,"cash":1,"corrected":false,"cost":0.0735,"first_cost":0.0735,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.8009087709852283,"seconds":203,"started":150,"stratum":"s0","ticket":"t005"},{"accepted":true,"attempts":2,"cash":0,"corrected":false,"cost":0.14,"first_cost":0.14,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.494883412249289,"seconds":19,"started":100,"stratum":"s0","ticket":"t006"},{"accepted":true,"attempts":3,"cash":1,"corrected":false,"cost":1.4499,"first_cost":1.4499,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.8334771199961473,"seconds":216,"started":300,"stratum":"s1","ticket":"t007"},{"accepted":true,"attempts":1,"cash":0.25,"corrected":false,"cost":0.55882,"first_cost":0.55882,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.6819821366349667,"seconds":463,"started":200,"stratum":"s1","ticket":"t008"},{"accepted":true,"attempts":3,"cash":0.25,"corrected":false,"cost":1.29178,"first_cost":1.29178,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.9646329473090614,"seconds":358,"started":200,"stratum":"s1","ticket":"t009"},{"accepted":true,"attempts":3,"cash":0,"corrected":false,"cost":0.09,"first_cost":0.09,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.06346057714522935,"seconds":146,"started":300,"stratum":"s1","ticket":"t010"},{"accepted":true,"attempts":2,"cash":0,"corrected":false,"cost":0.1,"first_cost":0.1,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.02012535403587845,"seconds":211,"started":100,"stratum":"s1","ticket":"t011"},{"accepted":true,"attempts":3,"cash":1,"corrected":false,"cost":0.1,"first_cost":0.1,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.5863750974159996,"seconds":194,"started":100,"stratum":"s1","ticket":"t012"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.0,"seconds":60,"started":100,"stratum":"only-a","ticket":"lonely"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.0,"seconds":60,"started":100,"stratum":null,"ticket":"nostratum"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"c","quota":0.0,"seconds":60,"started":100,"stratum":"s0","ticket":"other"}],true,{"ok":{"arms":{"a":{"accepted":7,"cash_committed":0.75,"corrected":0,"cost_interval":[0.5717209778684642,1.3627290221315356],"cost_per_acceptance":0.9672249999999999,"inherited":0,"matched":6,"measured_first":6.30335,"measured_first_per_task":0.9672249999999999,"measured_per_task":0.9672249999999999,"measured_total":6.30335,"observed_acceptance":1.0,"pending":0,"quota":0.5676368819316082,"retries":6,"seconds":317.0,"tickets":7,"unknown":0,"unknown_fraction":0.0,"unmatched":1,"unresolved_fraction":0.0},"b":{"accepted":7,"cash_committed":0.3333333333333333,"corrected":0,"cost_interval":[0.08096970428503007,0.12019696238163656],"cost_per_acceptance":0.10058333333333332,"inherited":0,"matched":6,"measured_first":1.1035,"measured_first_per_task":0.10058333333333332,"measured_per_task":0.10058333333333332,"measured_total":1.1035,"observed_acceptance":1.0,"pending":0,"quota":0.46488728717748157,"retries":8,"seconds":154.66666666666666,"tickets":7,"unknown":0,"unknown_fraction":0.0,"unmatched":1,"unresolved_fraction":0.0}},"evidence":["t001","t002","t003","t004","t005","t006","t007","t008","t009","t010","t011","t012"],"matched_per_arm":6,"overlap":2,"reservation_windows":{"disjoint":{"matched_per_arm":0,"strata":0},"overlapping":{"matched_per_arm":3,"strata":1},"single_time":{"matched_per_arm":3,"strata":1},"unknown":{"matched_per_arm":0,"strata":0}},"status":"paired_trial_required","strata":3,"unit":"USD API equivalent at frozen rates"}}],[[{"accepted":true,"attempts":2,"cash":0,"corrected":false,"cost":0.4,"first_cost":0.4,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.06651509567958991,"seconds":80,"started":150,"stratum":"s0","ticket":"t001"},{"accepted":true,"attempts":2,"cash":1,"corrected":false,"cost":0.847,"first_cost":0.847,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.5366800081748135,"seconds":114,"started":100,"stratum":"s0","ticket":"t002"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.0,"seconds":60,"started":100,"stratum":"only-a","ticket":"lonely"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.0,"seconds":60,"started":100,"stratum":null,"ticket":"nostratum"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"c","quota":0.0,"seconds":60,"started":100,"stratum":"s0","ticket":"other"}],false,{"ok":{"arms":{"a":{"accepted":2,"cash_committed":0.0,"corrected":0,"cost_interval":null,"cost_per_acceptance":0.4,"inherited":0,"matched":1,"measured_first":0.9,"measured_first_per_task":0.4,"measured_per_task":0.4,"measured_total":0.9,"observed_acceptance":1.0,"pending":0,"quota":0.06651509567958991,"retries":1,"seconds":80.0,"tickets":2,"unknown":0,"unknown_fraction":0.0,"unmatched":1,"unresolved_fraction":0.0},"b":{"accepted":2,"cash_committed":1.0,"corrected":0,"cost_interval":null,"cost_per_acceptance":0.847,"inherited":0,"matched":1,"measured_first":1.347,"measured_first_per_task":0.847,"measured_per_task":0.847,"measured_total":1.347,"observed_acceptance":1.0,"pending":0,"quota":0.5366800081748135,"retries":1,"seconds":114.0,"tickets":2,"unknown":0,"unknown_fraction":0.0,"unmatched":1,"unresolved_fraction":0.0}},"evidence":["t001","t002"],"matched_per_arm":1,"overlap":1,"status":"uncertain","strata":2,"unit":"USD API equivalent at frozen rates"}}],[[{"accepted":true,"attempts":1,"cash":0.25,"corrected":false,"cost":0.953,"first_cost":0.953,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.7759585674357169,"seconds":431,"started":100,"stratum":"s0","ticket":"t001"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.99,"first_cost":0.99,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.38075791704476514,"seconds":445,"started":150,"stratum":"s0","ticket":"t002"},{"accepted":true,"attempts":2,"cash":0,"corrected":false,"cost":0.9,"first_cost":0.9,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.9163453718085519,"seconds":144,"started":150,"stratum":"s0","ticket":"t003"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.3,"first_cost":0.3,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.0017748622025346439,"seconds":65,"started":150,"stratum":"s0","ticket":"t004"},{"accepted":false,"attempts":1,"cash":0,"corrected":false,"cost":0.35,"first_cost":0.35,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.2893051677469265,"seconds":447,"started":200,"stratum":"s1","ticket":"t005"},{"accepted":true,"attempts":2,"cash":0.25,"corrected":false,"cost":0.83,"first_cost":0.83,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.29878889785386775,"seconds":495,"started":200,"stratum":"s1","ticket":"t006"},{"accepted":true,"attempts":3,"cash":1,"corrected":false,"cost":0.65,"first_cost":0.65,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.5861412585033708,"seconds":155,"started":300,"stratum":"s1","ticket":"t007"},{"accepted":true,"attempts":2,"cash":0.25,"corrected":false,"cost":1.033,"first_cost":1.033,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.48074518663003896,"seconds":420,"started":300,"stratum":"s1","ticket":"t008"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.0,"seconds":60,"started":100,"stratum":"only-a","ticket":"lonely"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.0,"seconds":60,"started":100,"stratum":null,"ticket":"nostratum"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"c","quota":0.0,"seconds":60,"started":100,"stratum":"s0","ticket":"other"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.2,"first_cost":0.2,"inherited":false,"known":true,"pending":true,"profile":"a","quota":0.0,"seconds":60,"started":100,"stratum":"s0","ticket":"p1"}],true,{"ok":{"arms":{"a":{"accepted":5,"cash_committed":0.10416666666666666,"corrected":0,"cost_interval":null,"cost_per_acceptance":null,"inherited":0,"matched":5,"measured_first":3.823,"measured_first_per_task":0.6521666666666666,"measured_per_task":0.6521666666666666,"measured_total":3.823,"observed_acceptance":0.75,"pending":1,"quota":0.3398095971469456,"retries":1,"seconds":391.5,"tickets":6,"unknown":0,"unknown_fraction":0.0,"unmatched":1,"unresolved_fraction":0.16666666666666666},"b":{"accepted":5,"cash_committed":0.3125,"corrected":0,"cost_interval":[0.3648395477792202,1.0766604522207799],"cost_per_acceptance":0.72075,"inherited":0,"matched":4,"measured_first":3.383,"measured_first_per_task":0.72075,"measured_per_task":0.72075,"measured_total":3.383,"observed_acceptance":1.0,"pending":0,"quota":0.4962516697861241,"retries":4,"seconds":196.0,"tickets":5,"unknown":0,"unknown_fraction":0.0,"unmatched":1,"unresolved_fraction":0.0}},"evidence":["p1","t001","t002","t003","t004","t005","t006","t007","t008"],"matched_per_arm":4,"overlap":2,"reservation_windows":{"disjoint":{"matched_per_arm":2,"strata":1},"overlapping":{"matched_per_arm":0,"strata":0},"single_time":{"matched_per_arm":2,"strata":1},"unknown":{"matched_per_arm":0,"strata":0}},"status":"uncertain","strata":3,"unit":"USD API equivalent at frozen rates"}}],[[{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.1,"first_cost":0.1,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.0,"seconds":60,"started":100,"stratum":"s0","ticket":"x"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.2,"first_cost":0.2,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.0,"seconds":60,"started":100,"stratum":"s1","ticket":"y"}],false,{"ok":{"arms":{"a":{"accepted":1,"corrected":0,"inherited":0,"matched":0,"measured_first":0.1,"measured_total":0.1,"pending":0,"retries":0,"tickets":1,"unknown":0,"unmatched":1},"b":{"accepted":1,"corrected":0,"inherited":0,"matched":0,"measured_first":0.2,"measured_total":0.2,"pending":0,"retries":0,"tickets":1,"unknown":0,"unmatched":1}},"evidence":[],"matched_per_arm":0,"overlap":0,"status":"no_overlap","strata":2,"unit":"USD API equivalent at frozen rates"}}],[[{"accepted":true,"attempts":3,"cash":0,"corrected":false,"cost":1.2,"first_cost":1.2,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.14557801680876725,"seconds":19,"started":300,"stratum":"s0","ticket":"t001"},{"accepted":true,"attempts":3,"cash":0.25,"corrected":false,"cost":0.732,"first_cost":0.732,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.8019154831626036,"seconds":140,"started":100,"stratum":"s0","ticket":"t002"},{"accepted":true,"attempts":3,"cash":1,"corrected":false,"cost":1.70968,"first_cost":1.70968,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.5536151654982843,"seconds":99,"started":100,"stratum":"s0","ticket":"t003"},{"accepted":true,"attempts":2,"cash":0,"corrected":false,"cost":0.56551,"first_cost":0.56551,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.36214058697434304,"seconds":172,"started":150,"stratum":"s0","ticket":"t004"},{"accepted":true,"attempts":1,"cash":1,"corrected":false,"cost":1.2169,"first_cost":1.2169,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.7964108608006206,"seconds":359,"started":200,"stratum":"s1","ticket":"t005"},{"accepted":false,"attempts":3,"cash":0,"corrected":false,"cost":1.42949,"first_cost":1.42949,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.514651161252579,"seconds":250,"started":300,"stratum":"s1","ticket":"t006"},{"accepted":false,"attempts":2,"cash":0.25,"corrected":false,"cost":1.89351,"first_cost":1.89351,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.24489570857396148,"seconds":325,"started":100,"stratum":"s1","ticket":"t007"},{"accepted":true,"attempts":2,"cash":1,"corrected":false,"cost":0.63865,"first_cost":0.63865,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.662741171329354,"seconds":60,"started":200,"stratum":"s1","ticket":"t008"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.0,"seconds":60,"started":100,"stratum":"only-a","ticket":"lonely"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.0,"seconds":60,"started":100,"stratum":null,"ticket":"nostratum"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"c","quota":0.0,"seconds":60,"started":100,"stratum":"s0","ticket":"other"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.2,"first_cost":0.2,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.0,"seconds":60,"started":-1,"stratum":"s1","ticket":"neg"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.2,"first_cost":0.2,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.0,"seconds":60,"started":true,"stratum":"s0","ticket":"bool"}],true,{"ok":{"arms":{"a":{"accepted":5,"cash_committed":0.22916666666666666,"corrected":0,"cost_interval":[0.2757263261907815,2.0220296738092185],"cost_per_acceptance":1.148878,"inherited":0,"matched":5,"measured_first":5.27839,"measured_first_per_task":0.9573983333333334,"measured_per_task":0.9573983333333334,"measured_total":5.27839,"observed_acceptance":0.8333333333333333,"pending":0,"quota":0.45538371200170935,"retries":6,"seconds":151.25,"tickets":6,"unknown":0,"unknown_fraction":0.0,"unmatched":1,"unresolved_fraction":0.0},"b":{"accepted":5,"cash_committed":0.47916666666666663,"corrected":0,"cost_interval":[0,3.2612436723114477],"cost_per_acceptance":1.3940955555555556,"inherited":0,"matched":5,"measured_first":5.50735,"measured_first_per_task":1.0455716666666668,"measured_per_task":1.0455716666666668,"measured_total":5.50735,"observed_acceptance":0.75,"pending":0,"quota":0.37953517872126674,"retries":5,"seconds":151.41666666666666,"tickets":6,"unknown":0,"unknown_fraction":0.0,"unmatched":1,"unresolved_fraction":0.0}},"evidence":["bool","neg","t001","t002","t003","t004","t005","t006","t007","t008"],"matched_per_arm":4,"overlap":2,"reservation_windows":{"disjoint":{"matched_per_arm":0,"strata":0},"overlapping":{"matched_per_arm":0,"strata":0},"single_time":{"matched_per_arm":0,"strata":0},"unknown":{"matched_per_arm":4,"strata":2}},"status":"uncertain","strata":3,"unit":"USD API equivalent at frozen rates"}}],[[{"accepted":true,"attempts":3,"cash":1,"corrected":false,"cost":0.52,"first_cost":0.52,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.09413004193968255,"seconds":38,"started":100,"stratum":"s0","ticket":"t001"},{"accepted":true,"attempts":1,"cash":0.25,"corrected":false,"cost":0.1341,"first_cost":0.1341,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.06985542357461894,"seconds":223,"started":100,"stratum":"s0","ticket":"t002"},{"accepted":false,"attempts":3,"cash":0,"corrected":false,"cost":0.8,"first_cost":0.8,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.6306259157317371,"seconds":486,"started":100,"stratum":"s0","ticket":"t003"},{"accepted":false,"attempts":1,"cash":0,"corrected":false,"cost":1.42418,"first_cost":1.42418,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.04658268061775628,"seconds":500,"started":100,"stratum":"s0","ticket":"t004"},{"accepted":false,"attempts":3,"cash":1,"corrected":false,"cost":0.47,"first_cost":0.47,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.18072637992393747,"seconds":287,"started":300,"stratum":"s0","ticket":"t005"},{"accepted":true,"attempts":2,"cash":0,"corrected":false,"cost":0.88,"first_cost":0.88,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.6190095931735539,"seconds":289,"started":100,"stratum":"s0","ticket":"t006"},{"accepted":false,"attempts":1,"cash":0.25,"corrected":false,"cost":1.0366,"first_cost":1.0366,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.36158235594456634,"seconds":300,"started":151,"stratum":"s1","ticket":"t007"},{"accepted":true,"attempts":3,"cash":0.25,"corrected":false,"cost":1.2,"first_cost":1.2,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.8751374955734289,"seconds":269,"started":300,"stratum":"s1","ticket":"t008"},{"accepted":false,"attempts":2,"cash":0.25,"corrected":false,"cost":0.70081,"first_cost":0.70081,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.16496210364357322,"seconds":263,"started":100,"stratum":"s1","ticket":"t009"},{"accepted":true,"attempts":2,"cash":1,"corrected":false,"cost":0.2704,"first_cost":0.2704,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.573025940277384,"seconds":392,"started":100,"stratum":"s1","ticket":"t010"},{"accepted":false,"attempts":2,"cash":0,"corrected":false,"cost":0.543,"first_cost":0.543,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.9446810951079374,"seconds":36,"started":151,"stratum":"s1","ticket":"t011"},{"accepted":true,"attempts":2,"cash":1,"corrected":false,"cost":1.1,"first_cost":1.1,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.9930959394666341,"seconds":332,"started":300,"stratum":"s1","ticket":"t012"},{"accepted":false,"attempts":3,"cash":0.25,"corrected":false,"cost":0.4627,"first_cost":0.4627,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.355464109540346,"seconds":12,"started":300,"stratum":"s2","ticket":"t013"},{"accepted":true,"attempts":2,"cash":1,"corrected":false,"cost":0.2,"first_cost":0.2,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.24761483369691428,"seconds":67,"started":300,"stratum":"s2","ticket":"t014"},{"accepted":true,"attempts":1,"cash":1,"corrected":false,"cost":1.3794,"first_cost":1.3794,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.27783913078445066,"seconds":206,"started":152,"stratum":"s2","ticket":"t015"},{"accepted":true,"attempts":1,"cash":1,"corrected":false,"cost":1.23796,"first_cost":1.23796,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.884192827198217,"seconds":184,"started":152,"stratum":"s2","ticket":"t016"},{"accepted":true,"attempts":1,"cash":0.25,"corrected":false,"cost":0.27,"first_cost":0.27,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.8310935615682863,"seconds":7,"started":200,"stratum":"s2","ticket":"t017"},{"accepted":true,"attempts":1,"cash":1,"corrected":false,"cost":0.4,"first_cost":0.4,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.31861168111188654,"seconds":313,"started":300,"stratum":"s2","ticket":"t018"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.0,"seconds":60,"started":100,"stratum":"only-a","ticket":"lonely"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.0,"seconds":60,"started":100,"stratum":null,"ticket":"nostratum"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"c","quota":0.0,"seconds":60,"started":100,"stratum":"s0","ticket":"other"}],false,{"ok":{"arms":{"a":{"accepted":6,"cash_committed":0.4722222222222222,"corrected":0,"cost_interval":[0.2931549967015208,2.280289003298479],"cost_per_acceptance":1.286722,"inherited":0,"matched":9,"measured_first":6.93361,"measured_first_per_task":0.7148455555555555,"measured_per_task":0.7148455555555555,"measured_total":6.93361,"observed_acceptance":0.5555555555555556,"pending":0,"quota":0.34191237893659093,"retries":10,"seconds":207.11111111111111,"tickets":10,"unknown":0,"unknown_fraction":0.0,"unmatched":1,"unresolved_fraction":0.0},"b":{"accepted":7,"cash_committed":0.5833333333333334,"corrected":0,"cost_interval":[0.40777231350910725,1.7907410198242264],"cost_per_acceptance":1.0992566666666668,"inherited":0,"matched":9,"measured_first":7.09554,"measured_first_per_task":0.7328377777777778,"measured_per_task":0.7328377777777778,"measured_total":7.09554,"observed_acceptance":0.6666666666666666,"pending":0,"quota":0.5990021887161769,"retries":6,"seconds":260.0,"tickets":10,"unknown":0,"unknown_fraction":0.0,"unmatched":1,"unresolved_fraction":0.0}},"evidence":["t001","t002","t003","t004","t005","t006","t007","t008","t009","t010","t011","t012","t013","t014","t015","t016","t017","t018"],"matched_per_arm":9,"overlap":3,"status":"uncertain","strata":4,"unit":"USD API equivalent at frozen rates"}}],[[{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.1,"first_cost":0.1,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.0,"seconds":60,"started":100,"stratum":"s0","ticket":"x"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.2,"first_cost":0.2,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.0,"seconds":60,"started":100,"stratum":"s1","ticket":"y"}],true,{"error":"same_method"}]],"episodes":[[[{"at":200,"comparable":"c1","coverage":"reported","debit":{"cash":0,"quota":0.5,"seconds":10},"equivalent":0.25,"profile":"b","profile_revision":1,"project":"demo","ticket":"t1","ticket_revision":2,"usage":{"in":10,"out":5}},{"at":100,"choice_evaluation":"ev1","comparable":"c1","coverage":"reported","debit":{"cash":0,"quota":0.5,"seconds":10},"equivalent":0.1,"peers":{"a":1,"b":1},"profile":"a","profile_revision":1,"project":"demo","settings":{"x":{"status":"default"}},"slot_elapsed":30,"stratum":"s1","ticket":"t1","ticket_revision":1,"usage":{"in":3}},{"at":300,"comparable":"c1","coverage":"reported","debit":{"cash":0,"quota":0.5,"seconds":5.5},"equivalent":0.125,"profile":"b","profile_revision":1,"project":"demo","ticket":"t1","ticket_revision":3},{"at":150,"comparable":"c1","coverage":"reported","debit":{"cash":0,"quota":0.5,"seconds":10},"profile":"a","profile_revision":1,"project":"demo","stratum":"s1","ticket":"t2","ticket_revision":1,"unused_claim":true},{"at":160,"comparable":"c1","coverage":"estimated","debit":{"cash":0,"quota":0.5,"seconds":10},"equivalent":1,"profile":"b","profile_revision":1,"project":"demo","settings":{"x":{"status":"proposed"}},"stratum":"s2","ticket":"t3","ticket_revision":1},{"at":170,"comparable":"c1","coverage":"reported","debit":{"cash":0,"quota":0.5,"seconds":10},"equivalent":0.3,"profile":"a","profile_revision":1,"project":"demo","stratum":"s2","ticket":"t4","ticket_revision":1,"unpriced":true,"unused_claim":0},{"at":180,"comparable":"c1","coverage":"reported","debit":{"cash":0,"quota":0.5,"seconds":10},"equivalent":0.3,"profile":"a","profile_revision":1,"project":"demo","settings":{},"stratum":"s3","ticket":"t5","ticket_revision":1},{"at":190,"comparable":"c1","coverage":"reported","debit":{"cash":0,"quota":0.5,"seconds":10},"profile":"b","profile_revision":1,"project":"demo","stratum":"s3","ticket":"t6","ticket_revision":1,"unused_claim":null},{"at":140,"comparable":"c1","coverage":"reported","debit":{"cash":0,"quota":0.5,"seconds":10},"equivalent":0.5,"profile":"c","profile_revision":1,"project":"demo","ticket":"t2","ticket_revision":0}],{"t1":{"state":"completed"},"t2":{"state":"ready"},"t3":{"state":"cancelled"},"t4":{"review_target":"x","state":"completed"},"t5":{"state":"completed"},"t6":{"state":"suspended"}},["t5"],[null,"t6"],{"ok":[{"accepted":true,"attempts":3,"cash":0,"choice":"ev1","comparable":"c1","confirmed":true,"corrected":false,"cost":0.475,"first_cost":0.1,"inherited":true,"known":true,"peers":{"a":1,"b":1},"pending":false,"profile":"a","quota":1.5,"repairs":{"b":0.375},"revision":1,"revisions":[["a",1],["b",1],["b",1]],"seconds":25.5,"sequence":["a","b","b"],"slot":30,"started":100,"stratum":"s1","ticket":"t1","tokens":18,"unused":false},{"accepted":false,"attempts":2,"cash":0,"choice":null,"comparable":"c1","confirmed":false,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":true,"known":true,"peers":null,"pending":true,"profile":"c","quota":1.0,"repairs":{"a":0.0},"revision":1,"revisions":[["c",1],["a",1]],"seconds":20,"sequence":["c","a"],"slot":null,"started":140,"stratum":null,"ticket":"t2","tokens":0,"unused":false},{"accepted":false,"attempts":1,"cash":0,"choice":null,"comparable":"c1","confirmed":false,"corrected":false,"cost":1,"first_cost":1,"inherited":false,"known":false,"peers":null,"pending":false,"profile":"b","quota":0.5,"repairs":{},"revision":1,"revisions":[["b",1]],"seconds":10,"sequence":["b"],"slot":null,"started":160,"stratum":"s2","ticket":"t3","tokens":0,"unused":false},{"accepted":false,"attempts":1,"cash":0,"choice":null,"comparable":"c1","confirmed":false,"corrected":false,"cost":0.3,"first_cost":0.3,"inherited":false,"known":false,"peers":null,"pending":true,"profile":"a","quota":0.5,"repairs":{},"revision":1,"revisions":[["a",1]],"seconds":10,"sequence":["a"],"slot":null,"started":170,"stratum":null,"ticket":"t4","tokens":0,"unused":0},{"accepted":false,"attempts":1,"cash":0,"choice":null,"comparable":"c1","confirmed":false,"corrected":true,"cost":0.3,"first_cost":0.3,"inherited":false,"known":true,"peers":null,"pending":false,"profile":"a","quota":0.5,"repairs":{},"revision":1,"revisions":[["a",1]],"seconds":10,"sequence":["a"],"slot":null,"started":180,"stratum":"s3","ticket":"t5","tokens":0,"unused":false},{"accepted":false,"attempts":1,"cash":0,"choice":null,"comparable":"c1","confirmed":false,"corrected":true,"cost":0,"first_cost":0,"inherited":false,"known":true,"peers":null,"pending":false,"profile":"b","quota":0.5,"repairs":{},"revision":1,"revisions":[["b",1]],"seconds":10,"sequence":["b"],"slot":null,"started":190,"stratum":"s3","ticket":"t6","tokens":0,"unused":null}]}],[[{"at":200,"comparable":"c1","coverage":"reported","debit":{"cash":0,"quota":0.5,"seconds":10},"equivalent":0.25,"profile":"b","profile_revision":1,"project":"demo","ticket":"t1","ticket_revision":2,"usage":{"in":10,"out":5}},{"at":100,"choice_evaluation":"ev1","comparable":"c1","coverage":"reported","debit":{"cash":0,"quota":0.5,"seconds":10},"equivalent":0.1,"peers":{"a":1,"b":1},"profile":"a","profile_revision":1,"project":"demo","settings":{"x":{"status":"default"}},"slot_elapsed":30,"stratum":"s1","ticket":"t1","ticket_revision":1,"usage":{"in":3}},{"at":300,"comparable":"c1","coverage":"reported","debit":{"cash":0,"quota":0.5,"seconds":5.5},"equivalent":0.125,"profile":"b","profile_revision":1,"project":"demo","ticket":"t1","ticket_revision":3},{"at":150,"comparable":"c1","coverage":"reported","debit":{"cash":0,"quota":0.5,"seconds":10},"profile":"a","profile_revision":1,"project":"demo","stratum":"s1","ticket":"t2","ticket_revision":1,"unused_claim":true},{"at":160,"comparable":"c1","coverage":"estimated","debit":{"cash":0,"quota":0.5,"seconds":10},"equivalent":1,"profile":"b","profile_revision":1,"project":"demo","settings":{"x":{"status":"proposed"}},"stratum":"s2","ticket":"t3","ticket_revision":1},{"at":170,"comparable":"c1","coverage":"reported","debit":{"cash":0,"quota":0.5,"seconds":10},"equivalent":0.3,"profile":"a","profile_revision":1,"project":"demo","stratum":"s2","ticket":"t4","ticket_revision":1,"unpriced":true,"unused_claim":0},{"at":180,"comparable":"c1","coverage":"reported","debit":{"cash":0,"quota":0.5,"seconds":10},"equivalent":0.3,"profile":"a","profile_revision":1,"project":"demo","settings":{},"stratum":"s3","ticket":"t5","ticket_revision":1},{"at":190,"comparable":"c1","coverage":"reported","debit":{"cash":0,"quota":0.5,"seconds":10},"profile":"b","profile_revision":1,"project":"demo","stratum":"s3","ticket":"t6","ticket_revision":1,"unused_claim":null},{"at":140,"comparable":"c1","coverage":"reported","debit":{"cash":0,"quota":0.5,"seconds":10},"equivalent":0.5,"profile":"c","profile_revision":1,"project":"demo","ticket":"t2","ticket_revision":0}],{"t1":{"state":"completed"}},[],[],{"raised":"KeyError"}]],"matched":[[[{"accepted":true,"attempts":2,"cash":0,"corrected":false,"cost":0.4,"first_cost":0.4,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.06651509567958991,"seconds":80,"started":150,"stratum":"s0","ticket":"t001"},{"accepted":true,"attempts":2,"cash":1,"corrected":false,"cost":0.847,"first_cost":0.847,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.5366800081748135,"seconds":114,"started":100,"stratum":"s0","ticket":"t002"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"a","quota":0.0,"seconds":60,"started":100,"stratum":"only-a","ticket":"lonely"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"b","quota":0.0,"seconds":60,"started":100,"stratum":null,"ticket":"nostratum"},{"accepted":true,"attempts":1,"cash":0,"corrected":false,"cost":0.5,"first_cost":0.5,"inherited":false,"known":true,"pending":false,"profile":"c","quota":0.0,"seconds":60,"started":100,"stratum":"s0","ticket":"other"}],["a","b","c"],{"ok":{"arms":{"a":{"accepted":2,"cash_committed":0.0,"corrected":0,"cost_interval":null,"cost_per_acceptance":0.4,"inherited":0,"matched":1,"measured_first":0.9,"measured_first_per_task":0.4,"measured_per_task":0.4,"measured_total":0.9,"observed_acceptance":1.0,"pending":0,"quota":0.06651509567958991,"retries":1,"seconds":80.0,"tickets":2,"unknown":0,"unknown_fraction":0.0,"unmatched":1,"unresolved_fraction":0.0},"b":{"accepted":2,"cash_committed":1.0,"corrected":0,"cost_interval":null,"cost_per_acceptance":0.847,"inherited":0,"matched":1,"measured_first":1.347,"measured_first_per_task":0.847,"measured_per_task":0.847,"measured_total":1.347,"observed_acceptance":1.0,"pending":0,"quota":0.5366800081748135,"retries":1,"seconds":114.0,"tickets":2,"unknown":0,"unknown_fraction":0.0,"unmatched":1,"unresolved_fraction":0.0},"c":{"accepted":1,"cash_committed":0.0,"corrected":0,"cost_interval":null,"cost_per_acceptance":0.5,"inherited":0,"matched":1,"measured_first":0.5,"measured_first_per_task":0.5,"measured_per_task":0.5,"measured_total":0.5,"observed_acceptance":1.0,"pending":0,"quota":0.0,"retries":0,"seconds":60.0,"tickets":1,"unknown":0,"unknown_fraction":0.0,"unmatched":0,"unresolved_fraction":0.0}},"evidence":["other","t001","t002"],"matched_per_arm":1,"overlap":1,"reservation_windows":{"disjoint":{"matched_per_arm":1,"strata":1},"overlapping":{"matched_per_arm":0,"strata":0},"single_time":{"matched_per_arm":0,"strata":0},"unknown":{"matched_per_arm":0,"strata":0}},"strata":2,"unit":"USD API equivalent at frozen rates"}}]],"time_floors":[[[{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":30,"started":100,"ticket":"fast01"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":31,"started":110,"ticket":"fast02"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":32,"started":120,"ticket":"fast03"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":33,"started":130,"ticket":"fast04"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":29,"started":140,"ticket":"fast05"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":90,"started":100,"ticket":"slow06"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.3,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":95,"started":110,"ticket":"slow07"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":100,"started":120,"ticket":"slow08"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.3,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":92,"started":130,"ticket":"slow09"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":97,"started":140,"ticket":"slow10"}],{"fast":{"expected_seconds":40,"rev":1},"slow":{"expected_seconds":50,"rev":2}},{"ok":{"slow":{"baseline":{"cutoff":140,"error":2.5,"estimate":31.5,"held_out":1,"prior":40,"prior_error":11,"range":[29,33],"training":4},"evidence":"43f0addb7eea6ff3b1facd2518929d8824bf6a4802aac932d243db33cb334b7e","floor":102.0,"observed":{"cutoff":140,"error":3.5,"estimate":93.5,"held_out":1,"prior":50,"prior_error":47,"range":[90,100],"training":4},"reference":"fast"}}}],[[{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"mid":3,"slow":2},"profile":"fast","quota":0.05,"slot":30,"started":100,"ticket":"fast01"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"mid":3,"slow":2},"profile":"fast","quota":0.05,"slot":31.5,"started":110,"ticket":"fast02"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"mid":3,"slow":2},"profile":"fast","quota":0.05,"slot":32,"started":120,"ticket":"fast03"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"mid":3,"slow":2},"profile":"fast","quota":0.05,"slot":33,"started":130,"ticket":"fast04"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"mid":3,"slow":2},"profile":"fast","quota":0.05,"slot":29,"started":140,"ticket":"fast05"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"mid":3,"slow":2},"profile":"slow","quota":0.1,"slot":90,"started":100,"ticket":"slow06"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"mid":3,"slow":2},"profile":"slow","quota":0.1,"slot":95,"started":110,"ticket":"slow07"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"mid":3,"slow":2},"profile":"slow","quota":0.1,"slot":100,"started":120,"ticket":"slow08"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"mid":3,"slow":2},"profile":"slow","quota":0.1,"slot":92,"started":130,"ticket":"slow09"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"mid":3,"slow":2},"profile":"slow","quota":0.1,"slot":97,"started":140,"ticket":"slow10"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"mid":3,"slow":2},"profile":"slow","quota":0.1,"slot":99,"started":150,"ticket":"slow11"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.15,"known":true,"peers":{"fast":1,"mid":3,"slow":2},"profile":"mid","quota":0.07,"slot":70,"started":100,"ticket":"mid12"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.15,"known":true,"peers":{"fast":1,"mid":3,"slow":2},"profile":"mid","quota":0.07,"slot":71,"started":110,"ticket":"mid13"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.15,"known":true,"peers":{"fast":1,"mid":3,"slow":2},"profile":"mid","quota":0.07,"slot":72,"started":120,"ticket":"mid14"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.15,"known":true,"peers":{"fast":1,"mid":3,"slow":2},"profile":"mid","quota":0.07,"slot":73,"started":130,"ticket":"mid15"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.15,"known":true,"peers":{"fast":1,"mid":3,"slow":2},"profile":"mid","quota":0.07,"slot":74,"started":140,"ticket":"mid16"}],{"fast":{"expected_seconds":40.5,"rev":1},"mid":{"expected_seconds":70,"rev":3},"slow":{"rev":2}},{"ok":{"slow":{"baseline":{"cutoff":140,"error":2.75,"estimate":31.75,"held_out":1,"prior":40.5,"prior_error":11.5,"range":[29,33],"training":4},"evidence":"a0258fda27ef2fed41aff3c8d4bb3420d52ed280aafade0465c96dbfe825744f","floor":102.25,"observed":{"cutoff":140,"error":4.5,"estimate":93.5,"held_out":2,"prior":60,"prior_error":38,"range":[90,100],"training":4},"reference":"fast"}}}],[[{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":30,"started":100,"ticket":"fast01"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":31,"started":110,"ticket":"fast02"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":32,"started":120,"ticket":"fast03"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":90,"started":100,"ticket":"slow04"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":95,"started":110,"ticket":"slow05"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":100,"started":120,"ticket":"slow06"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":92,"started":130,"ticket":"slow07"}],{"fast":{"rev":1},"slow":{"rev":2}},{"ok":{}}],[[{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":30,"started":100,"ticket":"fast01"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":31,"started":110,"ticket":"fast02"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":32,"started":120,"ticket":"fast03"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":33,"started":130,"ticket":"fast04"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":90,"started":100,"ticket":"slow05"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":95,"started":110,"ticket":"slow06"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":100,"started":120,"ticket":"slow07"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":92,"started":130,"ticket":"slow08"}],{"fast":{"quality":0.5,"rev":1},"slow":{"quality":0.9,"rev":2}},{"ok":{}}],[[{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.3,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":30,"started":100,"ticket":"fast01"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.3,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":31,"started":110,"ticket":"fast02"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.3,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":32,"started":120,"ticket":"fast03"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.3,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":33,"started":130,"ticket":"fast04"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.3,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":29,"started":140,"ticket":"fast05"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":90,"started":100,"ticket":"slow06"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.3,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":95,"started":110,"ticket":"slow07"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":100,"started":120,"ticket":"slow08"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.3,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":92,"started":130,"ticket":"slow09"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":97,"started":140,"ticket":"slow10"}],{"fast":{"expected_seconds":40,"rev":1},"slow":{"expected_seconds":50,"rev":2}},{"ok":{}}],[[{"accepted":true,"attempts":2,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":30,"started":100,"ticket":"fast01"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":31,"started":110,"ticket":"fast02"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":32,"started":120,"ticket":"fast03"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":33,"started":130,"ticket":"fast04"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":29,"started":140,"ticket":"fast05"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":90,"started":100,"ticket":"slow06"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.3,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":95,"started":110,"ticket":"slow07"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":100,"started":120,"ticket":"slow08"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.3,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":92,"started":130,"ticket":"slow09"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":97,"started":140,"ticket":"slow10"}],{"fast":{"expected_seconds":40,"rev":1},"slow":{"expected_seconds":50,"rev":2}},{"ok":{}}],[[{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"ghost","quota":0.05,"slot":30,"started":100,"ticket":"fast01"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":31,"started":110,"ticket":"fast02"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":32,"started":120,"ticket":"fast03"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":33,"started":130,"ticket":"fast04"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":29,"started":140,"ticket":"fast05"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":90,"started":100,"ticket":"slow06"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.3,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":95,"started":110,"ticket":"slow07"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":100,"started":120,"ticket":"slow08"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.3,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":92,"started":130,"ticket":"slow09"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":97,"started":140,"ticket":"slow10"}],{"fast":{"expected_seconds":40,"rev":1},"slow":{"expected_seconds":50,"rev":2}},{"raised":"KeyError"}],[[{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":30,"started":100,"ticket":"fast01"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":31,"started":110,"ticket":"fast02"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":32,"started":120,"ticket":"fast03"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":33,"started":130,"ticket":"fast04"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.1,"known":true,"peers":{"fast":1,"slow":2},"profile":"fast","quota":0.05,"slot":29,"started":140,"ticket":"fast05"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":90,"started":100,"ticket":"slow06"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.3,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":95,"started":110,"ticket":"slow07"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":100,"started":120,"ticket":"slow08"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.3,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":92,"started":130,"ticket":"slow09"},{"accepted":true,"attempts":1,"cash":0,"confirmed":true,"cost":0.2,"known":true,"peers":{"fast":1,"slow":2},"profile":"slow","quota":0.1,"slot":97,"started":140,"ticket":"slow10"}],{},{"raised":"ValueError"}]]}"#;
}
