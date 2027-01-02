//! `engine/ticket_people.py`: how much of people's time a project's tickets need. That is what
//! `start.set` is meant to save, so it is counted.

use crate::py;
use mw_store::{Error, Store, now};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};

pub const DAYS: i64 = 30;

/// One SQLite cell as Python's `sqlite3` returns it.
fn cell(r: &rusqlite::Row, i: usize) -> rusqlite::Result<Value> {
    use rusqlite::types::ValueRef;
    Ok(match r.get_ref(i)? {
        ValueRef::Null => Value::Null,
        ValueRef::Integer(n) => json!(n),
        ValueRef::Real(f) => json!(f),
        ValueRef::Text(t) => json!(String::from_utf8_lossy(t)),
        ValueRef::Blob(_) => Value::Null,
    })
}

fn rows(c: &Store, sql: &str, width: usize) -> Result<Vec<Vec<Value>>, Error> {
    rows_with(c, sql, [], width)
}

fn rows_with(
    c: &Store,
    sql: &str,
    params: impl rusqlite::Params,
    width: usize,
) -> Result<Vec<Vec<Value>>, Error> {
    let mut stmt = c.db().prepare(sql).map_err(py::sql_error)?;
    let found = stmt
        .query_map(params, |r| (0..width).map(|i| cell(r, i)).collect())
        .map_err(py::sql_error)?
        .collect::<rusqlite::Result<Vec<Vec<Value>>>>()
        .map_err(py::sql_error)?;
    Ok(found)
}

/// `set(x or ())` of hashable items, as the keys `tickets & ...` compares.
fn listed(v: Option<&Value>) -> Result<Vec<Value>, Error> {
    match v {
        Some(v) if py::truthy(v) => {
            let items = py::iterate(v)?;
            for x in &items {
                py::hashable(x)?;
            }
            Ok(items)
        }
        _ => Ok(Vec::new()),
    }
}

fn about(tickets: &BTreeSet<String>, q: &Value) -> Result<BTreeSet<String>, Error> {
    Ok(listed(py::get_opt(q, "tickets")?)?
        .into_iter()
        .filter_map(|x| {
            x.as_str()
                .filter(|x| tickets.contains(*x))
                .map(str::to_string)
        })
        .collect())
}

/// `statistics.median` of floats.
fn median(mut xs: Vec<f64>) -> f64 {
    xs.sort_by(f64::total_cmp);
    let n = xs.len();
    if n % 2 == 1 {
        xs[n / 2]
    } else {
        (xs[n / 2 - 1] + xs[n / 2]) / 2.0
    }
}

/// `count(c, project)`: what was finished lately, how much of it by itself, and what somebody
/// had to do for the rest.
pub fn count(c: &Store, project: &Value) -> Result<Value, Error> {
    let since = json!(now() - DAYS * 86400);
    let mut tickets = BTreeSet::new();
    for t in c.all("ticket")? {
        if py::eq(py::item(&t, "project")?, project)
            && py::eq(py::item(&t, "role")?, &json!("implementation"))
        {
            let id = py::item(&t, "id")?;
            tickets.insert(
                id.as_str()
                    .ok_or_else(|| Error::raised("TypeError"))?
                    .to_string(),
            );
        }
    }
    let mut before: BTreeMap<String, (Value, Value)> = BTreeMap::new();
    let (mut needed, mut done) = (BTreeSet::new(), BTreeSet::new());
    let mut did: [(&str, i64); 3] = [("questions", 0), ("approvals", 0), ("restarts", 0)];
    let mut somebody = |ticket: &str,
                        what: &str,
                        at: &Value,
                        needed: &mut BTreeSet<String>|
     -> Result<(), Error> {
        needed.insert(ticket.to_string());
        let late = py::le(&since, at)?;
        for (name, n) in did.iter_mut() {
            if *name == what {
                *n += i64::from(late);
            }
        }
        Ok(())
    };
    // Nothing that counts has happened to the others, so their history need not be read.
    let mut lately = BTreeSet::new();
    for row in rows_with(
        c,
        "select distinct id from events where kind='ticket' and at>=?",
        [since.as_i64().unwrap_or_default()],
        1,
    )? {
        if let Some(id) = row[0].as_str().filter(|id| tickets.contains(*id)) {
            lately.insert(id.to_string());
        }
    }
    let lately: Vec<&String> = lately.iter().collect();
    let events = rows_with(
        c,
        "select id, at, json_extract(data,'$.body.state'), json_extract(data,'$.body.authorized'), \
         json_extract(data,'$.body.cause') from events where kind='ticket' \
         and id in (select value from json_each(?)) order by id, seq",
        [serde_json::to_string(&lately).map_err(|_| Error::raised("TypeError"))?],
        5,
    )?;
    for row in events {
        let [ticket, at, state, yes, cause] =
            <[Value; 5]>::try_from(row).map_err(|_| Error::raised("ValueError"))?;
        let Some(ticket) = ticket.as_str().filter(|t| tickets.contains(*t)) else {
            continue;
        };
        let old = before.insert(ticket.to_string(), (state.clone(), yes.clone()));
        // The factory itself never approves a ticket and never changes one that has stopped.
        if let Some(old) = &old {
            if py::truthy(&yes) && !py::truthy(&old.1) {
                somebody(ticket, "approvals", &at, &mut needed)?;
            } else if py::eq(&old.0, &json!("suspended")) && py::eq(&cause, &json!("revised")) {
                somebody(ticket, "restarts", &at, &mut needed)?;
            }
        }
        if py::eq(&state, &json!("completed"))
            && old.as_ref().is_none_or(|old| !py::eq(&old.0, &state))
            && py::le(&since, &at)?
        {
            done.insert(ticket.to_string());
        }
    }
    let mut asked: BTreeMap<String, Value> = BTreeMap::new();
    for row in rows(
        c,
        "select id, min(at) from events where kind='question' group by id",
        2,
    )? {
        if let Some(id) = row[0].as_str() {
            asked.insert(id.to_string(), row[1].clone());
        }
    }
    let mut waits = Vec::new();
    let answered = rows(
        c,
        "select id, min(at) from events where kind='question' \
         and json_extract(data,'$.body.state')='answered' group by id",
        2,
    )?;
    let mut questions = 0;
    for row in answered {
        let (question, at) = (&row[0], &row[1]);
        let q = c
            .get_value("question", question)?
            .unwrap_or_else(|| json!({}));
        let these = about(&tickets, &q)?;
        if !these.is_empty()
            && !py::eq(
                py::get_opt(&q, "respondent_kind")?.unwrap_or(&Value::Null),
                &json!("agent"),
            )
        {
            needed.extend(these);
            if py::le(&since, at)? {
                questions += 1;
                let first = question
                    .as_str()
                    .and_then(|q| asked.get(q))
                    .ok_or_else(|| Error::raised("KeyError"))?;
                let gap = py::sub(at, first)?;
                waits.push(gap.as_f64().ok_or_else(|| Error::raised("TypeError"))? / 3600.0);
            }
        }
    }
    did[0].1 += questions;
    let mut still = 0;
    for q in c.all("question")? {
        if py::eq(py::item(&q, "state")?, &json!("pending")) && !about(&tickets, &q)?.is_empty() {
            still += 1;
        }
    }
    let hours = if waits.is_empty() {
        Value::Null
    } else {
        let longest = waits.iter().copied().fold(f64::NEG_INFINITY, f64::max);
        json!({"middle": py::round(median(waits), 1), "longest": py::round(longest, 1)})
    };
    let by_themselves = done.difference(&needed).count();
    Ok(json!({
        "days": DAYS, "finished": done.len(), "by_themselves": by_themselves,
        "somebody_had_to": {"questions": did[0].1, "approvals": did[1].1, "restarts": did[2].1},
        "open_questions": still, "hours_to_an_answer": hours,
    }))
}
