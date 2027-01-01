//! Port of `engine/delivery_scope.py`: optional hermetic component checks. Only an exact protected
//! input can be reused. Helper only: `delivery` (not in Rust yet) and `delivery_baseline` call it.
//!
//! `retain` stamps cache pointers with `int(time.time())`, the wall clock Python reads directly
//! (not `core.now`), so comparisons with Python must not depend on that field.

use super::delivery_cases;
use super::delivery_checks::{self as checks, Artifact};
use super::execution;
use super::execution_firecracker::temporary_directory;
use super::intent;
use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Store, require};
use serde_json::{Map, Value, json};
use std::path::PathBuf;

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn text(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

/// One owned file of a source tree: `(name, mode, bytes)`.
pub type File = (String, i64, Vec<u8>);

/// `selected_files(check, plan, files)`: the files of the declared components, or every file.
pub fn selected_files(check: &Value, plan: &Value, files: &Artifact) -> Result<Vec<File>, Error> {
    let none = Value::Null;
    let components = py::get(check, "components", &none)?;
    if components.is_null() {
        return Ok(files.to_vec());
    }
    let ok = match components {
        Value::Array(names) if !names.is_empty() => {
            let mut ok = true;
            for name in names {
                if !(name.is_string() && py::within(py::item(plan, "pins")?, name)?) {
                    ok = false;
                    break;
                }
            }
            ok && {
                let dot = json!(".");
                let cwd = py::get(check, "cwd", &dot)?;
                py::eq(cwd, &dot) || names.iter().any(|n| py::eq(cwd, n))
            }
        }
        _ => false,
    };
    require(ok, "invalid_components", "")?;
    let names = components.as_array().cloned().unwrap_or_default();
    Ok(files
        .iter()
        .filter(|(k, _, _)| {
            let head = k.split_once('/').map_or(k.as_str(), |(h, _)| h);
            names.iter().any(|n| n.as_str() == Some(head))
        })
        .cloned()
        .collect())
}

/// One planned check: `(check, archive, signature, hit)`.
pub type Planned = (Value, Option<Value>, Option<String>, Option<Value>);

/// `list.append(x)` on `obj[key]`.
fn append(obj: &mut Value, key: &str, x: Value) -> Result<(), Error> {
    match py::item(obj, key)? {
        Value::Array(_) => {}
        _ => return Err(Error::raised("AttributeError")),
    }
    obj[key].as_array_mut().unwrap().push(x);
    Ok(())
}

/// `obj.setdefault(key, []).append(x)`.
fn setdefault_append(obj: &mut Value, key: &str, x: Value) -> Result<(), Error> {
    let Value::Object(m) = obj else {
        return Err(Error::raised("AttributeError"));
    };
    match m.entry(key.to_string()).or_insert_with(|| json!([])) {
        Value::Array(items) => {
            items.push(x);
            Ok(())
        }
        _ => Err(Error::raised("AttributeError")),
    }
}

/// `c.read(h)` for a stored value: TypeError unless it is a string.
fn read(c: &Store, h: &Value) -> Result<Vec<u8>, Error> {
    match h {
        Value::String(s) => c.read_artifact(s),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `json.loads(bytes)`.
fn loads(bytes: &[u8]) -> Result<Value, Error> {
    match crate::py::json::loads(bytes) {
        Ok(v) => Ok(v),
        Err(crate::py::json::Loads::Invalid(name)) => Err(Error::raised(name)),
        Err(crate::py::json::Loads::Unrepresentable) => {
            Err(Error::new(FALLBACK, "JSON outside Rust's range"))
        }
    }
}

/// `authorize(c, run, files, policy, fresh, sources)`: prepare a separate archive per explicit
/// input boundary. Everything else gets the full tree.
pub fn authorize(
    c: &Store,
    run: &mut Value,
    files: &Artifact,
    policy: &Value,
    fresh: bool,
    sources: &Artifact,
) -> Result<Vec<Planned>, Error> {
    let mut planned = Vec::new();
    let plan = py::item(run, "plan")?.clone();
    let none = Value::Null;
    // A cached success cannot show the transition requested by this criterion.
    let mut compare_now: Vec<Value> = Vec::new();
    for row in py::iterate(py::item(py::item(&plan, "acceptance")?, "criteria")?)? {
        if py::truthy(py::get(&row, "must_change", &none)?) && py::within(&row, &json!("link"))? {
            let check = py::item(py::item(&row, "link")?, "check")?.clone();
            py::hashable(&check)?;
            if !compare_now.iter().any(|x| py::eq(x, &check)) {
                compare_now.push(check);
            }
        }
    }
    for check in py::iterate(py::item(&plan, "commands")?)? {
        let components = py::get(&check, "components", &none)?;
        let compare = py::within(&check, &json!("compare_paths"))?;
        if components.is_null() {
            let archive = if compare {
                None
            } else {
                Some(py::item(py::item(run, "manifest")?, "artifact")?.clone())
            };
            planned.push((check, archive, None, None));
            continue;
        }
        let subset = selected_files(&check, &plan, if compare { sources } else { files })?;
        let artifact = c.blob(&checks::tar(&subset)?)?;
        append(run, "evidence", json!(artifact))?;
        setdefault_append(run, "private_evidence", json!(artifact))?;
        // No ambient workspace, controller credentials, outside dependencies or
        // network. A worker cannot submit its own cache record.
        let empty = json!({});
        let mut execution = Map::new();
        match py::get(&plan, "execution", &empty)? {
            Value::Object(m) => {
                for (k, v) in m {
                    if k != "ticket" && k != "ticket_version" {
                        execution.insert(k.clone(), v.clone());
                    }
                }
            }
            _ => return Err(Error::raised("AttributeError")),
        }
        let signature = hash(&json!([
            c.instance,
            py::item(run, "project")?,
            artifact,
            check,
            policy,
            py::item(&plan, "image")?,
            py::item(&plan, "inputs")?,
            py::item(&plan, "python")?,
            py::get(&plan, "runtime", &none)?,
            py::item(&plan, "controls")?,
            py::item(&plan, "drivers")?,
            execution,
        ]))?;
        let skip = fresh || {
            let id = py::item(&check, "id")?;
            py::hashable(id)?;
            compare_now.iter().any(|x| py::eq(x, id))
        };
        let mut hit = if skip {
            None
        } else {
            c.get("check_result", &signature)?
        };
        if let Some(found) = hit.take().filter(py::truthy) {
            let proof = c.need_value("verification", py::item(&found, "run")?)?;
            let evidence = py::item(&proof, "evidence")?;
            let ok = py::truthy(py::item(&proof, "passed")?)
                && py::eq(py::item(&proof, "verifier")?, &json!(c.instance))
                && py::within(evidence, &json!(artifact))?
                && py::within(evidence, py::item(&found, "proof")?)?;
            require(ok, "untrusted_cache", "")?;
            let result = loads(&read(c, py::item(&found, "proof")?)?)?;
            let ok = py::eq(py::item(&result, "input")?, &json!(signature))
                && py::eq(py::item(&result, "state")?, &json!("passed"))
                && py::eq(py::item(&result, "artifact")?, &json!(artifact))
                && py::eq(py::item(&result, "rule")?, py::item(&check, "id")?)
                && py::within(evidence, py::get(&result, "log_ref", &none)?)?;
            require(ok, "untrusted_cache", "")?;
            c.read_artifact(&artifact)?;
            match read(c, py::item(&result, "log_ref")?) {
                Err(e) if py::raised(&e, "OSError") => {
                    return Err(Error::new("evidence_unavailable", ""));
                }
                other => {
                    other?;
                }
            }
            hit = if super::reach::trusted(c, std::slice::from_ref(&result))? {
                Some(py::merge(
                    &result,
                    json!({"cached": true, "reused_from": py::item(&proof, "id")?, "elapsed": 0.0}),
                ))
            } else {
                None
            };
        }
        planned.push((check, Some(json!(artifact)), Some(signature), hit));
    }
    Ok(planned)
}

/// `execute(c, run, policy, planned, sources)`: share one disposable source-only input across
/// opt-in full-tree checks.
pub fn execute(
    c: &mut Store,
    run: &mut Value,
    policy: &Value,
    planned: &[Planned],
    sources: &Artifact,
) -> Result<(), Error> {
    let mut directory: Option<PathBuf> = None;
    let outcome = (|| -> Result<(), Error> {
        let mut raw: Option<PathBuf> = None;
        for (check, archive, signature, hit) in planned {
            if let Some(hit) = hit {
                append(run, "tests", hit.clone())?;
                continue;
            }
            if archive.is_none() && raw.is_none() {
                let dir = temporary_directory(".cases-")?;
                directory = Some(dir.clone());
                let path = dir.join("input.tar");
                std::fs::write(&path, checks::tar(sources)?).map_err(|e| py::os_error(&e))?;
                raw = Some(path);
            }
            let path = match archive {
                None => raw.clone().unwrap_or_default(),
                Some(Value::String(a)) => c.home.join("artifacts").join(a),
                Some(_) => return Err(Error::raised("TypeError")),
            };
            let plan = py::item(run, "plan")?.clone();
            if py::truthy(py::get(run, "place", &Value::Null)?) {
                // A check on another machine (reach.check). `run` routes those before any effect.
                return Err(crate::routed(super::reach::ROUTE));
            }
            let mut result = execution::run(c, &plan, &path, policy, check, None)?;
            if py::within(check, &json!("compare_paths"))? {
                let selected = selected_files(check, &plan, sources)?;
                delivery_cases::pin(&mut result, check, &plan, policy, &selected)?;
            }
            if let Some(signature) = signature.as_ref().filter(|s| !s.is_empty()) {
                let Value::Object(m) = &mut result else {
                    return Err(Error::raised("AttributeError"));
                };
                m.insert("input".into(), json!(signature));
                m.insert("cached".into(), json!(false));
                m.insert("artifact".into(), archive.clone().unwrap_or(Value::Null));
            }
            append(run, "tests", result)?;
        }
        Ok(())
    })();
    // TemporaryDirectory's cleanup runs last; its failure replaces any earlier outcome.
    if let Some(dir) = directory {
        std::fs::remove_dir_all(&dir).map_err(|e| py::os_error(&e))?;
    }
    outcome
}

/// `c.blob(data)`, where a failed write is Python's `OSError` from `ops_writer.write`.
fn blob(c: &Store, data: &[u8]) -> Result<String, Error> {
    c.blob(data).map_err(|e| {
        if e.code == "storage" && e.exception.is_none() {
            Error::raised("OSError")
        } else {
            e
        }
    })
}

/// `int(time.time())`: Python reads the wall clock directly here, not `core.now`.
fn wall_seconds() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

/// The number of tests in `run.get("tests", [])`, each of which Python reads as a dict.
fn tests_len(run: &Value) -> Result<usize, Error> {
    let empty = json!([]);
    match py::get(run, "tests", &empty)? {
        Value::Array(items) => Ok(items.len()),
        other if py::iterate(other)?.is_empty() => Ok(0),
        _ => Err(Error::raised("AttributeError")),
    }
}

/// The `try` block of `retain`: seal logs and proofs. `Ok(None)` when the run did not pass.
fn seal(c: &Store, run: &mut Value) -> Result<Option<Vec<(Value, String)>>, Error> {
    let none = Value::Null;
    let count = tests_len(run)?;
    for i in 0..count {
        let test = &mut run["tests"][i];
        if py::truthy(py::get(test, "cached", &none)?) {
            read(c, py::item(test, "log_ref")?)?;
        } else {
            let Value::Object(m) = &mut *test else {
                return Err(Error::raised("AttributeError"));
            };
            let log = m
                .shift_remove("log")
                .ok_or_else(|| Error::raised("KeyError"))?;
            let Value::String(log) = log else {
                return Err(Error::raised("AttributeError"));
            };
            let reference = blob(c, log.as_bytes())?;
            m.insert("log_ref".into(), json!(reference));
            if !py::eq(py::item(test, "state")?, &json!("passed")) {
                test["detail"] = json!(py::slice(&log, Some(-800), None));
            }
        }
        let reference = py::item(&run["tests"][i], "log_ref")?.clone();
        append(run, "evidence", reference)?;
    }
    if !py::truthy(py::item(run, "passed")?) {
        return Ok(None);
    }
    let mut pending = Vec::new();
    for i in 0..count {
        let record = run["tests"][i].clone();
        if py::truthy(py::get(&record, "input", &none)?)
            && !py::truthy(py::get(&record, "cached", &none)?)
        {
            let proof = blob(c, text(&record)?.as_bytes())?;
            append(run, "evidence", json!(proof))?;
            setdefault_append(run, "private_evidence", json!(proof))?;
            pending.push((py::item(&record, "input")?.clone(), proof));
        }
    }
    Ok(Some(pending))
}

/// `retain(c, run)`: recheck evidence under the writer lock before publishing any cache pointers.
pub fn retain(c: &Store, run: &mut Value) -> Result<(), Error> {
    let pending = match seal(c, run) {
        Ok(Some(pending)) => pending,
        Ok(None) => return Ok(()),
        Err(e) => {
            let engine = py::is_error(&e);
            if !(engine || py::raised(&e, "OSError"))
                || (engine && !matches!(e.code.as_str(), "artifact_corrupt" | "missing_artifact"))
            {
                return Err(e);
            }
            // The running proof was committed before execution. Leave an unusable
            // receipt, release the slot and keep unsealed output out of the journal.
            let count = tests_len(run)?;
            for i in 0..count {
                let evidence = py::item(run, "evidence")?.clone();
                let test = &mut run["tests"][i];
                let Value::Object(m) = test else {
                    return Err(Error::raised("AttributeError"));
                };
                m.shift_remove("log");
                let reference = m.get("log_ref").cloned().unwrap_or(Value::Null);
                if !py::within(&evidence, &reference)? {
                    m.shift_remove("log_ref");
                    m.insert("state".into(), json!("unavailable"));
                }
            }
            let reason = if engine {
                e.code.clone()
            } else {
                "evidence_unavailable".to_string()
            };
            let Value::Object(m) = run else {
                return Err(Error::raised("AttributeError"));
            };
            m.insert("state".into(), json!("unavailable"));
            m.insert("passed".into(), json!(false));
            m.insert("reason".into(), json!(reason));
            m.insert(
                "message".into(),
                json!("Verification evidence unavailable. Restore storage and run a fresh check."),
            );
            return Ok(());
        }
    };
    for (signature, proof) in pending {
        let Value::String(signature) = signature else {
            return Err(Error::new(FALLBACK, "non-text cache key"));
        };
        let data = json!({
            "run": py::item(run, "run")?, "project": py::item(run, "project")?, "proof": proof,
            "at": wall_seconds(),
        });
        c.put("check_result", &signature, data.as_object().unwrap(), None)?;
    }
    Ok(())
}

/// Run in the same networkless, read-only executor as other protected checks.
/// Verify actual packaged paths, not just the proposed task description.
pub const DOCUMENTS: &str = r#"
import json, pathlib, sys, xml.etree.ElementTree as ET
paths = json.loads(sys.argv[1])
assert paths
for name in paths:
    path = pathlib.Path(name)
    assert path.is_file() and not (path.stat().st_mode & 0o111)
    text = path.read_text(encoding="utf-8")
    assert text.strip() and "\0" not in text
    if path.suffix.lower() == ".svg":
        assert "<!DOCTYPE" not in text.upper()
        root = ET.fromstring(text)
        assert root.tag in ("svg", "{http://www.w3.org/2000/svg}svg")
        for node in root.iter():
            assert node.tag.split("}")[-1].lower() not in ("script", "foreignobject")
            assert all(not key.lower().startswith("on") for key in node.attrib)
    else:
        assert path.suffix.lower() in (".txt", ".md", ".rst")
print("packaged document integrity")
"#;

/// `check_documents(spec, ticket, candidate)`: add the packaged document check to a document-only
/// ticket's plan.
pub fn check_documents(spec: &mut Value, ticket: &Value, candidate: &Value) -> Result<(), Error> {
    if !intent::document_scope(py::item(ticket, "scope")?)? {
        return Ok(());
    }
    let empty = json!({});
    let mut changed: Vec<String> = Vec::new();
    let Value::Object(repos) = py::get(candidate, "changed", &empty)? else {
        return Err(Error::raised("AttributeError"));
    };
    for (repo, paths) in repos {
        for name in py::iterate(paths)? {
            let Value::String(name) = name else {
                return Err(Error::raised("TypeError"));
            };
            changed.push(format!("{repo}/{name}"));
        }
    }
    changed.sort();
    let (Value::Array(commands), Value::Array(remote)) =
        (py::item(spec, "commands")?, py::item(spec, "remote")?)
    else {
        return Err(Error::raised("TypeError"));
    };
    for item in commands.iter().chain(remote) {
        require(
            !py::eq(py::item(item, "id")?, &json!("millwright.document")),
            "control_conflict",
            "",
        )?;
    }
    let argv = json!(["python3", "-ISc", DOCUMENTS, text(&json!(changed))?]);
    append(
        spec,
        "commands",
        json!({
            "id": "millwright.document", "cases": ["packaged document integrity"],
            "compatibility": false, "argv": argv,
        }),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    /// `selected_files` against Python 3.14 (`tests/vectors/delivery_scope.py`).
    #[test]
    fn selected_files_match_python() {
        let vectors = include_str!("../../tests/vectors/delivery_scope.json");
        let cases: Vec<Value> = serde_json::from_str(vectors).unwrap();
        assert!(cases.len() >= 50);
        for case in cases {
            let files: Vec<File> = case["files"]
                .as_array()
                .unwrap()
                .iter()
                .map(|n| (n.as_str().unwrap().to_string(), 0o644, b"x".to_vec()))
                .collect();
            let shown = match selected_files(&case["check"], &case["plan"], &files) {
                Ok(v) => json!({"ok": v.iter().map(|f| f.0.clone()).collect::<Vec<_>>()}),
                Err(e) => match e.exception {
                    Some(name) => json!({"exception": name}),
                    None => json!({"error": e.code}),
                },
            };
            assert_eq!(shown, case["expect"], "{case}");
        }
    }
}
