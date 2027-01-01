//! `engine/checkpoint_context.py`: give a replacement worker the history of its draft, without
//! transferring authority. Helper only.

use crate::py;
use crate::py::json::{Loads, loads};
use crate::py::value::{dict_get, getitem};
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store};
use serde_json::{Map, Value, json};

/// `x != y` in Python.
fn ne(x: &Value, y: &Value) -> bool {
    !py::eq(x, y)
}

fn get(v: &Value, key: &str) -> Value {
    v.get(key).cloned().unwrap_or(Value::Null)
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// `earlier_failure(c, ticket, attempt)`: recheck the old brief's references. Never send the old
/// brief or verifier output.
pub fn earlier_failure(c: &Store, ticket: &Value, attempt: &Value) -> Result<Value, Error> {
    let unavailable = || Ok(json!({"prior_context_unavailable": true}));
    let context = getitem(attempt, "context")?;
    let Value::String(h) = context else {
        // re.fullmatch on a non-string raises TypeError, which this handler does not catch.
        return Err(Error::raised("TypeError"));
    };
    let old = match c.read_artifact(h) {
        Err(e) if e.exception.is_none() && e.code != FALLBACK => return unavailable(),
        Err(e) => return Err(e),
        Ok(bytes) => match loads(&bytes) {
            Ok(v) => v,
            Err(Loads::Invalid(_)) => return unavailable(),
            Err(Loads::Unrepresentable) => {
                return Err(Error::new(FALLBACK, "brief outside Rust's exact range"));
            }
        },
    };
    let work = old.get("work");
    if !old.is_object()
        || !work.is_some_and(Value::is_object)
        || ne(&get(&old["work"], "id"), getitem(ticket, "id")?)
    {
        return unavailable();
    }
    let previous = get(&old, "prior_failure");
    if !previous.is_object()
        || !previous.get("candidate").is_some_and(Value::is_string)
        || !previous.get("run").is_some_and(Value::is_string)
    {
        return Ok(json!({}));
    }
    let proof = c.get_value("proof", &previous["candidate"])?;
    let Some(proof) = proof.filter(py::truthy) else {
        return Ok(json!({}));
    };
    if ne(getitem(&proof, "ticket")?, getitem(ticket, "id")?)
        || ne(getitem(&proof, "project")?, getitem(ticket, "project")?)
        || ne(getitem(&proof, "candidate")?, &previous["candidate"])
        || ne(getitem(&proof, "run")?, &previous["run"])
        || ne(getitem(&proof, "state")?, &json!("failed"))
        || py::truthy(getitem(&proof, "passed")?)
    {
        return Ok(json!({}));
    }
    Ok(json!({"earlier_failure": {"candidate": proof["candidate"], "run": proof["run"]}}))
}

/// `external_wait(c, ticket, pins)`: only describe the last assignment's saved work and the exact
/// check it awaited.
pub fn external_wait(c: &Store, ticket: &Value, pins: &Value) -> Result<Value, Error> {
    let t = |k: &str| ticket.get(k).cloned().unwrap_or(Value::Null);
    let (key, wait) = (t("checkpoint"), t("wait"));
    let Value::String(key) = key else {
        return Ok(json!({}));
    };
    if !(py::truthy(&wait) && py::truthy(&t("last_attempt"))) {
        return Ok(json!({}));
    }
    let saved = c.get("checkpoint", &key)?;
    let Some(saved) = saved.filter(py::truthy) else {
        return Ok(json!({}));
    };
    if ne(getitem(&saved, "ticket")?, getitem(ticket, "id")?)
        || ne(
            getitem(&saved, "attempt")?,
            getitem(ticket, "last_attempt")?,
        )
        || ne(getitem(&wait, "project")?, getitem(ticket, "project")?)
        || ne(
            getitem(&saved, "digest")?,
            &json!(hash(getitem(&saved, "files")?)?),
        )
    {
        return Ok(json!({}));
    }
    let attempt = c.get_value("attempt", getitem(&saved, "attempt")?)?;
    let Some(attempt) = attempt.filter(py::truthy) else {
        return Ok(json!({}));
    };
    if ne(getitem(&attempt, "ticket")?, getitem(ticket, "id")?)
        || ne(getitem(&attempt, "state")?, &json!("waiting"))
        || ne(getitem(&saved, "context")?, getitem(&attempt, "context")?)
    {
        return Ok(json!({}));
    }
    let mut source = getitem(&saved, "bases")?.clone();
    let cid = get(&saved, "candidate");
    if py::truthy(&cid) {
        let candidate = c.get_value("candidate", &cid)?;
        let Some(candidate) = candidate.filter(py::truthy) else {
            return Ok(json!({}));
        };
        if ne(getitem(&candidate, "ticket")?, getitem(ticket, "id")?)
            || ne(getitem(&candidate, "project")?, getitem(ticket, "project")?)
            || ne(getitem(&candidate, "attempt")?, getitem(&attempt, "id")?)
        {
            return Ok(json!({}));
        }
        source = getitem(&candidate, "pins")?.clone();
    }
    // `source.get` is looked up before its argument is evaluated.
    if !source.is_object() {
        return Err(Error::raised("AttributeError"));
    }
    let repo = getitem(&wait, "repo")?;
    let pinned = dict_get(&source, repo)?.cloned().unwrap_or(Value::Null);
    if ne(&pinned, getitem(&wait, "commit")?) {
        return Ok(json!({}));
    }
    let mut history = Map::new();
    history.insert("id".into(), json!(key));
    history.insert("digest".into(), getitem(&saved, "digest")?.clone());
    history.insert("candidate".into(), cid);
    history.insert("verification_required".into(), json!(true));
    let changed = ne(getitem(&attempt, "intent")?, pins)
        || ne(
            py::get_or(ticket, "version", &json!(0)),
            getitem(&attempt, "version")?,
        );
    history.insert("intent_changed".into(), json!(changed));
    if let Value::Object(more) = earlier_failure(c, ticket, &attempt)? {
        history.extend(more);
    }
    let receipt = hash(&wait)?;
    let callback = c.get("callback", &receipt)?;
    if let Some(callback) = callback.filter(py::truthy) {
        let mut all = true;
        for (k, v) in wait.as_object().into_iter().flatten() {
            if !py::eq(&get(&callback, k), v) {
                all = false;
                break;
            }
        }
        if all {
            history.insert(
                "prior_check".into(),
                json!({
                    "receipt": receipt,
                    "commit": getitem(&wait, "commit")?,
                    "number": getitem(&wait, "number")?,
                    "result": getitem(&callback, "result")?,
                }),
            );
        }
    }
    Ok(json!({"checkpoint": Value::Object(history)}))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{case_store, check, vectors};

    #[test]
    fn matches_python_vectors() {
        for case in vectors("checkpoint_context") {
            let (_home, store) = case_store(&case);
            let a = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "earlier_failure" => earlier_failure(&store, &a[0], &a[1]),
                _ => external_wait(&store, &a[0], &a[1]),
            };
            check(&case, got);
        }
    }
}
