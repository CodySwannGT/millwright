//! `engine/commission_history.py`: separate the age of a retired commissioning fixture from
//! operational cache health. Helper only.

use crate::py::value::{getitem, hashable, member};
use crate::py::{self, Dumps};
use mw_store::{Error, Store};
use serde_json::{Map, Value, json};

/// `len(a)` for an alert row: a list, a string or a dict.
fn length(a: &Value) -> Result<usize, Error> {
    match a {
        Value::Array(x) => Ok(x.len()),
        Value::String(s) => Ok(py::len(s)),
        Value::Object(m) => Ok(m.len()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `len(a) == 3 and a[0] == "stale_cache" and a[1] in ("index", "proof")`.
fn eligible(a: &Value) -> Result<bool, Error> {
    if length(a)? != 3 {
        return Ok(false);
    }
    let (first, second) = match a {
        Value::Array(x) => (x[0].clone(), x[1].clone()),
        Value::String(s) => {
            let c: Vec<char> = s.chars().collect();
            (json!(c[0].to_string()), json!(c[1].to_string()))
        }
        _ => return Err(Error::raised("KeyError")),
    };
    Ok(py::eq(&first, &json!("stale_cache"))
        && (py::eq(&second, &json!("index")) || py::eq(&second, &json!("proof"))))
}

/// The alerts `historical` considers: `[a for a in alerts if len(a) == 3 and a[0] == "stale_cache"
/// and a[1] in ("index", "proof")]`.
pub fn eligible_alerts(alerts: &Value) -> Result<Vec<Value>, Error> {
    // Python iterates whatever it is given: list items, string characters or dict keys.
    let rows: Vec<Value> = match alerts {
        Value::Array(a) => a.clone(),
        Value::String(s) => s.chars().map(|c| json!(c.to_string())).collect(),
        Value::Object(m) => m.keys().map(|k| json!(k)).collect(),
        _ => return Err(Error::raised("TypeError")),
    };
    let mut kept = Vec::new();
    for a in rows {
        if eligible(&a)? {
            kept.push(a);
        }
    }
    Ok(kept)
}

/// `historical(c, alerts)`: only stale-cache notices proven to belong to retired, settled work.
pub fn historical(c: &Store, alerts: &Value) -> Result<Value, Error> {
    let kept = eligible_alerts(alerts)?;
    if kept.is_empty() {
        return Ok(json!([]));
    }
    let workloads = super::readiness::workloads(c)?;
    historical_with(c, &kept, workloads)
}

/// The rest of `historical` once `readiness.workloads(c)` has returned `workloads`.
pub fn historical_with(
    c: &Store,
    eligible: &[Value],
    workloads: Vec<Value>,
) -> Result<Value, Error> {
    let mut projects: Vec<Value> = Vec::new();
    for p in c.all("project")? {
        let id = getitem(&p, "id")?.clone();
        if !member(&projects, &id)? {
            projects.push(id);
        }
    }
    let mut active = Vec::new();
    for p in &workloads {
        let id = getitem(p, "id")?;
        hashable(id)?;
        active.push(id.clone());
    }
    let mut retired: Vec<Value> = Vec::new();
    for id in projects {
        if !member(&active, &id)? {
            retired.push(id);
        }
    }
    if retired.is_empty() {
        return Ok(json!([]));
    }
    let mut used: Vec<Value> = Vec::new();
    let mut retained: Vec<Value> = Vec::new();
    let add = |set: &mut Vec<Value>, v: &Value| {
        if !set.iter().any(|x| py::eq(x, v)) {
            set.push(v.clone());
        }
    };
    for w in c.all("worker")? {
        if let Some(probe) = w.get("probe") {
            if !probe.is_string() {
                return Ok(json!([]));
            }
            add(&mut used, probe);
        }
        let proofs = w.get("proofs").cloned().unwrap_or(json!([]));
        let Value::Array(proofs) = proofs else {
            return Ok(json!([]));
        };
        if proofs
            .iter()
            .any(|x| !x.is_object() || !x.get("candidate").is_some_and(Value::is_string))
        {
            return Ok(json!([]));
        }
        for x in &proofs {
            add(&mut retained, &x["candidate"]);
        }
    }
    for cid in &retained {
        let candidate = c.get_value("candidate", cid)?.unwrap_or(json!({}));
        let reference = candidate.get("ticket").cloned().unwrap_or(Value::Null);
        if !reference.is_string()
            || !c
                .get_value("ticket", &reference)?
                .is_some_and(|t| py::truthy(&t))
        {
            return Ok(json!([]));
        }
        add(&mut used, &reference);
    }
    // workloads already verified single-ticket provenance and ruled out mixed use.
    let mut tickets: Vec<(Value, Value)> = Vec::new();
    for t in c.all("ticket")? {
        let project = getitem(&t, "project")?.clone();
        if !member(&retired, &project)? || member(&used, getitem(&t, "id")?)? {
            continue;
        }
        let d = c.get_value("decision", &project)?.unwrap_or(json!({}));
        let q = c
            .get_value("question", getitem(&d, "source")?)?
            .unwrap_or(json!({}));
        let g = |v: &Value, k: &str| v.get(k).cloned().unwrap_or(Value::Null);
        let settled = py::eq(&g(&q, "state"), &json!("answered"))
            && py::eq(&g(&q, "project"), &g(&q, "rule"))
            && py::eq(&g(&q, "rule"), &project)
            && py::eq(&g(&q, "scope"), &json!("disposable"))
            && g(&d, "withdrawn") == json!(false)
            && py::eq(&g(&d, "answer"), &json!({"isolated": true}))
            && getitem(getitem(&d, "answer")?, "isolated")? == &json!(true);
        if !settled {
            continue;
        }
        let account = c
            .get_value("reservation", getitem(&t, "last_attempt")?)?
            .unwrap_or(json!({}));
        if py::eq(&g(&account, "ticket"), getitem(&t, "id")?)
            && py::eq(&g(&account, "status"), &json!("settled"))
        {
            match tickets.iter_mut().find(|(k, _)| py::eq(k, &project)) {
                Some(entry) => entry.1 = t.clone(),
                None => tickets.push((project, t.clone())),
            }
        }
    }
    let lookup = |key: &Value| {
        tickets
            .iter()
            .find(|(k, _)| py::eq(k, key))
            .map(|(_, t)| t.clone())
    };
    let fields = |data: &Value| -> String {
        let mut m = Map::new();
        if let Value::Object(d) = data {
            for (k, v) in d {
                if !matches!(k.as_str(), "id" | "rev" | "updated") {
                    m.insert(k.clone(), v.clone());
                }
            }
        }
        py::dumps(
            &Value::Object(m),
            &Dumps {
                sort_keys: true,
                ..Dumps::default()
            },
        )
    };
    let matches = |row: &Value| -> Result<bool, Error> {
        let (kind, key) = (&row[1], &row[2]);
        if py::eq(kind, &json!("index")) {
            hashable(key)?;
            return Ok(lookup(key).is_some());
        }
        let proof = c.get_value("proof", key)?.unwrap_or(json!({}));
        match proof.get("evidence") {
            Some(Value::Array(e)) if !e.is_empty() => {}
            _ => return Ok(false),
        }
        let project = proof.get("project").cloned().unwrap_or(Value::Null);
        hashable(&project)?;
        let ticket = lookup(&project);
        let Some(ticket) = ticket.filter(py::truthy) else {
            return Ok(false);
        };
        if member(&retained, key)? {
            return Ok(false);
        }
        let state = proof.get("state").cloned().unwrap_or(Value::Null);
        if !["failed", "passed", "interrupted", "unavailable"]
            .iter()
            .any(|s| py::eq(&state, &json!(s)))
        {
            return Ok(false);
        }
        let passed = py::eq(getitem(&proof, "state")?, &json!("passed"));
        if proof.get("passed") != Some(&json!(passed))
            || !proof.get("run").is_some_and(Value::is_string)
        {
            return Ok(false);
        }
        let cand = c.get_value("candidate", key)?.unwrap_or(json!({}));
        let g = |v: &Value, k: &str| v.get(k).cloned().unwrap_or(Value::Null);
        if !(py::eq(&g(&proof, "candidate"), key)
            && py::eq(&g(&proof, "ticket"), &g(&cand, "ticket"))
            && py::eq(&g(&cand, "ticket"), getitem(&ticket, "id")?)
            && py::eq(&g(&cand, "project"), getitem(&ticket, "project")?)
            && py::eq(&g(&cand, "attempt"), getitem(&ticket, "last_attempt")?))
        {
            return Ok(false);
        }
        let verdict = c
            .get_value("verification", getitem(&proof, "run")?)?
            .unwrap_or(json!({}));
        Ok(fields(&verdict) == fields(&proof))
    };
    let mut out = Vec::new();
    for row in eligible {
        if matches(row)? {
            out.push(row.clone());
        }
    }
    Ok(Value::Array(out))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{case_store, check, vectors};

    /// Python's `historical` with `readiness.workloads` returning the case's `workloads`.
    #[test]
    fn matches_python_vectors() {
        for case in vectors("commission_history") {
            let (_home, store) = case_store(&case);
            let got = eligible_alerts(&case["args"][0]).and_then(|kept| {
                if kept.is_empty() {
                    Ok(json!([]))
                } else {
                    historical_with(&store, &kept, case["workloads"].as_array().unwrap().clone())
                }
            });
            check(&case, got);
        }
        // Eligible alerts read the workloads through `readiness.workloads`: none on an empty home.
        let (_home, store) = crate::ops::testkit::store(&json!([]), &json!([]), &json!([]), 4);
        let alerts = json!([["stale_cache", "index", "p"]]);
        let kept = eligible_alerts(&alerts).unwrap();
        assert_eq!(
            historical(&store, &alerts).unwrap(),
            historical_with(&store, &kept, Vec::new()).unwrap()
        );
        assert_eq!(
            historical(&store, &json!([["x", "index", "p"]])).unwrap(),
            json!([])
        );
    }
}
