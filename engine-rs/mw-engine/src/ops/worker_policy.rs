//! `engine/worker_policy.py`: intersect funding constraints before routing by preference. Helper
//! only.

use crate::py;
use crate::py::value::{getitem, getitem_value, hashable};
use mw_store::{Error, Store, require};
use serde_json::{Map, Value, json};
use std::cmp::Ordering;

pub const MODES: &[&str] = &[
    "subscription-only",
    "local-only",
    "api-only",
    "subscription-preferred",
    "lowest-cost",
    "highest-quality",
    "fastest",
];

fn is_mode(v: &Value) -> bool {
    MODES.iter().any(|m| py::eq(v, &json!(m)))
}

/// `key in v`: dict keys, list items or a substring; TypeError for anything else.
fn has(v: &Value, key: &Value) -> Result<bool, Error> {
    match v {
        Value::Object(_) => {
            hashable(key)?;
            Ok(py::contains(v, key))
        }
        Value::Array(_) => Ok(py::contains(v, key)),
        Value::String(_) if key.is_string() => Ok(py::contains(v, key)),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `validate(record)`.
pub fn validate(record: &Value) -> Result<(), Error> {
    let ok = !has(record, &json!("routing"))? || is_mode(getitem(record, "routing")?);
    require(ok, "invalid_routing", "")
}

/// `resolve(c, t)`: the routing mode each source sets, as `{"factory"|"project"|"ticket": mode}`.
pub fn resolve(c: &Store, t: &Value) -> Result<Map<String, Value>, Error> {
    let project = c.need_value("project", getitem(t, "project")?)?;
    let sources = [
        ("factory", c.need("system", "instance")?),
        ("project", getitem(&project, "policy")?.clone()),
        ("ticket", t.clone()),
    ];
    let mut values = Map::new();
    for (name, src) in &sources {
        if has(src, &json!("routing"))? {
            values.insert(name.to_string(), getitem(src, "routing")?.clone());
        }
    }
    require(values.values().all(is_mode), "invalid_routing", "")?;
    Ok(values)
}

fn get(v: &Value, k: &str) -> Value {
    v.get(k).cloned().unwrap_or(Value::Null)
}

/// `-x` for a number.
fn negate(v: &Value) -> Result<Value, Error> {
    match v {
        Value::Bool(b) => Ok(json!(-i64::from(*b))),
        Value::Number(n) => {
            if let Some(i) = n.as_i64().and_then(i64::checked_neg) {
                Ok(json!(i))
            } else if let Some(f) = n.as_f64().filter(|_| n.is_f64()) {
                Ok(json!(-f))
            } else {
                Err(Error::new(mw_store::FALLBACK, "integer beyond 64 bits"))
            }
        }
        _ => Err(Error::raised("TypeError")),
    }
}

/// `rank(c, t, p, reasons)`: the preference score of profile `p` for ticket `t`. Appends the
/// reasons `p` is ineligible to `reasons`, as Python appends to the list it is given.
pub fn rank(c: &Store, t: &Value, p: &Value, reasons: &mut Vec<Value>) -> Result<Value, Error> {
    let modes = resolve(c, t)?;
    let provider = get(p, "provider");
    let is = |v: &Value, s: &str| py::eq(v, &json!(s));
    let sub = (is(&provider, "codex") || is(&provider, "claude"))
        && !py::truthy(&get(p, "metered"))
        && py::truthy(&get(p, "volume"));
    let local = is(&provider, "offline")
        || (is(&provider, "external") && is(py::get_or(p, "network", &json!("none")), "none"));
    let eligibility = [
        ("subscription-only", json!(sub)),
        ("api-only", get(p, "metered")),
        ("local-only", json!(local)),
    ];
    let eligible = |mode: &Value| {
        eligibility
            .iter()
            .find(|(k, _)| is(mode, k))
            .map(|(_, v)| v)
    };
    for (source, mode) in &modes {
        if eligible(mode).is_some_and(|v| !py::truthy(v)) {
            reasons.push(json!(format!("routing:{source}")));
        }
    }
    if sub {
        let login = c
            .get_value("login", getitem(p, "id")?)?
            .unwrap_or(json!({}));
        if py::eq(&get(&login, "revision"), getitem(p, "rev")?)
            && !py::truthy(&get(&login, "available"))
        {
            reasons.push(json!("reauthenticate"));
        }
    }
    if py::truthy(&get(p, "concurrency")) {
        let mut occupied = 0i64;
        for x in c.all("attempt")? {
            if py::eq(getitem(&x, "state")?, &json!("active"))
                && py::eq(
                    getitem(getitem(&x, "route")?, "profile")?,
                    getitem(p, "id")?,
                )
            {
                occupied += 1;
            }
        }
        let limit = getitem(p, "concurrency")?;
        match py::cmp(&json!(occupied), limit) {
            Some(Ordering::Less) => {}
            Some(_) => reasons.push(json!("profile_capacity")),
            None => return Err(Error::raised("TypeError")),
        }
    }
    let exhausted = py::get_or(t, "exhausted", &json!({})).clone();
    if has(&exhausted, &get(p, "id"))?
        && py::eq(
            getitem_value(getitem(t, "exhausted")?, getitem(p, "id")?)?,
            getitem(p, "rev")?,
        )
    {
        reasons.push(json!("quota"));
    }
    if py::truthy(&get(p, "resume")) {
        let prior = c
            .get_value("attempt", &get(p, "resume_attempt"))?
            .unwrap_or(json!({}));
        let scoped = py::eq(&get(&prior, "ticket"), &get(t, "id"))
            && py::eq(&get(&prior, "session"), getitem(p, "resume")?)
            && {
                let empty = json!({});
                let route = py::get_or(&prior, "route", &empty);
                if !route.is_object() {
                    return Err(Error::raised("AttributeError"));
                }
                py::eq(&get(route, "profile"), getitem(p, "id")?)
            };
        if !scoped {
            reasons.push(json!("session_scope"));
        }
    }
    let order: Vec<&Value> = modes.values().filter(|v| eligible(v).is_none()).collect();
    let strategy = order.last().copied().cloned().unwrap_or(Value::Null);
    // The table is built in full before it is consulted, as Python's dict literal is.
    let lowest = py::get_or(
        p,
        "expected_cost",
        py::get_or(p, "enforced_cash", &json!(0)),
    )
    .clone();
    let quality = negate(py::get_or(p, "quality", &json!(1)))?;
    let fastest = py::get_or(p, "expected_seconds", &json!(60)).clone();
    Ok(match strategy.as_str() {
        Some("subscription-preferred") => json!(i64::from(!sub)),
        Some("lowest-cost") => lowest,
        Some("highest-quality") => quality,
        Some("fastest") => fastest,
        _ => json!(0),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{case_store, check, vectors};

    #[test]
    fn matches_python_vectors() {
        for case in vectors("worker_policy") {
            let (_home, store) = case_store(&case);
            let a = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "validate" => validate(&a[0]).map(|()| Value::Null),
                "resolve" => resolve(&store, &a[0]).map(Value::Object),
                _ => {
                    let mut reasons = Vec::new();
                    rank(&store, &a[0], &a[1], &mut reasons).map(|v| json!([v, reasons]))
                }
            };
            check(&case, got);
        }
    }
}
