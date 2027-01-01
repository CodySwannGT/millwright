//! `engine/reach.py`, in part: machines the factory reaches out to. Only closed sessions and closed
//! checks run there. What they mean is decided here.
//!
//! Rust decides where work may go (`out`, `free`, `waiting`, `checker`, `takes`) and whether a
//! result from another machine still counts (`results`, `trusted`). Whatever runs there (`launch`,
//! `check`, `settle`, `configure`) runs in Python: a request that would reach it routes there
//! before any effect (`ROUTE`, engine-rs/routed.json).

use crate::py;
use mw_store::{Error, Store, now};
use serde_json::{Value, json};

/// The name of this module's routed change.
pub const ROUTE: &str = "reach";

fn at<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::at(v, key)
}

fn get(v: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get_default(v, key, &Value::Null)?.clone())
}

fn get_or(v: &Value, key: &str, default: Value) -> Result<Value, Error> {
    Ok(py::get_default(v, key, &default)?.clone())
}

/// `out(a)`: whether the session of this attempt runs elsewhere. Afterwards the work goes on here.
pub fn out(a: &Value) -> Result<bool, Error> {
    Ok(py::truthy(&get(a, "place")?) && !py::truthy(&get(a, "launched")?))
}

/// Whether the factory knows any machine at all. Without one, nothing goes elsewhere.
pub fn any(c: &Store) -> Result<bool, Error> {
    Ok(!c.all("reach")?.is_empty())
}

/// How many of `items` equal `x`, as `Counter` or a `dict.get(x, 0)` count.
fn count(items: &[Value], x: &Value) -> usize {
    items.iter().filter(|v| py::eq(v, x)).count()
}

/// `used[x] / slots`, then the ID: the emptiest first.
fn emptiest(rows: &mut [(Value, usize)], slots: &str) -> Result<(), Error> {
    let mut failed = None;
    rows.sort_by(|(a, ua), (b, ub)| {
        let key = |row: &Value, used: usize| -> Result<Value, Error> {
            py::truediv(&json!(used), at(row, slots)?)
        };
        let order = (|| -> Result<std::cmp::Ordering, Error> {
            let (ka, kb) = (key(a, *ua)?, key(b, *ub)?);
            if !py::eq(&ka, &kb) {
                return py::ordering(&ka, &kb);
            }
            py::ordering(at(a, "id")?, at(b, "id")?)
        })();
        order.unwrap_or_else(|e| {
            failed.get_or_insert(e);
            std::cmp::Ordering::Equal
        })
    });
    failed.map_or(Ok(()), Err)
}

/// `_open(c, active)`: machines with a free slot, the emptiest first.
fn open(c: &Store, active: &[Value]) -> Result<Vec<Value>, Error> {
    let mut places = Vec::new();
    for a in active {
        if out(a)? {
            let place = at(a, "place")?.clone();
            py::hashable(&place)?;
            places.push(place);
        }
    }
    let mut rows = Vec::new();
    for x in c.all("reach")? {
        if !py::truthy(at(&x, "enabled")?) {
            continue;
        }
        if py::lt(&json!(now()), &get_or(&x, "away", json!(0))?)? {
            continue;
        }
        let used = count(&places, at(&x, "id")?);
        if py::lt(&json!(used), at(&x, "slots")?)? {
            rows.push((x, used));
        }
    }
    emptiest(&mut rows, "slots")?;
    Ok(rows.into_iter().map(|(x, _)| x).collect())
}

/// `takes(c, place, profile)`: whether the login of that machine can do what this agent does here.
/// A paid key never leaves the factory.
pub fn takes(c: &Store, place: &Value, profile: &Value) -> Result<bool, Error> {
    let p = c.get_id("profile", profile)?.unwrap_or_else(py::dict);
    let when = json!(now());
    Ok(py::truthy(&get(&p, "enabled")?)
        && py::truthy(&get(&p, "authorized")?)
        && py::within(at(place, "providers")?, &get(&p, "provider")?)?
        && !py::truthy(&get(&p, "metered")?)
        && !py::truthy(&get(&p, "resume")?)
        && !py::truthy(&get(&p, "argv")?)
        && py::lt(&when, &get_or(&p, "expires", json!(0))?)?
        && py::le(&get_or(&p, "blocked_until", json!(0))?, &when)?)
}

/// `free(c, p, t, profiles, active)`: the machine that takes this ticket now. Only an owner says
/// whose code a machine may see: `policy.workers`.
pub fn free(
    c: &Store,
    p: &Value,
    t: &Value,
    profiles: &Value,
    active: &[Value],
) -> Result<Option<Value>, Error> {
    let allowed = get_or(at(p, "policy")?, "workers", json!([]))?;
    if !py::eq(at(t, "role")?, &json!("implementation")) {
        return Ok(None);
    }
    for x in open(c, active)? {
        if !py::within(&allowed, at(&x, "id")?)? {
            continue;
        }
        for name in py::iterate(profiles)? {
            if takes(c, &x, &name)? {
                return Ok(Some(x));
            }
        }
    }
    Ok(None)
}

/// `waiting(c, active)`: whether any machine could take something now.
pub fn waiting(c: &Store, active: &[Value]) -> Result<bool, Error> {
    Ok(!open(c, active)?.is_empty())
}

/// `checker(c, p, t, running)`: the machine that checks this ticket when there is no room here.
/// Checking is a permission of its own.
pub fn checker(c: &Store, p: &Value, t: &Value, running: &[Value]) -> Result<Value, Error> {
    let policy = at(p, "policy")?;
    // A browser, a prepared environment and a named provider need more than one command and one
    // answer.
    if py::truthy(&get(policy, "product")?)
        || py::truthy(at(&super::delivery_readiness::contract(policy)?, "active")?)
        || py::within(policy, &json!("execution"))?
        || py::within(t, &json!("execution"))?
        || py::truthy(at(&super::execution::config(c)?, "rev")?)
    {
        return Ok(Value::Null);
    }
    let mut places = Vec::new();
    for x in running {
        let place = get(x, "place")?;
        py::hashable(&place)?;
        places.push(place);
    }
    let workers = get_or(policy, "workers", json!([]))?;
    let when = json!(now());
    let mut rows = Vec::new();
    for x in c.all("reach")? {
        if !py::truthy(at(&x, "enabled")?) || !py::within(&workers, at(&x, "id")?)? {
            continue;
        }
        let resting = get_or(&x, "resting", json!({}))?;
        let mine = py::value::dict_get(&resting, at(p, "id")?)?
            .cloned()
            .unwrap_or_else(|| json!({}));
        if py::lt(&when, &get_or(&mine, "away", json!(0))?)? {
            continue;
        }
        let used = count(&places, at(&x, "id")?);
        if py::lt(&json!(used), &get_or(&x, "checks", json!(0))?)? {
            rows.push((x, used));
        }
    }
    emptiest(&mut rows, "checks")?;
    Ok(match rows.into_iter().next() {
        Some((x, _)) => at(&x, "id")?.clone(),
        None => Value::Null,
    })
}

/// `results(run)`: every result of a check, also of the steps in between when a change touches
/// several repositories.
pub fn results(run: &Value) -> Result<Vec<Value>, Error> {
    let mut out = py::iterate(&get_or(run, "tests", json!([]))?)?;
    for step in py::iterate(&get_or(run, "intermediate", json!([]))?)? {
        out.extend(py::iterate(at(&step, "checks")?)?);
    }
    Ok(out)
}

/// `trusted(c, tests)`: whether these results still count. Those of another machine do only while
/// it may check, without a break since then.
pub fn trusted(c: &Store, tests: &[Value]) -> Result<bool, Error> {
    let mut rows = Vec::new();
    for x in tests {
        if py::truthy(&get(x, "place")?) {
            let row = c.get_id("reach", at(x, "place")?)?.unwrap_or_else(py::dict);
            rows.push((x, row));
        }
    }
    for (x, row) in rows {
        let ok = py::truthy(&get(&row, "enabled")?)
            && py::truthy(&get(&row, "checks")?)
            && py::eq(at(&row, "grant")?, at(x, "grant")?);
        if !ok {
            return Ok(false);
        }
    }
    Ok(true)
}
