//! Port of `engine/economy.py`: local forecasting, admission, routing, and accounting.
//!
//! The estimate is descriptive. Reservation uses limits imposed on all enclosing scopes and never
//! takes a spending authorization from a forecast.
//!
//! `reproduce` and `diagnostic.*` are delegated to `economy_replay`; the learning, objective and
//! experiment operations to `economy_learn` (which registers them as its own owner). Like Python,
//! `reserve` and `settle` read `time.monotonic_ns()` directly and `capacity.import` and
//! `capacity.measure` time real threads with `perf_counter`: comparison fixtures cannot depend on
//! those values.

use super::Owner;
use super::economy_routes;
use super::worker_policy;
use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Store, now, require, uid};
use serde_json::{Map, Value, json};
use std::cmp::Ordering;

pub const OWNER: Owner = Owner {
    module: "economy",
    ops: &[
        "quote",
        "cost.policy",
        "cost.list",
        "cost.usage",
        "cost.routes",
        "cost.results",
        "capacity.measure",
        "capacity.import",
        "capacity.set",
        "capacity.sample",
        "diagnostic.export",
        "diagnostic.replay",
        "diagnostic.followup",
        "diagnostic.capture",
        "reproduce",
    ],
    // The `ECONOMY_LEARN` operations, which `economy.handle` passes on to `economy_learn`, are
    // registered by `economy_learn`'s own owner, with its calls.
    calls: &[],
    handle,
};

/// `MODES`: name and weights, in Python's dict order.
const MODES: &[(&str, [f64; 3])] = &[
    ("economical", [1.0, 0.05, 0.2]),
    ("balanced", [1.0, 0.2, 0.2]),
    ("performance", [0.2, 1.0, 0.1]),
    ("high-assurance", [1.0, 0.25, 0.1]),
    ("adaptive", [1.0, 0.15, 0.15]),
    ("custom", [1.0, 0.1, 0.1]),
];
pub const KINDS: [&str; 4] = ["input", "output", "read", "write"];
const LIMIT_KEYS: [&str; 6] = [
    "cash",
    "seconds",
    "compute",
    "quota",
    "storage",
    "experiments",
];

/// `LIMITS`.
fn limits() -> Value {
    json!({"cash": 0, "seconds": 900, "compute": 900, "quota": 16, "storage": 4i64 << 30, "experiments": 6})
}

/// `GLOBAL`.
fn global() -> Value {
    json!({"cash": 0, "seconds": 1_000_000_000, "compute": 1_000_000_000, "quota": 1_000_000_000,
           "storage": 1i64 << 42, "experiments": 1000})
}

/// `MODES[mode]` as Python's tuple of weights (ints stay ints).
fn mode_weights(mode: &Value) -> Result<Value, Error> {
    py::value::hashable(mode)?;
    let found = MODES.iter().find(|(m, _)| mode.as_str() == Some(m));
    let Some((_, w)) = found else {
        return Err(Error::raised("KeyError"));
    };
    Ok(Value::Array(
        w.iter()
            .map(|x| {
                if x.fract() == 0.0 {
                    json!(*x as i64)
                } else {
                    json!(x)
                }
            })
            .collect(),
    ))
}

fn is_mode(mode: &Value) -> Result<bool, Error> {
    py::value::hashable(mode)?;
    Ok(MODES.iter().any(|(m, _)| mode.as_str() == Some(m)))
}

// ---- Python value helpers.

fn item<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::value::getitem(d, key)
}

/// `d.get(key)`: None when missing, AttributeError unless `d` is a dict.
fn get(d: &Value, key: &str) -> Result<Value, Error> {
    get_or(d, key, Value::Null)
}

/// `d.get(key, default)` with the default already evaluated, as Python does.
fn get_or(d: &Value, key: &str, default: Value) -> Result<Value, Error> {
    match d {
        Value::Object(m) => Ok(m.get(key).cloned().unwrap_or(default)),
        _ => Err(Error::raised("AttributeError")),
    }
}

/// `key in d` for a dict.
fn has(d: &Value, key: &str) -> bool {
    d.as_object().is_some_and(|m| m.contains_key(key))
}

fn truthy(v: &Value) -> bool {
    py::truthy(v)
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

/// `a OP b` for values Python can order; TypeError otherwise.
fn order(a: &Value, b: &Value) -> Result<Ordering, Error> {
    py::cmp(a, b).ok_or_else(|| Error::raised("TypeError"))
}

fn lt(a: &Value, b: &Value) -> Result<bool, Error> {
    Ok(order(a, b)? == Ordering::Less)
}

fn gt(a: &Value, b: &Value) -> Result<bool, Error> {
    Ok(order(a, b)? == Ordering::Greater)
}

fn le(a: &Value, b: &Value) -> Result<bool, Error> {
    Ok(order(a, b)? != Ordering::Greater)
}

fn ge(a: &Value, b: &Value) -> Result<bool, Error> {
    Ok(order(a, b)? != Ordering::Less)
}

/// `max(a, b)`: the first of equal values.
fn max2(a: &Value, b: &Value) -> Result<Value, Error> {
    Ok(py::extreme([a, b], true)?.clone())
}

/// `min(a, b)`: the first of equal values.
fn min2(a: &Value, b: &Value) -> Result<Value, Error> {
    Ok(py::extreme([a, b], false)?.clone())
}

/// `x in (values...)`: Python equality, which never raises.
fn among(x: &Value, values: &[&str]) -> bool {
    values.iter().any(|v| py::eq(x, &json!(v)))
}

/// Python iteration of a JSON value: list items, string characters or dict keys.
fn iterate(v: &Value) -> Result<Vec<Value>, Error> {
    match v {
        Value::Array(a) => Ok(a.clone()),
        Value::String(s) => Ok(s.chars().map(|ch| json!(ch.to_string())).collect()),
        Value::Object(m) => Ok(m.keys().map(|k| json!(k)).collect()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `len(v)`.
fn length(v: &Value) -> Result<i64, Error> {
    match v {
        Value::Array(a) => Ok(a.len() as i64),
        Value::String(s) => Ok(py::len(s) as i64),
        Value::Object(m) => Ok(m.len() as i64),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `sorted(items)`: TypeError when Python would meet two items it cannot order.
fn sorted(mut items: Vec<Value>) -> Result<Vec<Value>, Error> {
    if items.len() >= 2 {
        for i in 0..items.len() {
            for j in i + 1..items.len() {
                order(&items[i], &items[j])?;
            }
        }
    }
    py::sort_by_key(&mut items, Value::clone);
    Ok(items)
}

/// `sorted(items, key=...)` with the same TypeError rule.
fn sorted_by(
    mut items: Vec<Value>,
    key: impl Fn(&Value) -> Result<Value, Error>,
) -> Result<Vec<Value>, Error> {
    let keys: Vec<Value> = items.iter().map(&key).collect::<Result<_, _>>()?;
    if keys.len() >= 2 {
        for i in 0..keys.len() {
            for j in i + 1..keys.len() {
                order(&keys[i], &keys[j])?;
            }
        }
    }
    let mut pairs: Vec<(Value, Value)> = keys.into_iter().zip(items.drain(..)).collect();
    py::sort_by_key(&mut pairs, |(k, _)| k.clone());
    Ok(pairs.into_iter().map(|(_, v)| v).collect())
}

/// Add `x` to a Python set kept as a list: hashed membership, first value kept.
fn set_add(set: &mut Vec<Value>, x: Value) -> Result<(), Error> {
    if !py::value::member(set, &x)? {
        set.push(x);
    }
    Ok(())
}

/// `{**a, **b}`: TypeError unless `b` is a mapping.
fn splat(a: &Value, b: &Value) -> Result<Value, Error> {
    match b {
        Value::Object(_) => Ok(py::merge(a, b.clone())),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `d[key] = d.get(key, 0) + n`.
fn accumulate(d: &mut Map<String, Value>, key: &str, n: &Value) -> Result<(), Error> {
    let total = py::add(d.get(key).unwrap_or(&json!(0)), n)?;
    d.insert(key.to_string(), total);
    Ok(())
}

/// A record ID taken from data for `c.put`: Python would store a non-text ID as it is.
fn text_id(id: &Value) -> Result<String, Error> {
    match id {
        Value::String(s) => Ok(s.clone()),
        _ => Err(Error::new(FALLBACK, "non-text record key")),
    }
}

fn object(v: Value) -> Result<Map<String, Value>, Error> {
    match v {
        Value::Object(m) => Ok(m),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `c.put(kind, id, data, expected)` for any `expected` value: Python compares `rev == expected`.
fn put_expected(
    c: &Store,
    kind: &str,
    id: &str,
    data: &Map<String, Value>,
    expected: &Value,
) -> Result<Value, Error> {
    require(c.in_transaction(), "unlocked", "")?;
    if expected.is_null() {
        return c.put(kind, id, data, None);
    }
    let rev = match c.get(kind, id)? {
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
    c.put(kind, id, data, Some(rev))
}

/// `c.get(kind, id, {})` for an ID taken from data.
fn get_record(c: &Store, kind: &str, id: &Value) -> Result<Value, Error> {
    Ok(c.get_value(kind, id)?.unwrap_or(json!({})))
}

/// `time.monotonic_ns()`: the clock Python reads (mach_absolute_time on macOS).
fn monotonic_ns() -> i64 {
    #[cfg(target_os = "macos")]
    let clock = libc::CLOCK_UPTIME_RAW;
    #[cfg(not(target_os = "macos"))]
    let clock = libc::CLOCK_MONOTONIC;
    let mut ts = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    // SAFETY: clock_gettime writes one timespec we own.
    #[allow(unsafe_code)]
    unsafe {
        libc::clock_gettime(clock, &mut ts);
    }
    ts.tv_sec * 1_000_000_000 + ts.tv_nsec
}

// ---- economy.py.

/// `numeric(x)`: a finite, non-negative int or float (never a bool).
pub fn numeric(x: &Value) -> bool {
    match x {
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                i >= 0
            } else if n.is_u64() {
                true
            } else {
                n.as_f64().is_some_and(|f| f.is_finite() && f >= 0.0)
            }
        }
        _ => false,
    }
}

/// `_policy(c, project)`.
pub fn policy(c: &Store, project: &Value) -> Result<Value, Error> {
    let factory = c.get("allowance", "factory")?.unwrap_or(json!({}));
    let Value::String(name) = project else {
        return Err(Error::raised("TypeError"));
    };
    let local = c
        .get("allowance", &format!("project-{name}"))?
        .unwrap_or(json!({}));
    let mut base = py::merge(&factory, local.clone());
    let mut ceilings = Vec::new();
    for p in [&factory, &local] {
        ceilings.push(splat(&global(), &get_or(p, "limits", json!({}))?)?);
    }
    base["ceilings"] = Value::Array(ceilings);
    Ok(base)
}

/// `_class(t)`: the comparable work class of a ticket.
pub fn class(t: &Value) -> Result<String, Error> {
    let project = item(t, "project")?.clone();
    let area = get(t, "area")?;
    let risk = get(t, "risk")?;
    let kind = get(t, "kind")?;
    let role = get_or(t, "role", json!("implementation"))?;
    let scope = sorted(iterate(&get_or(t, "scope", json!([]))?)?)?;
    let dependencies = length(&get_or(t, "dependencies", json!([]))?)?;
    hash(&json!([
        project,
        area,
        risk,
        kind,
        role,
        scope,
        dependencies
    ]))
}

/// `_rates(c, t, policy)`.
fn rates(c: &Store, t: &Value, policy: &Value) -> Result<Value, Error> {
    let mut table = match get_or(policy, "prices", json!({}))? {
        Value::Object(m) => m,
        _ => return Err(Error::new(FALLBACK, "prices are not a dict")),
    };
    for profile in iterate(&options(t)?)? {
        let p = get_record(c, "profile", &profile)?;
        let price = get(&p, "price")?;
        if !(truthy(&price) && truthy(&get(&p, "model")?)) {
            continue;
        }
        let Value::Object(prices) = &price else {
            continue;
        };
        if !KINDS
            .iter()
            .filter(|k| prices.contains_key(**k))
            .all(|k| numeric(&prices[*k]))
        {
            continue;
        }
        match item(&p, "model")? {
            Value::String(model) => {
                if !table.contains_key(model) {
                    table.insert(model.clone(), price.clone());
                }
            }
            Value::Array(_) | Value::Object(_) => return Err(Error::raised("TypeError")),
            _ => return Err(Error::new(FALLBACK, "non-text model key")),
        }
    }
    Ok(Value::Object(table))
}

/// `equivalent(tokens, model, rates)`: API-equivalent USD, or None when a count is unpriced.
pub fn equivalent(tokens: &Value, model: &Value, rates: &Value) -> Result<Value, Error> {
    let Value::Object(rates) = rates else {
        return Err(Error::raised("AttributeError"));
    };
    py::value::hashable(model)?;
    let price = match model {
        Value::String(m) => rates.get(m).cloned().unwrap_or(json!({})),
        _ => json!({}),
    };
    if !truthy(tokens) {
        return Ok(Value::Null);
    }
    let Value::Object(tokens) = tokens else {
        return Err(Error::raised("AttributeError"));
    };
    for (k, n) in tokens {
        if truthy(n) && !numeric(&get(&price, k)?) {
            return Ok(Value::Null);
        }
    }
    let mut products = Vec::new();
    for (k, n) in tokens {
        products.push(py::mul(&get_or(&price, k, json!(0))?, n)?);
    }
    py::truediv(&py::sum(&products)?, &json!(1_000_000))
}

/// `_options(t)`: the candidate profiles, as Python's value (iterated by callers).
pub fn options(t: &Value) -> Result<Value, Error> {
    let profiles = get(t, "profiles")?;
    if truthy(&profiles) {
        return Ok(profiles);
    }
    let profile = get(t, "profile")?;
    Ok(json!([if truthy(&profile) {
        profile
    } else {
        json!("offline")
    }]))
}

/// `v[0]`.
fn first(v: &Value) -> Result<Value, Error> {
    match v {
        Value::Array(a) => a
            .first()
            .cloned()
            .ok_or_else(|| Error::raised("IndexError")),
        Value::String(s) => s
            .chars()
            .next()
            .map(|ch| json!(ch.to_string()))
            .ok_or_else(|| Error::raised("IndexError")),
        Value::Object(_) => Err(Error::raised("KeyError")),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `forecast(c, ticket, selected=None)`.
pub fn forecast(c: &Store, ticket: &Value, selected: Option<&Value>) -> Result<Value, Error> {
    let policy = policy(c, item(ticket, "project")?)?;
    let rates = rates(c, ticket, &policy)?;
    let selected = selected.filter(|s| truthy(s));
    let profile = match selected {
        Some(s) => s.clone(),
        None => first(&options(ticket)?)?,
    };
    let deployed = get(&get_record(c, "profile", &profile)?, "model")?;
    let tmodel = get(ticket, "model")?;
    let model = [
        if selected.is_some() {
            &deployed
        } else {
            &tmodel
        },
        &deployed,
        &tmodel,
    ]
    .into_iter()
    .find(|v| truthy(v))
    .cloned()
    .unwrap_or(json!("default"));
    // One setup, then incremental effort per acceptance boundary. No recursive inference.
    let acceptance = length(&get_or(ticket, "acceptance", json!([]))?)?;
    let units = acceptance.max(1) + length(&get_or(ticket, "dependencies", json!([]))?)?;
    let size = 10_000 + 5_000 * units;
    let templates = get_or(&policy, "templates", json!({}))?;
    let Value::Object(template_map) = &templates else {
        return Err(Error::raised("AttributeError"));
    };
    let kind = get(ticket, "kind")?;
    py::value::hashable(&kind)?;
    let fallback = json!({"input": size, "output": py::floordiv(size, 10)});
    let default = match &kind {
        Value::String(k) => template_map.get(k).cloned().unwrap_or(fallback),
        _ => fallback,
    };
    let case = class(ticket)?;
    let previous = c
        .get("calibration", &hash(&json!([case, profile]))?)?
        .unwrap_or(json!({}));
    let enabled = truthy(&get_or(&policy, "estimator", json!(true))?)
        && truthy(&get(&previous, "adopt")?)
        && py::eq(
            &get(&previous, "profile_revision")?,
            &get(&get_record(c, "profile", &profile)?, "rev")?,
        );
    let expected = if enabled {
        item(&previous, "median")?.clone()
    } else {
        default.clone()
    };
    let exposure = equivalent(&expected, &model, &rates)?;
    let broad = !enabled
        && !match &kind {
            Value::String(k) => template_map.contains_key(k),
            _ => false,
        };
    let setup = if broad {
        equivalent(&json!({"input": 10000, "output": 1000}), &model, &rates)?
    } else {
        Value::Null
    };
    let mut groups = Vec::new();
    for v in iterate(&get_or(ticket, "scope", json!([]))?)? {
        let Value::String(s) = v else {
            return Err(Error::raised("AttributeError"));
        };
        set_add(&mut groups, json!(s.split('/').next().unwrap_or("")))?;
    }
    let setup_group = hash(&json!([profile, model, sorted(groups)?, rates]))?;
    let factor = if enabled {
        item(&previous, "factor")?.clone()
    } else {
        json!(1.6)
    };
    let upper = if exposure.is_null() {
        Value::Null
    } else {
        py::mul(&exposure, &factor)?
    };
    let budget = get_or(ticket, "budget", json!({}))?;
    let cash_cap = get_or(&budget, "cash", json!(0))?;
    let capacity_seconds = get_or(&budget, "seconds", json!(900))?;
    Ok(json!({
        "estimator": if enabled { "historical/1" } else { "broad/1" },
        "comparable": case,
        "pricing": rates,
        "currency": "USD",
        "priced_at": now(),
        "profile": profile,
        "model": model,
        "tokens": expected,
        "baseline": default,
        "api_equivalent": exposure,
        "shared_setup_usd": setup,
        "setup_group": setup_group,
        "upper_usd": upper,
        "range_factor": [0.45, factor],
        "confidence": if enabled { "limited" } else { "low" },
        "status": if exposure.is_null() { "unpriced" } else { "priced" },
        "scope": get_or(ticket, "scope", json!([]))?,
        "objective": get(ticket, "title")?,
        "assumptions": {
            "shared_setup": "one per feature",
            "risk": "one review and repair allowance",
            "operating_cost": "unknown",
            "stage_weights": {
                "investigate": 0.1,
                "implement": 0.35,
                "test": 0.2,
                "review": 0.1,
                "repair": 0.15,
                "deploy": 0.05,
                "observe": 0.05,
            },
        },
        "alternatives": ["leave unchanged", "measure demand", "deliver scope"],
        "cash_cap": cash_cap,
        "capacity_seconds": capacity_seconds,
    }))
}

/// `_available(c, t, policy)`: the remaining allowance and the enclosing scopes.
fn available(
    c: &Store,
    t: &Value,
    policy: &Value,
) -> Result<(Value, Vec<Value>, Vec<Value>), Error> {
    let tid = item(t, "id")?;
    let ceilings = item(policy, "ceilings")?;
    let project = item(t, "project")?;
    let (Value::String(tid_text), Value::String(project_text)) = (tid, project) else {
        return Err(Error::raised("TypeError"));
    };
    let mut scopes: Vec<(String, Value)> = vec![
        ("factory".into(), ceilings[0].clone()),
        (format!("project:{project_text}"), ceilings[1].clone()),
        (
            format!("ticket:{tid_text}"),
            splat(&limits(), &get_or(t, "budget", json!({}))?)?,
        ),
    ];
    let mut parent = get(t, "parent")?;
    while truthy(&parent) {
        let p = c.need_value("ticket", &parent)?;
        require(
            py::eq(item(&p, "project")?, project) && scopes.len() < 20,
            "invalid_parent",
            "",
        )?;
        let Value::String(name) = &parent else {
            return Err(Error::raised("TypeError"));
        };
        scopes.push((
            format!("ticket:{name}"),
            splat(&limits(), &get_or(&p, "budget", json!({}))?)?,
        ));
        parent = get(&p, "parent")?;
    }
    let mut left = ceilings[0].clone();
    let ledger = c.all("reservation")?;
    for (scope, lim) in &scopes {
        for k in LIMIT_KEYS {
            require(numeric(item(lim, k)?), "invalid_budget", k)?;
            let mut debits = Vec::new();
            for x in &ledger {
                if py::contains(item(x, "scopes")?, &json!(scope)) {
                    debits.push(item(item(x, "debit")?, k)?.clone());
                }
            }
            let used = py::sum(&debits)?;
            let rest = py::sub(item(lim, k)?, &used)?;
            let smaller = min2(item(&left, k)?, &rest)?;
            left[k] = smaller;
        }
    }
    Ok((
        left,
        scopes.into_iter().map(|(s, _)| json!(s)).collect(),
        ledger,
    ))
}

/// `_checkout_floor(c, t)`: estimate the minimum size of files materialized for this attempt.
fn checkout_floor(c: &Store, t: &Value) -> Result<Value, Error> {
    if among(&get(t, "role")?, &["evaluation", "foreman"]) {
        return Ok(json!(0));
    }
    let p = c.need_value("project", item(t, "project")?)?;
    if truthy(&get(&p, "preserved_assets")?)
        || truthy(&get(&get_or(&p, "policy", json!({}))?, "omit_private")?)
    {
        // Use the same path, mode and object checks as sparse checkout.
        let Value::Object(mirrors) = item(&p, "mirrors")? else {
            return Err(Error::new(FALLBACK, "mirrors outside a dict"));
        };
        let mut pins = Map::new();
        for name in mirrors.keys() {
            let Value::String(branch) = item(&p, "branch")? else {
                return Err(Error::raised("TypeError"));
            };
            pins.insert(name.clone(), json!(format!("refs/heads/{branch}")));
        }
        // `knowledge.git(root, *args, binary=True)`.
        let mut git = |root: &Value, args: &[Value], _: Option<&[u8]>| -> Result<Vec<u8>, Error> {
            let args: Vec<&str> = args
                .iter()
                .map(|a| a.as_str().ok_or_else(|| Error::raised("TypeError")))
                .collect::<Result<_, _>>()?;
            super::knowledge::run_git(std::path::Path::new(&py::str(root)), &args)
        };
        let mut size = 0i64;
        super::delivery_inputs::entries(&p, &Value::Object(pins), &mut git, &mut |_, row| {
            size += row.4;
            Ok(())
        })?;
        return Ok(json!(size));
    }
    let mirrors = get_or(&p, "mirrors", json!({}))?;
    let Value::Object(mirrors) = mirrors else {
        return Err(Error::raised("AttributeError"));
    };
    let mut size: i64 = 0;
    for mirror in mirrors.values() {
        let branch = item(&p, "branch")?
            .as_str()
            .ok_or_else(|| Error::raised("TypeError"))?;
        let reference = format!("refs/heads/{branch}");
        let tree = super::knowledge::run_git(
            std::path::Path::new(&py::str(mirror)),
            &["ls-tree", "-rzl", reference.as_str()],
        )?;
        for line in tree.split(|b| *b == 0) {
            if line.is_empty() {
                continue;
            }
            let Some(tab) = line.iter().position(|b| *b == b'\t') else {
                return Err(Error::raised("ValueError"));
            };
            let (head, path) = (&line[..tab], &line[tab + 1..]);
            // A reservation is only useful if checkout can represent the whole tree.
            super::delivery_inputs::path_text(path)?;
            let length = head
                .split(|b| b.is_ascii_whitespace() || *b == 0x0b)
                .rfind(|w| !w.is_empty())
                .ok_or_else(|| Error::raised("IndexError"))?;
            if length.iter().all(u8::is_ascii_digit) {
                let n: i64 = std::str::from_utf8(length)
                    .ok()
                    .and_then(|t| t.parse().ok())
                    .ok_or_else(|| Error::new(FALLBACK, "object size beyond 64 bits"))?;
                size = size
                    .checked_add(n)
                    .ok_or_else(|| Error::new(FALLBACK, "size beyond 64 bits"))?;
            }
        }
    }
    Ok(json!(size))
}

/// `_bytes(paths)`: the apparent size of every file under the paths, links not followed.
fn bytes(paths: &Value) -> Result<i64, Error> {
    let Value::Object(paths) = paths else {
        return Err(Error::raised("AttributeError"));
    };
    let mut total = 0i64;
    for path in paths.values() {
        let Value::String(path) = path else {
            return Err(Error::raised("TypeError"));
        };
        total += walk(std::path::Path::new(path))?;
    }
    Ok(total)
}

/// `os.walk(top, followlinks=False)` summing `os.lstat(file).st_size`; listing errors are ignored.
fn walk(top: &std::path::Path) -> Result<i64, Error> {
    use std::os::unix::fs::MetadataExt;
    let Ok(entries) = std::fs::read_dir(top) else {
        return Ok(0);
    };
    let mut total = 0i64;
    let mut dirs = Vec::new();
    for entry in entries {
        let Ok(entry) = entry else {
            break;
        };
        let path = entry.path();
        // DirEntry.is_dir() follows links; a link to a directory is listed but not entered.
        let is_dir = std::fs::metadata(&path).is_ok_and(|m| m.is_dir());
        if is_dir {
            let link = std::fs::symlink_metadata(&path).is_ok_and(|m| m.file_type().is_symlink());
            if !link {
                dirs.push(path);
            }
            continue;
        }
        match std::fs::symlink_metadata(&path) {
            Ok(m) => total += m.size() as i64,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => continue,
            Err(e) => return Err(py::value::os_error(&e)),
        }
    }
    for dir in dirs {
        total += walk(&dir)?;
    }
    Ok(total)
}

/// `check_storage(c, attempt_id, paths)`.
pub fn check_storage(c: &Store, attempt_id: &str, paths: &Value) -> Result<Value, Error> {
    let r = c.need("reservation", attempt_id)?;
    let measured = json!(bytes(paths)?);
    let peak = max2(&measured, &get_or(&r, "peak_storage", json!(0))?)?;
    if !py::eq(&peak, &get(&r, "peak_storage")?) {
        let mut data = object(r.clone())?;
        data.insert("peak_storage".into(), peak.clone());
        c.put("reservation", attempt_id, &data, None)?;
    }
    require(
        le(&peak, item(item(&r, "limits")?, "storage")?)?,
        "storage_budget",
        &py::str(&peak),
    )?;
    Ok(peak)
}

/// `shutil.disk_usage(path).free`.
fn disk_free(path: &std::path::Path) -> Result<i64, Error> {
    use std::os::unix::ffi::OsStrExt;
    let c_path = std::ffi::CString::new(path.as_os_str().as_bytes())
        .map_err(|_| Error::raised("ValueError"))?;
    // SAFETY: statvfs fills a struct we own from a NUL-terminated path.
    #[allow(unsafe_code)]
    let (rc, st) = unsafe {
        let mut st: libc::statvfs = std::mem::zeroed();
        let rc = libc::statvfs(c_path.as_ptr(), &mut st);
        (rc, st)
    };
    if rc != 0 {
        return Err(py::value::os_error(&std::io::Error::last_os_error()));
    }
    #[allow(clippy::unnecessary_cast)]
    Ok(st.f_bavail as i64 * st.f_frsize as i64)
}

/// `reserve(c, ticket, attempt_id)`: choose a profile and hold its limits in every scope.
pub fn reserve(c: &Store, ticket: &Value, attempt_id: &str) -> Result<Value, Error> {
    let t = ticket;
    require(
        !c.get("reservation", attempt_id)?
            .is_some_and(|r| truthy(&r)),
        "duplicate_reservation",
        "",
    )?;
    let policy = policy(c, item(t, "project")?)?;
    let (left, scopes, ledger) = available(c, t, &policy)?;
    let mode = get_or(&policy, "mode", json!("economical"))?;
    let default_weights = mode_weights(&mode)?;
    let weights = get_or(&policy, "weights", default_weights)?;
    let w = |i: usize| -> Result<Value, Error> {
        match &weights {
            Value::Array(a) => a.get(i).cloned().ok_or_else(|| Error::raised("IndexError")),
            _ => Err(Error::new(FALLBACK, "weights are not a list")),
        }
    };
    let role = get_or(t, "role", json!("implementation"))?;
    let exp = i64::from(truthy(&get(t, "experiment")?));
    let optional = exp != 0 || py::eq(&role, &json!("maintenance"));
    let free = disk_free(&c.home)?;
    let reserve_disk = get_or(&policy, "reserve_disk", json!(256i64 << 20))?;
    require(
        gt(
            &json!(free),
            &py::mul(&reserve_disk, &json!(if optional { 2 } else { 1 }))?,
        )?,
        "storage_pressure",
        "",
    )?;
    let mut smallest = item(&left, "quota")?.clone();
    for k in ["storage", "seconds", "compute"] {
        smallest = min2(&smallest, item(&left, k)?)?;
    }
    require(
        ge(item(&left, "experiments")?, &json!(exp))? && ge(&smallest, &json!(1))?,
        "budget_exhausted",
        "",
    )?;
    let floor = checkout_floor(c, t)?;
    require(
        le(&floor, &min2(&json!(free), item(&left, "storage")?)?)?,
        "storage_budget",
        "",
    )?;
    let mut eligible: Map<String, Value> = Map::new();
    let mut options_map: Map<String, Value> = Map::new();
    let tclass = class(t)?;
    let learned = c
        .get("choice", &hash(&json!([tclass, role]))?)?
        .unwrap_or(json!({}));
    let mut learned = economy_routes::monitor(c, &learned)?;
    let independent = !(truthy(&learned) || exp != 0 || truthy(&get(t, "mandatory")?));
    if py::eq(&get(&learned, "stage")?, &json!("observing")) || truthy(item(t, "tries")?) {
        learned = json!({});
    }
    if truthy(&get(&learned, "publisher")?) {
        let trust = get_record(c, "publisher", item(&learned, "publisher")?)?;
        if !truthy(&get(&trust, "enabled")?)
            || !py::eq(item(&trust, "rev")?, item(&learned, "trust")?)
        {
            learned = json!({});
        }
    }
    for name in iterate(&options(t)?)? {
        let Value::String(key) = &name else {
            return Err(Error::new(FALLBACK, "non-text profile name"));
        };
        let p = get_record(c, "profile", &name)?;
        let mut mismatch = false;
        for k in ["model", "effort"] {
            let want = get(t, k)?;
            if truthy(&want) && !py::eq(&get(&p, k)?, item(t, k)?) {
                mismatch = true;
                break;
            }
        }
        let quota_start = get_or(&p, "quota_start", json!(0))?;
        let mut quota_debits = Vec::new();
        for x in &ledger {
            if py::eq(item(x, "profile")?, &name) && ge(item(x, "at")?, &quota_start)? {
                quota_debits.push(item(item(x, "debit")?, "quota")?.clone());
            }
        }
        let used = py::sum(&quota_debits)?;
        let cap = if truthy(&get(&p, "metered")?) {
            get(&p, "enforced_cash")?
        } else {
            json!(0)
        };
        let mut reasons: Vec<Value> = Vec::new();
        let preference = worker_policy::rank(c, t, &p, &mut reasons)?;
        let roles = get_or(&p, "roles", json!([role.clone()]))?;
        if !truthy(&get(&p, "enabled")?) || !contains(&roles, &role)? {
            reasons.push(json!("authority"));
        }
        let projects = get(&p, "projects")?;
        if truthy(&projects) && !contains(&projects, item(t, "project")?)? {
            reasons.push(json!("project"));
        }
        if le(&get_or(&p, "expires", json!(now() + 1))?, &json!(now()))?
            || gt(&get_or(&p, "blocked_until", json!(0))?, &json!(now()))?
        {
            reasons.push(json!("unavailable"));
        }
        if truthy(&get(t, "mandatory")?) && mismatch {
            reasons.push(json!("mandatory"));
        }
        if !numeric(&cap)
            || gt(&cap, item(&left, "cash")?)?
            || (truthy(&get(&p, "metered")?) && !truthy(&get(&p, "hard_cap_reference")?))
        {
            reasons.push(json!("cash"));
        }
        if gt(
            &py::add(&used, &json!(1))?,
            &get_or(&p, "quota", json!(1e12))?,
        )? {
            reasons.push(json!("quota"));
        }
        if lt(
            &get_or(&p, "quality", json!(1))?,
            &get_or(t, "min_quality", json!(0))?,
        )? || !subset(
            &get_or(t, "tools", json!([]))?,
            &get_or(&p, "tools", json!([]))?,
        )? {
            reasons.push(json!("capability"));
        }
        if contains(
            &get_or(t, "exclude_identities", json!([]))?,
            &get_or(&p, "identity", name.clone())?,
        )? {
            reasons.push(json!("independence"));
        }
        let restriction = c
            .get("restriction", &hash(&json!([name, class(t)?]))?)?
            .unwrap_or(json!({}));
        if truthy(&get(&restriction, "active")?) {
            reasons.push(json!("drift"));
        }
        if reasons.is_empty() {
            eligible.insert(key.clone(), p.clone());
        }
        options_map.insert(
            key.clone(),
            json!({
                "excluded": reasons, "score": null, "acceptance": get(&p, "acceptance")?,
                "quota_used": used, "quota": get(&p, "quota")?, "window_start": get(&p, "quota_start")?,
                "preference": preference, "risk": get(t, "risk")?,
                "confidence": if has(&p, "acceptance") { "configured" } else { "unknown" },
            }),
        );
    }
    require(
        !eligible.is_empty(),
        "no_eligible_profile",
        &py::str(&Value::Object(options_map.clone())),
    )?;
    let baseline = get_record(c, "feature_baseline", item(t, "id")?)?;
    let frozen = {
        let f = get(t, "frozen")?;
        if truthy(&f) {
            f
        } else {
            get(&baseline, "forecast")?
        }
    };
    let pricing = if truthy(&frozen) {
        item(&frozen, "pricing")?.clone()
    } else {
        rates(c, t, &policy)?
    };
    let names: Vec<Value> = eligible.keys().map(|k| json!(k)).collect();
    let stratum = json!(hash(&json!([
        class(t)?,
        length(item(t, "acceptance")?)?,
        sorted(iterate(&get_or(t, "tools", json!([]))?)?)?,
        get(t, "scenario")?,
        get(t, "min_quality")?,
        get(t, "mandatory")?,
        sorted(names)?,
        hash(&pricing)?,
    ]))?);
    let mut priors: Map<String, Value> = Map::new();
    for (name, p) in &eligible {
        let fallback = if truthy(&get(p, "metered")?) {
            item(p, "enforced_cash")?.clone()
        } else {
            json!(0)
        };
        let cost = get_or(p, "expected_cost", fallback)?;
        priors.insert(
            name.clone(),
            py::truediv(&cost, &get_or(p, "acceptance", json!(1))?)?,
        );
    }
    let mut floors = json!({});
    let mut times = json!({});
    let reverted = py::eq(&get(&learned, "stage")?, &json!("reverted"))
        && py::eq(&get(&learned, "reason")?, &json!("cost_regression"));
    let is_adaptive = py::eq(&mode, &json!("adaptive"));
    if !truthy(item(t, "tries")?)
        && truthy(&w(0)?)
        && eligible.len() > 1
        && (is_adaptive || reverted)
    {
        let mut kinds: Vec<Value> = Vec::new();
        for (n, p) in &eligible {
            // A Python tuple `(preference, metered)`: hashable when its items are, so it is the
            // items, not the pair, that must pass `hashable` (a JSON array would always fail).
            let preference = &options_map[n]["preference"];
            py::value::hashable(preference)?;
            let pair = json!([preference, truthy(&get(p, "metered")?)]);
            if !kinds.iter().any(|k| py::eq(k, &pair)) {
                kinds.push(pair);
            }
        }
        if kinds.len() == 1 {
            let profiles = if is_adaptive && independent && truthy(&w(1)?) {
                Some(&eligible)
            } else {
                None
            };
            let (f, s) = economy_routes::adjustments(
                c,
                item(t, "project")?,
                Some(ledger.as_slice()),
                &stratum,
                &priors,
                if is_adaptive { None } else { Some(&learned) },
                profiles,
            )?;
            floors = f;
            times = s;
        }
    }
    let mut rank: Vec<Value> = Vec::new();
    for (name, p) in &eligible {
        let option = options_map
            .get_mut(name)
            .and_then(Value::as_object_mut)
            .ok_or_else(|| Error::raised("KeyError"))?;
        let mut cost = priors[name].clone();
        if let Some(fl) = floors.get(name) {
            option.insert("acceptance_cost".into(), fl.clone());
            cost = max2(&cost, item(fl, "floor")?)?;
        }
        let mut seconds = get_or(p, "expected_seconds", json!(60))?;
        if let Some(tm) = times.get(name) {
            option.insert("slot_time".into(), tm.clone());
            seconds = max2(&seconds, item(tm, "floor")?)?;
        }
        let pressure = if truthy(&get(p, "quota")?) {
            py::truediv(&option["quota_used"], item(p, "quota")?)?
        } else {
            json!(0)
        };
        let acceptance = get_or(p, "acceptance", json!(1))?;
        let spread = py::add(&py::mul(&w(1)?, &seconds)?, &py::mul(&w(2)?, &pressure)?)?;
        let mut score = py::add(
            &py::mul(&w(0)?, &cost)?,
            &py::truediv(&spread, &acceptance)?,
        )?;
        if among(&get(t, "risk")?, &["high", "critical"]) || py::eq(&mode, &json!("high-assurance"))
        {
            score = py::truediv(&score, &get_or(p, "acceptance", json!(1))?)?;
        }
        option.insert("score".into(), score.clone());
        let preferred = py::eq(&get(&learned, "profile")?, &json!(name))
            && py::eq(&get(&learned, "revision")?, item(p, "rev")?)
            && gt(&get_or(&learned, "until", json!(0))?, &json!(now()))?;
        rank.push(json!([
            option["preference"],
            !preferred,
            score,
            rank.len(),
            name
        ]));
    }
    let best = py::extreme(&rank, false)?;
    let name = best[4].as_str().unwrap_or_default().to_string();
    let p = c.need("profile", &name)?;
    let bound_value = py::extreme(
        [
            item(&left, "seconds")?,
            item(&left, "compute")?,
            &get_or(&p, "timeout", json!(900))?,
        ],
        false,
    )?
    .clone();
    let bound = int(&bound_value)?;
    require(bound > 0, "budget_exhausted", "")?;
    let debit = json!({
        "cash": if truthy(&get(&p, "metered")?) { item(&p, "enforced_cash")?.clone() } else { json!(0) },
        "seconds": bound,
        "compute": bound,
        "quota": 1,
        "experiments": exp,
        "storage": min2(item(&left, "storage")?, &json!(free))?,
    });
    // A child can start before its feature has ever been assigned. Preserve
    // the agreed parent scope without mutating that ticket's edit revision.
    for scope in scopes.iter().skip(3) {
        let scope = scope.as_str().unwrap_or_default();
        let parent = c.need("ticket", scope.strip_prefix("ticket:").unwrap_or(scope))?;
        let pid = text_id(item(&parent, "id")?)?;
        if !c.get("feature_baseline", &pid)?.is_some_and(|b| truthy(&b)) {
            let agreed = [get(&parent, "frozen")?, get(&parent, "reforecast")?]
                .into_iter()
                .find(truthy)
                .map_or_else(|| item(&parent, "forecast").cloned(), Ok)?;
            let data = object(json!({
                "project": item(t, "project")?, "forecast": agreed, "revision": item(&parent, "rev")?,
                "child": item(t, "id")?, "attempt": attempt_id,
            }))?;
            c.put("feature_baseline", &pid, &data, Some(0))?;
        }
    }
    let estimate = if truthy(&frozen) {
        frozen.clone()
    } else {
        forecast(c, t, Some(&json!(name)))?
    };
    let routing = worker_policy::resolve(c, t)?;
    let reason = format!(
        "{}eligible paired winner or minimum expected cost through acceptance{}{}",
        if routing.is_empty() {
            ""
        } else {
            "funding constraints and routing preference, then "
        },
        if truthy(&floors) {
            " with matched cost floors"
        } else {
            ""
        },
        if truthy(&times) {
            " with validated slot time floors"
        } else {
            ""
        },
    );
    let project = item(t, "project")?.clone();
    let tid = item(t, "id")?.clone();
    let provider = get(&p, "provider")?;
    let model = get(&p, "model")?;
    let effort = get(&p, "effort")?;
    let recommendation = get(t, "profile")?;
    let prediction = feedback_prediction(c, t)?;
    let mut requested = Map::new();
    for k in ["model", "effort", "mandatory"] {
        requested.insert(k.into(), get(t, k)?);
    }
    let peers: Map<String, Value> = eligible
        .iter()
        .map(|(k, profile)| Ok((k.clone(), item(profile, "rev")?.clone())))
        .collect::<Result<_, Error>>()?;
    let choice_evaluation = if py::eq(&get(&learned, "profile")?, &json!(name)) {
        get(&learned, "evaluation")?
    } else {
        Value::Null
    };
    let data = object(json!({
        "project": project,
        "ticket": tid,
        "role": role,
        "profile": name,
        "provider": provider,
        "model": model,
        "effort": effort,
        "recommendation": recommendation,
        "prediction": prediction,
        "requested": requested,
        "profile_revision": item(&p, "rev")?,
        "policy": mode,
        "policy_digest": hash(&policy)?,
        "ticket_revision": get(t, "rev")?,
        "routing": routing,
        "reason": reason,
        "alternatives": options_map,
        "scopes": scopes,
        "debit": debit,
        "limits": debit,
        "at": now(),
        "started_ns": monotonic_ns(),
        "status": "reserved",
        "forecast": estimate,
        "metered": truthy(&get(&p, "metered")?),
        "comparable": class(t)?,
        "stratum": stratum,
        "peers": peers,
        "choice_evaluation": choice_evaluation,
    }))?;
    c.put("reservation", attempt_id, &data, None)
}

/// `feedback.prediction(c, t)`.
fn feedback_prediction(c: &Store, t: &Value) -> Result<Value, Error> {
    super::feedback::prediction(c, t)
}

/// `feedback.external(c, tickets)`.
fn feedback_external(c: &Store, tickets: &[Value]) -> Result<Value, Error> {
    for t in tickets {
        py::value::hashable(t)?;
    }
    super::feedback::external(c, tickets)
}

/// `int(x)` for a number: truncation toward zero.
fn int(v: &Value) -> Result<i64, Error> {
    match py::Num::of(v)? {
        py::Num::Int(i) => Ok(i),
        py::Num::Float(f) if f.is_finite() && f.abs() < 9.2e18 => Ok(f.trunc() as i64),
        py::Num::Float(_) => Err(Error::new(FALLBACK, "integer beyond 64 bits")),
    }
}

/// `x in container`: list items, dict keys or a substring; TypeError otherwise.
fn contains(container: &Value, x: &Value) -> Result<bool, Error> {
    match container {
        Value::Array(_) => Ok(py::contains(container, x)),
        Value::Object(_) => {
            py::value::hashable(x)?;
            Ok(py::contains(container, x))
        }
        Value::String(_) if x.is_string() => Ok(py::contains(container, x)),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `set(a) <= set(b)`.
fn subset(a: &Value, b: &Value) -> Result<bool, Error> {
    let mut left = Vec::new();
    for x in iterate(a)? {
        set_add(&mut left, x)?;
    }
    let mut right = Vec::new();
    for x in iterate(b)? {
        set_add(&mut right, x)?;
    }
    Ok(left.iter().all(|x| right.iter().any(|y| py::eq(x, y))))
}

/// `settle(c, ticket, attempt_id, usage)`.
pub fn settle(c: &Store, ticket: &Value, attempt_id: &str, usage: &Value) -> Result<Value, Error> {
    let r = c.need("reservation", attempt_id)?;
    if !py::eq(item(&r, "status")?, &json!("reserved")) {
        return Ok(r);
    }
    let mut r = object(r)?;
    let w = c.get("workspace", attempt_id)?.unwrap_or(json!({}));
    let usage = if truthy(usage) {
        usage.clone()
    } else {
        json!({})
    };
    if py::eq(&get(&usage, "outcome")?, &json!("cancelled"))
        && py::eq(item(ticket, "state")?, &json!("planning"))
        && !truthy(&w)
    {
        let x = c.need("attempt", attempt_id)?;
        if py::eq(item(&x, "worker")?, &json!("local"))
            && !truthy(&get(&x, "launch_budget")?)
            && !truthy(r.get("metered").ok_or_else(|| Error::raised("KeyError"))?)
        {
            r.insert("unused_claim".into(), json!(true));
        }
    }
    let measured = json!(bytes(&get_or(&w, "paths", json!({}))?)?);
    let peak = max2(&measured, r.get("peak_storage").unwrap_or(&json!(0)))?;
    r.insert("peak_storage".into(), peak);
    receipt(c, r, &json!("terminal"), &usage, true)
}

/// A key of `lines` in `_receipt`: a cumulative stream tuple or a receipt source.
enum Line {
    Stream(Value),
    Source(String),
}

impl Line {
    fn same(&self, other: &Line) -> bool {
        match (self, other) {
            (Line::Stream(a), Line::Stream(b)) => py::eq(a, b),
            (Line::Source(a), Line::Source(b)) => a == b,
            _ => false,
        }
    }
}

/// `_receipt(c, r, source, usage, terminal=False)`.
fn receipt(
    c: &Store,
    mut r: Map<String, Value>,
    source: &Value,
    usage: &Value,
    terminal: bool,
) -> Result<Value, Error> {
    let rv = |r: &Map<String, Value>, k: &str| -> Result<Value, Error> {
        r.get(k).cloned().ok_or_else(|| Error::raised("KeyError"))
    };
    require(
        terminal || !py::eq(source, &json!("terminal")),
        "reserved_source",
        "",
    )?;
    let rid = rv(&r, "id")?;
    let key = hash(&json!([rid, source]))?;
    if let Some(prior) = c.get("receipt", &key)?
        && truthy(&prior)
    {
        require(
            py::eq(item(&prior, "usage")?, usage),
            "receipt_conflict",
            "",
        )?;
        return Ok(Value::Object(r));
    }
    require(
        matches!(source, Value::String(s) if !s.is_empty()) && usage.is_object(),
        "invalid_source",
        "",
    )?;
    let u = usage.as_object().cloned().unwrap_or_default();
    for k in ["included_in", "replaces", "stream", "model"] {
        if let Some(v) = u.get(k)
            && !v.is_null()
        {
            require(
                matches!(v, Value::String(s) if !s.is_empty()),
                "invalid_usage",
                k,
            )?;
        }
    }
    if let Some(v) = u.get("sequence") {
        require(is_int(v), "invalid_usage", "sequence")?;
    }
    for k in ["includes_read", "includes_write", "inferred"] {
        if let Some(v) = u.get(k) {
            require(v.is_boolean(), "invalid_usage", k)?;
        }
    }
    let replaces = u.get("replaces").cloned().unwrap_or(Value::Null);
    if truthy(&replaces) {
        let prior = c.need("receipt", &hash(&json!([rid, replaces]))?)?;
        require(
            py::eq(item(&prior, "attempt")?, &rid),
            "correction_scope",
            "",
        )?;
        let mut superseded = false;
        for x in c.all("receipt")? {
            if py::eq(item(&x, "attempt")?, &rid)
                && py::eq(&get(item(&x, "usage")?, "replaces")?, &replaces)
            {
                superseded = true;
                break;
            }
        }
        require(!superseded, "superseded_receipt", "")?;
    }
    for k in KINDS.iter().copied().chain([
        "seconds", "compute", "cash", "credit", "fee", "storage", "quota", "sequence", "ci",
        "services",
    ]) {
        if let Some(v) = u.get(k)
            && !v.is_null()
        {
            require(numeric(v), "invalid_usage", k)?;
        }
    }
    let data = object(json!({"attempt": rid, "source": source, "usage": usage, "actor": c.actor}))?;
    c.put("receipt", &key, &data, None)?;
    let running = !terminal && py::eq(&rv(&r, "status")?, &json!("reserved"));
    let mut receipts = Vec::new();
    for x in c.all("receipt")? {
        if py::eq(item(&x, "attempt")?, &rid) {
            receipts.push(x);
        }
    }
    // Ignore only a cancelled local reservation with no workspace or worker activity.
    // Any separate receipt (including an inferred or late one) invalidates that exemption.
    if receipts.len() > 1 {
        r.shift_remove("unused_claim");
    }
    let mut removed: Vec<Value> = Vec::new();
    for x in &receipts {
        set_add(&mut removed, get(item(x, "usage")?, "replaces")?)?;
    }
    let mut lines: Vec<(Line, Value)> = Vec::new();
    let mut known: Vec<Value> = Vec::new();
    for x in &receipts {
        set_add(&mut known, item(x, "source")?.clone())?;
    }
    let mut unresolved: Vec<String> = Vec::new();
    let mut links: Map<String, Value> = Map::new();
    for x in &receipts {
        let xu = item(x, "usage")?;
        if truthy(&get(xu, "included_in")?) {
            links.insert(
                text_id(item(x, "source")?)?,
                item(xu, "included_in")?.clone(),
            );
        }
    }
    for x in &receipts {
        let xu = item(x, "usage")?;
        if truthy(&get(xu, "replaces")?) {
            links.insert(text_id(item(xu, "replaces")?)?, item(x, "source")?.clone());
        }
    }
    let starts: Vec<String> = links.keys().cloned().collect();
    for start in starts {
        let mut node = json!(start);
        let mut visited: Vec<String> = Vec::new();
        while let Some(next) = node.as_str().and_then(|n| links.get(n)) {
            let n = node.as_str().unwrap_or_default().to_string();
            require(!visited.contains(&n), "receipt_cycle", "")?;
            let next = next.clone();
            visited.push(n);
            node = next;
        }
        if !py::value::member(&known, &node)? {
            let text = text_id(&node)?;
            if !unresolved.contains(&text) {
                unresolved.push(text);
            }
        }
        for entry in visited {
            links.insert(entry, node.clone());
        }
    }
    let mut sequence_values: Vec<(Value, Value)> = Vec::new();
    for row in &receipts {
        let u = item(row, "usage")?;
        if truthy(&get(u, "included_in")?) || py::value::member(&removed, item(row, "source")?)? {
            continue;
        }
        let um = get(u, "model")?;
        let model = if truthy(&um) { um } else { rv(&r, "model")? };
        let stream = if has(u, "sequence") {
            py::value::hashable(&model)?;
            let stream = json!([
                get_or(u, "stream", json!("session"))?,
                model,
                truthy(&get(u, "inferred")?)
            ]);
            let event = json!([stream, item(u, "sequence")?]);
            match sequence_values.iter().find(|(e, _)| py::eq(e, &event)) {
                Some((_, first)) => require(py::eq(first, u), "cumulative_conflict", "")?,
                None => sequence_values.push((event, u.clone())),
            }
            let key = Line::Stream(stream);
            if let Some((_, line)) = lines.iter().find(|(k, _)| k.same(&key))
                && ge(item(line, "sequence")?, item(u, "sequence")?)?
            {
                continue;
            }
            key
        } else {
            Line::Source(text_id(item(row, "source")?)?)
        };
        match lines.iter_mut().find(|(k, _)| k.same(&stream)) {
            Some((_, slot)) => *slot = u.clone(),
            None => lines.push((stream, u.clone())),
        }
    }
    let mut sums: Map<String, Value> = Map::new();
    let mut inferred: Map<String, Value> = Map::new();
    let mut by_model: Map<String, Value> = Map::new();
    let mut subtotal = json!(0);
    let mut unpriced: Vec<Value> = Vec::new();
    let mut total: Map<String, Value> = Map::new();
    let mut inferred_costs: Map<String, Value> = Map::new();
    let mut complete = false;
    let mut gaps = 0i64;
    for (_, u) in &lines {
        let is_inferred = truthy(&get(u, "inferred")?);
        if is_inferred {
            for k in KINDS {
                let v = get(u, k)?;
                if numeric(&v) {
                    accumulate(&mut inferred, k, &v)?;
                }
            }
            gaps += 1;
        }
        let mut counts: Map<String, Value> = Map::new();
        for k in KINDS {
            let v = get(u, k)?;
            if numeric(&v) && !is_inferred {
                counts.insert(k.into(), v);
            }
        }
        for category in ["read", "write"] {
            if truthy(&get(u, &format!("includes_{category}"))?) && counts.contains_key("input") {
                if !counts.contains_key(category) {
                    // The gross count cannot be priced as uncached input.
                    counts.shift_remove("input");
                    gaps += 1;
                } else {
                    let rest = py::sub(&counts["input"], &counts[category])?;
                    counts.insert("input".into(), rest);
                    require(ge(&counts["input"], &json!(0))?, "cache_overlap", "")?;
                }
            }
        }
        if !counts.is_empty() {
            let um = get(u, "model")?;
            let mut model = if truthy(&um) {
                um.clone()
            } else {
                let m = rv(&r, "model")?;
                if truthy(&m) { m } else { json!("unreported") }
            };
            if um.is_null() && among(&rv(&r, "provider")?, &["claude", "codex"]) {
                model = json!("unreported");
            }
            py::value::hashable(&model)?;
            let model_key = text_id(&model)?;
            let allocation = by_model
                .entry(model_key)
                .or_insert_with(|| json!({}))
                .as_object_mut()
                .ok_or_else(|| Error::raised("TypeError"))?;
            for (k, n) in &counts {
                accumulate(allocation, k, n)?;
            }
            let pricing = item(&rv(&r, "forecast")?, "pricing")?.clone();
            let charge = equivalent(&Value::Object(counts.clone()), &model, &pricing)?;
            if charge.is_null() {
                unpriced.push(model);
            } else {
                subtotal = py::add(&subtotal, &charge)?;
            }
            let full = counts.contains_key("input") && counts.contains_key("output");
            complete |= full;
            gaps += i64::from(!full);
            for (k, n) in &counts {
                accumulate(&mut sums, k, n)?;
            }
        }
        let account = if is_inferred {
            &mut inferred_costs
        } else {
            &mut total
        };
        for k in [
            "cash", "credit", "fee", "seconds", "compute", "storage", "quota", "ci", "services",
        ] {
            let v = get(u, k)?;
            if numeric(&v) {
                accumulate(account, k, &v)?;
            }
        }
    }
    if terminal {
        let at = rv(&r, "at")?;
        let waited = r.get("waited").cloned().unwrap_or(json!(0));
        let elapsed = max2(
            &json!(0),
            &py::sub(&py::sub(&json!(now()), &at)?, &waited)?,
        )?;
        r.insert("elapsed".into(), elapsed.clone());
        // Preserve policy debits in whole seconds. Keep measured subsecond slot
        // occupancy when the monotonic and ledger clocks still agree.
        if let Some(started) = r.get("started_ns").cloned() {
            let delta = py::sub(&json!(monotonic_ns()), &started)?;
            let measured = py::truediv(&delta, &json!(1e9))?;
            if ge(&measured, &json!(0))?
                && le(&py::abs(&py::sub(&measured, &elapsed)?)?, &json!(1))?
            {
                r.insert("slot_elapsed".into(), measured);
            }
        }
        let mut observed = Map::new();
        for k in ["model", "effort", "version", "outcome"] {
            observed.insert(k.into(), get(usage, k)?);
        }
        r.insert("observed".into(), Value::Object(observed));
        r.insert("settings".into(), json!({}));
        let requested_all = rv(&r, "requested")?;
        for k in ["model", "effort"] {
            let asked = get(&requested_all, k)?;
            let requested = if truthy(&asked) {
                asked
            } else {
                r.get(k).cloned().unwrap_or(Value::Null)
            };
            let observed = get(usage, k)?;
            let status = if !truthy(&requested) {
                "default"
            } else if !truthy(&observed) {
                "unknown"
            } else if py::eq(&requested, &observed) {
                "confirmed"
            } else {
                "substituted"
            };
            r["settings"][k] =
                json!({"requested": requested, "observed": observed, "status": status});
        }
        let mut mismatch = false;
        if truthy(item(&requested_all, "mandatory")?) {
            for k in ["model", "effort"] {
                if truthy(&get(&requested_all, k)?)
                    && !py::eq(&get(usage, k)?, item(&requested_all, k)?)
                {
                    mismatch = true;
                    break;
                }
            }
        }
        r.insert("mismatch".into(), json!(mismatch));
    }
    // `r.get("elapsed", ...)`: Python builds the default before it looks, so a missing "at" raises.
    let waited = r.get("waited").cloned().unwrap_or(json!(0));
    let fallback = py::sub(&py::sub(&json!(now()), &rv(&r, "at")?)?, &waited)?;
    let elapsed = max2(
        total.get("seconds").unwrap_or(&json!(0)),
        r.get("elapsed").unwrap_or(&fallback),
    )?;
    // Credits only release funds against a confirmed gross charge on this attempt.
    let net = match total.get("cash") {
        Some(cash) => max2(
            &json!(0),
            &py::sub(cash, total.get("credit").unwrap_or(&json!(0)))?,
        )?,
        None => Value::Null,
    };
    let lim = rv(&r, "limits")?;
    let debit_cash = if net.is_null() {
        item(&lim, "cash")?.clone()
    } else {
        net.clone()
    };
    let compute = total.get("compute").cloned().unwrap_or(elapsed.clone());
    let storage = max2(
        total.get("storage").unwrap_or(&json!(0)),
        r.get("peak_storage").unwrap_or(&json!(0)),
    )?;
    let quota = max2(&json!(1), total.get("quota").unwrap_or(&json!(1)))?;
    let experiments = item(&lim, "experiments")?.clone();
    let debit: Vec<(&str, Value)> = vec![
        ("cash", debit_cash),
        ("seconds", elapsed),
        ("compute", compute),
        ("storage", storage),
        ("quota", quota),
        ("experiments", experiments),
    ];
    let mut new_debit = Map::new();
    for (k, v) in &debit {
        let v = if running {
            max2(v, item(&lim, k)?)?
        } else {
            v.clone()
        };
        new_debit.insert(k.to_string(), v);
    }
    let mut coverage_by_kind = Map::new();
    for k in KINDS {
        let state = match (inferred.contains_key(k), sums.contains_key(k)) {
            (true, true) => "mixed",
            (true, false) => "inferred",
            (false, true) => "reported",
            (false, false) => "unknown",
        };
        coverage_by_kind.insert(k.into(), json!(state));
    }
    unresolved.sort();
    let coverage = if !running && complete && gaps == 0 && unresolved.is_empty() {
        "reported"
    } else if !sums.is_empty() {
        "partial"
    } else {
        "unknown"
    };
    let mut overrun = Vec::new();
    for (k, v) in &debit {
        if gt(v, item(&lim, k)?)? {
            overrun.push(json!(k));
        }
    }
    let updates = [
        (
            "status",
            json!(if running { "reserved" } else { "settled" }),
        ),
        ("debit", Value::Object(new_debit)),
        ("usage", Value::Object(sums)),
        ("by_model", Value::Object(by_model)),
        ("net_cash", net),
        ("inferred_costs", Value::Object(inferred_costs)),
        ("inferred", Value::Object(inferred)),
        ("category_coverage", Value::Object(coverage_by_kind)),
        ("actual", Value::Object(total)),
        ("equivalent", subtotal),
        ("unpriced", Value::Array(unpriced)),
        (
            "missing_sources",
            Value::Array(unresolved.into_iter().map(Value::String).collect()),
        ),
        ("coverage", json!(coverage)),
        ("overrun", Value::Array(overrun)),
    ];
    for (k, v) in updates {
        r.insert(k.into(), v);
    }
    let id = text_id(&rid)?;
    let result = c.put("reservation", &id, &r, None)?;
    if !running {
        calibrate(c, &Value::Object(r))?;
    }
    Ok(result)
}

/// `calibrate(c, r)`: group retries by ticket and evaluate the estimator on chronologically later
/// outcomes.
pub fn calibrate(c: &Store, r: &Value) -> Result<(), Error> {
    let mut tickets: Vec<(Value, Vec<Value>)> = Vec::new();
    for x in c.all("reservation")? {
        if py::eq(item(&x, "project")?, item(r, "project")?) {
            let tid = item(&x, "ticket")?.clone();
            py::value::hashable(&tid)?;
            match tickets.iter_mut().find(|(k, _)| py::eq(k, &tid)) {
                Some((_, group)) => group.push(x),
                None => tickets.push((tid, vec![x])),
            }
        }
    }
    let mut kept = Vec::new();
    for (tid, group) in tickets {
        let group = sorted_by(group, |v| Ok(item(v, "ticket_revision")?.clone()))?;
        kept.push((tid, group));
    }
    let mut tickets = Vec::new();
    for (tid, group) in kept {
        if py::eq(item(&group[0], "comparable")?, item(r, "comparable")?) {
            tickets.push((tid, group));
        }
    }
    let mut cases: Vec<Value> = Vec::new();
    let profile_revision = get(&get_record(c, "profile", item(r, "profile")?)?, "rev")?;
    let mut incidents: Vec<Value> = Vec::new();
    for incident in c.all("incident")? {
        set_add(&mut incidents, get(&incident, "ticket")?)?;
    }
    for (tid, group) in &tickets {
        let t = get_record(c, "ticket", tid)?;
        let first = &group[0];
        let mut skip = !py::eq(item(first, "profile")?, item(r, "profile")?)
            || !py::eq(item(first, "profile_revision")?, &profile_revision)
            || py::value::member(&incidents, tid)?;
        if !skip {
            for x in group {
                if !py::eq(&get(x, "coverage")?, &json!("reported")) {
                    skip = true;
                    break;
                }
            }
        }
        skip =
            skip || !among(
                &get(&t, "state")?,
                &["done", "closed", "completed", "complete"],
            ) || c.get_value("correction", tid)?.is_some_and(|v| truthy(&v));
        if skip {
            continue;
        }
        let mut counts = Map::new();
        for k in KINDS {
            let mut values = Vec::new();
            for x in group {
                values.push(get_or(item(x, "usage")?, k, json!(0))?);
            }
            counts.insert(k.into(), py::sum(&values)?);
        }
        let baseline = item(item(first, "forecast")?, "baseline")?;
        let Value::Object(baseline) = baseline else {
            return Err(Error::raised("AttributeError"));
        };
        let planned = py::sum(baseline.values())?;
        cases.push(json!([item(first, "at")?, counts, planned]));
    }
    let cases = sorted_by(cases, |v| Ok(v[0].clone()))?;
    let key = hash(&json!([item(r, "comparable")?, item(r, "profile")?]))?;
    if cases.len() < 8 {
        let old = c.get("calibration", &key)?.unwrap_or(json!({}));
        if truthy(&get(&old, "adopt")?) {
            let data = object(py::merge(
                &old,
                json!({"n": cases.len(), "adopt": false, "reason": "insufficient_after_correction"}),
            ))?;
            c.put("calibration", &key, &data, None)?;
        }
        return Ok(());
    }
    let split = cases.len() * 2 / 3;
    let (train, test) = cases.split_at(split);
    let mut predictor = Map::new();
    for k in KINDS {
        let values: Vec<Value> = train.iter().map(|x| x[1][k].clone()).collect();
        let middle = py::median(&values)?;
        let rounded = match py::Num::of(&middle)? {
            py::Num::Int(i) => i,
            py::Num::Float(f) => {
                if !f.is_finite() || f.abs() >= 9.2e18 {
                    return Err(Error::new(FALLBACK, "integer beyond 64 bits"));
                }
                py::round_int(f)
            }
        };
        predictor.insert(k.into(), json!(rounded));
    }
    let totals = |x: &Value| -> Result<Value, Error> {
        match &x[1] {
            Value::Object(m) => py::sum(m.values()),
            _ => Err(Error::raised("AttributeError")),
        }
    };
    let actual: Vec<Value> = test.iter().map(totals).collect::<Result<_, _>>()?;
    let fit = py::sum(predictor.values())?;
    let mut gaps = Vec::new();
    for (y, x) in actual.iter().zip(test) {
        gaps.push(py::abs(&py::sub(y, &x[2])?)?);
    }
    let baseline = py::mean(&gaps)?;
    let mut errors = Vec::new();
    for y in &actual {
        errors.push(py::abs(&py::sub(y, &fit)?)?);
    }
    let mae = py::mean(&errors)?;
    let train_totals = sorted(train.iter().map(totals).collect::<Result<_, _>>()?)?;
    let index = (0.9 * train.len() as f64).ceil() as usize - 1;
    let upper = train_totals[index].clone();
    let mut covered = Vec::new();
    for y in &actual {
        covered.push(json!(le(y, &upper)?));
    }
    let mut narrow = Vec::new();
    for x in train {
        narrow.push(py::add(&x[1]["input"], &x[1]["output"])?);
    }
    let width = py::sub(&upper, py::extreme(&narrow, false)?)?;
    let mut bias = Vec::new();
    for y in &actual {
        bias.push(py::sub(&fit, y)?);
    }
    let fit_floor = max2(&json!(1), &fit)?;
    let factor = py::extreme(
        [
            &json!(1),
            &py::truediv(&upper, &fit_floor)?,
            &py::truediv(py::extreme(&actual, true)?, &fit_floor)?,
        ],
        true,
    )?
    .clone();
    let adopt = lt(&mae, &py::mul(&baseline, &json!(0.9))?)? && gt(&fit, &json!(0))?;
    let data = json!({
        "n": cases.len(),
        "profile_revision": profile_revision,
        "excluded": tickets.len() as i64 - cases.len() as i64,
        "held_out": test.len(),
        "baseline_mae": baseline,
        "mae": mae,
        "median": predictor,
        "coverage": py::mean(&covered)?,
        "width": width,
        "bias": py::mean(&bias)?,
        "factor": factor,
        "adopt": adopt,
    });
    let old = c.get("calibration", &key)?.unwrap_or(json!({}));
    let changed = data.as_object().is_some_and(|m| {
        m.iter()
            .any(|(k, v)| !py::eq(old.get(k).unwrap_or(&Value::Null), v))
    });
    if changed {
        c.put("calibration", &key, &object(data)?, None)?;
    }
    Ok(())
}

/// `_summary(c, a)`: actual coverage, forecast and variance for a ticket or feature.
fn summary(c: &Store, a: &Value) -> Result<Value, Error> {
    let t = c.need_value("ticket", item(a, "ticket")?)?;
    let tid = item(&t, "id")?.clone();
    let family_requested = truthy(&get(a, "family")?);
    let mut group = Vec::new();
    for x in c.all("reservation")? {
        let mine = py::eq(item(&x, "ticket")?, &tid);
        let scoped = !mine && family_requested && {
            let Value::String(id) = &tid else {
                return Err(Error::raised("TypeError"));
            };
            contains(item(&x, "scopes")?, &json!(format!("ticket:{id}")))?
        };
        if mine || scoped {
            group.push(x);
        }
    }
    let mut unknown = Vec::new();
    for x in &group {
        if !py::eq(&get(x, "coverage")?, &json!("reported")) || truthy(&get(x, "unpriced")?) {
            unknown.push(item(x, "id")?.clone());
        }
    }
    let mut spent = Vec::new();
    for x in &group {
        spent.push(get_or(x, "equivalent", json!(0))?);
    }
    let usd = py::sum(&spent)?;
    let original = get_or(&t, "forecast", json!({}))?;
    let baseline = c
        .get_value("feature_baseline", &tid)?
        .unwrap_or(Value::Null);
    let plan = {
        let frozen = get(&t, "frozen")?;
        if truthy(&frozen) {
            frozen
        } else {
            let from_baseline = if truthy(&baseline) {
                item(&baseline, "forecast")?.clone()
            } else {
                baseline.clone()
            };
            if truthy(&from_baseline) {
                from_baseline
            } else {
                let reforecast = get(&t, "reforecast")?;
                if truthy(&reforecast) {
                    reforecast
                } else {
                    original.clone()
                }
            }
        }
    };
    let mut family = vec![t.clone()];
    if family_requested {
        let tickets = c.all("ticket")?;
        let mut i = 0;
        while i < family.len() {
            let member_id = item(&family[i], "id")?.clone();
            for x in &tickets {
                if py::eq(&get(x, "parent")?, &member_id) {
                    family.push(x.clone());
                }
            }
            i += 1;
        }
    }
    let variance_against = |snapshot: &Value| -> Result<Value, Error> {
        let target = get(snapshot, "api_equivalent")?;
        if !truthy(&target) || group.is_empty() {
            return Ok(Value::Null);
        }
        for x in &group {
            if !py::eq(&get(x, "coverage")?, &json!("reported")) {
                return Ok(Value::Null);
            }
        }
        let mut charges = Vec::new();
        for attempt in &group {
            if !has(attempt, "by_model") {
                // Reservations from earlier installations.
                if !py::eq(
                    item(item(attempt, "forecast")?, "pricing")?,
                    item(snapshot, "pricing")?,
                ) || truthy(&get(attempt, "unpriced")?)
                {
                    return Ok(Value::Null);
                }
                charges.push(item(attempt, "equivalent")?.clone());
            } else {
                let Value::Object(models) = item(attempt, "by_model")? else {
                    return Err(Error::raised("AttributeError"));
                };
                for (model, counts) in models {
                    charges.push(equivalent(
                        counts,
                        &json!(model),
                        item(snapshot, "pricing")?,
                    )?);
                }
            }
        }
        if charges.iter().any(Value::is_null) {
            return Ok(Value::Null);
        }
        let ratio = py::sub(&py::truediv(&py::sum(&charges)?, &target)?, &json!(1))?;
        match ratio.as_f64() {
            Some(f) => Ok(json!(py::round(f, 8))),
            None => Err(Error::new(FALLBACK, "non-float variance")),
        }
    };
    let mut remaining: Vec<Value> = Vec::new();
    let mut setups: Vec<Value> = Vec::new();
    let mut allocations: Vec<Value> = Vec::new();
    for member in &family {
        if among(
            item(member, "state")?,
            &["completed", "closed", "cancelled", "rejected"],
        ) {
            continue;
        }
        let estimate = [get(member, "reforecast")?, get(member, "frozen")?]
            .into_iter()
            .find(truthy)
            .map_or_else(|| get_or(member, "forecast", json!({})), Ok)?;
        if family_requested {
            let member_id = item(member, "id")?;
            let mut split = false;
            for x in &family {
                if py::eq(&get(x, "parent")?, member_id) {
                    split = true;
                    break;
                }
            }
            if split {
                continue; // Scope of a split feature is represented by the leaf plans.
            }
        }
        let amount = get(&estimate, "api_equivalent")?;
        let key = get(&estimate, "setup_group")?;
        let shared = {
            let s = get(&estimate, "shared_setup_usd")?;
            if truthy(&s) { s } else { json!(0) }
        };
        let saved = if py::value::member(&setups, &key)? {
            shared
        } else {
            json!(0)
        };
        set_add(&mut setups, key)?;
        let left = if amount.is_null() {
            Value::Null
        } else {
            py::sub(&amount, &saved)?
        };
        remaining.push(left.clone());
        let factor = match get_or(&estimate, "range_factor", json!([0, 1]))? {
            Value::Array(f) => f
                .get(1)
                .cloned()
                .ok_or_else(|| Error::raised("IndexError"))?,
            Value::String(s) => s
                .chars()
                .nth(1)
                .map(|ch| json!(ch.to_string()))
                .ok_or_else(|| Error::raised("IndexError"))?,
            Value::Object(_) => return Err(Error::raised("KeyError")),
            _ => return Err(Error::raised("TypeError")),
        };
        allocations.push(json!({
            "ticket": item(member, "id")?, "planned": amount, "setup_already_allocated": saved,
            "remaining": left, "factor": factor,
        }));
    }
    let to_go = if remaining.iter().any(Value::is_null) {
        Value::Null
    } else {
        py::sum(&remaining)?
    };
    let upper = if to_go.is_null() {
        Value::Null
    } else {
        let mut parts = Vec::new();
        for x in &allocations {
            parts.push(py::mul(&x["remaining"], &x["factor"])?);
        }
        py::sum(&parts)?
    };
    let attempts = group.len();
    let ids: Vec<Value> = family
        .iter()
        .map(|m| item(m, "id").cloned())
        .collect::<Result<_, _>>()?;
    let external = feedback_external(c, &ids)?;
    let intake_variance = variance_against(&original)?;
    let high = if !unknown.is_empty() || upper.is_null() {
        Value::Null
    } else {
        py::add(&usd, &upper)?
    };
    let projected = if !unknown.is_empty() || to_go.is_null() {
        Value::Null
    } else {
        py::add(&usd, &to_go)?
    };
    let variance = variance_against(&plan)?;
    let mut tallies = Map::new();
    for k in ["fee", "cash", "credit", "ci", "services"] {
        let mut values = Vec::new();
        for x in &group {
            values.push(get_or(&get_or(x, "actual", json!({}))?, k, json!(0))?);
        }
        tallies.insert(k.into(), py::sum(&values)?);
    }
    let mut unconfirmed = Vec::new();
    for x in &group {
        if truthy(item(x, "metered")?) && !has(&get_or(x, "actual", json!({}))?, "cash") {
            unconfirmed.push(item(x, "id")?.clone());
        }
    }
    let mut committed = Map::new();
    for k in LIMIT_KEYS {
        let mut values = Vec::new();
        for x in &group {
            values.push(item(item(x, "debit")?, k)?.clone());
        }
        committed.insert(k.into(), py::sum(&values)?);
    }
    Ok(json!({
        "ticket": tid,
        "attempts": attempts,
        "external": external,
        "forecast": plan,
        "intake": original,
        "feature_baseline": baseline,
        "intake_variance": intake_variance,
        "allocations": allocations,
        "high_scenario_usd": high,
        "remaining_usd": to_go,
        "projected_usd": projected,
        "projection_basis": "measured plus unfinished leaf plans sharing broad setup within the same repo and route",
        "measured_subtotal": usd,
        "unknown": unknown,
        "variance": variance,
        "tallies": tallies,
        "unconfirmed_cash": unconfirmed,
        "committed": committed,
    }))
}

/// `import_workers(state, slots)`: a reserved pool can be larger than the safe parallelism of one
/// import.
pub fn import_workers(state: &Value, slots: &Value) -> Result<Value, Error> {
    Ok(if truthy(&get_or(state, "splittable", json!(true))?) {
        slots.clone()
    } else {
        json!(1)
    })
}

/// `set(r) == {"sku", "quantity"}`.
fn inventory_keys(r: &Value) -> Result<bool, Error> {
    let mut keys = Vec::new();
    for x in iterate(r)? {
        set_add(&mut keys, x)?;
    }
    Ok(keys.len() == 2 && keys.iter().any(|k| k == "sku") && keys.iter().any(|k| k == "quantity"))
}

/// `0 < len(rows) <= 10000 and all(...)`: the inventory rows `run_import` accepts.
fn valid_inventory(rows: &Value) -> Result<bool, Error> {
    let n = length(rows)?;
    if !(0 < n && n <= 10000) {
        return Ok(false);
    }
    for r in iterate(rows)? {
        if !inventory_keys(&r)? {
            return Ok(false);
        }
        let sku = item(&r, "sku")?;
        if !is_int(sku) {
            return Ok(false);
        }
        let quantity = item(&r, "quantity")?;
        if !is_int(quantity) {
            return Ok(false);
        }
        let in_range = |v: &Value, hi: i64, inclusive: bool| {
            v.as_i64()
                .is_some_and(|i| 0 <= i && if inclusive { i <= hi } else { i < hi })
        };
        if !in_range(quantity, 1_000_000, true) || !in_range(sku, 1_000_000_000, false) {
            return Ok(false);
        }
    }
    Ok(true)
}

/// `run_import(c, state, a)`: partition a local product import across measured ephemeral
/// execution slots. Timings come from real threads, as in Python.
pub fn run_import(c: &Store, state: &Value, a: &Value) -> Result<Value, Error> {
    let rows = item(a, "rows")?;
    require(valid_inventory(rows)?, "invalid_inventory", "")?;
    let key = hash(&json!([
        item(state, "project")?,
        item(state, "id")?,
        item(a, "job")?
    ]))?;
    if let Some(previous) = c.get("import", &key)?
        && truthy(&previous)
    {
        require(
            py::eq(item(&previous, "source")?, &json!(hash(rows)?)),
            "import_conflict",
            "",
        )?;
        return Ok(previous);
    }
    let fresh = {
        let sampled = get(state, "sampled")?;
        if !truthy(&sampled) {
            true
        } else {
            let limit = get_or(state, "freshness", item(state, "cooldown")?.clone())?;
            le(&py::sub(&json!(now()), item(state, "sampled")?)?, &limit)?
        }
    };
    require(
        !among(
            &get(state, "action")?,
            &["freeze_missing_measurement", "admission_control", "restore"],
        ) && fresh,
        "import_deferred",
        "",
    )?;
    let Value::Array(rows) = rows else {
        return Err(Error::new(FALLBACK, "inventory rows are not a list"));
    };
    let workers = import_workers(state, item(state, "current")?)?;
    let size = min2(&workers, &json!(rows.len()))?;
    let size = match py::Num::of(&size) {
        Ok(py::Num::Int(i)) => i,
        // Barrier(parties) refuses anything but a positive integer.
        _ => return Err(Error::raised("TypeError")),
    };
    if size <= 0 {
        return Err(Error::raised("ValueError"));
    }
    let size = size as usize;
    let items: Vec<(i64, i64)> = rows
        .iter()
        .map(|r| {
            (
                r["sku"].as_i64().unwrap_or_default(),
                r["quantity"].as_i64().unwrap_or_default(),
            )
        })
        .collect();
    let start = std::time::Instant::now();
    let wait = std::sync::Barrier::new(size);
    let parts: Vec<(f64, Vec<(i64, i64)>)> = std::thread::scope(|s| {
        let handles: Vec<_> = (0..size)
            .map(|index| {
                let (items, wait) = (&items, &wait);
                s.spawn(move || {
                    wait.wait();
                    let mut slots: Vec<(i64, i64)> = Vec::new();
                    let mut at: std::collections::HashMap<i64, usize> =
                        std::collections::HashMap::new();
                    for &(sku, quantity) in items.iter().skip(index).step_by(size) {
                        match at.get(&sku) {
                            Some(&i) => slots[i].1 += quantity,
                            None => {
                                at.insert(sku, slots.len());
                                slots.push((sku, quantity));
                            }
                        }
                    }
                    (start.elapsed().as_secs_f64(), slots)
                })
            })
            .collect();
        handles
            .into_iter()
            .map(|h| h.join().unwrap_or((0.0, Vec::new())))
            .collect()
    });
    // Every scoped thread has been joined: none is alive.
    let mut merged: Vec<(i64, i64)> = Vec::new();
    let mut at: std::collections::HashMap<i64, usize> = std::collections::HashMap::new();
    for (_, group) in &parts {
        for &(sku, quantity) in group {
            match at.get(&sku) {
                Some(&i) => merged[i].1 += quantity,
                None => {
                    at.insert(sku, merged.len());
                    merged.push((sku, quantity));
                }
            }
        }
    }
    let distinct = merged.len();
    merged.sort();
    let snapshot = canonical(&json!(merged)).map_err(|_| Error::raised("ValueError"))?;
    let reference = c.blob(snapshot.as_bytes())?;
    let seconds = start.elapsed().as_secs_f64();
    let started_in = parts.iter().map(|(t, _)| *t).fold(f64::INFINITY, f64::min);
    let data = object(json!({
        "project": item(state, "project")?,
        "capacity": item(state, "id")?,
        "revision": item(state, "rev")?,
        "workers": size,
        "source": hash(&Value::Array(rows.clone()))?,
        "snapshot": reference,
        "lines": rows.len(),
        "distinct": distinct,
        "started_in": started_in,
        "wall": seconds,
        "throughput": py::truediv(&json!(rows.len()), &json!(seconds))?,
        "slot_seconds": seconds * size as f64,
        "cash": 0,
        "cleaned": true,
    }))?;
    c.put("import", &key, &data, None)
}

/// `range(start, stop)` bounds: integers only.
fn range_bound(v: &Value) -> Result<i64, Error> {
    match v {
        Value::Bool(b) => Ok(i64::from(*b)),
        Value::Number(n) if n.is_i64() => Ok(n.as_i64().unwrap_or_default()),
        Value::Number(n) if n.is_u64() => Err(Error::new(FALLBACK, "integer beyond 64 bits")),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `capacity(c, op, a)`: the local import controller.
pub fn capacity(c: &Store, op: &str, a: &Value) -> Result<Value, Error> {
    let key = item(a, "id")?;
    if op == "capacity.set" {
        c.need_value("project", item(a, "project")?)?;
        let ok = capacity_settings(a)?;
        require(ok, "invalid_floor", "")?;
        let prior = c.get_value("capacity", key)?;
        require(
            match &prior {
                Some(p) if truthy(p) => py::eq(item(p, "project")?, item(a, "project")?),
                _ => true,
            },
            "wrong_project",
            "",
        )?;
        let mut saved = Map::new();
        for k in [
            "project",
            "floor",
            "max",
            "rate",
            "startup",
            "cooldown",
            "splittable",
        ] {
            if let Some(v) = a.get(k) {
                saved.insert(k.into(), v.clone());
            }
        }
        let freshness = get_or(a, "freshness", item(a, "cooldown")?.clone())?;
        let current = item(a, "floor")?.clone();
        for (k, v) in [
            ("current", current),
            ("changed", json!(0)),
            ("low", json!(0)),
            ("cost", json!(0)),
            ("freshness", freshness),
        ] {
            saved.insert(k.into(), v);
        }
        let id = text_id(key)?;
        return put_expected(
            c,
            "capacity",
            &id,
            &saved,
            &get_or(a, "expected", json!(0))?,
        );
    }
    let mut state = object(c.need_value("capacity", key)?)?;
    let n = state
        .get("current")
        .cloned()
        .ok_or_else(|| Error::raised("KeyError"))?;
    if op == "capacity.import" {
        return run_import(c, &Value::Object(state), a);
    }
    let sv = |state: &Map<String, Value>, k: &str| -> Result<Value, Error> {
        state
            .get(k)
            .cloned()
            .ok_or_else(|| Error::raised("KeyError"))
    };
    if op == "capacity.measure" {
        require(
            py::eq(item(a, "expected")?, &sv(&state, "rev")?),
            "stale_revision",
            "",
        )?;
        let demand = item(a, "demand")?;
        require(
            numeric(demand) && gt(demand, &json!(0))?,
            "invalid_demand",
            "",
        )?;
        let sample = state.get("sample").cloned().unwrap_or(json!({}));
        require(
            !among(
                state.get("action").unwrap_or(&Value::Null),
                &["freeze_missing_measurement", "admission_control"],
            ) && get(&sample, "healthy")? != json!(false),
            "import_deferred",
            "",
        )?;
        // Measure actual slots with the production import and read back both
        // the resulting inventory and thread termination on each repeat.
        let snapshot = Value::Object(state.clone());
        let mut receipts: Vec<Value> = Vec::new();
        let mut floor = Value::Null;
        let floor_default = sv(&state, "floor")?;
        let minimum = state.get("minimum").cloned().unwrap_or(floor_default);
        let maximum = min2(
            &import_workers(&snapshot, &sv(&state, "max")?)?,
            &json!(length(item(a, "rows")?)?),
        )?;
        let low = range_bound(&import_workers(&snapshot, &minimum)?)?;
        let high = range_bound(&py::add(&maximum, &json!(1))?)?;
        let mut rate = Value::Null;
        for count in low..high {
            let mut trials = Vec::new();
            for _ in 0..3 {
                let trial_state = py::merge(&snapshot, json!({"current": count}));
                let job = json!({"job": uid(), "rows": item(a, "rows")?});
                trials.push(run_import(c, &trial_state, &job)?);
            }
            receipts.extend(trials.iter().cloned());
            let mut readback = true;
            for x in &trials {
                if !(py::eq(item(x, "workers")?, &json!(count))
                    && truthy(item(x, "cleaned")?)
                    && py::eq(item(x, "snapshot")?, item(&receipts[0], "snapshot")?))
                {
                    readback = false;
                    break;
                }
            }
            require(readback, "capacity_readback", "")?;
            for x in &trials {
                let Value::String(h) = item(x, "snapshot")? else {
                    return Err(Error::raised("TypeError"));
                };
                c.read_artifact(h)?;
            }
            let rates: Vec<&Value> = trials
                .iter()
                .map(|x| item(x, "throughput"))
                .collect::<Result<_, _>>()?;
            rate = py::extreme(rates, false)?.clone();
            if ge(&rate, demand)? {
                floor = max2(&minimum, &json!(count))?;
                break;
            }
        }
        require(!receipts.is_empty(), "insufficient_sample", "")?;
        let ids: Vec<Value> = receipts
            .iter()
            .map(|x| item(x, "id").cloned())
            .collect::<Result<_, _>>()?;
        let starts: Vec<&Value> = receipts
            .iter()
            .map(|x| item(x, "started_in"))
            .collect::<Result<_, _>>()?;
        let startup = py::extreme(starts, true)?.clone();
        let slots: Vec<&Value> = receipts
            .iter()
            .map(|x| item(x, "slot_seconds"))
            .collect::<Result<_, _>>()?;
        let measured = json!({
            "floor": floor, "demand": demand, "receipts": ids, "startup": startup,
            "minimum_throughput": rate, "slot_seconds": py::sum(slots)?, "at": now(),
        });
        if !state.contains_key("minimum") {
            let f = sv(&state, "floor")?;
            state.insert("minimum".into(), f);
        }
        let cooling = || -> Result<bool, Error> {
            Ok(gt(&floor, &n)?
                && lt(
                    &py::sub(&json!(now()), &sv(&state, "changed")?)?,
                    &sv(&state, "cooldown")?,
                )?)
        };
        if floor.is_null() || cooling()? {
            state.insert("action".into(), json!("admission_control"));
        } else {
            let per_slot = py::truediv(
                &rate,
                &import_workers(&Value::Object(state.clone()), &floor)?,
            )?;
            let updates = [
                ("action", json!("measured")),
                ("floor", floor.clone()),
                ("current", max2(&n, &floor)?),
                ("startup", measured["startup"].clone()),
                ("rate", per_slot),
                ("prior", max2(&floor, &n)?),
            ];
            for (k, v) in updates {
                state.insert(k.into(), v);
            }
            if lt(&n, &floor)? {
                state.insert("changed".into(), json!(now()));
            }
        }
        state.insert("measured".into(), measured);
        let id = text_id(key)?;
        return put_expected(c, "capacity", &id, &state, item(a, "expected")?);
    }
    let sampled = get_or(a, "at", json!(now()))?;
    require(
        is_int(&sampled)
            && le(&sampled, &json!(now()))?
            && ge(&sampled, state.get("sampled").unwrap_or(&json!(0)))?,
        "out_of_order_sample",
        "",
    )?;
    let tied = has(a, "at") && py::eq(&sampled, state.get("sampled").unwrap_or(&Value::Null));
    if tied {
        let mine = canonical(a).map_err(|_| Error::raised("ValueError"))?;
        let theirs = canonical(state.get("sample").unwrap_or(&Value::Null))
            .map_err(|_| Error::raised("ValueError"))?;
        if mine == theirs {
            return Ok(Value::Object(state));
        }
    }
    state.insert("sampled".into(), sampled.clone());
    state.shift_remove("comparison");
    state.shift_remove("conflict_at");
    let mut target = n.clone();
    let mut action = "freeze_missing_measurement";
    let cooldown = sv(&state, "cooldown")?;
    let freshness = state.get("freshness").cloned().unwrap_or(cooldown);
    if gt(&py::sub(&json!(now()), &sampled)?, &freshness)? {
        state.insert("low".into(), json!(0));
    } else if a.get("healthy") == Some(&json!(false)) {
        target = state.get("prior").cloned().unwrap_or_else(|| n.clone());
        action = "restore";
        state.insert("low".into(), json!(0));
    } else if tied {
        // Delayed samples in the same second have no reliable order. Keep the
        // existing freeze action so older controllers also defer new imports.
        state.insert("conflict_at".into(), sampled.clone());
    } else if numeric(&get(a, "arrival")?)
        && numeric(&get(a, "saturation")?)
        && a.get("healthy") == Some(&json!(true))
    {
        let mut demand = item(a, "arrival")?.clone();
        require(
            numeric(&get_or(a, "remaining", json!(0))?),
            "invalid_remaining",
            "",
        )?;
        let mut window = Value::Null;
        if truthy(&get(a, "remaining")?) {
            require(is_int(&get(a, "deadline")?), "invalid_deadline", "")?;
            window = py::sub(
                &py::sub(item(a, "deadline")?, &json!(now()))?,
                &sv(&state, "startup")?,
            )?;
            demand = py::add(
                &demand,
                &py::truediv(item(a, "remaining")?, &max2(&json!(1), &window)?)?,
            )?;
        }
        let snapshot = Value::Object(state.clone());
        let workers = import_workers(&snapshot, &n)?;
        let available = import_workers(
            &snapshot,
            &min2(&sv(&state, "max")?, &py::add(&n, &json!(1))?)?,
        )?;
        let rate = sv(&state, "rate")?;
        let current = py::mul(&rate, &workers)?;
        let expanded = py::mul(&rate, &available)?;
        let load = py::truediv(&demand, &current)?;
        let saturation = item(a, "saturation")?;
        let limited = gt(saturation, &json!(0.8))?;
        state.insert(
            "comparison".into(),
            json!({
                "required_per_second": demand, "service_seconds": window,
                "current_per_second": current, "expanded_per_second": expanded,
                "extra_slots": py::sub(&available, &workers)?, "database_limited": limited,
                "admission_shortfall": max2(&json!(0), &py::sub(&demand, &current)?)?,
                "expansion_shortfall": max2(&json!(0), &py::sub(&demand, &expanded)?)?,
            }),
        );
        if limited || (!window.is_null() && le(&window, &json!(0))?) {
            action = "admission_control";
        } else if lt(
            &py::sub(&json!(now()), &sv(&state, "changed")?)?,
            &sv(&state, "cooldown")?,
        )? {
            action = "cooldown";
        } else if gt(&load, &json!(0.8))? {
            if gt(&available, &workers)? {
                target = py::add(&n, &json!(1))?;
                action = "expand";
            } else {
                action = "admission_control";
            }
        } else {
            let low = if lt(&load, &json!(0.3))? {
                py::add(&sv(&state, "low")?, &json!(1))?
            } else {
                json!(0)
            };
            state.insert("low".into(), low.clone());
            if ge(&low, &json!(3))? && gt(&n, &sv(&state, "floor")?)? {
                target = py::sub(&n, &json!(1))?;
                action = "reduce";
            } else {
                action = "hold";
            }
        }
    }
    if action != "hold" {
        state.insert("low".into(), json!(0));
    }
    if !py::eq(&target, &n) {
        let prior = if action == "restore" {
            target.clone()
        } else {
            n.clone()
        };
        for (k, v) in [
            ("prior", prior),
            ("current", target.clone()),
            ("changed", json!(now())),
            ("low", json!(0)),
        ] {
            state.insert(k.into(), v);
        }
    }
    state.insert("action".into(), json!(action));
    state.insert("sample".into(), a.clone());
    let id = text_id(key)?;
    c.put("capacity", &id, &state, None)
}

/// The `capacity.set` settings check, in Python's order of evaluation.
fn capacity_settings(a: &Value) -> Result<bool, Error> {
    let floor = item(a, "floor")?;
    let max = item(a, "max")?;
    // `type(floor) is type(max) is int`.
    if !(is_int(floor) && is_int(max)) {
        return Ok(false);
    }
    if !(le(&json!(1), floor)? && le(floor, max)? && le(max, &json!(32))?) {
        return Ok(false);
    }
    let rate = item(a, "rate")?;
    if !(numeric(rate) && gt(rate, &json!(0))?) {
        return Ok(false);
    }
    if !numeric(item(a, "startup")?) {
        return Ok(false);
    }
    let cooldown = item(a, "cooldown")?;
    if !(is_int(cooldown) && gt(cooldown, &json!(0))?) {
        return Ok(false);
    }
    let freshness = get_or(a, "freshness", json!(1))?;
    if !(is_int(&freshness) && gt(&freshness, &json!(0))?) {
        return Ok(false);
    }
    Ok(get_or(a, "splittable", json!(true))?.is_boolean())
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    match op {
        "quote" => {
            c.need_value("project", item(a, "project")?)?;
            let id = uid();
            let data = object(forecast(c, a, None)?)?;
            c.put("quote", &id, &data, None)
        }
        "cost.policy" => cost_policy(c, a),
        "cost.list" => {
            let ticket = get(a, "ticket")?;
            let mut attempts = Vec::new();
            for x in c.all("reservation")? {
                if !truthy(&ticket) || py::eq(item(&x, "ticket")?, &ticket) {
                    attempts.push(x);
                }
            }
            Ok(json!({"attempts": attempts, "calibration": c.all("calibration")?}))
        }
        "cost.routes" => {
            let mut comparable = Value::Null;
            if truthy(&get(a, "ticket")?) {
                let ticket = c.need_value("ticket", item(a, "ticket")?)?;
                require(
                    py::eq(item(&ticket, "project")?, item(a, "project")?),
                    "wrong_project",
                    "",
                )?;
                comparable = json!(class(&ticket)?);
            }
            let (project, baseline, candidate) = (
                item(a, "project")?,
                item(a, "baseline")?,
                item(a, "candidate")?,
            );
            economy_routes::report(c, project, baseline, candidate, &comparable)
        }
        "cost.results" => summary(c, a),
        "cost.usage" => {
            let r = c.need_value("reservation", item(a, "attempt")?)?;
            let (source, usage) = (item(a, "source")?, item(a, "usage")?);
            receipt(c, object(r)?, source, usage, false)
        }
        _ if op.starts_with("capacity.") => capacity(c, op, a),
        _ if op == "reproduce" || op.starts_with("diagnostic.") => {
            super::economy_replay::handle(c, op, a)
        }
        _ => super::economy_learn::handle(c, op, a),
    }
}

/// `cost.policy`: validate and store a factory or project allowance.
fn cost_policy(c: &Store, a: &Value) -> Result<Value, Error> {
    let id = item(a, "id")?;
    let key = if id.as_str() == Some("factory") {
        "factory".to_string()
    } else {
        c.need_value("project", id)?;
        let Value::String(name) = id else {
            return Err(Error::raised("TypeError"));
        };
        format!("project-{name}")
    };
    let mode_ok = is_mode(&get_or(a, "mode", json!("economical"))?)?;
    let mut ok = mode_ok && numeric(&get_or(a, "reserve_disk", json!(0))?);
    if ok {
        let Value::Object(lim) = get_or(a, "limits", json!({}))? else {
            return Err(Error::raised("AttributeError"));
        };
        ok = lim
            .iter()
            .all(|(k, n)| LIMIT_KEYS.contains(&k.as_str()) && numeric(n));
    }
    require(ok, "invalid_policy", "")?;
    let Value::Object(templates) = get_or(a, "templates", json!({}))? else {
        return Err(Error::raised("AttributeError"));
    };
    for value in templates.values() {
        let shape = inventory_like(value, &["input", "output"])?;
        let ok = shape && {
            let Value::Object(m) = value else {
                return Err(Error::raised("AttributeError"));
            };
            m.values().all(numeric)
        };
        require(ok, "invalid_template", "")?;
    }
    let weights = get_or(a, "weights", json!([1, 1, 1]))?;
    let mut all_numeric = true;
    for v in iterate(&weights)? {
        if !numeric(&v) {
            all_numeric = false;
            break;
        }
    }
    require(all_numeric && length(&weights)? == 3, "invalid_weights", "")?;
    let Value::Object(prices) = get_or(a, "prices", json!({}))? else {
        return Err(Error::raised("AttributeError"));
    };
    for rate in prices.values() {
        let mut ok = true;
        for k in KINDS {
            let present = match rate {
                Value::Object(m) => m.contains_key(k),
                Value::Array(items) => items.iter().any(|x| x == k),
                Value::String(s) => s.contains(k),
                _ => return Err(Error::raised("TypeError")),
            };
            if present {
                let Value::Object(m) = rate else {
                    return Err(Error::raised("TypeError"));
                };
                if !numeric(&m[k]) {
                    ok = false;
                    break;
                }
            }
        }
        let ok = ok && {
            let Value::Object(_) = rate else {
                return Err(Error::raised("AttributeError"));
            };
            truthy(&get(rate, "source")?) && truthy(&get(rate, "date")?)
        };
        require(ok, "invalid_price", "")?;
    }
    put_expected(
        c,
        "allowance",
        &key,
        a.as_object().ok_or_else(|| Error::raised("TypeError"))?,
        &get_or(a, "expected", json!(0))?,
    )
}

/// `set(value) == {names...}` for a value Python iterates.
fn inventory_like(value: &Value, names: &[&str]) -> Result<bool, Error> {
    let mut keys = Vec::new();
    for x in iterate(value)? {
        set_add(&mut keys, x)?;
    }
    Ok(keys.len() == names.len() && names.iter().all(|n| keys.iter().any(|k| k == *n)))
}

/// `maintain(c)`.
pub fn maintain(c: &mut Store) -> Result<Value, Error> {
    super::economy_learn::maintain(c)
}

/// `replay_pending(c, t)`: automatic replay only for bounded, approved checkout diagnostics.
pub fn replay_pending(c: &mut Store, t: &Value) -> Result<(), Error> {
    for d in c.all("diagnostic")? {
        if !py::eq(item(&d, "ticket")?, item(t, "id")?) {
            continue;
        }
        let cand = c.need_value("candidate", item(t, "candidate")?)?;
        let project = c.need_value("project", item(t, "project")?)?;
        if !truthy(&get(&project, "managed")?) || !contains(item(&cand, "pins")?, &json!("app"))? {
            continue;
        }
        let pins = item(item(&cand, "pins")?, "app")?.clone();
        let mut done = false;
        for r in c.all("comparison")? {
            let spec = item(&r, "spec")?;
            if py::eq(item(item(spec, "diagnostic")?, "id")?, item(&d, "id")?)
                && py::eq(item(item(spec, "refs")?, "candidate")?, &pins)
            {
                done = true;
                break;
            }
        }
        if done {
            continue;
        }
        let mut sizes = Vec::new();
        for s in [
            json!(1),
            json!(10),
            json!(17),
            json!(40),
            item(&d, "size")?.clone(),
        ] {
            set_add(&mut sizes, s)?;
        }
        let sizes = sorted(sizes)?;
        let args = json!({
            "diagnostic": item(&d, "id")?, "base": item(item(&cand, "bases")?, "app")?,
            "candidate": pins, "sizes": sizes,
        });
        crate::call(c, "reproduce", &args)?;
    }
    Ok(())
}
