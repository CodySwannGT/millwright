//! `engine/ci_timing.py`: interpret provider job clocks without reading a name or step into a
//! report. Helper only.

use crate::py;
use mw_store::Error;
use serde_json::{Value, json};
use std::cmp::Ordering;

fn is_int(v: Option<&Value>) -> bool {
    v.is_some_and(|v| v.is_i64() || v.is_u64())
}

/// `unassigned(job)`: a cancelled job GitHub never gave a runner.
pub fn unassigned(job: &Value) -> Result<bool, Error> {
    let Value::Object(m) = job else {
        return Err(Error::raised("AttributeError"));
    };
    let get = |k: &str| m.get(k).cloned().unwrap_or(Value::Null);
    // GitHub can give a cancelled job a synthetic start at creation, even if
    // the queue never assigned it. Missing fields are not affirmative evidence.
    Ok(py::eq(&get("status"), &json!("completed"))
        && py::eq(&get("conclusion"), &json!("cancelled"))
        && ["runner_id", "runner_group_id"]
            .iter()
            .all(|k| is_int(m.get(*k)) && py::eq(&m[*k], &json!(0)))
        && py::eq(&get("runner_name"), &get("runner_group_name"))
        && py::eq(&get("runner_group_name"), &json!(""))
        && py::eq(&get("steps"), &json!([]))
        && get("created_at").is_string()
        && py::eq(&get("created_at"), &get("started_at")))
}

/// `a <= b` or `a < b` with Python's TypeError for values it cannot order.
fn order(a: &Value, b: &Value) -> Result<Ordering, Error> {
    py::cmp(a, b).ok_or_else(|| Error::raised("TypeError"))
}

/// `carried(attempt, created, start, end)`: a partial rerun copied a prior execution under a fresh
/// job ID.
pub fn carried(
    attempt: &Value,
    created: &Value,
    start: &Value,
    end: &Value,
) -> Result<bool, Error> {
    if !(is_int(Some(attempt)) && order(attempt, &json!(1))? == Ordering::Greater) {
        return Ok(false);
    }
    if [created, start, end].iter().any(|v| v.is_null()) {
        return Ok(false);
    }
    Ok(order(start, end)? != Ordering::Greater && order(end, created)? == Ordering::Less)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{check, vectors};

    #[test]
    fn matches_python_vectors() {
        for case in vectors("ci_timing") {
            let a = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "unassigned" => unassigned(&a[0]),
                _ => carried(&a[0], &a[1], &a[2], &a[3]),
            };
            check(&case, got.map(Value::from));
        }
    }
}
