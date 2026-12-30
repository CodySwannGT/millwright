//! Port of `engine/access.py`: revocable inspection grants bound to an immutable attempt identity,
//! service and environment generation. Owns `access.grant` and `access.revoke`; `authorize` and
//! `filter_result` guard the controller's inspector path (`lib.rs`), as in `controller.py`.

use super::Owner;
use super::ops_writer::{pathlib_str, write};
use crate::py;
use mw_core::digest;
use mw_store::{Error, Store, now, require, safe, uid};
use serde_json::{Map, Value, json};
use std::path::Path;

pub const OWNER: Owner = Owner {
    module: "access",
    ops: &["access.grant", "access.revoke"],
    calls: &[],
    handle,
};

pub const SCOPES: &[&str] = &[
    "logs",
    "status",
    "workspace.list",
    "preview",
    "evidence",
    "context",
    "explain",
    "history",
];

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// `c.put(..., expected)` with a request value: `None` skips the check, anything that cannot equal
/// an integer revision is stale (Python compares `rev == expected`).
fn expected(v: &Value) -> Option<i64> {
    match v {
        Value::Null => None,
        Value::Bool(b) => Some(i64::from(*b)),
        Value::Number(n) => match n.as_i64() {
            Some(i) => Some(i),
            None => {
                let f = n.as_f64().unwrap_or(f64::NAN);
                if f.fract() == 0.0 && f.abs() < 9.0e18 {
                    Some(f as i64)
                } else {
                    Some(i64::MIN)
                }
            }
        },
        _ => Some(i64::MIN),
    }
}

fn object(v: &Value) -> Result<Map<String, Value>, Error> {
    v.as_object()
        .cloned()
        .ok_or_else(|| Error::raised("TypeError"))
}

fn text(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

/// `set(actions) <= SCOPES`: TypeError for values Python cannot iterate or hash.
fn within_scopes(actions: &Value) -> Result<bool, Error> {
    let items = match actions {
        Value::Array(_) | Value::Object(_) | Value::String(_) => py::iterate(actions)?,
        _ => return Err(Error::raised("TypeError")),
    };
    for x in &items {
        py::hashable(x)?;
    }
    Ok(items
        .iter()
        .all(|x| x.as_str().is_some_and(|s| SCOPES.contains(&s))))
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    if op == "access.revoke" {
        let g = c.need_value("access", py::item(a, "id")?)?;
        let id = text(py::item(&g, "id")?)?.to_string();
        let mut data = object(&g)?;
        data.insert("enabled".into(), json!(false));
        return c.put("access", &id, &data, expected(py::item(a, "expected")?));
    }
    let x = c.need_value("attempt", py::item(a, "attempt")?)?;
    let t = c.need_value("ticket", py::item(a, "ticket")?)?;
    let scoped = py::eq(py::item(&x, "ticket")?, py::item(&t, "id")?) && {
        let left = py::sub(py::item(a, "expires")?, &json!(now()))?;
        py::lt(&json!(0), &left)?
            && py::le(&left, &json!(86400))?
            && within_scopes(py::item(a, "actions")?)?
    };
    require(scoped, "invalid_scope", "")?;
    let service = py::get(a, "service", &json!("web"))?.clone();
    require(py::eq(&service, &json!("web")), "unsupported", "")?;
    let project = py::item(&t, "project")?.clone();
    let ticket = py::item(&t, "id")?.clone();
    let attempt = py::item(&x, "id")?.clone();
    let generation = py::item(&x, "generation")?.clone();
    let actor = py::item(a, "actor")?;
    match actor {
        Value::String(s) => safe(s)?,
        _ => return Err(Error::new("invalid_id", "")),
    }
    let actions = py::item(a, "actions")?;
    let mut meta = json!({
        "project": project, "ticket": ticket, "attempt": attempt, "generation": generation,
        "actor": actor, "actions": actions, "service": service, "expires": py::item(a, "expires")?,
        "enabled": true,
    });
    if py::within(actions, &json!("preview"))? {
        let e = c.need_value("environment", py::item(a, "environment")?)?;
        let ready = py::eq(py::item(&e, "state")?, &json!("ready")) && {
            let candidate = c.need_value("candidate", py::item(&e, "candidate")?)?;
            py::eq(py::item(&candidate, "attempt")?, py::item(&x, "id")?)
        };
        require(ready, "wrong_attempt", "")?;
        meta["environment"] = py::item(&e, "id")?.clone();
        meta["env_generation"] = py::item(&e, "generation")?.clone();
    }
    let secret = format!("inspect:{}{}", uid(), uid());
    let output = text(py::item(a, "output")?)?;
    py::path_arg(output)?;
    let output = pathlib_str(output);
    write(Path::new(&output), format!("{secret}\n").as_bytes(), true)?;
    c.put("access", &hash(&json!(secret))?, &object(&meta)?, Some(0))
}

/// Inspection excludes source archives and cached command records.
pub fn evidence(proof: &Value) -> Result<Vec<Value>, Error> {
    let empty = json!({});
    let none = json!([]);
    // Python builds a set: each member must be hashable as it is added.
    let mut private: Vec<Value> = Vec::new();
    let mut add = |v: Value| -> Result<(), Error> {
        py::hashable(&v)?;
        private.push(v);
        Ok(())
    };
    let manifest = py::get(proof, "manifest", &empty)?;
    add(py::get(manifest, "artifact", &Value::Null)?.clone())?;
    for v in py::iterate(py::get(proof, "private_evidence", &none)?)? {
        add(v)?;
    }
    let mut sections = vec![proof.clone()];
    sections.extend(py::iterate(py::get(proof, "intermediate", &none)?)?);
    for section in &sections {
        let fallback = py::get(section, "checks", &none)?.clone();
        for test in py::iterate(py::get(section, "tests", &fallback)?)? {
            add(py::get(&test, "artifact", &Value::Null)?.clone())?;
        }
    }
    let mut out = Vec::new();
    for r in py::iterate(py::get(proof, "evidence", &none)?)? {
        py::hashable(&r)?;
        if !private.iter().any(|p| py::eq(p, &r)) {
            out.push(r);
        }
    }
    Ok(out)
}

/// `access.authorize(c, token, op, a)`: check an inspection token, switch the request to the
/// inspector's identity and adjust `a` as Python does. Returns the grant (Python's `c.grant`).
pub fn authorize(c: &mut Store, token: &str, op: &str, a: &mut Value) -> Result<Value, Error> {
    let grant = c.need("access", &hash(&json!(token))?)?;
    let open = py::truthy(py::item(&grant, "enabled")?)
        && py::lt(&json!(now()), py::item(&grant, "expires")?)?
        && py::within(py::item(&grant, "actions")?, &json!(op))?;
    require(open, "denied", "")?;
    let matches = py::eq(
        py::get(a, "ticket", &Value::Null)?,
        py::item(&grant, "ticket")?,
    ) && py::eq(
        py::get(a, "attempt", &Value::Null)?,
        py::item(&grant, "attempt")?,
    ) && py::eq(
        py::get(a, "service", &json!("web"))?,
        py::item(&grant, "service")?,
    );
    require(matches, "denied", "")?;
    let slot = c.need_value("attempt", py::item(&grant, "attempt")?)?;
    let w = c.need_value("worker", py::item(&slot, "worker")?)?;
    require(
        py::eq(py::item(&w, "generation")?, py::item(&grant, "generation")?)
            && py::truthy(py::item(&w, "enabled")?),
        "revoked",
        "",
    )?;
    let actor = py::item(&grant, "actor")?;
    c.actor = format!("inspector.{}", text(actor)?);
    c.role = "inspector".into();
    if op == "preview" {
        let current = py::eq(
            py::get(a, "environment", &Value::Null)?,
            py::item(&grant, "environment")?,
        ) && py::eq(
            py::get(a, "generation", &Value::Null)?,
            py::item(&grant, "env_generation")?,
        );
        require(current, "wrong_generation", "")?;
        let left = py::sub(py::item(&grant, "expires")?, &json!(now()))?;
        let asked = py::get(a, "ttl", &json!(120))?.clone();
        let ttl = py::extreme([&left, &asked], false)?.clone();
        a["ttl"] = ttl;
    }
    if op == "evidence" {
        let workspace = c.need_value("workspace", py::item(&grant, "attempt")?)?;
        let candidate = py::get(&workspace, "candidate", &Value::Null)?;
        let proof = py::context_get(c, "proof", candidate)?.unwrap_or_else(|| json!({}));
        let h = py::item(a, "hash")?.clone();
        let listed = evidence(&proof)?;
        require(listed.iter().any(|r| py::eq(r, &h)), "denied", "")?;
    }
    if op == "context" {
        a["role"] = json!("diagnostic");
    }
    let id = text(py::item(&grant, "id")?)?.to_string();
    let body =
        json!({"op": op, "ticket": py::item(&grant, "ticket")?, "attempt": py::item(&slot, "id")?});
    c.event("inspection", &id, &body)?;
    Ok(grant)
}

fn pick(d: &Value, keys: &[&str]) -> Result<Value, Error> {
    let mut out = Map::new();
    for k in keys {
        out.insert((*k).into(), py::item(d, k)?.clone());
    }
    Ok(Value::Object(out))
}

/// `access.filter_result(c, op, r)` with `c.grant` given as `grant`.
pub fn filter_result(grant: &Value, op: &str, r: Value) -> Result<Value, Error> {
    match op {
        "status" => pick(&r, &["id", "title", "state", "updated", "rev", "project"]),
        "workspace.list" => {
            let mut out = Vec::new();
            for w in py::iterate(&r)? {
                if py::eq(py::item(&w, "id")?, py::item(grant, "attempt")?) {
                    out.push(pick(&w, &["id", "ticket", "project", "bases", "created"])?);
                }
            }
            Ok(Value::Array(out))
        }
        "history" => {
            let mut out = Vec::new();
            for e in py::iterate(&r)? {
                let wanted = py::eq(py::item(&e, "kind")?, &json!("ticket")) && {
                    let body = py::item(py::item(&e, "data")?, "body")?;
                    py::eq(
                        py::get(body, "attempt", &Value::Null)?,
                        py::item(grant, "attempt")?,
                    )
                };
                if wanted {
                    let body = py::item(py::item(&e, "data")?, "body")?;
                    out.push(json!({
                        "seq": py::item(&e, "seq")?, "at": py::item(&e, "at")?,
                        "kind": py::item(&e, "kind")?,
                        "state": py::get(body, "state", &Value::Null)?,
                    }));
                }
            }
            Ok(Value::Array(out))
        }
        "logs" => {
            let x = py::item(&r, "attempt")?;
            let proof = py::item(&r, "proof")?;
            let p = if py::truthy(proof) {
                proof.clone()
            } else {
                json!({})
            };
            let mut tests = Vec::new();
            for test in py::iterate(py::get(&p, "tests", &json!([]))?)? {
                let Value::Object(m) = &test else {
                    return Err(Error::raised("AttributeError"));
                };
                let kept: Map<String, Value> = m
                    .iter()
                    .filter(|(k, _)| !matches!(k.as_str(), "argv" | "artifact" | "comparison"))
                    .map(|(k, v)| (k.clone(), v.clone()))
                    .collect();
                tests.push(Value::Object(kept));
            }
            let attempt = pick(x, &["id", "state", "worker", "started", "generation"])?;
            let mut verification = Map::new();
            for k in ["state", "reason", "message"] {
                verification.insert(k.into(), py::get(&p, k, &Value::Null)?.clone());
            }
            verification.insert("tests".into(), Value::Array(tests));
            verification.insert("evidence".into(), Value::Array(evidence(&p)?));
            Ok(json!({"attempt": attempt, "verification": verification}))
        }
        _ => Ok(r),
    }
}
