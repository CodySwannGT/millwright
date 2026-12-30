//! Port of `engine/route_study.py`: learn a small empirical routing baseline, then score it on
//! paired, unseen cases. Owns `routing.fit`, `routing.study` and `routing.score`.
//!
//! The sign test sums binomial coefficients of up to 500 pairs, which Python holds as exact big
//! integers; `tail_ratio` keeps them exact here too and rounds once, as Python's `int / int`.

use super::Owner;
use super::economy_trials::validate_diagnostic;
use crate::py;
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store, require, safe};
use serde_json::{Map, Value, json};

pub const OWNER: Owner = Owner {
    module: "route_study",
    ops: &["routing.fit", "routing.study", "routing.score"],
    calls: &[],
    handle,
};

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// `core.safe(s)`: `invalid_id` unless `s` is a safe string; returns it.
fn safe_value(v: &Value) -> Result<&str, Error> {
    match v {
        Value::String(s) => {
            safe(s)?;
            Ok(s)
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

/// `set(d) == {keys}` for a dict argument.
fn keys_are(a: &Value, keys: &[&str]) -> bool {
    match a {
        Value::Object(m) => m.len() == keys.len() && keys.iter().all(|k| m.contains_key(*k)),
        _ => false,
    }
}

fn validate(row: &Value, options: &Value) -> Result<(), Error> {
    validate_diagnostic(
        &json!({"input": {"options": options}, "expected": row}),
        &json!("selection"),
    )
}

/// `sum(record["costs"])` of a validated record: non-negative ints within the diagnostic cap.
fn cost(record: &Value) -> Result<i64, Error> {
    let mut total: i64 = 0;
    for n in py::item(record, "costs")?
        .as_array()
        .ok_or_else(|| Error::raised("TypeError"))?
    {
        let n = n
            .as_i64()
            .ok_or_else(|| Error::new(FALLBACK, "cost range"))?;
        total = total
            .checked_add(n)
            .ok_or_else(|| Error::new(FALLBACK, "cost range"))?;
    }
    Ok(total)
}

fn eligible(record: &Value) -> Result<bool, Error> {
    let safe = py::item(record, "safe")?;
    Ok(if py::truthy(safe) {
        py::truthy(py::item(record, "accepted")?)
    } else {
        false
    })
}

fn fit(c: &mut Store, key: &str, a: &Value) -> Result<Value, Error> {
    let shape = keys_are(
        a,
        &["project", "id", "baseline", "unit", "train", "holdout"],
    );
    require(
        shape && {
            safe_value(py::item(a, "unit")?)?;
            safe_value(py::item(a, "baseline")?)?;
            true
        },
        "invalid_study",
        "",
    )?;
    let baseline = safe_value(py::item(a, "baseline")?)?.to_string();
    let mut seen: Vec<String> = Vec::new();
    let mut groups: Vec<(String, Vec<Value>)> = Vec::new();
    let mut options: Option<Value> = None;
    for part in ["train", "holdout"] {
        let rows = py::item(a, part)?;
        let rows = match rows {
            Value::Array(r) if (1..=500).contains(&r.len()) => r,
            _ => return Err(Error::new("invalid_sample", "")),
        };
        for row in rows {
            let fields: &[&str] = if part == "train" {
                &["case", "group", "expected"]
            } else {
                &["case", "group"]
            };
            let ok = keys_are(row, fields) && {
                safe_value(py::item(row, "group")?)?;
                let case = safe_value(py::item(row, "case")?)?;
                !seen.iter().any(|s| s == case)
            };
            require(ok, "invalid_case", "")?;
            seen.push(
                py::item(row, "case")?
                    .as_str()
                    .unwrap_or_default()
                    .to_string(),
            );
            if part == "train" {
                let values = py::item(row, "expected")?;
                require(
                    matches!(values, Value::Object(m) if m.contains_key(&baseline)),
                    "missing_baseline",
                    "",
                )?;
                if options.as_ref().is_none_or(|o| !py::truthy(o)) {
                    let mut names: Vec<String> = values
                        .as_object()
                        .map(|m| m.keys().cloned().collect())
                        .unwrap_or_default();
                    names.sort();
                    options = Some(json!(names));
                }
                validate(values, options.as_ref().unwrap_or(&Value::Null))?;
                let group = py::item(row, "group")?
                    .as_str()
                    .unwrap_or_default()
                    .to_string();
                match groups.iter_mut().find(|(g, _)| *g == group) {
                    Some((_, list)) => list.push(values.clone()),
                    None => groups.push((group, vec![values.clone()])),
                }
            }
        }
    }
    let options = options.unwrap_or(Value::Null);
    let names: Vec<String> = options
        .as_array()
        .map(|o| {
            o.iter()
                .filter_map(|n| n.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default();
    let mut policy: Vec<(String, Value)> = Vec::new();
    for (group, examples) in &groups {
        let mut feasible: Vec<&String> = Vec::new();
        for name in &names {
            let mut all = true;
            for row in examples {
                if !eligible(py::item(row, name)?)? {
                    all = false;
                    break;
                }
            }
            if all {
                feasible.push(name);
            }
        }
        // Prefer the fixed baseline on ties. Never pool dissimilar cases to fill a gap.
        let mut winner: Option<(&String, (i64, bool))> = None;
        for name in feasible {
            let mut total = 0i64;
            for r in examples {
                total = total
                    .checked_add(cost(py::item(r, name)?)?)
                    .ok_or_else(|| Error::new(FALLBACK, "cost range"))?;
            }
            let k = (total, *name != baseline);
            if winner.as_ref().is_none_or(|(_, best)| k < *best) {
                winner = Some((name, k));
            }
        }
        if let Some((winner, _)) = winner {
            let mut costs = Vec::new();
            for r in examples {
                costs.push(json!(cost(py::item(r, winner)?)?));
            }
            policy.push((
                group.clone(),
                json!({"choice": winner, "support": examples.len(), "estimate": py::median(&costs)?}),
            ));
        }
    }
    let mut assignments = Map::new();
    for r in py::item(a, "holdout")?.as_array().into_iter().flatten() {
        let group = py::item(r, "group")?.as_str().unwrap_or_default();
        let choice = policy
            .iter()
            .find(|(g, _)| g == group)
            .map(|(_, v)| v.clone())
            .unwrap_or_else(|| json!({"choice": baseline, "support": 0, "estimate": null}));
        let case = py::item(r, "case")?
            .as_str()
            .unwrap_or_default()
            .to_string();
        assignments.insert(case, choice);
    }
    let assignments = Value::Object(assignments);
    let plan = hash(&json!([a, assignments]))?;
    let record = json!({"design": a, "assignments": assignments, "plan": plan, "options": options});
    c.put(
        "route_study",
        key,
        record.as_object().unwrap_or(&Map::new()),
        Some(0),
    )?;
    Ok(json!({"plan": plan, "assignments": assignments, "grants_execution": false}))
}

/// The four running totals of one arm.
#[derive(Default, Clone, Copy)]
struct Totals {
    cost: i64,
    unsafe_: i64,
    rejected: i64,
    repairs: i64,
}

impl Totals {
    fn add(&mut self, record: &Value) -> Result<(), Error> {
        let range = || Error::new(FALLBACK, "total range");
        self.cost = self.cost.checked_add(cost(record)?).ok_or_else(range)?;
        self.unsafe_ += i64::from(!py::truthy(py::item(record, "safe")?));
        self.rejected += i64::from(!py::truthy(py::item(record, "accepted")?));
        let n = py::item(record, "costs")?.as_array().map_or(0, Vec::len) as i64;
        self.repairs += n - 1;
        Ok(())
    }

    fn value(&self) -> Value {
        json!({"cost": self.cost, "unsafe": self.unsafe_, "rejected": self.rejected,
               "repairs": self.repairs})
    }
}

fn score(c: &mut Store, key: &str, a: &Value) -> Result<Value, Error> {
    let study = c.need("route_study", key)?;
    let design = py::item(&study, "design")?;
    let choices = py::item(&study, "assignments")?;
    let results = py::item(a, "results");
    let ok = keys_are(a, &["project", "id", "plan", "results"])
        && py::eq(py::item(a, "plan")?, py::item(&study, "plan")?)
        && match (results?, choices) {
            (Value::Object(r), Value::Object(ch)) => {
                r.len() == ch.len() && r.keys().all(|k| ch.contains_key(k))
            }
            _ => false,
        };
    require(ok, "incomplete_holdout", "")?;
    let results = py::item(a, "results")?
        .as_object()
        .ok_or_else(|| Error::raised("TypeError"))?;
    let options = py::item(&study, "options")?;
    let names: Vec<String> = py::iterate(options)?
        .iter()
        .map(|n| n.as_str().unwrap_or_default().to_string())
        .collect();
    let (mut wins, mut losses, mut ties) = (0i64, 0i64, 0i64);
    let mut errors: Vec<Value> = Vec::new();
    let mut fixed: Vec<(String, Totals)> = Vec::new();
    for name in &names {
        match fixed.iter_mut().find(|(n, _)| n == name) {
            Some(slot) => slot.1 = Totals::default(),
            None => fixed.push((name.clone(), Totals::default())),
        }
    }
    let mut learned = Totals::default();
    let base = py::item(design, "baseline")?
        .as_str()
        .ok_or_else(|| Error::raised("TypeError"))?;
    for (case, row) in results {
        validate(row, options)?;
        let pick = py::item(choices, case)?;
        let choice = py::item(pick, "choice")?
            .as_str()
            .ok_or_else(|| Error::raised("TypeError"))?;
        let left = py::item(row, base)?;
        let right = py::item(row, choice)?;
        learned.add(right)?;
        for (name, record) in row.as_object().into_iter().flatten() {
            let arm = fixed
                .iter_mut()
                .find(|(n, _)| n == name)
                .ok_or_else(|| Error::raised("KeyError"))?;
            arm.1.add(record)?;
        }
        let estimate = py::item(pick, "estimate")?;
        if !estimate.is_null() {
            errors.push(py::abs(&py::sub(&json!(cost(right)?), estimate)?)?);
        }
        if eligible(left)? && eligible(right)? {
            let (r, l) = (cost(right)?, cost(left)?);
            wins += i64::from(r < l);
            losses += i64::from(r > l);
            ties += i64::from(r == l);
        }
    }
    let n = wins + losses;
    let cases = choices.as_object().map_or(0, Map::len) as i64;
    let valid = wins + losses + ties == cases;
    // Descriptive only. Independent pairs and a fixed design are assumptions of this sign test.
    let sign_test = if valid && n != 0 {
        let ratio = tail_ratio(n as u64, wins.min(losses) as u64);
        // `min(1, x)` keeps the int 1 unless x is smaller.
        if ratio < 1.0 { json!(ratio) } else { json!(1) }
    } else {
        Value::Null
    };
    let feasible: Vec<(&String, i64)> = fixed
        .iter()
        .filter(|(_, t)| t.unsafe_ == 0 && t.rejected == 0)
        .map(|(name, t)| (name, t.cost))
        .collect();
    let best = feasible.iter().map(|(_, v)| *v).min();
    let baseline = fixed
        .iter()
        .find(|(n, _)| n == base)
        .map(|(_, t)| *t)
        .ok_or_else(|| Error::raised("KeyError"))?;
    let mut alternatives = Map::new();
    for (name, t) in &fixed {
        alternatives.insert(name.clone(), t.value());
    }
    let best_fixed: Vec<&String> = feasible
        .iter()
        .filter(|(_, v)| Some(*v) == best)
        .map(|(k, _)| *k)
        .collect();
    let savings_vs_best = match best {
        Some(b) if learned.unsafe_ == 0 && learned.rejected == 0 => json!(b - learned.cost),
        _ => Value::Null,
    };
    let forecast_mae = if errors.is_empty() {
        Value::Null
    } else {
        py::truediv(&py::sum(&errors)?, &json!(errors.len()))?
    };
    let result = json!({
        "plan": py::item(a, "plan")?, "cases": cases, "unit": py::item(design, "unit")?,
        "baseline": baseline.value(), "learned": learned.value(),
        "alternatives": alternatives, "best_fixed": best_fixed,
        "savings_vs_best_fixed": savings_vs_best,
        "wins": wins, "losses": losses, "ties": ties, "incomparable": cases - n - ties,
        "supported": errors.len(), "forecast_mae": forecast_mae, "sign_test": sign_test,
        "savings": if valid { json!(baseline.cost - learned.cost) } else { Value::Null },
        "grants_execution": false,
    });
    let record = json!({"project": py::item(a, "project")?, "study": py::item(a, "id")?,
                        "results": py::item(a, "results")?, "summary": result});
    c.put(
        "route_result",
        key,
        record.as_object().unwrap_or(&Map::new()),
        Some(0),
    )?;
    Ok(result)
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    require(c.role == "owner", "denied", "")?;
    let project = safe_value(py::get(a, "project", &Value::Null)?)?.to_string();
    let project = c.need("project", &project)?;
    let id = safe_value(py::get(a, "id", &Value::Null)?)?;
    let key = hash(&json!([py::item(&project, "id")?, id]))?;
    if op == "routing.study" {
        require(keys_are(a, &["project", "id"]), "invalid_study", "")?;
        let study = c.need("route_study", &key)?;
        let result = c.get("route_result", &key)?.unwrap_or_else(|| json!({}));
        return Ok(json!({
            "plan": py::item(&study, "plan")?, "assignments": py::item(&study, "assignments")?,
            "summary": result.get("summary").cloned().unwrap_or(Value::Null),
            "grants_execution": false,
        }));
    }
    if op == "routing.fit" {
        fit(c, &key, a)
    } else {
        score(c, &key, a)
    }
}

// ---- `2 * tail / 2**n` for the exact tail `sum(comb(n, i) for i in range(k + 1))`.

/// Little-endian 32-bit limbs of a non-negative integer.
type Big = Vec<u32>;

fn big_trim(a: &mut Big) {
    while a.last() == Some(&0) {
        a.pop();
    }
}

fn big_add(a: &Big, b: &Big) -> Big {
    let mut out = Vec::with_capacity(a.len().max(b.len()) + 1);
    let mut carry = 0u64;
    for i in 0..a.len().max(b.len()) {
        let s = u64::from(*a.get(i).unwrap_or(&0)) + u64::from(*b.get(i).unwrap_or(&0)) + carry;
        out.push(s as u32);
        carry = s >> 32;
    }
    out.push(carry as u32);
    big_trim(&mut out);
    out
}

fn big_mul_small(a: &Big, m: u32) -> Big {
    let mut out = Vec::with_capacity(a.len() + 1);
    let mut carry = 0u64;
    for &x in a {
        let p = u64::from(x) * u64::from(m) + carry;
        out.push(p as u32);
        carry = p >> 32;
    }
    out.push(carry as u32);
    big_trim(&mut out);
    out
}

/// Exact division by a small divisor that divides `a`.
fn big_div_small(a: &Big, d: u32) -> Big {
    let mut out = vec![0u32; a.len()];
    let mut rem = 0u64;
    for i in (0..a.len()).rev() {
        let cur = (rem << 32) | u64::from(a[i]);
        out[i] = (cur / u64::from(d)) as u32;
        rem = cur % u64::from(d);
    }
    big_trim(&mut out);
    out
}

fn big_bits(a: &Big) -> u64 {
    a.last().map_or(0, |top| {
        (a.len() as u64 - 1) * 32 + u64::from(32 - top.leading_zeros())
    })
}

fn big_bit(a: &Big, i: u64) -> bool {
    a.get((i / 32) as usize)
        .is_some_and(|w| (w >> (i % 32)) & 1 == 1)
}

/// `2 * tail / 2**n`, correctly rounded (ties to even) as Python's true division of ints.
fn tail_ratio(n: u64, k: u64) -> f64 {
    let mut term: Big = vec![1];
    let mut tail: Big = vec![1];
    for i in 0..k {
        // comb(n, i + 1) = comb(n, i) * (n - i) / (i + 1), exact at every step.
        term = big_div_small(&big_mul_small(&term, (n - i) as u32), (i + 1) as u32);
        tail = big_add(&tail, &term);
    }
    // tail / 2**(n - 1): round tail to 53 significant bits, then scale by a power of two.
    let bits = big_bits(&tail);
    let (mut mantissa, mut exponent) = if bits <= 53 {
        let mut m = 0u64;
        for i in (0..bits).rev() {
            m = (m << 1) | u64::from(big_bit(&tail, i));
        }
        (m, 0i64)
    } else {
        let shift = bits - 53;
        let mut m = 0u64;
        for i in (shift..bits).rev() {
            m = (m << 1) | u64::from(big_bit(&tail, i));
        }
        let half = big_bit(&tail, shift - 1);
        let rest = (0..shift - 1).any(|i| big_bit(&tail, i));
        if half && (rest || m & 1 == 1) {
            m += 1;
        }
        (m, shift as i64)
    };
    if mantissa == 1 << 53 {
        mantissa >>= 1;
        exponent += 1;
    }
    let scale = exponent - (n as i64 - 1);
    mantissa as f64 * f64::from_bits(((scale + 1023) as u64) << 52)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sign_test_ratios_match_python() {
        // Python 3.14: [min(1, 2*sum(comb(n, i) for i in range(k+1))/2**n) for n, k in CASES]
        let cases: &[(u64, u64, f64)] = &[
            (1, 0, 1.0),
            (2, 0, 0.5),
            (5, 1, 0.375),
            (10, 2, 0.109375),
            (64, 20, 0.0036899642765400487),
            (100, 30, 7.85013964559367e-05),
            (499, 200, 1.079317255572146e-05),
            (500, 0, 6.10987272699921e-151),
            (500, 249, 0.964335354446651),
            (500, 250, 1.0),
            (7, 3, 1.0),
            (97, 31, 0.0004901579489633008),
            (333, 111, 1.1759267854586803e-09),
        ];
        for &(n, k, want) in cases {
            let got = tail_ratio(n, k);
            let shown = if got < 1.0 { got } else { 1.0 };
            assert_eq!(shown.to_bits(), want.to_bits(), "n={n} k={k}: {got}");
        }
    }
}
