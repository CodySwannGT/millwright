//! `engine/check_history.py`: how a project's own checks really ran, as the guardrail report
//! shows it.
//!
//! Only what the report reads is here: `sources`, `current` and `status`. Reading the history
//! (`guardrail.history`, `refresh` and `folder` for an examination) asks GitHub and summarizes many
//! runs; Python serves that op, and `guardrail_look` that uses the rest is routed to Python.

use crate::py;
use mw_store::{Error, Store, now};
use serde_json::{Map, Value, json};

pub const KIND: &str = "check_history";
const DAY: i64 = 86400;
const KEEP: i64 = 30 * DAY;
const WHY: [(&str, &str); 6] = [
    ("never_read", "Nobody has read the run history yet."),
    (
        "not_on_github",
        "This repository is not enrolled from GitHub, so its run history cannot be read here.",
    ),
    (
        "no_access",
        "The access that exists may not read the run history.",
    ),
    (
        "unavailable",
        "The run history could not be read. It may work later.",
    ),
    (
        "repository_changed",
        "The repository at this address is not the one that was enrolled.",
    ),
    ("old", "The run history was read more than 30 days ago."),
];

fn why(reason: &Value) -> Option<&'static str> {
    let reason = reason.as_str()?;
    WHY.iter().find(|(k, _)| *k == reason).map(|(_, v)| *v)
}

/// `re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*/[A-Za-z0-9_.-]+", repo)`.
fn repository(repo: &str) -> bool {
    let Some((owner, name)) = repo.split_once('/') else {
        return false;
    };
    let mut first = owner.chars();
    first.next().is_some_and(|c| c.is_ascii_alphanumeric())
        && first.all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')
        && !name.is_empty()
        && name
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-'))
}

/// `sources(p)`: every repository of the project with its enrolled GitHub source, or None.
pub fn sources(p: &Value) -> Result<Vec<(String, Option<Value>)>, Error> {
    let empty = json!({});
    let known = py::get(py::get(p, "dependencies", &empty)?, "sources", &empty)?;
    let Value::Object(mirrors) = py::at(p, "mirrors")? else {
        return Err(Error::raised("TypeError"));
    };
    let mut names: Vec<&String> = mirrors.keys().collect();
    names.sort();
    let mut result = Vec::new();
    for name in names {
        let row = py::get(known, name, &empty)?;
        let good = row
            .get("repo")
            .and_then(Value::as_str)
            .is_some_and(repository)
            && row.get("id").is_some_and(|v| v.is_i64() || v.is_u64())
            && row.get("branch").is_some_and(Value::is_string);
        let source = if good {
            Some(json!({"repo": row["repo"], "id": row["id"], "branch": row["branch"]}))
        } else {
            None
        };
        result.push((name.clone(), source));
    }
    Ok(result)
}

/// `unreadable(reason, **at)`.
fn unreadable(reason: &str, at: Option<&Value>) -> Value {
    let reason = if why(&json!(reason)).is_some() {
        reason
    } else {
        "unavailable"
    };
    let mut row = json!({"state": "unreadable", "reason": reason});
    if let Some(at) = at {
        row["at"] = at.clone();
    }
    row
}

/// `current(c, p)`: what still counts for each repository. Old or absent history is unreadable,
/// never fine.
pub fn current(c: &Store, p: &Value) -> Result<Vec<(String, Value)>, Error> {
    let record = c
        .get_value(KIND, py::at(p, "id")?)?
        .unwrap_or_else(|| json!({}));
    let empty = json!({});
    let known = py::get(&record, "repositories", &empty)?;
    let mut rows = Vec::new();
    for (name, source) in sources(p)? {
        let stored = py::get(known, &name, &Value::Null)?;
        let row = if py::truthy(stored) {
            stored.clone()
        } else {
            unreadable(
                if source.is_some() {
                    "never_read"
                } else {
                    "not_on_github"
                },
                None,
            )
        };
        let old = py::eq(py::at(&row, "state")?, &json!("read"))
            && !py::lt(&py::sub(&json!(now()), py::at(&row, "at")?)?, &json!(KEEP))?;
        let row = if old {
            unreadable("old", Some(py::at(&row, "at")?))
        } else {
            row
        };
        let row = match row.get("reason") {
            Some(reason) => {
                let text = why(reason).ok_or_else(|| Error::raised("KeyError"))?;
                py::merge(&row, json!({ "why": text }))
            }
            None => row,
        };
        rows.push((name, row));
    }
    Ok(rows)
}

/// `status(c, p)`: for the report: what was read, when, and what stood out.
pub fn status(c: &Store, p: &Value) -> Result<Value, Error> {
    const SHOWN: [&str; 9] = [
        "state",
        "at",
        "why",
        "enough",
        "wait_minutes",
        "machine_wait",
        "waiting_for",
        "noticed",
        "not_read",
    ];
    let mut out = Map::new();
    for (name, row) in current(c, p)? {
        let mut shown = Map::new();
        for k in SHOWN {
            if let Some(v) = row.get(k).filter(|v| !v.is_null()) {
                shown.insert(k.to_string(), v.clone());
            }
        }
        out.insert(name, Value::Object(shown));
    }
    Ok(Value::Object(out))
}
