//! `engine/trackers.py`: the issue lists that a project trusts. A product in several repositories
//! often has one for each.
//!
//! `tracker` names the first one, as it always did, so an older version goes on with that one
//! alone. `trackers` names the others. A ticket waits only for the list that it came from.

use super::{knowledge, signals, ticket_start};
use crate::py;
use crate::pylib::casefold::casefold;
use mw_store::{Error, Store, now};
use serde_json::{Map, Value, json};

pub const FRESH: i64 = 300;

fn get<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    Ok(py::get_opt(v, key)?.unwrap_or(&Value::Null))
}

fn record(c: &Store, kind: &str, id: &Value) -> Result<Value, Error> {
    Ok(c.get_value(kind, id)?.unwrap_or_else(|| json!({})))
}

/// `of(p)`: the trusted lists, the first one first.
pub fn of(p: &Value) -> Result<Vec<Value>, Error> {
    if !py::truthy(get(p, "tracker")?) {
        return Ok(Vec::new());
    }
    let mut out = vec![py::item(p, "tracker")?.clone()];
    if let Some(more) = py::get_opt(p, "trackers")? {
        out.extend(py::iterate(more)?);
    }
    Ok(out)
}

fn contains(list: &[Value], v: &Value) -> bool {
    list.iter().any(|x| py::eq(x, v))
}

/// `joined(p, ident)`: the project with this list among the trusted ones. It replaces none.
pub fn joined(p: &Value, ident: &Value) -> Result<Value, Error> {
    let lists = of(p)?;
    if contains(&lists, ident) {
        return Ok(p.clone());
    }
    if py::truthy(get(p, "tracker")?) {
        let mut more = match py::get_opt(p, "trackers")? {
            Some(v) => py::iterate(v)?,
            None => Vec::new(),
        };
        more.push(ident.clone());
        Ok(py::merge(p, json!({"trackers": more})))
    } else {
        Ok(py::merge(p, json!({"tracker": ident})))
    }
}

/// `without(p, ident)`: the project without this list. The only one stays, so that its tickets
/// wait instead of starting unchecked.
pub fn without(p: &Value, ident: &Value) -> Result<Value, Error> {
    let lists = of(p)?;
    let rest: Vec<Value> = lists
        .iter()
        .filter(|k| !py::eq(k, ident))
        .cloned()
        .collect();
    if rest.is_empty() || !contains(&lists, ident) {
        return Ok(p.clone());
    }
    let mut changed = py::merge(p, json!({"tracker": rest[0], "trackers": rest[1..]}));
    if rest.len() == 1
        && let Value::Object(m) = &mut changed
    {
        m.shift_remove("trackers");
    }
    Ok(changed)
}

/// `save(c, p, changed)`: keep the changed lists, and the project's page with them unless somebody
/// is editing it.
///
/// The factory may have read a list long before it is trusted, or trusted it once before. Its
/// tickets from that time were there before, and none of them starts by surprise.
pub fn save(c: &Store, p: &Value, changed: &Value) -> Result<Value, Error> {
    if changed == p {
        return Ok(p.clone());
    }
    let before = of(p)?;
    let mut added = Vec::new();
    for key in of(changed)? {
        py::hashable(&key)?;
        if !contains(&before, &key) {
            let Value::String(key) = key else {
                // A route ID is text; a number in a set of routes never matches a key of `routes`.
                continue;
            };
            added.push(key);
        }
    }
    let id = py::item(p, "id")?;
    ticket_start::start_anew(c, id, &added)?;
    let follows = knowledge::own_page(c, p)?;
    let Value::Object(data) = changed else {
        return Err(Error::raised("TypeError"));
    };
    let key = id.as_str().ok_or_else(|| Error::raised("TypeError"))?;
    let rev = py::item(p, "rev")?
        .as_i64()
        .ok_or_else(|| Error::new(mw_store::FALLBACK, "non-integer project revision"))?;
    let saved = c.put("project", key, data, Some(rev))?;
    if follows {
        knowledge::curate(c, "project", &saved, None)
    } else {
        Ok(saved)
    }
}

/// `_server(origin)`: the same address may be written with capitals or with its usual port.
fn server(origin: &Value) -> Result<Value, Error> {
    let text = origin.as_str().ok_or_else(|| Error::raised("TypeError"))?;
    let u = signals::urlsplit(text, true)?;
    let port = match u.port()? {
        Some(n) => json!(n),
        None => match u.scheme.as_str() {
            "https" => json!(443),
            "http" => json!(80),
            _ => Value::Null,
        },
    };
    Ok(json!([u.scheme, u.hostname(), port, u.path]))
}

/// `single(c, p, route)`: two connections to the same issues would take every issue twice.
pub fn single(c: &Store, p: &Value, route: &Value) -> Result<(), Error> {
    // `str(other.get(k, ""))`: a stored null reads "None", as in Python.
    let text = |v: &Value| casefold(&py::str(v));
    for key in of(p)? {
        let other = record(c, "route", &key)?;
        let mut same = true;
        for k in ["provider", "target"] {
            let a = py::get_opt(&other, k)?.cloned().unwrap_or(json!(""));
            let b = py::get_opt(route, k)?.cloned().unwrap_or(json!(""));
            if text(&a) != text(&b) {
                same = false;
                break;
            }
        }
        if !py::eq(&key, py::item(route, "id")?)
            && same
            && (py::eq(py::item(route, "provider")?, &json!("github"))
                || server(py::item(&other, "origin")?)? == server(py::item(route, "origin")?)?)
        {
            return Err(Error::new("authority_conflict", "").with_next(format!(
                "The project already trusts this issue list through {}. Change that route.",
                text_of(&key)?
            )));
        }
    }
    Ok(())
}

/// `"..." + key`: only text joins a text.
fn text_of(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

/// `link(c, t)`: the issue a ticket came from.
pub fn link(c: &Store, t: &Value) -> Result<Value, Error> {
    ticket_start::link(c, t)
}

/// `current(c, p, ident, at)`: whether this list was read completely a short time ago.
pub fn current(c: &Store, p: &Value, ident: &Value, at: Option<i64>) -> Result<bool, Error> {
    let (sync, route) = (record(c, "sync", ident)?, record(c, "route", ident)?);
    if !(py::truthy(get(&route, "enabled")?)
        && py::eq(get(&route, "project")?, py::item(p, "id")?)
        && py::within(py::item(&route, "actions")?, &json!("sync"))?
        && py::truthy(get(&sync, "complete")?))
    {
        return Ok(false);
    }
    let updated = py::get_opt(&sync, "updated")?.cloned().unwrap_or(json!(0));
    let age = py::sub(&json!(at.unwrap_or_else(now)), &updated)?;
    Ok(py::le(&json!(0), &age)? && py::le(&age, &json!(FRESH))?)
}

/// `ready(c, p, t, internal, at)`: the same checks of the trusted lists for admissions and
/// follow-ups.
pub fn ready(
    c: &Store,
    p: &Value,
    t: &Value,
    internal: bool,
    at: Option<i64>,
) -> Result<bool, Error> {
    let lists = of(p)?;
    let row = link(c, t)?;
    if lists.is_empty() {
        return Ok(true);
    }
    let route = get(&row, "route")?;
    let listed = {
        py::hashable(route)?;
        contains(&lists, route)
    };
    // Controller comparisons, owner-pinned releases and requests for advice have no source issue.
    // None of these markers can be set through ticket submission. One list that answers is enough
    // for them.
    if internal {
        let keys = if listed { vec![route.clone()] } else { lists };
        for key in keys {
            if current(c, p, &key, at)? {
                return Ok(true);
            }
        }
        return Ok(false);
    }
    Ok(listed
        && current(c, p, route, at)?
        && py::eq(get(&row, "ticket")?, py::item(t, "id")?)
        && py::eq(get(&row, "revision")?, get(t, "tracker_revision")?))
}

/// `repository(c, p, ident)`: which repository of the project this list belongs to. None when
/// nothing says so.
pub fn repository(c: &Store, p: &Value, ident: &Value) -> Result<Value, Error> {
    let route = record(c, "route", ident)?;
    if py::truthy(get(&route, "repo")?) {
        return Ok(py::item(&route, "repo")?.clone());
    }
    let app = get(&route, "github_app")?;
    if py::truthy(app) {
        return Ok(get(&record(c, "github_app", app)?, "repo")?.clone());
    }
    if !py::eq(get(&route, "provider")?, &json!("github")) {
        return Ok(Value::Null);
    }
    let empty = json!({});
    let dependencies = py::get_opt(p, "dependencies")?.unwrap_or(&empty);
    let sources = py::get_opt(dependencies, "sources")?.unwrap_or(&empty);
    let Value::Object(sources) = sources else {
        return Err(Error::raised("AttributeError"));
    };
    let mut names: Vec<(&String, &Value)> = sources.iter().collect();
    names.sort_by(|a, b| a.0.cmp(b.0));
    for (name, source) in names {
        let repo = py::get_opt(source, "repo")?.cloned().unwrap_or(json!(""));
        // `route["target"].casefold()`, read for each source as Python's generator does.
        let target = py::item(&route, "target")?
            .as_str()
            .ok_or_else(|| Error::raised("AttributeError"))?;
        if casefold(&py::str(&repo)) == casefold(target) {
            return Ok(json!(name));
        }
    }
    Ok(Value::Null)
}

/// `opened_in(c, p, t)`: the repository whose issue list holds this ticket. A hint for the agent,
/// never a limit on what it may change.
pub fn opened_in(c: &Store, p: &Value, t: &Value) -> Result<Value, Error> {
    let ident = get(&link(c, t)?, "route")?.clone();
    if py::truthy(&ident) {
        repository(c, p, &ident)
    } else {
        Ok(Value::Null)
    }
}

/// `shown(c, p, t)`: where a ticket came from, and whether that list can be read now.
pub fn shown(c: &Store, p: &Value, t: &Value) -> Result<Value, Error> {
    let ident = get(&link(c, t)?, "route")?.clone();
    if !py::truthy(&ident) {
        return Ok(Value::Null);
    }
    let sync = record(c, "sync", &ident)?;
    let mut out = Map::new();
    out.insert("id".into(), ident.clone());
    out.insert("repository".into(), repository(c, p, &ident)?);
    out.insert("current".into(), json!(current(c, p, &ident, None)?));
    out.insert(
        "read".into(),
        if py::truthy(get(&sync, "complete")?) {
            get(&sync, "updated")?.clone()
        } else {
            Value::Null
        },
    );
    let lists = of(p)?;
    if !lists.is_empty() {
        py::hashable(&ident)?;
        out.insert("trusted".into(), json!(contains(&lists, &ident)));
    }
    Ok(Value::Object(out))
}
