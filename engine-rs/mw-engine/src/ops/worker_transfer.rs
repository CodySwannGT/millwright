//! Port of `engine/worker_transfer.py`: compose optional forecasts with the accepted worker
//! transfer in its transaction.
//!
//! `agents.handle` (`worker.pull`, `worker.return`, `worker.heartbeat`) is not in Rust yet and is
//! `pending`. Every operation here is a worker's, and `invoke` leaves restricted callers with Python
//! for now, so these run in Rust only once the worker protocol moves.

use super::Owner;
use super::{check_placement, worker_chunks};
use crate::py;
use mw_store::{Error, Store};
use serde_json::{Map, Value, json};

pub const OWNER: Owner = Owner {
    module: "worker_transfer",
    ops: &[
        "worker.pull",
        "worker.checkout",
        "worker.chunk",
        "worker.return",
        "worker.heartbeat",
    ],
    calls: &[],
    handle,
};

fn agents_handle(_c: &mut Store, _op: &str, _a: &Value) -> Result<Value, Error> {
    Err(crate::pending("agents.handle"))
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    // Claims, budgets, worker identity, the fence and returned tree belong to
    // the worker protocol. Only enrich the receipt once it accepts the request.
    let has_prediction = op == "worker.return" && py::within(a, &json!("prediction"))?;
    let request = if has_prediction {
        let Value::Object(m) = a else {
            return Err(Error::raised("AttributeError"));
        };
        let rest: Map<String, Value> = m
            .iter()
            .filter(|(k, _)| k.as_str() != "prediction")
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect();
        Value::Object(rest)
    } else {
        a.clone()
    };
    let result = if matches!(op, "worker.checkout" | "worker.chunk") {
        if op == "worker.chunk" {
            return worker_chunks::read(c, &request);
        }
        worker_chunks::checkout(c, &request)?
    } else {
        if op == "worker.return" && c.role == "worker" {
            let key = py::get_opt(a, "attempt")?.cloned().unwrap_or(Value::Null);
            let attempt = c.get_value("attempt", &key)?;
            if let Some(attempt) = attempt.filter(py::truthy)
                && py::truthy(py::get_opt(&attempt, "manifest")?.unwrap_or(&Value::Null))
            {
                let args = py::merge(a, json!({"manifest": attempt["manifest"]}));
                worker_chunks::current(c, &args)?;
            }
        }
        agents_handle(c, op, &request)?
    };
    if matches!(op, "worker.pull" | "worker.checkout") {
        let lease = c.need_value("attempt", py::at(&result, "attempt")?)?;
        let ticket = c.need_value("ticket", py::at(&lease, "ticket")?)?;
        let project = c.need_value("project", py::at(&ticket, "project")?)?;
        let checks = check_placement::advertised(c, &project, &ticket)?;
        let context = py::merge(
            py::at(&result, "context")?,
            json!({"predictable_checks": checks}),
        );
        return Ok(py::merge(&result, json!({"context": context})));
    }
    if has_prediction {
        let candidate = c.need_value("candidate", py::at(&result, "candidate")?)?;
        let prediction = check_placement::returned(c, &candidate, py::at(a, "prediction")?)?;
        return Ok(py::merge(&result, json!({"prediction": prediction})));
    }
    Ok(result)
}
