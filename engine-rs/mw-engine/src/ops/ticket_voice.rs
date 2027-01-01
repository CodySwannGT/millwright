//! `engine/ticket_voice.py`, in part: the factory writes on the tickets it works on.
//!
//! Rust checks the owner's setting (`validate`, `warnings`), reports (`summary`) and tells a status
//! the factory did not set (`placed`). Writing on a ticket and moving it (`schedule`) runs in
//! Python: a request that would reach it routes there before any effect (`ROUTE`,
//! engine-rs/routed.json).

use crate::py;
use crate::pylib::casefold::casefold;
use mw_store::{Error, Store, require};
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
pub const ROUTE: &str = "ticket_voice";
pub const KIND: &str = "ticket_voice";

/// `ticket_voice.STATES`.
const STATES: [&str; 3] = ["working", "person", "done"];

/// `{"sync", "issue"} <= set(actions)`.
fn writes(actions: &Value) -> Result<bool, Error> {
    let items = py::iterate(actions)?;
    for x in &items {
        py::hashable(x)?;
    }
    Ok(["sync", "issue"]
        .iter()
        .all(|k| items.iter().any(|x| is(x, k))))
}

/// `ticket_voice.validate(c, project, rule, value)`.
pub fn validate(c: &Store, project: &Value, rule: &Value, value: &Value) -> Result<Value, Error> {
    let ok = match value {
        Value::Object(m) => {
            m.keys().all(|k| k == "ask" || STATES.contains(&k.as_str()))
                && !m.is_empty()
                && m.get("ask").is_none_or(Value::is_boolean)
                && STATES.iter().all(|k| match m.get(*k) {
                    None => true,
                    Some(Value::String(v)) => {
                        let n = py::len(py::strip(v));
                        0 < n && n <= 100
                    }
                    Some(_) => false,
                })
        }
        _ => false,
    };
    require(
        ok,
        "invalid_tell",
        "tell takes ask (true or false) and the names for working, person and done.",
    )?;
    let mut out = Map::new();
    for (k, v) in value.as_object().into_iter().flatten() {
        let v = match (k.as_str(), v) {
            ("ask", v) => v.clone(),
            (_, Value::String(s)) => json!(py::strip(s)),
            (_, v) => v.clone(),
        };
        out.insert(k.clone(), v);
    }
    let names: Vec<String> = STATES
        .iter()
        .filter_map(|k| out.get(*k).and_then(Value::as_str).map(casefold))
        .collect();
    let mut taken = py::iterate(at(rule, "ready")?)?;
    taken.extend(py::iterate(at(rule, "hold")?)?);
    for x in &taken {
        py::hashable(x)?;
    }
    let distinct = names
        .iter()
        .enumerate()
        .all(|(i, n)| !names[..i].contains(n));
    let clash = names.iter().any(|n| taken.iter().any(|x| is(x, n)));
    require(distinct && !clash, "status_conflict", "")?;
    let mut writable = false;
    for r in c.all("route")? {
        if eq(at(&r, "project")?, project)
            && writes(at(&r, "actions")?)?
            && truthy(at(&r, "enabled")?)
        {
            writable = true;
            break;
        }
    }
    require(
        writable,
        "tracker_read_only",
        "This project's tracker connection may only read. Allow it to write issues first.",
    )?;
    // Taking this one off after a move would also take the ticket out of the factory's list.
    let mut labels = Vec::new();
    for r in c.all("route")? {
        if !eq(at(&r, "project")?, project) {
            continue;
        }
        let Some(app) = r.get("github_app").filter(|a| truthy(a)) else {
            continue;
        };
        let label = match c.get_value("github_app", app)? {
            Some(found) => found.get("label").cloned().unwrap_or(Value::Null),
            None => Value::Null,
        };
        labels.push(if truthy(&label) {
            casefold(
                label
                    .as_str()
                    .ok_or_else(|| Error::raised("AttributeError"))?,
            )
        } else {
            String::new()
        });
    }
    require(
        !labels.iter().any(|l| names.contains(l)),
        "status_conflict",
        "The GitHub App uses this label to tell which issues are the factory's. Choose another one for the status.",
    )?;
    Ok(Value::Object(out))
}

/// `ticket_voice.warnings(c, project, tell)`: connections that may sign in as a person. Only a
/// GitHub App is sure to have an account of its own.
pub fn warnings(c: &Store, project: &Value, tell: &Value) -> Result<Value, Error> {
    let asks = truthy(tell) && truthy(&get(tell, "ask")?);
    let mut routes = Vec::new();
    if asks {
        for r in c.all("route")? {
            if eq(at(&r, "project")?, project)
                && truthy(at(&r, "enabled")?)
                && !truthy(&get(&r, "github_app")?)
                && writes(at(&r, "actions")?)?
            {
                routes.push(at(&r, "id")?.clone());
            }
        }
        super::ticket_start::sort(&mut routes)?;
    }
    if routes.is_empty() {
        return Ok(json!([]));
    }
    Ok(
        json!([{"code": "account_may_be_a_person", "routes": routes, "meaning":
        "This connection signs in with a token. If the token belongs to a person, the factory's own comments are told \
         apart only by their mark, and whatever else posts with that token can answer as that person. Use a GitHub App \
         or an account that only the factory uses."}]),
    )
}

/// `ticket_voice.summary(c, project)`.
pub fn summary(c: &Store, project: &Value) -> Result<Value, Error> {
    let mut rows = Vec::new();
    for r in c.all("ticket_voice")? {
        if eq(at(&r, "project")?, project) {
            rows.push(r);
        }
    }
    let mut waiting = 0;
    for r in &rows {
        let asked = get_or(r, "asked", json!({}))?;
        let questions = get(&asked, "questions")?;
        if !truthy(&questions) {
            continue;
        }
        for q in py::iterate(at(&asked, "questions")?)? {
            let row = c.get_id("question", &q)?.unwrap_or_else(py::dict);
            if is(&get(&row, "state")?, "pending") {
                waiting += 1;
                break;
            }
        }
    }
    let mut problems = Vec::new();
    for r in &rows {
        if truthy(&get(r, "problem")?) {
            problems.push(json!({"ticket": at(r, "id")?, "problem": at(r, "problem")?, "tries": at(r, "tries")?}));
        }
    }
    problems.truncate(20);
    Ok(json!({"waiting_for_an_answer": waiting, "problems": problems}))
}

/// Whether `schedule(c)` could do anything. When it could, Python does it.
pub fn scheduled(c: &Store) -> Result<bool, Error> {
    let s = c.need("system", "instance")?;
    if !truthy(at(&s, "autonomous")?) || truthy(at(&s, "paused")?) {
        return Ok(false);
    }
    for r in c.all(super::ticket_start::KIND)? {
        if truthy(&get(&r, "tell")?) && !is(at(&r, "tickets")?, "ask") {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Whether a sync of this route could meet a ticket the factory is moving (`placed`, whose reply
/// may have been lost). Python reads those, before anything is written.
pub fn moving(c: &Store, route: &Value) -> Result<bool, Error> {
    if is(at(route, "provider")?, "github") {
        return Ok(false);
    }
    for row in c.all(KIND)? {
        if truthy(&get(&row, "moving")?) {
            return Ok(true);
        }
    }
    Ok(false)
}

/// `placed(c, t, route, marks)`: whether the ticket is where the factory put it, or meant to. A
/// label stands beside the others, so it hides nothing. Once somebody moves it elsewhere, where it
/// is and where it goes next is their word.
pub fn placed(c: &Store, t: &Value, route: &Value, marks: &[Value]) -> Result<bool, Error> {
    let row = c.get_id(KIND, at(t, "id")?)?.unwrap_or_else(py::dict);
    if is(at(route, "provider")?, "github") {
        return Ok(false);
    }
    let has = |name: &Value| -> Result<bool, Error> {
        let Value::String(name) = name else {
            return Err(Error::raised("AttributeError"));
        };
        let folded = json!(casefold(name));
        Ok(marks.iter().any(|m| eq(m, &folded)))
    };
    let moving = get(&row, "moving")?;
    if truthy(&moving) && has(&moving)? {
        // The reply was lost. Now it is clear that the move arrived: Python records that.
        return Err(crate::routed(ROUTE));
    }
    let status = get(&row, "status")?;
    if truthy(&status) && has(&status)? {
        return Ok(true);
    }
    if truthy(&status) {
        // A move that failed is over as well. Otherwise it would later pass for the factory's.
        let mut cleared = row.as_object().cloned().unwrap_or_default();
        for k in ["status", "before", "moving"] {
            cleared.insert(k.into(), Value::Null);
        }
        let id = at(t, "id")?
            .as_str()
            .ok_or_else(|| Error::raised("TypeError"))?
            .to_string();
        c.put(KIND, &id, &cleared, None)?;
    }
    Ok(false)
}
