//! `engine/guardrail_outcome.py`: whether anyone would notice that a change made the product
//! better or worse for the people who use it.
//!
//! An agent looks for what is measured already and proposes. The owner only says what matters.
//! Their pick becomes an objective, and from then on that objective answers the question, here and
//! in mission.status. Nobody enters anything twice.

use super::readiness_outcomes::{self, Measurements};
use crate::py;
use mw_store::{Error, Store, require};
use serde_json::{Map, Value, json};
use std::collections::BTreeSet;

pub const QUESTION: &str = "running.outcome";
const NEEDS: [&str; 9] = [
    "cohort",
    "denominator",
    "guardrails",
    "metric",
    "min_sample",
    "privacy",
    "source",
    "stop",
    "window",
];
const MAY: [&str; 3] = ["baseline", "direction", "freshness"];
/// What an objective says once it is measured. Worse than wanted is an answer too.
const KNOWN: [&str; 4] = [
    "objective_measured",
    "objective_holding",
    "objective_drift",
    "guardrail_breach",
];

fn is(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

/// `core.safe(s)` for a value of any type.
fn safe(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => {
            mw_store::safe(s)?;
            Ok(s.clone())
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

/// `named(p, option)`.
pub fn named(p: &Value, option: &Value) -> Result<String, Error> {
    safe(&json!(format!(
        "{}-{}",
        py::str(py::at(p, "id")?),
        py::str(option)
    )))
}

/// `text(value, limit, code, name)`: `guardrail_answers._text`.
pub type Text = fn(&Value, usize, &str, &str) -> Result<(), Error>;

/// `check(p, option, text)`: refuse a measure that could not become an objective. Without today's
/// value it can still be proposed.
pub fn check(p: &Value, option: &Value, text: Text) -> Result<(), Error> {
    let measure = py::at(option, "measure")?;
    let fits = measure.as_object().is_some_and(|m| {
        NEEDS.iter().all(|k| m.contains_key(*k))
            && m.keys()
                .all(|k| NEEDS.contains(&k.as_str()) || MAY.contains(&k.as_str()))
    });
    require(
        fits,
        "invalid_measure",
        &format!(
            "measure takes {} and may have {}.",
            NEEDS.join(", "),
            MAY.join(", ")
        ),
    )?;
    for field in ["source", "privacy", "stop"] {
        text(py::at(measure, field)?, 300, "invalid_measure", field)?;
    }
    let guards = py::at(measure, "guardrails")?;
    require(
        guards
            .as_object()
            .is_some_and(|g| !g.is_empty() && g.len() <= 5),
        "counterweight_missing",
        "guardrails names what must not get worse meanwhile, with the most cases that are still fine.",
    )?;
    let guards = guards.as_object().cloned().unwrap_or_default();
    for key in ["metric", "denominator", "cohort"] {
        safe(py::at(measure, key)?)?;
    }
    for name in guards.keys() {
        safe(&json!(name))?;
    }
    let mut whole = json!({"baseline": 0});
    if let (Value::Object(w), Value::Object(m)) = (&mut whole, measure) {
        for (k, v) in m {
            w.insert(k.clone(), v.clone());
        }
    }
    let apart = [py::at(measure, "metric")?, py::at(measure, "denominator")?]
        .iter()
        .all(|v| v.as_str().is_none_or(|s| !guards.contains_key(s)));
    let ok = super::economy_learn::o_valid(&whole)?
        && py::lt(&json!(0), py::at(measure, "min_sample")?)?
        && apart;
    require(
        ok,
        "invalid_measure",
        "baseline, window and freshness are numbers from 0, min_sample counts people or cases, and \
         metric, denominator and guardrails are different events.",
    )?;
    named(p, py::at(option, "id")?)?;
    Ok(())
}

/// `listed(c, p, names)`: the objectives of this project that an answer says measure it.
pub fn listed(c: &Store, p: &Value, names: &Value) -> Result<Value, Error> {
    let ok = match names {
        Value::Array(items) => {
            let mut seen = BTreeSet::new();
            items.len() <= 20
                && items
                    .iter()
                    .all(|n| n.as_str().is_some_and(|s| seen.insert(s.to_string())))
        }
        _ => false,
    };
    require(ok, "invalid_objectives", "")?;
    for name in py::iterate(names)? {
        let o = c
            .get_value("objective", &name)?
            .unwrap_or_else(|| json!({}));
        require(
            py::eq(py::get(&o, "project", &Value::Null)?, py::at(p, "id")?),
            "unknown_objective",
            &py::str(&name),
        )?;
    }
    Ok(names.clone())
}

/// `accept(c, p, offer)`: the owner picked it. Now it is an objective like any other, and
/// mission.status says what it still needs.
pub fn accept(c: &mut Store, p: &Value, offer: &Value) -> Result<Value, Error> {
    let name = named(p, py::at(offer, "id")?)?;
    require(
        c.get("objective", &name)?.is_none_or(|o| !py::truthy(&o)),
        "objective_exists",
        &format!("Change {name} with objective.set."),
    )?;
    let args = py::merge(
        py::at(offer, "measure")?,
        json!({"id": name, "project": py::at(p, "id")?}),
    );
    let made = super::economy_learn::objective(c, "objective.set", &args)?;
    Ok(py::at(&made, "id")?.clone())
}

/// `rows(c, p, record)`: what the objectives behind this answer say now.
pub fn rows(c: &Store, p: &Value, record: &Value) -> Result<Vec<Value>, Error> {
    let mut names = BTreeSet::new();
    for key in ["objectives", "picked"] {
        for name in py::iterate(py::get(record, key, &json!([]))?)? {
            names.insert(
                name.as_str()
                    .ok_or_else(|| Error::raised("TypeError"))?
                    .to_string(),
            );
        }
    }
    let mut found = Vec::new();
    for name in names {
        if let Some(o) = c.get("objective", &name)?.filter(py::truthy)
            && py::eq(py::at(&o, "project")?, py::at(p, "id")?)
        {
            found.push(o);
        }
    }
    measured(c, p, &found)
}

fn measured(c: &Store, p: &Value, found: &[Value]) -> Result<Vec<Value>, Error> {
    let mut observe = Measurements::new(None);
    let mut result = Vec::new();
    for o in found {
        let need = json!({"kind": "objective", "id": py::at(o, "id")?});
        let rows = readiness_outcomes::objective_rows(c, p, &need, &mut observe)?;
        let row = rows.first().ok_or_else(|| Error::raised("IndexError"))?;
        let reason = py::at(row, "reason")?.clone();
        let grade = if KNOWN.iter().any(|k| is(&reason, k)) {
            "verified"
        } else {
            "declared"
        };
        result.push(json!({
            "kind": "factory", "id": py::at(o, "id")?, "status": "holds", "grade": grade,
            "scope": "An objective of this project. mission.status says what it needs",
            "reason": reason,
        }));
    }
    Ok(result)
}

/// `settle(state, measured)`: an objective with enough data answers the question. One without
/// says at least what is going to be measured.
pub fn settle(state: &Value, measured: &[Value]) -> Result<(Value, Value), Error> {
    if let Some(known) = measured
        .iter()
        .find(|row| KNOWN.iter().any(|k| is(&row["reason"], k)))
    {
        return Ok((json!("covered"), known["reason"].clone()));
    }
    if is(state, "covered") {
        return Ok((json!("covered"), json!("recorded")));
    }
    let first = measured
        .first()
        .ok_or_else(|| Error::raised("IndexError"))?;
    Ok((json!("partial"), py::at(first, "reason")?.clone()))
}

/// `shown(c, p)`: for the agent that examines the project. Where the numbers come from and whom
/// they are about is the owner's.
pub fn shown(c: &Store, p: &Value) -> Result<Vec<Value>, Error> {
    let mut found = Vec::new();
    for o in c.all("objective")? {
        if py::eq(py::at(&o, "project")?, py::at(p, "id")?) {
            found.push(o);
        }
    }
    let rows = measured(c, p, &found)?;
    let mut out = Vec::new();
    for (o, row) in found.iter().zip(rows) {
        let mut guards: Vec<String> = match py::at(o, "guardrails")? {
            Value::Object(m) => m.keys().cloned().collect(),
            _ => return Err(Error::raised("TypeError")),
        };
        guards.sort();
        out.push(json!({
            "id": py::at(o, "id")?, "metric": py::at(o, "metric")?,
            "out_of": py::at(o, "denominator")?, "must_not_get_worse": guards,
            "reason": row["reason"],
        }));
    }
    Ok(out)
}

/// `asked(c, p)`: whether anyone has answered it. Until then there is nothing to read the whole
/// report for.
pub fn asked(c: &Store, p: &Value) -> Result<bool, Error> {
    for r in c.all(super::guardrail_answers::KIND)? {
        if py::eq(py::at(&r, "project")?, py::at(p, "id")?)
            && (is(py::at(&r, "question")?, QUESTION)
                || is(py::get(&r, "replaces", &Value::Null)?, QUESTION))
        {
            return Ok(true);
        }
    }
    Ok(false)
}

/// `mission(view)`: what mission.status says while the project has no objective, so that both
/// reports say the same. `areas` is the first part of the view.
pub fn mission(areas: &Value) -> Result<Option<Value>, Error> {
    let mut found = None;
    for q in py::iterate(py::at(py::at(areas, "running")?, "questions")?)? {
        if is(py::at(&q, "id")?, QUESTION) || is(py::get(&q, "replaces", &Value::Null)?, QUESTION) {
            found = Some(q);
            break;
        }
    }
    let Some(found) = found else {
        return Ok(None);
    };
    let id = py::at(&found, "id")?.clone();
    let mut evidence = Map::new();
    evidence.insert("question".into(), id.clone());
    let state = py::at(&found, "state")?;
    if is(state, "covered") || is(state, "not_needed") {
        return Ok(Some(super::readiness::row(
            "ready",
            &format!("outcome_{}", py::str(state)),
            "none",
            "",
            evidence,
        )));
    }
    let next = py::at(&found, "next")?;
    if is(next, "choose") || is(next, "ask") {
        let choose = is(next, "choose");
        return Ok(Some(super::readiness::row(
            "unknown",
            if choose {
                "outcome_proposed"
            } else {
                "outcome_question"
            },
            "human",
            &format!(
                "Say what matters most. quality.guardrails shows the {} under {}.",
                if choose { "proposals" } else { "question" },
                py::str(&id)
            ),
            evidence,
        )));
    }
    Ok(None)
}
