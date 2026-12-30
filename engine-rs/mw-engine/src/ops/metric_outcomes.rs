//! `engine/metric_outcomes.py`: derived results. A missing denominator or incomplete period cannot
//! earn a win. Owner of the `METRIC_OUTCOMES` operations.
//!
//! Every operation goes through `metrics` (`definition`, `project_scope`, `record`, `feed_gaps`,
//! `catalog`, `participants`), which is not in Rust yet (`pending`); `metric_store.opened` also
//! sends requests to Python until `metric_events` moves. `Decimal` arithmetic is
//! `pylib::decimal`. Sets and dicts keyed by stored tag values use Python's hash equality (1, 1.0
//! and True are one key).

use super::Owner;
use super::metric_store as store;
use crate::py;
use crate::pylib::decimal::{Decimal, Rounding};
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Store, now, require};
use rusqlite::Connection;
use serde_json::{Map, Value, json};
use std::collections::HashMap;

pub const OWNER: Owner = Owner {
    module: "metric_outcomes",
    ops: &[
        "metrics.stops",
        "metrics.timeline",
        "metrics.score",
        "metrics.allocate",
        "metrics.reconcile",
        "metrics.deployment",
        "metrics.intervals",
        "metrics.history",
    ],
    calls: &[],
    handle,
};

pub const SCORE_METRICS: &[&str] = &[
    "ticket.started",
    "ticket.completed",
    "ticket.rejected",
    "ticket.cancelled",
    "ticket.stage_seconds",
    "attempt.started",
    "attempt.slot_seconds",
    "delivery.verified",
    "delivery.escape",
    "cost.cash_usd",
    "outcome.accepted",
];

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn obj(v: Value) -> Map<String, Value> {
    match v {
        Value::Object(m) => m,
        _ => Map::new(),
    }
}

/// `core.safe(value)`: the value when it is a safe ID, `invalid_id` otherwise.
fn safe(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => {
            mw_store::safe(s)?;
            Ok(s.clone())
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

/// `set(d) <= allowed` / `set(d) == allowed` for a dict's keys.
fn keys_within(a: &Value, allowed: &[&str]) -> bool {
    a.as_object()
        .is_some_and(|m| m.keys().all(|k| allowed.contains(&k.as_str())))
}

fn keys_equal(a: &Value, allowed: &[&str]) -> bool {
    keys_within(a, allowed) && a.as_object().is_some_and(|m| m.len() == allowed.len())
}

/// `type(v) == int`.
fn int(v: &Value) -> Option<i64> {
    match v {
        Value::Number(n) => n.as_i64(),
        _ => None,
    }
}

fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

fn sha256_text(v: &Value) -> bool {
    v.as_str().is_some_and(|s| {
        s.len() == 64
            && s.bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    })
}

/// The key under which Python's `hash` and `==` file a JSON scalar in a set or dict.
fn hkey(v: &Value) -> Result<String, Error> {
    Ok(match v {
        Value::Null => "N".into(),
        Value::Bool(b) => format!("n:{}", u8::from(*b)),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                format!("n:{i}")
            } else if let Some(u) = n.as_u64() {
                format!("n:{u}")
            } else {
                let f = n.as_f64().unwrap_or(f64::NAN);
                if f.is_finite() && f.fract() == 0.0 {
                    format!("n:{f:.0}")
                } else {
                    format!("f:{}", f.to_bits())
                }
            }
        }
        Value::String(s) => format!("s:{s}"),
        _ => return Err(Error::raised("TypeError")),
    })
}

/// A Python dict keyed by JSON scalars: the first key object stays, the last value wins.
#[derive(Debug, Clone, Default)]
struct PyDict {
    items: Vec<(Value, Value)>,
    index: HashMap<String, usize>,
}

impl PyDict {
    fn insert(&mut self, k: Value, v: Value) -> Result<(), Error> {
        let h = hkey(&k)?;
        match self.index.get(&h) {
            Some(&i) => self.items[i].1 = v,
            None => {
                self.index.insert(h, self.items.len());
                self.items.push((k, v));
            }
        }
        Ok(())
    }

    fn get(&self, k: &Value) -> Result<Option<&Value>, Error> {
        Ok(self.index.get(&hkey(k)?).map(|&i| &self.items[i].1))
    }

    fn contains(&self, k: &Value) -> Result<bool, Error> {
        Ok(self.index.contains_key(&hkey(k)?))
    }

    fn len(&self) -> usize {
        self.items.len()
    }
}

/// A Python set of JSON scalars.
#[derive(Debug, Clone, Default)]
struct PySet(PyDict);

impl PySet {
    fn add(&mut self, k: Value) -> Result<(), Error> {
        if !self.0.contains(&k)? {
            self.0.insert(k, Value::Null)?;
        }
        Ok(())
    }

    fn contains(&self, k: &Value) -> Result<bool, Error> {
        self.0.contains(k)
    }

    fn len(&self) -> usize {
        self.0.len()
    }

    fn is_empty(&self) -> bool {
        self.0.len() == 0
    }

    fn keys(&self) -> impl Iterator<Item = &Value> {
        self.0.items.iter().map(|(k, _)| k)
    }

    /// `self - other`.
    fn minus(&self, other: &PySet) -> Result<PySet, Error> {
        let mut out = PySet::default();
        for k in self.keys() {
            if !other.contains(k)? {
                out.add(k.clone())?;
            }
        }
        Ok(out)
    }

    /// `self == other`.
    fn same(&self, other: &PySet) -> Result<bool, Error> {
        Ok(self.len() == other.len() && self.minus(other)?.is_empty())
    }
}

/// `sorted(items, key=...)`, sending incomparable keys to Python (which would raise TypeError for
/// some of them, depending on which pairs its sort compares).
fn sorted_by(items: &mut [Value], key: impl Fn(&Value) -> Value) -> Result<(), Error> {
    let mut incomparable = false;
    items.sort_by(|a, b| {
        py::cmp(&key(a), &key(b)).unwrap_or_else(|| {
            incomparable = true;
            std::cmp::Ordering::Equal
        })
    });
    if incomparable {
        return Err(Error::new(
            FALLBACK,
            "sort keys Python may refuse to compare",
        ));
    }
    Ok(())
}

/// `rollout(c, project, a)`: record an evidenced production rollout and its incident clocks.
pub fn rollout(c: &mut Store, project: &str, a: &Value) -> Result<Value, Error> {
    require(
        keys_within(
            a,
            &[
                "project",
                "service",
                "deployment",
                "environment",
                "committed",
                "deployed",
                "failed",
                "rework",
                "incident",
                "restored",
                "proof",
                "revision",
                "previous",
            ],
        ),
        "invalid_rollout",
        "",
    )?;
    require(
        a.get("environment") == Some(&json!("production"))
            && matches!(a.get("failed"), Some(Value::Bool(_)))
            && matches!(a.get("rework"), Some(Value::Bool(_))),
        "production_required",
        "",
    )?;
    let service = safe(py::item(a, "service")?)?;
    let deployment = safe(py::item(a, "deployment")?)?;
    let (commit, at) = (py::item(a, "committed")?, py::item(a, "deployed")?);
    let incident = a.get("incident").unwrap_or(&Value::Null);
    let restored = a.get("restored").unwrap_or(&Value::Null);
    let stamp = now();
    // Integers beyond 64 bits are never within the clock, as Python's comparisons find.
    let (commit, at) = match (int(commit), int(at)) {
        (Some(x), Some(y)) if 0 < x && x <= y && y <= stamp => (x, y),
        _ => return Err(Error::new("invalid_rollout", "")),
    };
    let failed = a["failed"] == json!(true);
    let incident_ok = if !failed {
        incident.is_null() && restored.is_null()
    } else {
        match int(incident) {
            Some(i) if at <= i && i <= stamp => {
                restored.is_null() || int(restored).is_some_and(|r| i <= r && r <= stamp)
            }
            _ => false,
        }
    };
    require(incident_ok, "invalid_incident", "")?;
    require(
        sha256_text(a.get("proof").unwrap_or(&Value::Null)),
        "invalid_receipt",
        "",
    )?;
    let mut values = Map::new();
    values.insert("deployment".into(), json!(1));
    values.insert("lead_seconds".into(), json!(at - commit));
    values.insert("failed".into(), json!(i64::from(failed)));
    values.insert(
        "rework".into(),
        json!(i64::from(a["rework"] == json!(true))),
    );
    if !incident.is_null() {
        let recovery = match (int(restored), int(incident)) {
            (Some(r), Some(i)) => json!(r - i),
            _ => Value::Null,
        };
        values.insert("recovery_seconds".into(), recovery);
    }
    // Link the same deployment to a later restoration. Earlier updates remain auditable.
    let key = hash(&json!([project, service, deployment]))?;
    let old = c.get("metric_rollout", &key)?.unwrap_or_else(|| json!({}));
    if old.get("input").is_some_and(|i| py::eq(i, a)) {
        return py::item(&old, "result").cloned();
    }
    let one = json!(1);
    let revision = a.get("revision").unwrap_or(&one);
    let zero = json!(0);
    let next = py::add(old.get("rev").unwrap_or(&zero), &json!(1))?;
    require(
        py::eq(revision, &next)
            && py::eq(
                a.get("previous").unwrap_or(&Value::Null),
                old.get("proof").unwrap_or(&Value::Null),
            ),
        "stale_revision",
        "",
    )?;
    let unchanged = match old.as_object() {
        Some(m) if m.is_empty() => true,
        _ => {
            let input = py::item(&old, "input")?;
            py::eq(py::item(input, "deployed")?, &json!(at))
                && py::eq(py::item(input, "committed")?, &json!(commit))
                && (!py::truthy(py::item(input, "failed")?) || failed)
        }
    };
    require(unchanged, "deployment_changed", "")?;
    let proof = a["proof"].clone();
    let none = json!({});
    let old_hashes = old.get("hashes").unwrap_or(&none);
    let (mut events, mut hashes) = (Vec::new(), Map::new());
    for (name, amount) in &values {
        let mut event = json!({
            "project": project, "metric": format!("service.{name}"), "id": key, "at": at,
            "amount": amount,
            "tags": {"service": service, "deployment": deployment, "proof": proof},
        });
        let mut unscoped = event.clone();
        unscoped.as_object_mut().map(|m| m.shift_remove("project"));
        hashes.insert(name.clone(), json!(hash(&unscoped)?));
        if py::within(old_hashes, &json!(name))? {
            require(
                !py::eq(py::item(&old, "proof")?, &proof),
                "new_proof_required",
                "",
            )?;
            let version = py::item(py::item(&old, "versions")?, name)?;
            event["revision"] = py::add(version, &json!(1))?;
            event["supersedes"] = py::item(old_hashes, name)?.clone();
        }
        events.push(event);
    }
    let response = metrics_record(
        c,
        &json!({"project": project, "source": "production", "feed": service, "events": events}),
    )?;
    let old_versions = py::get_default(&old, "versions", &none)?;
    let mut versions = Map::new();
    for name in values.keys() {
        let prior = py::get_default(old_versions, name, &zero)?;
        versions.insert(name.clone(), py::add(prior, &json!(1))?);
    }
    let expected = py::sub(revision, &json!(1))?;
    c.put(
        "metric_rollout",
        &key,
        &obj(json!({
            "input": a, "result": response, "hashes": hashes, "versions": versions, "proof": proof,
        })),
        expected_rev(&expected),
    )?;
    Ok(response)
}

/// `rev == expected` for a computed number.
fn expected_rev(v: &Value) -> Option<i64> {
    match v {
        Value::Null => None,
        Value::Bool(b) => Some(i64::from(*b)),
        Value::Number(n) => Some(match n.as_i64() {
            Some(i) => i,
            None => {
                let f = n.as_f64().unwrap_or(f64::NAN);
                if f.fract() == 0.0 && f.abs() < 9.0e18 {
                    f as i64
                } else {
                    i64::MIN
                }
            }
        }),
        _ => Some(i64::MIN),
    }
}

/// `merged(pairs)`: the union of closed intervals, sorted.
pub fn merged(pairs: &Value) -> Result<Vec<[i64; 2]>, Error> {
    let Value::Array(items) = pairs else {
        return Err(Error::new("invalid_intervals", ""));
    };
    require(items.len() <= 256, "invalid_intervals", "")?;
    let stamp = now();
    let mut found: Vec<[i64; 2]> = Vec::new();
    for pair in items {
        let ok = match pair {
            Value::Array(p) if p.len() == 2 => match (int(&p[0]), int(&p[1])) {
                (Some(x), Some(y)) => 0 < x && x < y && y <= stamp,
                // An integer beyond 64 bits is never within the clock.
                _ => false,
            },
            _ => false,
        };
        require(ok, "invalid_intervals", "")?;
        found.push([int(&pair[0]).unwrap_or(0), int(&pair[1]).unwrap_or(0)]);
    }
    found.sort();
    let mut spans: Vec<[i64; 2]> = Vec::new();
    for [start, end] in found {
        match spans.last_mut() {
            Some(last) if start <= last[1] => last[1] = last[1].max(end),
            _ => spans.push([start, end]),
        }
    }
    Ok(spans)
}

/// `overlap(a, b)`: seconds both span lists cover.
pub fn overlap(a: &[[i64; 2]], b: &[[i64; 2]]) -> i64 {
    let mut total = 0;
    for [x, y] in a {
        for [u, v] in b {
            total += 0.max((*y).min(*v) - (*x).max(*u));
        }
    }
    total
}

/// `intervals(c, p, a)`: union wait and observed worker intervals for a ticket.
pub fn intervals(c: &mut Store, p: &str, a: &Value) -> Result<Value, Error> {
    require(
        keys_equal(
            a,
            &["project", "ticket", "slot", "id", "wait", "idle", "reused"],
        ),
        "invalid_intervals",
        "",
    )?;
    let ticket = c.need("ticket", &safe(&a["ticket"])?)?;
    require(
        py::eq(py::item(&ticket, "project")?, &json!(p)),
        "metric_scope",
        "",
    )?;
    let wait = merged(&a["wait"])?;
    let idle = merged(&a["idle"])?;
    let other = merged(&a["reused"])?;
    require(
        !wait.is_empty() && overlap(&idle, &other) == 0,
        "conflicting_intervals",
        "",
    )?;
    let wall: i64 = wait.iter().map(|[x, y]| y - x).sum();
    let (unused, reused) = (overlap(&wait, &idle), overlap(&wait, &other));
    let tags = json!({"ticket": py::item(&ticket, "id")?, "slot": safe(&a["slot"])?});
    let ident = hash(&json!([tags, safe(&a["id"])?]))?;
    let mut values = Map::new();
    values.insert("ticket.external_seconds".into(), json!(wall));
    values.insert(
        "worker.blocked_seconds".into(),
        if idle.is_empty() {
            Value::Null
        } else {
            json!(unused)
        },
    );
    values.insert(
        "worker.reuse_seconds".into(),
        if other.is_empty() {
            Value::Null
        } else {
            json!(reused)
        },
    );
    values.insert(
        "worker.unassigned_seconds".into(),
        json!(wall - unused - reused),
    );
    let last = wait.last().map_or(0, |w| w[1]);
    let events: Vec<Value> = values
        .iter()
        .map(|(name, value)| {
            json!({"project": p, "metric": name, "id": ident, "at": last, "amount": value, "tags": tags})
        })
        .collect();
    let result = metrics_record(
        c,
        &json!({"project": p, "source": "operator", "events": events}),
    )?;
    Ok(py::merge(&result, json!({ "intervals": values })))
}

/// `allocate(c, project, a)`: one closed, dedicated host period. Unobserved capacity stays
/// unattributed.
pub fn allocate(c: &mut Store, project: &str, a: &Value) -> Result<Value, Error> {
    require(
        keys_equal(
            a,
            &[
                "project",
                "provider",
                "period",
                "host",
                "proof",
                "at",
                "fixed_usd",
                "capacity",
                "usage",
                "idle",
            ],
        ) && sha256_text(&a["proof"]),
        "invalid_receipt",
        "",
    )?;
    let mut tags = Map::new();
    for k in ["provider", "period", "host", "proof"] {
        tags.insert(k.into(), json!(safe(&a[k])?));
    }
    tags.insert("allocation".into(), json!("slot_seconds"));
    let usage = &a["usage"];
    let limit = 1_000_000_000_000i64;
    let counted = |v: &Value| int(v).is_some_and(|n| (0..=limit).contains(&n));
    let usage_map = usage.as_object();
    let fixed = &a["fixed_usd"];
    let fixed_ok = match fixed {
        Value::Number(_) => {
            py::le(&json!(0), fixed).unwrap_or(false)
                && py::le(fixed, &json!(limit)).unwrap_or(false)
        }
        _ => false,
    };
    require(
        usage_map.is_some_and(|m| {
            m.len() <= 498
                && counted(&a["idle"])
                && counted(&a["capacity"])
                && m.values().all(counted)
        }) && int(&a["capacity"]).is_some_and(|n| n > 0)
            && fixed_ok,
        "invalid_allocation",
        "",
    )?;
    let usage_map = usage_map.cloned().unwrap_or_default();
    let capacity = int(&a["capacity"]).unwrap_or(1);
    let idle = int(&a["idle"]).unwrap_or(0);
    let used: i64 = usage_map.values().filter_map(int).sum();
    let remaining = capacity - used - idle;
    require(remaining >= 0, "invalid_allocation", "")?;
    let base = json!([project, tags["provider"], tags["period"], tags["host"]]);
    let key = hash(&base)?;
    let input = hash(a)?;
    if let Some(old) = c.get("metric_allocation", &key)?
        && py::truthy(&old)
    {
        require(
            py::eq(py::item(&old, "input")?, &json!(input)),
            "allocation_conflict",
            "",
        )?;
        return py::item(&old, "result").cloned();
    }
    let amount = Decimal::parse(&py::str(fixed))?;
    let capacity_d = Decimal::from_int(capacity);
    let mut allocated = Decimal::from_int(0);
    let mut events = Vec::new();
    let mut entries: Vec<(&String, &Value)> = usage_map.iter().collect();
    entries.sort_by(|x, y| x.0.cmp(y.0));
    for (ticket, seconds) in entries {
        let record = c.need("ticket", &safe(&json!(ticket))?)?;
        require(
            py::eq(py::item(&record, "project")?, &json!(project)),
            "metric_scope",
            "",
        )?;
        let share = amount
            .mul(&Decimal::from_int(int(seconds).unwrap_or(0)))?
            .div(&capacity_d)?
            .quantize(-8, Rounding::Down)?;
        allocated = allocated.add(&share)?;
        let mut ticket_tags = tags.clone();
        ticket_tags.insert("ticket".into(), json!(ticket));
        events.push(json!({
            "project": project, "metric": "billing.allocated_usd",
            "id": hash(&json!([base, ticket]))?, "amount": float(share.to_f64())?, "at": a["at"],
            "tags": ticket_tags,
        }));
    }
    // Idle and unmeasured periods consume the remainder exactly once.
    let unassigned = amount.sub(&allocated)?;
    events.push(json!({
        "project": project, "metric": "billing.unassigned_usd", "id": key, "at": a["at"],
        "amount": float(unassigned.to_f64())?, "tags": tags,
    }));
    let receipt = metrics_record(
        c,
        &json!({"project": project, "source": "billing", "feed": key, "events": events}),
    )?;
    let result = py::merge(
        &receipt,
        json!({
            "occupied_seconds": used, "idle_seconds": a["idle"], "unknown_seconds": remaining,
            "allocated_usd": float(allocated.to_f64())?,
            "unassigned_usd": float(unassigned.to_f64())?,
        }),
    );
    c.put(
        "metric_allocation",
        &key,
        &obj(json!({"input": input, "result": result})),
        Some(0),
    )?;
    Ok(result)
}

fn float(f: f64) -> Result<Value, Error> {
    serde_json::Number::from_f64(f)
        .map(Value::Number)
        .ok_or_else(|| Error::new(FALLBACK, "non-finite float"))
}

/// `balance(rows, provider, period)`: provider totals against direct, allocated and unassigned
/// receipts, in exact decimals.
pub fn balance(rows: &[Value], provider: &str, period: &str) -> Result<Value, Error> {
    let mut matches = Vec::new();
    for r in rows {
        let tags = py::item(r, "tags")?;
        if py::get_default(tags, "provider", &Value::Null)? == &json!(provider)
            && py::get_default(tags, "period", &Value::Null)? == &json!(period)
        {
            matches.push(r);
        }
    }
    let mut values: Vec<(String, Vec<Decimal>)> = Vec::new();
    let entry = |values: &mut Vec<(String, Vec<Decimal>)>, metric: &str| -> usize {
        match values.iter().position(|(m, _)| m == metric) {
            Some(i) => i,
            None => {
                values.push((metric.to_string(), Vec::new()));
                values.len() - 1
            }
        }
    };
    for r in &matches {
        let amount = py::item(r, "amount")?;
        if !amount.is_null() {
            let Value::String(metric) = py::item(r, "metric")? else {
                return Err(Error::new(FALLBACK, "metric name is not text"));
            };
            let i = entry(&mut values, metric);
            values[i].1.push(Decimal::parse(&py::str(amount))?);
        }
    }
    let i = entry(&mut values, "billing.total_usd");
    let totals = values[i].1.clone();
    let mut sums = Vec::new();
    for k in ["direct", "allocated", "unassigned"] {
        let i = entry(&mut values, &format!("billing.{k}_usd"));
        let mut total = Decimal::parse("0")?;
        for d in &values[i].1 {
            total = total.add(d)?;
        }
        sums.push(total);
    }
    let (direct, allocated, unassigned) = (&sums[0], &sums[1], &sums[2]);
    let delta = if totals.len() == 1 {
        Some(totals[0].sub(direct)?.sub(allocated)?.sub(unassigned)?)
    } else {
        None
    };
    let counted: usize = values.iter().map(|(_, v)| v.len()).sum();
    let complete = delta.as_ref().is_some_and(Decimal::is_zero) && counted == matches.len();
    Ok(json!({
        "provider": provider, "period": period, "receipts": matches.len(), "complete": complete,
        "direct_usd": float(direct.to_f64())?, "allocated_usd": float(allocated.to_f64())?,
        "unassigned_usd": float(unassigned.to_f64())?,
        "fully_attributed": complete && unassigned.is_zero(),
        "difference_usd": match &delta { None => Value::Null, Some(d) => float(d.to_f64())? },
    }))
}

fn tag<'a>(r: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::item(py::item(r, "tags")?, key)
}

fn tag_get<'a>(r: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::get_default(py::item(r, "tags")?, key, &Value::Null)
}

/// `cohort(rows, a, stamp)`: verified work per slot-hour for tickets started in one window.
pub fn cohort(rows: &[Value], a: &Value, stamp: i64) -> Result<Value, Error> {
    let local = json!("local");
    let scope = py::get_default(a, "scope", &local)?;
    require(
        keys_within(
            a,
            &[
                "project", "since", "until", "role", "risk", "window", "basis", "cohort", "scope",
            ],
        ) && (py::eq(scope, &local) || py::eq(scope, &json!("client"))),
        "invalid_metric_window",
        "",
    )?;
    let duration = a.get("window").unwrap_or(&Value::Null);
    let default_start = json!(stamp - store::DETAIL);
    let default_end = json!(stamp + 1);
    let start = a.get("since").unwrap_or(&default_start);
    let end = a.get("until").unwrap_or(&default_end);
    let window = match (int(duration), int(start), int(end)) {
        (Some(d), Some(s), Some(e))
            if 0 < d
                && d < store::DETAIL
                && stamp - store::DETAIL <= s
                && s < e
                && e <= stamp + 1 =>
        {
            Some((d, s, e))
        }
        _ => None,
    };
    require(window.is_some(), "invalid_metric_window", "")?;
    let (duration, start, end) = window.unwrap_or_default();
    let verified_basis = json!("verified");
    let basis = a.get("basis").unwrap_or(&verified_basis);
    let basis_name = match basis.as_str() {
        Some(b @ ("verified" | "review" | "production" | "product")) => b,
        _ => return Err(Error::new("invalid_outcome", "")),
    };
    let mut filters = Map::new();
    for k in ["role", "risk", "cohort"] {
        if let Some(v) = a.get(k) {
            filters.insert(k.into(), json!(safe(v)?));
        }
    }
    let mut started = PySet::default();
    for r in rows {
        if py::item(r, "metric")? != &json!("ticket.started") {
            continue;
        }
        let at = py::item(r, "at")?;
        if !(py::le(&json!(start), at)? && py::lt(at, &json!(end))?) {
            continue;
        }
        let mut matched = true;
        for (k, v) in &filters {
            if !py::eq(tag_get(r, k)?, v) {
                matched = false;
                break;
            }
        }
        if matched {
            started.add(tag(r, "ticket")?.clone())?;
        }
    }
    let mut grouped: HashMap<String, Vec<Value>> = HashMap::new();
    for r in rows {
        if started.contains(tag_get(r, "ticket")?)? {
            let Value::String(metric) = py::item(r, "metric")? else {
                return Err(Error::new(FALLBACK, "metric name is not text"));
            };
            grouped.entry(metric.clone()).or_default().push(r.clone());
        }
    }
    let group = |name: &str| grouped.get(name).cloned().unwrap_or_default();
    let mut attempts = PySet::default();
    for r in group("attempt.started") {
        attempts.add(tag(&r, "attempt")?.clone())?;
    }
    let slots = group("attempt.slot_seconds");
    let mut amounts = Vec::new();
    for r in &slots {
        let amount = py::item(r, "amount")?;
        amounts.push(if py::truthy(amount) {
            amount.clone()
        } else {
            json!(0)
        });
    }
    let seconds = py::sum(amounts.iter())?;
    let mut settled = PySet::default();
    for r in &slots {
        if !py::item(r, "amount")?.is_null() {
            settled.add(tag(r, "attempt")?.clone())?;
        }
    }
    let mut verified = PyDict::default();
    for r in group("delivery.verified") {
        if py::eq(py::item(&r, "amount")?, &json!(1)) {
            verified.insert(tag(&r, "ticket")?.clone(), py::item(&r, "at")?.clone())?;
        }
    }
    let mut escaped = PySet::default();
    for r in group("delivery.escape") {
        escaped.add(tag(&r, "ticket")?.clone())?;
    }
    let mut staged = group("ticket.stage_seconds");
    for r in &staged {
        py::item(r, "revision")?;
    }
    sorted_by(&mut staged, |x| x["revision"].clone())?;
    let mut stages = PyDict::default();
    for r in &staged {
        stages.insert(tag(r, "ticket")?.clone(), tag(r, "outcome")?.clone())?;
    }
    let mut dispositions: Vec<Value> = Vec::new();
    if basis_name != "verified" {
        let mut begun = group("attempt.started");
        for r in &begun {
            py::item(r, "revision")?;
        }
        sorted_by(&mut begun, |r| r["revision"].clone())?;
        let mut current = PyDict::default();
        for r in &begun {
            current.insert(tag(r, "ticket")?.clone(), tag(r, "attempt")?.clone())?;
        }
        for r in group("outcome.accepted") {
            if !py::eq(tag(&r, "class")?, basis) {
                continue;
            }
            let ticket = tag(&r, "ticket")?;
            let attempt = current.get(ticket)?.unwrap_or(&Value::Null);
            if !py::eq(attempt, tag_get(&r, "attempt")?) {
                continue;
            }
            let amount = py::item(&r, "amount")?;
            let accepted = if !py::eq(amount, &json!(1)) {
                true
            } else {
                let stage = stages.get(ticket)?.unwrap_or(&Value::Null);
                ![
                    "submitted",
                    "ready",
                    "repair",
                    "refined",
                    "suspended",
                    "cancelled",
                    "rejected",
                ]
                .iter()
                .any(|s| py::eq(stage, &json!(s)))
            };
            if accepted {
                dispositions.push(r.clone());
            }
        }
        verified = PyDict::default();
        for r in &dispositions {
            if py::eq(py::item(r, "amount")?, &json!(1)) {
                verified.insert(tag(r, "ticket")?.clone(), py::item(r, "at")?.clone())?;
            }
        }
        if dispositions.iter().any(|r| r["amount"].is_null()) {
            return Ok(json!({
                "complete": false, "basis": basis, "gaps": ["missing_disposition"],
                "outcomes_per_slot_hour": null, "acceptance_per_start": null,
                "authorized_starts": started.len(),
            }));
        }
    }
    let mut durable = PySet::default();
    for (t, at) in &verified.items {
        if py::le(&py::add(at, &json!(duration))?, &json!(stamp))? && !escaped.contains(t)? {
            durable.add(t.clone())?;
        }
    }
    let mut closed = PySet::default();
    for k in ["ticket.completed", "ticket.cancelled", "ticket.rejected"] {
        for r in group(k) {
            closed.add(tag(&r, "ticket")?.clone())?;
        }
    }
    let mut finished = PySet::default();
    for t in closed.keys() {
        let stage = stages.get(t)?.unwrap_or(&Value::Null);
        if ["completed", "cancelled", "rejected"]
            .iter()
            .any(|s| py::eq(stage, &json!(s)))
        {
            finished.add(t.clone())?;
        }
    }
    let mut closed = finished;
    if basis_name != "verified" {
        closed = PySet::default();
        for r in &dispositions {
            closed.add(tag(r, "ticket")?.clone())?;
        }
    }
    let mut verified_keys = PySet::default();
    for (t, _) in &verified.items {
        verified_keys.add(t.clone())?;
    }
    let pending = verified_keys.minus(&durable)?.minus(&escaped)?;
    let mut gaps: Vec<&str> = Vec::new();
    if started.is_empty() {
        gaps.push("no_starts");
    }
    if attempts.is_empty() || !attempts.same(&settled)? || !py::truthy(&seconds) {
        gaps.push("occupancy_incomplete");
    }
    if !pending.is_empty() {
        gaps.push("observation_pending");
    }
    let unfinished = started.minus(&closed)?;
    if !unfinished.is_empty() {
        gaps.push("unfinished");
    }
    let mut ages = Vec::new();
    for r in group("ticket.started") {
        if !closed.contains(tag(&r, "ticket")?)? {
            ages.push(py::sub(&json!(stamp), py::item(&r, "at")?)?);
        }
    }
    let oldest = if ages.is_empty() {
        Value::Null
    } else {
        py::extreme(ages.iter(), true)?.clone()
    };
    let mut charges = PyDict::default();
    for r in group("cost.cash_usd") {
        charges.insert(tag(&r, "attempt")?.clone(), py::item(&r, "amount")?.clone())?;
    }
    let mut charged = PySet::default();
    for (k, _) in &charges.items {
        charged.add(k.clone())?;
    }
    let priced = attempts.same(&charged)? && charges.items.iter().all(|(_, v)| !v.is_null());
    let complete = gaps.is_empty();
    let cash = if priced && !durable.is_empty() && complete {
        let total = py::sum(charges.items.iter().map(|(_, v)| v))?;
        py::truediv(&total, &json!(durable.len()))?
    } else {
        Value::Null
    };
    let per_hour = if complete {
        py::truediv(&json!(3600 * durable.len() as i64), &seconds)?
    } else {
        Value::Null
    };
    let per_start = if complete {
        py::truediv(&json!(durable.len()), &json!(started.len()))?
    } else {
        Value::Null
    };
    Ok(json!({
        "since": start, "until": end, "observed_at": stamp, "window": duration,
        "filters": filters, "basis": basis, "oldest_open_seconds": oldest,
        "confirmed_attempt_cash_per_outcome": cash, "authorized_starts": started.len(),
        "unfinished": unfinished.len(), "escaped": escaped.len(),
        "observation_pending": pending.len(), "durable_verified": durable.len(),
        "attempts": attempts.len(), "slot_seconds": seconds, "gaps": gaps,
        "complete": complete, "outcomes_per_slot_hour": per_hour,
        "acceptance_per_start": per_start,
    }))
}

fn sql_rows(db: &Connection, query: &str, args: &[Value]) -> Result<Vec<Value>, Error> {
    let params: Vec<rusqlite::types::Value> =
        args.iter().map(py::sql_param).collect::<Result<_, _>>()?;
    let mut stmt = db.prepare(query).map_err(py::sql_error)?;
    let mut found = stmt
        .query(rusqlite::params_from_iter(params.iter()))
        .map_err(py::sql_error)?;
    let mut out = Vec::new();
    while let Some(r) = found.next().map_err(py::sql_error)? {
        out.push(Value::Object(store::row_dict(r)?));
    }
    Ok(out)
}

fn decoded_rows(db: &Connection, query: &str, args: &[Value]) -> Result<Vec<Value>, Error> {
    raw_rows(db, query, args)?.into_iter().collect()
}

/// Rows decoded one by one, each failure kept for the moment Python would meet it.
fn raw_rows(
    db: &Connection,
    query: &str,
    args: &[Value],
) -> Result<Vec<Result<Value, Error>>, Error> {
    let params: Vec<rusqlite::types::Value> =
        args.iter().map(py::sql_param).collect::<Result<_, _>>()?;
    let mut stmt = db.prepare(query).map_err(py::sql_error)?;
    let mut found = stmt
        .query(rusqlite::params_from_iter(params.iter()))
        .map_err(py::sql_error)?;
    let mut out = Vec::new();
    while let Some(r) = found.next().map_err(py::sql_error)? {
        out.push(store::decode(r));
    }
    Ok(out)
}

/// `stops(db, state, a)`: count interruptions independently from affected tickets and days of
/// operation.
pub fn stops(db: &Connection, state: &Value, a: &Value) -> Result<Value, Error> {
    let floor = py::item(state, "detail_since")?;
    let default_end = json!(now() + 1);
    let start = a.get("since").unwrap_or(floor);
    let end = a.get("until").unwrap_or(&default_end);
    let ok = keys_within(a, &["since", "until"])
        && match (int(start), int(end), int(floor)) {
            (Some(s), Some(e), Some(f)) => f <= s && s < e && e <= now() + 1,
            _ => false,
        };
    require(ok, "invalid_metric_window", "")?;
    let starts = sql_rows(
        db,
        "SELECT count(*) FROM facts WHERE origin='' AND metric='ticket.started'
                      AND at>=? AND at<?",
        &[start.clone(), end.clone()],
    )?;
    let starts = starts
        .first()
        .and_then(|r| r.as_object())
        .and_then(|m| m.values().next().cloned())
        .unwrap_or(json!(0));
    let mut breakdown = Map::new();
    for row in sql_rows(
        db,
        "SELECT json_extract(tags,'$.reason') AS cause,
              sum(metric='factory.pause') AS pauses,
              sum(CASE WHEN metric='factory.pause_seconds' THEN amount ELSE 0 END) AS elapsed,
              sum(amount IS NULL) AS unknown
              FROM facts WHERE origin='' AND project='' AND metric IN ('factory.pause','factory.pause_seconds')
                   AND at>=? AND at<? GROUP BY cause",
        &[start.clone(), end.clone()],
    )? {
        let Value::String(cause) = &row["cause"] else {
            // A missing or non-text reason becomes a key json.dumps may refuse to sort.
            return Err(Error::new(FALLBACK, "pause reason is not text"));
        };
        let closed = if py::truthy(&row["unknown"]) {
            Value::Null
        } else {
            row["elapsed"].clone()
        };
        breakdown.insert(
            cause.clone(),
            json!({"pauses": row["pauses"], "closed_seconds": closed}),
        );
    }
    let zero = json!(0);
    let pauses = |reason: &str| -> Value {
        breakdown
            .get(reason)
            .and_then(|r| r.get("pauses"))
            .unwrap_or(&zero)
            .clone()
    };
    let emergencies = pauses("emergency");
    let unknown = pauses("unknown");
    let known = py::truthy(&starts)
        && !py::truthy(&unknown)
        && (!py::truthy(py::item(state, "truncated")?) || a.get("since").is_some());
    let rate = if known {
        py::truediv(&py::mul(&json!(100), &emergencies)?, &starts)?
    } else {
        Value::Null
    };
    Ok(json!({
        "since": start, "until": end, "authorized_starts": starts, "by_reason": breakdown,
        "unclassified": unknown, "declared_emergencies": emergencies,
        "emergencies_per_100_starts": rate,
    }))
}

/// `timeline(db, p, a)`: observe one CI run.
pub fn timeline(db: &Connection, p: &str, a: &Value) -> Result<Value, Error> {
    require(
        keys_within(
            a,
            &[
                "project",
                "repository",
                "run_id",
                "attempt",
                "offset",
                "limit",
            ],
        ),
        "metric_scope",
        "",
    )?;
    let mut ids = Vec::new();
    for k in ["repository", "run_id", "attempt"] {
        ids.push(json!(safe(py::item(a, k)?)?));
    }
    let (zero, twenty) = (json!(0), json!(20));
    let start = a.get("offset").unwrap_or(&zero);
    let limit = a.get("limit").unwrap_or(&twenty);
    let (start, limit) = match (int(start), int(limit)) {
        (Some(s), Some(l)) if (0..=3000).contains(&s) && (1..=50).contains(&l) => (s, l),
        _ => return Err(Error::new("invalid_metric_window", "")),
    };
    let mut args = vec![json!(p)];
    args.extend(ids);
    let rows = raw_rows(
        db,
        "SELECT * FROM facts WHERE project=? AND origin='' AND source='github-actions'
        AND metric IN ('ci.job','ci.queue_seconds','ci.job_seconds','ci.span_seconds')
        AND json_extract(tags,'$.repository')=? AND json_extract(tags,'$.run_id')=?
        AND json_extract(tags,'$.attempt')=? LIMIT 9001",
        &args,
    )?;
    require(
        !rows.is_empty() && rows.len() <= 9000,
        "incomplete_timeline",
        "",
    )?;
    let mut jobs = PyDict::default();
    let mut span = Value::Null;
    for raw in rows {
        let row = &raw?;
        let tags = py::item(row, "tags")?;
        let metric = py::item(row, "metric")?;
        if metric == &json!("ci.span_seconds") {
            span = py::item(row, "amount")?.clone();
            continue;
        }
        require(
            py::within(tags, &json!("job_id"))? && py::within(tags, &json!("conclusion"))?,
            "incomplete_timeline",
            "",
        )?;
        let job_id = py::item(tags, "job_id")?.clone();
        if !jobs.contains(&job_id)? {
            let item = json!({
                "job": job_id, "suite": py::get_default(tags, "suite", &Value::Null)?,
                "runner": py::get_default(tags, "runner", &Value::Null)?,
                "conclusion": py::item(tags, "conclusion")?, "end": py::item(row, "at")?,
                "queue": null, "seconds": null,
            });
            jobs.insert(job_id.clone(), item)?;
        }
        let i = jobs.index[&hkey(&job_id)?];
        let item = jobs.items[i]
            .1
            .as_object_mut()
            .expect("job entries are dicts");
        if metric == &json!("ci.job") {
            if !item.contains_key("ref") {
                item.insert("ref".into(), py::item(row, "ref")?.clone());
            }
        } else if metric == &json!("ci.queue_seconds") {
            item.insert("queue".into(), py::item(row, "amount")?.clone());
        } else if metric == &json!("ci.job_seconds") {
            item.insert("seconds".into(), py::item(row, "amount")?.clone());
            item.insert("ref".into(), py::item(row, "ref")?.clone());
        }
    }
    let mut spans: Vec<Value> = Vec::new();
    for (_, job) in jobs.items.iter_mut() {
        let start_at = if job["seconds"].is_null() {
            Value::Null
        } else {
            py::sub(&job["end"], &job["seconds"])?
        };
        job["start"] = start_at.clone();
        if !start_at.is_null() && py::lt(&start_at, &job["end"])? {
            spans.push(json!([start_at, 1]));
            spans.push(json!([job["end"], -1]));
        }
    }
    sorted_by(&mut spans, Value::clone)?;
    let (mut active, mut peak) = (0i64, 0i64);
    let mut busy = json!(0);
    let mut prev = json!(0);
    for s in &spans {
        let (t, delta) = (&s[0], s[1].as_i64().unwrap_or(0));
        if active != 0 {
            busy = py::add(&busy, &py::sub(t, &prev)?)?;
        }
        active += delta;
        peak = peak.max(active);
        prev = t.clone();
    }
    let mut ordered: Vec<Value> = jobs.items.iter().map(|(_, j)| j.clone()).collect();
    sorted_by(&mut ordered, |j| {
        let first = if py::truthy(&j["start"]) {
            j["start"].clone()
        } else {
            j["end"].clone()
        };
        json!([first, j["job"]])
    })?;
    let missing = ordered
        .iter()
        .filter(|j| j["seconds"].is_null() && !py::eq(&j["conclusion"], &json!("skipped")))
        .count();
    let summed = if missing == 0 {
        let amounts: Vec<Value> = ordered
            .iter()
            .map(|j| {
                if py::truthy(&j["seconds"]) {
                    j["seconds"].clone()
                } else {
                    json!(0)
                }
            })
            .collect();
        py::sum(amounts.iter())?
    } else {
        Value::Null
    };
    let total = jobs.len() as i64;
    let entries: Vec<Value> = ordered
        .iter()
        .skip(start as usize)
        .take(limit as usize)
        .cloned()
        .collect();
    Ok(json!({
        "project": p, "jobs": total, "missing": missing, "span_seconds": span,
        "summed_seconds": summed, "observed_busy_seconds": busy,
        "observed_peak_parallel": peak, "critical_path_seconds": null,
        "dependencies": "unobserved", "idle_seconds": null, "attributed_cost": null,
        "entries": entries,
        "next_offset": if start + limit < total { json!(start + limit) } else { Value::Null },
    }))
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    if op == "metrics.stops" {
        let definition = metrics_definition()?;
        let opened = store::opened(c, &definition)?;
        require(
            py::truthy(py::item(&opened.progress, "complete")?),
            "metrics_catching_up",
            "",
        )?;
        return stops(&opened.db, &opened.progress, a);
    }
    let p = metrics_project_scope(c, a)?;
    require(!p.is_empty(), "metric_scope", "")?;
    if op == "metrics.deployment" {
        return rollout(c, &p, a);
    }
    if op == "metrics.allocate" {
        return allocate(c, &p, a);
    }
    if op == "metrics.intervals" {
        return intervals(c, &p, a);
    }
    let definition = metrics_definition()?;
    let opened = store::opened(c, &definition)?;
    let (db, state) = (&opened.db, &opened.progress);
    require(
        py::truthy(py::item(state, "complete")?),
        "metrics_catching_up",
        "",
    )?;
    if op == "metrics.timeline" {
        let mut result = timeline(db, &p, a)?;
        let mut gaps = metrics_feed_gaps(c, &p, "ci.job")?;
        if py::truthy(&result["missing"]) || result["span_seconds"].is_null() {
            gaps.push(json!("incomplete_timing"));
        }
        let complete = gaps.is_empty();
        result["gaps"] = Value::Array(gaps);
        result["complete"] = json!(complete);
        return Ok(result);
    }
    if op == "metrics.history" {
        let ok = keys_equal(a, &["project", "metric"]) && {
            let catalog = metrics_catalog()?;
            py::value::hashable(&a["metric"])?;
            py::within(&catalog, &a["metric"])?
        };
        require(ok, "invalid_measure", "")?;
        let buckets = sql_rows(
            db,
            "SELECT day,source,n,total,missing FROM daily
                WHERE project=? AND metric=? ORDER BY day DESC",
            &[json!(p), a["metric"].clone()],
        )?;
        let mut valid = Vec::new();
        let mut invalid = Vec::new();
        for r in &buckets {
            if py::le(&json!(0), py::item(r, "n")?)? {
                valid.push(r.clone());
            } else {
                invalid.push(r["day"].clone());
            }
        }
        let complete = valid.len() == buckets.len();
        return Ok(json!({
            "project": p, "metric": a["metric"], "precision": "local_expired_totals",
            "rows": valid, "invalid_days": invalid, "complete": complete,
        }));
    }
    let billing = op == "metrics.reconcile";
    if py::truthy(py::item(state, "truncated")?) {
        let since = a.get("since");
        let ok = !billing
            && since.is_some_and(is_int)
            && py::le(
                py::item(state, "detail_since")?,
                since.unwrap_or(&Value::Null),
            )?;
        require(ok, "outside_detail_window", "")?;
    }
    let mut peers = Map::new();
    let mut participant_gaps: Vec<&str> = Vec::new();
    let local = json!("local");
    let scope = py::get_default(a, "scope", &local)?.clone();
    let stamp = now();
    let mut rows = if billing {
        require(
            keys_equal(a, &["project", "provider", "period"]),
            "metric_scope",
            "",
        )?;
        let (provider, period) = (safe(&a["provider"])?, safe(&a["period"])?);
        decoded_rows(
            db,
            "SELECT * FROM facts WHERE project=? AND origin='' AND source='billing'
                      AND json_extract(tags,'$.provider')=? AND json_extract(tags,'$.period')=? LIMIT 10001",
            &[json!(p), json!(provider), json!(period)],
        )?
    } else {
        // Select starts first. Follow retries and corrections after the cohort closes, without
        // reading unrelated work into the sample.
        let window = cohort(&[], a, stamp)?;
        if py::eq(&scope, &json!("client")) {
            peers = metrics_participants(c, &p, "ticket.started")?;
            if peers.is_empty() {
                participant_gaps.push("no_participants");
            }
            let mut eligible: Vec<Value> = Vec::new();
            for pin in c.all("metric_peer")? {
                if !py::eq(py::item(&pin, "project")?, &json!(p))
                    || !py::truthy(py::item(&pin, "enabled")?)
                {
                    continue;
                }
                let empty = json!([]);
                let listed = py::iterate(py::get_default(&pin, "metrics", &empty)?)?;
                for m in &listed {
                    py::value::hashable(m)?;
                }
                if SCORE_METRICS
                    .iter()
                    .all(|s| listed.iter().any(|m| py::eq(m, &json!(s))))
                {
                    let peer = py::item(&pin, "peer")?.clone();
                    py::value::hashable(&peer)?;
                    eligible.push(peer);
                }
            }
            let outside = peers
                .keys()
                .any(|k| !eligible.iter().any(|e| py::eq(e, &json!(k))));
            let mut stale = false;
            for peer in peers.values() {
                if !py::truthy(py::item(peer, "current")?) {
                    stale = true;
                    break;
                }
            }
            if outside || stale {
                participant_gaps.push("participant_incomplete");
            }
        }
        let mut origins = vec![json!("")];
        origins.extend(peers.keys().map(|k| json!(k)));
        let origins = canonical(&Value::Array(origins)).map_err(|_| Error::raised("ValueError"))?;
        decoded_rows(
            db,
            "WITH starts AS (
                SELECT origin,json_extract(tags,'$.ticket') FROM facts WHERE project=?
                  AND origin IN (SELECT value FROM json_each(?)) AND metric='ticket.started'
                  AND at>=? AND at<? AND NOT EXISTS (
                     SELECT 1 FROM json_each(?) AS f WHERE json_extract(tags,'$.'||f.key) IS NOT f.value))
                SELECT * FROM facts WHERE project=? AND metric IN (SELECT value FROM json_each(?))
                    AND (origin,json_extract(tags,'$.ticket')) IN starts LIMIT 10001",
            &[
                json!(p),
                json!(origins),
                window["since"].clone(),
                window["until"].clone(),
                json!(canonical(&window["filters"]).map_err(|_| Error::raised("ValueError"))?),
                json!(p),
                json!(canonical(&json!(SCORE_METRICS)).map_err(|_| Error::raised("ValueError"))?),
            ],
        )?
    };
    require(rows.len() <= 10000, "narrow_window", "")?;
    if billing {
        let (provider, period) = (safe(&a["provider"])?, safe(&a["period"])?);
        let mut result = balance(&rows, &provider, &period)?;
        let gaps = metrics_feed_gaps(c, &p, "billing.total_usd")?;
        let incomplete = !gaps.is_empty();
        result["gaps"] = Value::Array(gaps);
        if incomplete {
            result["complete"] = json!(false);
            result["fully_attributed"] = json!(false);
        }
        let mut out = Map::new();
        out.insert("project".into(), json!(p));
        out.extend(obj(result));
        return Ok(Value::Object(out));
    }
    // Bind both ticket and attempt IDs to their actual controller origin.
    if !peers.is_empty() {
        for row in rows.iter_mut() {
            let origin = py::item(row, "origin")?.clone();
            for key in ["ticket", "attempt"] {
                if py::within(&row["tags"], &json!(key))? {
                    let bound = hash(&json!([origin, row["tags"][key]]))?;
                    row["tags"][key] = json!(bound);
                }
            }
        }
    }
    let mut score = cohort(&rows, a, stamp)?;
    if let Value::Array(gaps) = &mut score["gaps"] {
        gaps.extend(participant_gaps.iter().map(|g| json!(g)));
    }
    if score["basis"] != json!("verified")
        && !metrics_feed_gaps(c, &p, "outcome.accepted")?.is_empty()
        && let Value::Array(gaps) = &mut score["gaps"]
    {
        gaps.push(json!("source_incomplete"));
    }
    if py::truthy(&score["gaps"]) {
        let m = score.as_object_mut().expect("score is a dict");
        m.insert("complete".into(), json!(false));
        m.insert("outcomes_per_slot_hour".into(), Value::Null);
        m.insert("acceptance_per_start".into(), Value::Null);
        m.insert("confirmed_attempt_cash_per_outcome".into(), Value::Null);
    }
    let mut out = Map::new();
    out.insert("project".into(), json!(p));
    out.insert("scope".into(), scope);
    out.insert("participants".into(), Value::Object(peers));
    out.extend(obj(score));
    Ok(Value::Object(out))
}

/// `metrics.definition()`.
fn metrics_definition() -> Result<Value, Error> {
    Ok(json!(super::metrics::definition()))
}

/// `metrics.project_scope(c, a)`.
fn metrics_project_scope(c: &mut Store, a: &Value) -> Result<String, Error> {
    super::metrics::project_scope(c, a)
}

/// `metrics.record(c, a)`.
fn metrics_record(c: &mut Store, a: &Value) -> Result<Value, Error> {
    super::metrics::record(c, a, "", None)
}

/// `metrics.feed_gaps(c, project, name)`.
fn metrics_feed_gaps(c: &mut Store, project: &str, name: &str) -> Result<Vec<Value>, Error> {
    Ok(super::metrics::feed_gaps(c, project, name)?
        .into_iter()
        .map(Value::String)
        .collect())
}

/// `metrics.catalog()`.
fn metrics_catalog() -> Result<Value, Error> {
    Ok(Value::Object(super::metrics::catalog()))
}

/// `metrics.participants(c, project, name)`.
fn metrics_participants(
    c: &mut Store,
    project: &str,
    name: &str,
) -> Result<Map<String, Value>, Error> {
    super::metrics::participants(c, project, Some(name))
}
