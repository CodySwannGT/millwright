//! `engine/outcome_samples.py`: numeric outcomes for one prefiltered observation window. Helper
//! only. `statistics.mean` is exact (a rational sum, correctly rounded once) and `math.fsum` is
//! Shewchuk's algorithm with CPython's overflow rule; both are reproduced here.

use crate::py::value::{getitem, getitem_value, hashable};
use crate::py::{self};
use mw_core::digest;
use mw_store::{Error, FALLBACK};
use serde_json::{Map, Number, Value, json};
use std::cmp::Ordering;

/// A sample as Python sees it: an int (bools are ints) or a float.
#[derive(Clone, Copy)]
enum Num {
    Int(i128),
    Float(f64),
}

fn num(v: &Value) -> Option<Num> {
    match v {
        Value::Bool(b) => Some(Num::Int(i128::from(*b))),
        Value::Number(n) => match (n.as_i64(), n.as_u64()) {
            (Some(i), _) => Some(Num::Int(i128::from(i))),
            (_, Some(u)) => Some(Num::Int(i128::from(u))),
            _ => n.as_f64().map(Num::Float),
        },
        _ => None,
    }
}

fn int_value(i: i128) -> Result<Value, Error> {
    if let Ok(x) = i64::try_from(i) {
        Ok(json!(x))
    } else if let Ok(x) = u64::try_from(i) {
        Ok(json!(x))
    } else {
        Err(Error::new(FALLBACK, "integer beyond 64 bits"))
    }
}

fn float_value(f: f64) -> Value {
    Number::from_f64(f).map_or(Value::Null, Value::Number)
}

/// An unsigned integer of any size, little-endian 64-bit limbs.
#[derive(Clone, Debug, PartialEq, Eq)]
struct Big(Vec<u64>);

impl Big {
    fn zero() -> Big {
        Big(Vec::new())
    }

    fn trim(mut self) -> Big {
        while self.0.last() == Some(&0) {
            self.0.pop();
        }
        self
    }

    fn bits(&self) -> u64 {
        match self.0.iter().rposition(|l| *l != 0) {
            None => 0,
            Some(i) => 64 * i as u64 + 64 - u64::from(self.0[i].leading_zeros()),
        }
    }

    /// `self += m << shift`.
    fn add_shifted(&mut self, m: u128, shift: u64) {
        let (limb, bit) = ((shift / 64) as usize, (shift % 64) as u32);
        // m << bit spans at most three limbs.
        let lo = m << bit;
        let hi = if bit == 0 { 0 } else { m >> (128 - bit) };
        let parts = [lo as u64, (lo >> 64) as u64, hi as u64];
        if self.0.len() < limb + 4 {
            self.0.resize(limb + 4, 0);
        }
        let mut carry = 0u128;
        let mut i = limb;
        for p in parts {
            let s = u128::from(self.0[i]) + u128::from(p) + carry;
            self.0[i] = s as u64;
            carry = s >> 64;
            i += 1;
        }
        while carry != 0 {
            if i == self.0.len() {
                self.0.push(0);
            }
            let s = u128::from(self.0[i]) + carry;
            self.0[i] = s as u64;
            carry = s >> 64;
            i += 1;
        }
    }

    fn cmp(&self, other: &Big) -> Ordering {
        let (a, b) = (self.clone().trim(), other.clone().trim());
        a.0.len()
            .cmp(&b.0.len())
            .then_with(|| a.0.iter().rev().cmp(b.0.iter().rev()))
    }

    /// `self - other` for `self >= other`.
    fn sub(&self, other: &Big) -> Big {
        let mut out = self.0.clone();
        let mut borrow = 0i128;
        for (i, limb) in out.iter_mut().enumerate() {
            let o = i128::from(*other.0.get(i).unwrap_or(&0));
            let mut d = i128::from(*limb) - o - borrow;
            borrow = 0;
            if d < 0 {
                d += 1 << 64;
                borrow = 1;
            }
            *limb = d as u64;
        }
        Big(out).trim()
    }

    /// `self >> n`, and whether any bit shifted out was set.
    fn shr(&self, n: u64) -> (Big, bool) {
        let (limbs, bit) = ((n / 64) as usize, (n % 64) as u32);
        let sticky_limbs = self.0.iter().take(limbs).any(|l| *l != 0);
        let rest: Vec<u64> = self.0.iter().skip(limbs).copied().collect();
        if rest.is_empty() {
            return (Big::zero(), sticky_limbs);
        }
        let sticky = sticky_limbs || (bit > 0 && rest[0] & ((1u64 << bit) - 1) != 0);
        let mut out = vec![0u64; rest.len()];
        for i in 0..rest.len() {
            let next = rest.get(i + 1).copied().unwrap_or(0);
            out[i] = if bit == 0 {
                rest[i]
            } else {
                (rest[i] >> bit) | (next << (64 - bit))
            };
        }
        (Big(out).trim(), sticky)
    }

    fn shl(&self, n: u64) -> Big {
        let mut out = Big::zero();
        for (i, l) in self.0.iter().enumerate() {
            out.add_shifted(u128::from(*l), 64 * i as u64 + n);
        }
        out.trim()
    }

    /// `self // d` and whether the remainder is nonzero.
    fn divmod_small(&self, d: u64) -> (Big, bool) {
        let mut out = vec![0u64; self.0.len()];
        let mut rem = 0u128;
        for i in (0..self.0.len()).rev() {
            let cur = (rem << 64) | u128::from(self.0[i]);
            out[i] = (cur / u128::from(d)) as u64;
            rem = cur % u128::from(d);
        }
        (Big(out).trim(), rem != 0)
    }

    fn low_u128(&self) -> u128 {
        u128::from(*self.0.first().unwrap_or(&0)) | (u128::from(*self.0.get(1).unwrap_or(&0)) << 64)
    }
}

/// `m * 2**e` exactly, where the result is known to be representable.
fn ldexp(m: f64, e: i64) -> f64 {
    let (mut m, mut e) = (m, e);
    while e > 1000 {
        m *= 2f64.powi(1000);
        e -= 1000;
    }
    while e < -1000 {
        m *= 2f64.powi(-1000);
        e += 1000;
    }
    m * 2f64.powi(e as i32)
}

/// `float(Fraction(num, den_mul * 2**den_shift))`, correctly rounded (ties to even).
fn ratio_to_f64(negative: bool, num: &Big, den_mul: u64, den_shift: u64) -> f64 {
    let sign = if negative { -1.0 } else { 1.0 };
    let len = num.bits() as i64;
    if len == 0 {
        return 0.0;
    }
    let dbits = i64::from(64 - den_mul.leading_zeros());
    // Scale so the quotient has 66 or 67 bits.
    let s = 66 + den_shift as i64 + dbits - len;
    let (scaled, sticky1) = if s >= den_shift as i64 {
        (num.shl((s - den_shift as i64) as u64), false)
    } else {
        num.shr((den_shift as i64 - s) as u64)
    };
    let (q, sticky2) = scaled.divmod_small(den_mul);
    let sticky = sticky1 || sticky2;
    let q = q.low_u128();
    let qbits = 128 - i64::from(q.leading_zeros());
    // value = (q + fraction) * 2**-s, in [2**e2, 2**(e2 + 1)).
    let e2 = qbits - 1 - s;
    if e2 > 1023 {
        return sign * f64::INFINITY;
    }
    let precision = if e2 >= -1022 { 53 } else { e2 + 1074 + 1 };
    let drop = qbits - precision;
    if drop > 127 {
        return sign * 0.0;
    }
    let drop = drop as u32;
    let mut kept = q >> drop;
    let rem = q & ((1u128 << drop) - 1);
    let half = 1u128 << (drop - 1);
    if rem > half || (rem == half && (sticky || kept & 1 == 1)) {
        kept += 1;
    }
    let value = ldexp(kept as f64, i64::from(drop) - s);
    sign * value
}

/// The exact sum of the samples as a signed multiple of 2**-1074.
fn exact_sum(values: &[Num]) -> (bool, Big) {
    let (mut pos, mut neg) = (Big::zero(), Big::zero());
    for v in values {
        let (negative, m, shift) = match *v {
            Num::Int(i) => (i < 0, i.unsigned_abs(), 1074u64),
            Num::Float(f) => {
                let bits = f.to_bits();
                let exp = ((bits >> 52) & 0x7ff) as i64;
                let frac = bits & ((1u64 << 52) - 1);
                let (m, e) = if exp == 0 {
                    (frac, -1074)
                } else {
                    (frac | (1u64 << 52), exp - 1075)
                };
                (f.is_sign_negative(), u128::from(m), (e + 1074) as u64)
            }
        };
        if negative {
            neg.add_shifted(m, shift);
        } else {
            pos.add_shifted(m, shift);
        }
    }
    match pos.cmp(&neg) {
        Ordering::Less => (true, neg.sub(&pos)),
        _ => (false, pos.sub(&neg)),
    }
}

/// `statistics.mean(values)` for ints, bools and floats.
fn mean(values: &[Num]) -> Result<Value, Error> {
    let n = values.len() as u64;
    if values.iter().all(|v| matches!(v, Num::Int(_))) {
        let total: i128 = values
            .iter()
            .map(|v| if let Num::Int(i) = v { *i } else { 0 })
            .sum();
        if total % i128::from(n) == 0 {
            return int_value(total / i128::from(n));
        }
    }
    let (negative, total) = exact_sum(values);
    Ok(float_value(ratio_to_f64(negative, &total, n, 1074)))
}

/// `math.fsum(values)`: CPython's algorithm, including its intermediate overflow error.
fn fsum(values: &[f64]) -> Result<f64, ()> {
    let mut p: Vec<f64> = Vec::new();
    for &item in values {
        let mut x = item;
        let mut i = 0;
        for j in 0..p.len() {
            let mut y = p[j];
            if x.abs() < y.abs() {
                std::mem::swap(&mut x, &mut y);
            }
            let hi = x + y;
            let yr = hi - x;
            let lo = y - yr;
            if lo != 0.0 {
                p[i] = lo;
                i += 1;
            }
            x = hi;
        }
        p.truncate(i);
        if x != 0.0 {
            if !x.is_finite() {
                // Samples are finite, so this is an intermediate overflow.
                return Err(());
            }
            p.push(x);
        }
    }
    let mut hi = 0.0;
    let mut n = p.len();
    if n > 0 {
        n -= 1;
        hi = p[n];
        let mut lo = 0.0;
        while n > 0 {
            let x = hi;
            n -= 1;
            let y = p[n];
            hi = x + y;
            let yr = hi - x;
            lo = y - yr;
            if lo != 0.0 {
                break;
            }
        }
        if n > 0 && ((lo < 0.0 && p[n - 1] < 0.0) || (lo > 0.0 && p[n - 1] > 0.0)) {
            let y = lo * 2.0;
            let x = hi + y;
            let yr = x - hi;
            if y == yr {
                hi = x;
            }
        }
    }
    Ok(hi)
}

/// Order two samples as Python would, or raise TypeError.
fn order(a: &Value, b: &Value) -> Result<Ordering, Error> {
    py::cmp(a, b).ok_or_else(|| Error::raised("TypeError"))
}

/// `min(values)` / `max(values)`: the first extreme value.
fn extreme(values: &[Value], want: Ordering) -> Result<Value, Error> {
    let mut best = values.first().ok_or_else(|| Error::raised("ValueError"))?;
    for v in &values[1..] {
        if order(v, best)? == want {
            best = v;
        }
    }
    Ok(best.clone())
}

/// `sorted(values)`: stable, raising TypeError where Python would compare incomparable values.
fn sorted(values: &[Value]) -> Result<Vec<Value>, Error> {
    let mut out = values.to_vec();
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

fn numbers(values: &[Value]) -> Result<Vec<Num>, Error> {
    values
        .iter()
        .map(|v| num(v).ok_or_else(|| Error::raised("TypeError")))
        .collect()
}

/// `_estimate(statistic, values)`.
fn estimate(statistic: &Value, values: &[Value]) -> Result<Value, Error> {
    match statistic.as_str() {
        Some("mean") => {
            if values.is_empty() {
                return Err(Error::raised("StatisticsError"));
            }
            mean(&numbers(values)?)
        }
        Some("sum") => {
            // Individually finite samples can still overflow the aggregate.
            let nums = numbers(values)?;
            if nums.iter().all(|v| matches!(v, Num::Int(_))) {
                let total: i128 = nums
                    .iter()
                    .map(|v| if let Num::Int(i) = v { *i } else { 0 })
                    .sum();
                return int_value(total);
            }
            let floats: Vec<f64> = nums
                .iter()
                .map(|v| match *v {
                    Num::Int(i) => i as f64,
                    Num::Float(f) => f,
                })
                .collect();
            Ok(match fsum(&floats) {
                Ok(total) if total.is_finite() => float_value(total),
                _ => Value::Null,
            })
        }
        Some("min") => extreme(values, Ordering::Less),
        Some("max") => extreme(values, Ordering::Greater),
        _ => {
            hashable(statistic)?;
            let percentile: i64 = match statistic.as_str() {
                Some("p50") => 50,
                Some("p95") => 95,
                Some("p99") => 99,
                _ => return Err(Error::raised("KeyError")),
            };
            let sorted = sorted(values)?;
            let at = py::floordiv(percentile * sorted.len() as i64 - 1, 100);
            let n = sorted.len() as i64;
            let index = if at < 0 { at + n } else { at };
            sorted
                .get(usize::try_from(index).map_err(|_| Error::raised("IndexError"))?)
                .cloned()
                .ok_or_else(|| Error::raised("IndexError"))
        }
    }
}

/// `a - b` for numbers.
fn subtract(a: &Value, b: &Value) -> Result<Value, Error> {
    match (num(a), num(b)) {
        (Some(Num::Int(x)), Some(Num::Int(y))) => int_value(x - y),
        (Some(x), Some(y)) => {
            let f = |n: Num| match n {
                Num::Int(i) => i as f64,
                Num::Float(f) => f,
            };
            Ok(float_value(f(x) - f(y)))
        }
        _ => Err(Error::raised("TypeError")),
    }
}

/// `summarize(o, rows, at)`.
pub fn summarize(o: &Value, rows: &[Value], at: &Value) -> Result<Value, Error> {
    let statistic = getitem(getitem(o, "standing")?, "statistic")?.clone();
    // Dicts and sets keyed by (release, subject): Python's hashed equality.
    let mut samples: Vec<(Value, Value)> = Vec::new();
    let mut conflicts: Vec<Value> = Vec::new();
    let guardrails = getitem(o, "guardrails")?;
    let Value::Object(guardrails_map) = guardrails else {
        return Err(Error::new(FALLBACK, "guardrails that are not a dict"));
    };
    let mut votes: Vec<(String, Vec<Value>)> = guardrails_map
        .keys()
        .map(|k| (k.clone(), Vec::new()))
        .collect();
    let mut latest = Value::Null;
    let add = |set: &mut Vec<Value>, v: &Value| {
        if !set.iter().any(|x| py::eq(x, v)) {
            set.push(v.clone());
        }
    };
    for row in rows {
        let key = json!([getitem(row, "release")?, getitem(row, "subject")?]);
        let hash_key = || -> Result<(), Error> {
            for part in key.as_array().into_iter().flatten() {
                hashable(part)?;
            }
            Ok(())
        };
        if py::eq(getitem(row, "kind")?, getitem(o, "metric")?) {
            hash_key()?;
            if samples.iter().any(|(k, _)| py::eq(k, &key)) {
                add(&mut conflicts, &key);
            }
            let amount = getitem(row, "amount")?.clone();
            match samples.iter_mut().find(|(k, _)| py::eq(k, &key)) {
                Some(entry) => entry.1 = amount,
                None => samples.push((key, amount)),
            }
            let when = getitem(row, "at")?;
            // `row["at"] if latest is None else max(latest, row["at"])`
            if latest.is_null() || order(when, &latest)? == Ordering::Greater {
                latest = when.clone();
            }
        } else {
            let kind = getitem(row, "kind")?;
            hashable(kind)?;
            let Some(entry) = votes
                .iter_mut()
                .find(|(k, _)| Some(k.as_str()) == kind.as_str())
            else {
                return Err(Error::raised("KeyError"));
            };
            hash_key()?;
            add(&mut entry.1, &key);
        }
    }
    // Guard events need no ordering or matching sample to stop exposure.
    let mut guards = Map::new();
    for (k, keys) in &votes {
        guards.insert(k.clone(), json!(keys.len()));
    }
    let mut danger = false;
    for (k, n) in &guards {
        let limit = getitem_value(guardrails, &json!(k))?;
        if order(n, limit)? == Ordering::Greater {
            danger = true;
            break;
        }
    }
    let mut orphan: Vec<Value> = Vec::new();
    for (_, keys) in &votes {
        for key in keys {
            if !samples.iter().any(|(k, _)| py::eq(k, key)) {
                add(&mut orphan, key);
            }
        }
    }
    let count = samples.len();
    let estimate = if !samples.is_empty() && conflicts.is_empty() {
        let values: Vec<Value> = samples.iter().map(|(_, v)| v.clone()).collect();
        estimate(&statistic, &values)?
    } else {
        Value::Null
    };
    let fresh = if latest.is_null() {
        false
    } else {
        let age = subtract(at, &latest)?;
        let limit = py::get_or(o, "freshness", &json!(86400)).clone();
        order(&age, &limit)? != Ordering::Greater
    };
    let adequate = !estimate.is_null()
        && fresh
        && order(&json!(count), getitem(o, "min_sample")?)? != Ordering::Less
        && orphan.is_empty();
    let times: Vec<Value> = rows
        .iter()
        .map(|r| getitem(r, "at").cloned())
        .collect::<Result<_, _>>()?;
    let state = if danger {
        "guardrail"
    } else if adequate {
        "measured"
    } else {
        "insufficient"
    };
    let mut out = Map::new();
    let mut put = |k: &str, v: Value| {
        out.insert(k.to_string(), v);
    };
    put("revision", getitem(o, "rev")?.clone());
    put("source", getitem(o, "source")?.clone());
    put("cohort", getitem(o, "cohort")?.clone());
    put("events", json!(rows.len()));
    put(
        "direction",
        py::get_or(o, "direction", &json!("maximize")).clone(),
    );
    put("statistic", statistic);
    put("eligible", json!(count));
    put("exposure", json!(count));
    put("orphan_exposures", json!(0));
    put("missing_exposure", json!(0));
    put("missing_denominator", json!(orphan.len()));
    put("orphan_guards", json!(orphan.len()));
    put("conflicts", json!(conflicts.len()));
    let period = if times.is_empty() {
        Value::Null
    } else {
        json!([
            extreme(&times, Ordering::Less)?,
            extreme(&times, Ordering::Greater)?
        ])
    };
    put("period", period);
    put("complete_after", latest);
    let hashes: Vec<Value> = rows
        .iter()
        .map(|r| getitem(r, "hash").cloned())
        .collect::<Result<_, _>>()?;
    let population =
        digest(&Value::Array(sorted(&hashes)?)).map_err(|_| Error::raised("ValueError"))?;
    put("population_digest", json!(population));
    put("guards", Value::Object(guards));
    put("denominator", json!(count));
    put("numerator", Value::Null);
    put("estimate", estimate);
    put("fresh", json!(fresh));
    put("state", json!(state));
    Ok(Value::Object(out))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{check, vectors};

    #[test]
    fn matches_python_vectors() {
        for case in vectors("outcome_samples") {
            let a = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "summarize" => summarize(&a[0], a[1].as_array().unwrap(), &a[2]),
                _ => estimate(&a[0], a[1].as_array().unwrap()),
            };
            check(&case, got);
        }
    }
}
