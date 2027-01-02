//! `engine/blind_checks.py`: a check that can never pass, whatever a change does.
//!
//! A program that only ends without an error proves nothing: at least one case has to be seen.
//! Some checks never show one. An agent cannot repair the project's checks, so a ticket spends
//! one try on that at most. It goes on by itself once they are right.

use super::{delivery_checks, faults, knowledge, work};
use crate::py::{self, truthy};
use mw_store::{Error, Store};
use serde_json::{Value, json};

pub const CAUSE: &str = "check_never_passes";

/// `WHY[reason]`.
fn why(reason: &str) -> &'static str {
    match reason {
        "no_cases" => {
            "it does not say which cases it has to show. Name them in cases, or say in minimum \
             how many there have to be"
        }
        _ => {
            "its command shows no cases, whatever it says. python3 -m unittest does, and so does \
             a program given to python3 -c that calls report_case(name, result) with a result \
             from something it has read into a variable. Anything else can run elsewhere and \
             report through remote_checks"
        }
    }
}

fn get<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    Ok(py::get_opt(v, key)?.unwrap_or(&Value::Null))
}

/// `of(policy)`: these checks of a policy, each with the reason.
pub fn of(policy: &Value) -> Result<Vec<Value>, Error> {
    let mut found = Vec::new();
    let empty = json!([]);
    for check in py::iterate(py::get_opt(policy, "checks")?.unwrap_or(&empty))? {
        let Some(m) = check.as_object() else {
            continue;
        };
        if !m.contains_key("id") || !m.contains_key("argv") {
            continue;
        }
        let reason = if delivery_checks::adapter(&m["argv"])?.is_none() {
            Some("unreadable")
        } else if truthy(get(&check, "cases")?) || truthy(get(&check, "minimum")?) {
            None
        } else {
            Some("no_cases")
        };
        if let Some(reason) = reason {
            found.push(json!({"check": m["id"], "reason": reason, "next": why(reason)}));
        }
    }
    Ok(found)
}

/// `told(project)`: the answer to whoever sets a policy. What is stored stays as they wrote it.
pub fn told(project: Value) -> Result<Value, Error> {
    let found = of(py::item(&project, "policy")?)?;
    Ok(if found.is_empty() {
        project
    } else {
        py::merge(&project, json!({"never_pass": found}))
    })
}

/// `held(c, t)`: those that this ticket's change met and did not pass.
pub fn held(c: &Store, t: &Value) -> Result<Vec<Value>, Error> {
    let proof = c.need_value("proof", py::item(t, "candidate")?)?;
    let project = c.need_value("project", py::item(t, "project")?)?;
    met(&proof, py::item(&project, "policy")?)
}

fn met(proof: &Value, policy: &Value) -> Result<Vec<Value>, Error> {
    let left = left(proof)?;
    Ok(of(policy)?
        .into_iter()
        .filter(|row| left.iter().any(|(rule, _)| py::eq(rule, &row["check"])))
        .collect())
}

/// `{test["rule"]: test["state"] for test in proof.get("tests", []) if ...}`, in dict order.
fn left(proof: &Value) -> Result<Vec<(Value, Value)>, Error> {
    let mut out: Vec<(Value, Value)> = Vec::new();
    let empty = json!([]);
    for test in py::iterate(py::get_opt(proof, "tests")?.unwrap_or(&empty))? {
        let state = py::item(&test, "state")?;
        if py::eq(state, &json!("passed")) {
            continue;
        }
        let rule = py::item(&test, "rule")?.clone();
        py::hashable(&rule)?;
        match out.iter_mut().find(|(k, _)| py::eq(k, &rule)) {
            Some(slot) => slot.1 = state.clone(),
            None => out.push((rule, state.clone())),
        }
    }
    Ok(out)
}

/// `only(proof, policy)`: whether nothing but such checks kept this change from passing.
pub fn only(proof: &Value, policy: &Value) -> Result<bool, Error> {
    let left = left(proof)?;
    if left.is_empty() {
        return Ok(false);
    }
    let checks: Vec<Value> = met(proof, policy)?
        .into_iter()
        .map(|row| row["check"].clone())
        .collect();
    let same = left.len() == unique(&checks).len()
        && left
            .iter()
            .all(|(k, _)| checks.iter().any(|c| py::eq(c, k)));
    if !same {
        return Ok(false);
    }
    let states = unique(&left.iter().map(|(_, v)| v.clone()).collect::<Vec<_>>());
    if !(states.len() == 1 && py::eq(&states[0], &json!("inconclusive"))) {
        return Ok(false);
    }
    let reason = get(proof, "reason")?;
    Ok(reason.is_null() || py::eq(reason, &json!("incomplete_coverage")))
}

fn unique(values: &[Value]) -> Vec<Value> {
    let mut out: Vec<Value> = Vec::new();
    for v in values {
        if !out.iter().any(|o| py::eq(o, v)) {
            out.push(v.clone());
        }
    }
    out
}

/// `wake(c, t)`.
pub fn wake(c: &Store, t: &Value) -> Result<String, Error> {
    let rows = held(c, t)?;
    if rows.is_empty() {
        return Ok("the next pass".into());
    }
    let rows = held(c, t)?;
    let parts: Vec<String> = rows
        .iter()
        .map(|row| {
            format!(
                "{} can never pass, because {}",
                py::str(&row["check"]),
                py::str(&row["next"])
            )
        })
        .collect();
    Ok(format!(
        "correct this with project.policy: {}",
        parts.join("; ")
    ))
}

/// `resume(c)`.
pub fn resume(c: &mut Store) -> Result<(), Error> {
    for t in c.all("ticket")? {
        if py::item(&t, "state")? != "suspended" || py::item(&t, "cause")? != CAUSE {
            continue;
        }
        let id = py::str(py::item(&t, "id")?);
        faults::aside(c, "ticket", &id, |c| go_on(c, &t))?;
    }
    Ok(())
}

fn go_on(c: &mut Store, t: &Value) -> Result<(), Error> {
    if !held(c, t)?.is_empty() {
        return Ok(());
    }
    let last = c.need_value("attempt", py::item(t, "last_attempt")?)?;
    // The change is finished. It needs no agent again, unless what it had to keep to has changed
    // as well.
    let version = py::get_opt(t, "version")?.cloned().unwrap_or(json!(0));
    let finished = truthy(get(t, "checkpoint")?)
        && py::eq(py::item(&last, "version")?, &version)
        && py::eq(py::item(&last, "intent")?, &knowledge::pins(c, t, None)?);
    let spared = work::spare(c, t, py::item(&last, "id")?)?;
    let mut fields = json!({"spared": spared});
    if finished {
        fields["drafted"] = py::item(t, "checkpoint")?.clone();
    }
    work::transition(
        c,
        t,
        "ready",
        &json!("the project's checks can pass now"),
        fields,
    )?;
    Ok(())
}
