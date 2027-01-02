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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::twin::{Twin, show};

    /// Tickets of two projects through approvals, restarts and completion, some long ago, with
    /// questions that people and agents answered and some still open. Written by Python's own
    /// `Context`, so the events are those the factory keeps.
    const SEED: &str = r#"
import core
c = Context(home, "seed")
T = int(sys.argv[3])
clock = [T - 60 * 86400]
core.now = lambda: clock[0]
def at(t):
    clock[0] = t
def ticket(i, project="shop", **k):
    c.put("ticket", i, dict(dict(project=project, role="implementation", state="ready", authorized=False), **k))
at(T - 60 * 86400)
ticket("old-done")
at(T - 50 * 86400); ticket("old-done", state="completed", authorized=True)
at(T - 20 * 86400)
for i in ("a", "b", "c", "d", "e", "f"):
    ticket(i)
ticket("other", project="else")
ticket("fore", role="foreman")
at(T - 19 * 86400); ticket("a", authorized=True)
at(T - 18 * 86400); ticket("a", authorized=True, state="completed")
at(T - 17 * 86400); ticket("b", state="completed")
at(T - 16 * 86400); ticket("c", state="suspended", cause="quota")
at(T - 15 * 86400); ticket("c", state="ready", cause="revised")
at(T - 14 * 86400); ticket("c", state="completed")
at(T - 13 * 86400); ticket("d", state="suspended")
at(T - 12 * 86400); ticket("d", state="ready", cause="revised")
ticket("other", project="else", state="completed", authorized=True)
ticket("fore", role="foreman", state="completed")
at(T - 11 * 86400); ticket("e", state="completed")
at(T - 11 * 86400 + 1); ticket("e", state="completed")
def question(i, tickets, at_asked, at_answered=None, kind="human", **k):
    at(at_asked); c.put("question", i, dict(dict(state="pending", tickets=tickets, respondent_kind=kind), **k))
    if at_answered is not None:
        at(at_answered); c.put("question", i, dict(state="answered", tickets=tickets, respondent_kind=kind))
question("q1", ["e"], T - 12 * 86400, T - 12 * 86400 + 5400)
question("q2", ["b", "zz"], T - 10 * 86400, T - 10 * 86400 + 7200)
question("q3", ["b"], T - 9 * 86400, T - 9 * 86400 + 10 ** 5, kind="agent")
question("q4", ["old-done"], T - 55 * 86400, T - 54 * 86400)
question("q5", ["d"], T - 5 * 86400)
question("q6", None, T - 5 * 86400)
question("q7", ["other"], T - 5 * 86400)
question("q8", ["a"], T - 8 * 86400, T - 8 * 86400 + 900)
at(T - 7 * 86400); ticket("f", state="completed")
c.unlock()
c.close()
"#;

    #[test]
    fn matches_python() {
        let twin = Twin::new();
        // Dated from the real clock, which `count` reads in both engines. Nothing lies near the
        // edge of the 30 days, so the seconds between the two runs change nothing.
        let t = now();
        twin.python(&SEED.replace("int(sys.argv[3])", &t.to_string()));
        // `show` closes a Context it is given, so the calls go through a lambda.
        let code = "import ticket_people\nc = Context(home, 'r')\n\
                    for p in ('shop', 'else', 'none'):\n    show(lambda: ticket_people.count(c, p))\n";
        let want = twin.python_at(code, now());
        let c = twin.store();
        let got: Vec<Value> = ["shop", "else", "none"]
            .iter()
            .map(|p| show(count(&c, &json!(p))))
            .collect();
        assert_eq!(want, got);
        let text = got[1].to_string();
        let shop = got[0].to_string();
        for seen in [
            "\"finished\":5",
            "\"by_themselves\":1",
            "\"approvals\":1",
            "\"restarts\":2",
            "\"questions\":3",
            "\"open_questions\":1",
            "\"middle\":1.5",
        ] {
            assert!(shop.contains(seen), "{seen}: {shop}");
        }
        for seen in ["\"finished\":1", "\"approvals\":1", "\"open_questions\":1"] {
            assert!(text.contains(seen), "{seen}: {text}");
        }
    }
}
