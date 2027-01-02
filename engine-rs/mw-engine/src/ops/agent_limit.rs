//! `engine/agent_limit.py`: a used-up subscription limit belongs to the agent. Its tickets wait and
//! go on by themselves.
//!
//! After a limit the agent rests. Then one ticket tries it. As long as that fails, the next rest is
//! longer, up to an hour. When a limit resets is not read from anywhere: each provider says it
//! differently, and a try costs one short start.

use super::work;
use crate::py;
use mw_store::{Error, Store, now};
use serde_json::{Value, json};

pub const KIND: &str = "agent_limit";
const FIRST: i64 = 600;
const LONGEST: i64 = 3600;
/// An agent at its limit says so within the first minutes.
const TRY: i64 = 180;
/// The longest limits last a week. After that something else is wrong.
const STUCK: i64 = 8 * 86400;

fn at<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::at(v, key)
}

fn get(v: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get_default(v, key, &Value::Null)?.clone())
}

/// `_rest(c, p)`: the agent's rest, unless somebody changed the agent since: then it counts as new.
fn rest(c: &Store, p: &Value) -> Result<Option<Value>, Error> {
    let id = get(p, "id")?;
    let key = if py::truthy(&id) { id } else { json!("") };
    let row = c.get_id(KIND, &key)?.unwrap_or_else(py::dict);
    if !py::truthy(&row) {
        return Ok(None);
    }
    Ok(py::eq(at(&row, "revision")?, at(p, "rev")?).then_some(row))
}

/// `until(c, p, attempts=None)`: when a ticket may use this agent again. None when it may now.
pub fn until(c: &Store, p: &Value, attempts: Option<&[Value]>) -> Result<Value, Error> {
    let Some(row) = rest(c, p)? else {
        return Ok(Value::Null);
    };
    let when = json!(now());
    if py::lt(&when, at(&row, "until")?)? {
        return Ok(at(&row, "until")?.clone());
    }
    let all;
    let attempts = match attempts {
        Some(a) => a,
        None => {
            all = c.all("attempt")?;
            &all[..]
        }
    };
    // A rest is longer than a try, so no older one.
    let mut latest: Option<Value> = None;
    for a in attempts {
        if py::eq(at(a, "state")?, &json!("active"))
            && py::eq(at(at(a, "route")?, "profile")?, at(p, "id")?)
            && !py::truthy(&get(a, "place")?)
        {
            let end = py::add(at(a, "started")?, &json!(TRY))?;
            latest = Some(match latest {
                Some(m) if !py::lt(&m, &end)? => m,
                _ => end,
            });
        }
    }
    Ok(match latest {
        Some(m) if py::lt(&when, &m)? => m,
        _ => Value::Null,
    })
}

/// `waiting(c, names, attempts=None)`: why no agent of a ticket may start now, and when one may.
/// None when at least one may.
pub fn waiting(c: &Store, names: &Value, attempts: Option<&[Value]>) -> Result<Value, Error> {
    let mut agents = Vec::new();
    for name in py::iterate(names)? {
        agents.push(c.get_id("profile", &name)?.unwrap_or_else(py::dict));
    }
    let mut times = Vec::new();
    for p in &agents {
        times.push(until(c, p, attempts)?);
    }
    if times.is_empty() || times.iter().any(Value::is_null) {
        return Ok(Value::Null);
    }
    let mut first: Option<Value> = None;
    for p in &agents {
        let row = rest(c, p)?.ok_or_else(|| Error::raised("TypeError"))?;
        let since = at(&row, "since")?.clone();
        first = Some(match first {
            Some(m) if !py::lt(&since, &m)? => m,
            _ => since,
        });
    }
    let first = first.unwrap_or(Value::Null);
    let mut soonest = times[0].clone();
    for t in &times[1..] {
        if py::lt(t, &soonest)? {
            soonest = t.clone();
        }
    }
    let stuck = py::lt(&json!(STUCK), &py::sub(&json!(now()), &first)?)?;
    Ok(json!({"reason": if stuck { "agent_stuck" } else { "agent_limit" }, "until": soonest}))
}

/// `hit(c, slot)`: the agent of this attempt met its limit.
pub fn hit(c: &Store, slot: &Value) -> Result<(), Error> {
    let route = at(slot, "route")?;
    let p = c
        .get_id("profile", at(route, "profile")?)?
        .unwrap_or_else(py::dict);
    if !py::eq(&get(&p, "rev")?, at(route, "profile_revision")?) {
        return Ok(());
    }
    let row = rest(c, &p)?;
    let when = now();
    if let Some(row) = &row
        && py::lt(at(slot, "started")?, at(row, "until")?)?
    {
        // It started before the rest, so it met the same limit.
        return Ok(());
    }
    let times = match &row {
        Some(row) => py::add(at(row, "times")?, &json!(1))?,
        None => json!(0),
    };
    let since = match &row {
        Some(row) => at(row, "since")?.clone(),
        None => json!(when),
    };
    let exponent = match &times {
        Value::Number(n) => n.as_i64().map(|t| t.min(9)),
        _ => None,
    }
    .ok_or_else(|| Error::new(mw_store::FALLBACK, "times is not a small integer"))?;
    let wait = if exponent < 0 {
        return Err(Error::new(mw_store::FALLBACK, "negative times"));
    } else {
        (FIRST << exponent).min(LONGEST)
    };
    work::put(
        c,
        KIND,
        at(&p, "id")?,
        &json!({"revision": at(&p, "rev")?, "since": since, "times": times, "until": when + wait}),
        None,
    )?;
    Ok(())
}

/// `worked(c, slot)`: the agent did its work, so the limit has reset. One that started before the
/// rest says nothing about that.
pub fn worked(c: &Store, slot: &Value) -> Result<(), Error> {
    let Some(row) = c
        .get_id(KIND, at(at(slot, "route")?, "profile")?)?
        .filter(py::truthy)
    else {
        return Ok(());
    };
    if !py::lt(at(slot, "started")?, at(&row, "until")?)? {
        let id = at(&row, "id")?;
        c.delete(KIND, id.as_str().ok_or_else(|| Error::raised("TypeError"))?)?;
    }
    Ok(())
}

/// `resume(c)`: an older version suspends a ticket at the limit. Let it go on.
pub fn resume(c: &mut Store) -> Result<(), Error> {
    for t in c.all("ticket")? {
        if !py::eq(at(&t, "state")?, &json!("suspended")) {
            continue;
        }
        let id = py::str(at(&t, "id")?);
        super::faults::aside(c, "ticket", &id, |c| go_on(c, &t))?;
    }
    Ok(())
}

fn go_on(c: &mut Store, t: &Value) -> Result<(), Error> {
    if !py::eq(at(t, "cause")?, &json!("quota"))
        || py::truthy(&get(t, "attempt")?)
        || asked(t)?
        || py::truthy(&get(t, "review_target")?)
        || py::truthy(&get(t, "review_submission")?)
    {
        return Ok(());
    }
    let candidate = get(t, "candidate")?;
    let key = if py::truthy(&candidate) {
        candidate
    } else {
        json!("")
    };
    if c.get_id("pr", &key)?.is_some_and(|x| py::truthy(&x)) {
        return Ok(());
    }
    let last_id = get(t, "last_attempt")?;
    let key = if py::truthy(&last_id) {
        last_id
    } else {
        json!("")
    };
    let last = c.get_id("attempt", &key)?.unwrap_or_else(py::dict);
    if !py::eq(&get(&last, "reason")?, &json!("quota")) || py::truthy(&get(&last, "launching")?) {
        return Ok(());
    }
    let saved = py::truthy(&get(t, "checkpoint")?)
        || !c
            .get_id("workspace", at(&last, "id")?)?
            .is_some_and(|x| py::truthy(&x));
    if saved {
        // Without a saved draft somebody has to look at the work first.
        let spared = work::spare(c, t, at(&last, "id")?)?;
        work::transition(
            c,
            t,
            "ready",
            &json!("the agent's limit no longer stops it"),
            json!({"spared": spared}),
        )?;
    }
    Ok(())
}

/// `asked(t)`: advice that somebody waits for. They got the answer that the limit is used up, and
/// nothing comes later.
pub fn asked(t: &Value) -> Result<bool, Error> {
    Ok(py::eq(&get(t, "source")?, &json!("consultation")) && !py::truthy(&get(t, "monitor")?))
}

/// `summary(c)`.
pub fn summary(c: &Store) -> Result<Value, Error> {
    let mut out = Vec::new();
    for r in c.all(KIND)? {
        let p = c.get_id("profile", at(&r, "id")?)?.unwrap_or_else(py::dict);
        if py::eq(at(&r, "revision")?, &get(&p, "rev")?) {
            out.push(json!({"agent": at(&r, "id")?, "since": at(&r, "since")?,
                            "until": at(&r, "until")?, "tries": py::add(at(&r, "times")?, &json!(1))?}));
        }
    }
    Ok(json!(out))
}
