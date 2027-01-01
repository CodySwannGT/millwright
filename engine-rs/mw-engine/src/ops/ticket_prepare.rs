//! `engine/ticket_prepare.py`, in part: an agent fills in what a ticket leaves out. A person is
//! asked only for what nobody else can decide.
//!
//! Rust checks the owner's setting (`validate`, `approved`) and reports (`summary`, `notes`).
//! Preparing a ticket (`schedule`, `prepare`, `record`) runs in Python: a request that would reach
//! it routes there before any effect (`ROUTE`, engine-rs/routed.json).

use crate::py;
use mw_store::{Error, Store, now, require};
use serde_json::{Map, Value, json};

fn at<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::at(v, key)
}

fn get(v: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get_default(v, key, &Value::Null)?.clone())
}

fn get_or(v: &Value, key: &str, default: Value) -> Result<Value, Error> {
    Ok(py::get_default(v, key, &default)?.clone())
}

fn truthy(v: &Value) -> bool {
    py::truthy(v)
}

fn eq(a: &Value, b: &Value) -> bool {
    py::eq(a, b)
}

fn is(v: &Value, x: &str) -> bool {
    v.as_str() == Some(x)
}

/// The name of this module's routed change.
pub const ROUTE: &str = "ticket_prepare";
pub const KIND: &str = "ticket_fill";
/// What stopped a project's last round of `schedule`, said once.
pub const BLOCKED: &str = "ticket_fill_problem";

/// `ticket_prepare.AGENT`: the most each number may be.
const AGENT: [(&str, i64); 3] = [("revision", 1 << 53), ("until", 1 << 53), ("seconds", 7200)];
/// `ticket_prepare.validate(c, project, value)`: the owner names one agent for this. It may read
/// the project and may not cost extra money.
pub fn validate(c: &Store, project: &Value, value: &Value) -> Result<Value, Error> {
    let ok = match value {
        Value::Object(m) => {
            m.len() == 4
                && m.contains_key("profile")
                && AGENT.iter().all(|(k, _)| m.contains_key(*k))
                && m.get("profile").is_some_and(Value::is_string)
                && AGENT.iter().all(|(k, most)| {
                    m.get(*k)
                        .and_then(Value::as_i64)
                        .is_some_and(|n| 0 < n && n <= *most)
                })
                && m.get("until").and_then(Value::as_i64).unwrap_or(0) > now()
        }
        _ => false,
    };
    require(
        ok,
        "invalid_agent",
        "agent needs profile, revision, until and seconds (up to 7200).",
    )?;
    require(
        super::standing::granted(c, project, value)?,
        "profile_denied",
        "Choose an authorized, unmetered profile with the foreman role that may work on this project.",
    )?;
    Ok(value.clone())
}

/// `approved(c, t)`: the owner's setting still names this agent, and the ticket is still the one
/// that was picked.
pub fn approved(c: &Store, t: &Value) -> Result<bool, Error> {
    let given = at(t, "consultation")?;
    let s = c.need("system", "instance")?;
    let project = at(t, "project")?;
    let rule = super::ticket_start::active(c, project)?;
    let target = c.get_id("ticket", at(given, "prepares")?)?;
    let Some(rule) = rule.filter(truthy) else {
        return Ok(false);
    };
    let agent = get(&rule, "agent")?;
    if !truthy(&agent) {
        return Ok(false);
    }
    let Some(target) = target.filter(truthy) else {
        return Ok(false);
    };
    if !truthy(at(&s, "autonomous")?) || truthy(at(&s, "paused")?) {
        return Ok(false);
    }
    for k in py::iterate(&agent)? {
        let key = k.as_str().ok_or_else(|| Error::raised("TypeError"))?;
        if !eq(at(&agent, key)?, at(given, key)?) {
            return Ok(false);
        }
    }
    if !super::standing::granted(c, project, given)? {
        return Ok(false);
    }
    if !eq(at(t, "profile")?, at(given, "profile")?) {
        return Ok(false);
    }
    let budget = json!({"cash": 0, "seconds": at(given, "seconds")?});
    if !eq(at(t, "budget")?, &budget) {
        return Ok(false);
    }
    Ok(eq(at(&target, "rev")?, at(given, "at")?) && !truthy(&get(&target, "attempt")?))
}

/// `_by_agent(t, row)`: what still is as an agent wrote it. Once a person changes a field, it is
/// theirs.
fn by_agent(t: &Value, row: &Value) -> Result<Vec<String>, Error> {
    let mut mine = Vec::new();
    let filled = get_or(row, "filled", json!({}))?;
    let Value::Object(filled) = &filled else {
        return Err(Error::raised("AttributeError"));
    };
    for (k, mark) in filled {
        let d = mw_core::digest(&get(t, k)?).map_err(|_| Error::raised("ValueError"))?;
        if eq(&json!(d), mark) {
            mine.push(k.clone());
        }
    }
    mine.sort();
    Ok(mine)
}

/// `notes(c, t)`: for whoever does the work or checks it: what an agent assumed. Nobody confirmed
/// it.
pub fn notes(c: &Store, t: &Value) -> Result<Map<String, Value>, Error> {
    let row = c.get_id(KIND, at(t, "id")?)?.unwrap_or_else(py::dict);
    let mine = by_agent(t, &row)?;
    let mut out = Map::new();
    if !mine.is_empty() {
        out.insert(
            "filled_in_by_agent".into(),
            json!({"fields": mine, "assumptions": at(&row, "assumptions")?}),
        );
    }
    Ok(out)
}

/// Whether `schedule(c)` could do anything: prepare a ticket, settle an answer or tidy up. When it
/// could, Python does it.
pub fn scheduled(c: &Store) -> Result<bool, Error> {
    let s = c.need("system", "instance")?;
    if !truthy(at(&s, "autonomous")?) || truthy(at(&s, "paused")?) {
        return Ok(false);
    }
    let rules = c.all(super::ticket_start::KIND)?;
    if rules.is_empty() {
        return Ok(false);
    }
    if !c.all(KIND)?.is_empty() {
        return Ok(true);
    }
    // A project that failed last time is tried again, and the record of it cleared when it passes.
    for row in c.all(BLOCKED)? {
        if truthy(&get(&row, "why")?) {
            return Ok(true);
        }
    }
    for rule in &rules {
        if !is(at(rule, "tickets")?, "ask") && truthy(&get(rule, "agent")?) {
            return Ok(true);
        }
    }
    for t in c.all("ticket")? {
        if super::standing::prepares(&t) {
            return Ok(true);
        }
    }
    Ok(false)
}

/// `ticket_prepare.summary(c, project)`.
pub fn summary(c: &Store, project: &Value) -> Result<Value, Error> {
    let mut rows = Vec::new();
    for r in c.all("ticket_fill")? {
        if eq(at(&r, "project")?, project) {
            rows.push(r);
        }
    }
    let mut counts = Map::new();
    for r in &rows {
        let Value::String(state) = at(r, "state")? else {
            return Err(Error::new(mw_store::FALLBACK, "a state that is not text"));
        };
        let n = counts.get(state).and_then(Value::as_i64).unwrap_or(0);
        counts.insert(state.clone(), json!(n + 1));
    }
    let mut failed = Vec::new();
    for r in &rows {
        if is(at(r, "state")?, "failed") {
            failed.push(
                json!({"ticket": at(r, "id")?, "why": at(r, "why")?, "tries": at(r, "runs")?}),
            );
        }
    }
    failed.truncate(20);
    let mut out = Map::new();
    // `c.get(BLOCKED, project, {}).get("why")`: what stopped this project's last round.
    let blocked = match c.get_value(BLOCKED, project)? {
        Some(row) => get(&row, "why")?,
        None => Value::Null,
    };
    if truthy(&blocked) {
        out.insert("problem".into(), blocked);
    }
    out.insert("counts".into(), Value::Object(counts));
    out.insert("need_a_person".into(), json!(failed));
    Ok(Value::Object(out))
}
