//! `engine/guardrail_look.py`, in part: an agent examines a whole project and hands back one
//! report.
//!
//! Rust reports where looks stand (`status`, for `quality.guardrails`) and has the two helpers that
//! ticket_prepare shares (`attempt`, `export`). Everything else (`look`, `record`, `watch`,
//! `schedule` and the examination itself) runs in Python: a request that would reach it routes
//! there before any effect (`ROUTE`, engine-rs/routed.json), or has no Rust owner.

use crate::py;
use mw_store::{Error, Store, require};
use serde_json::{Map, Value, json};
use std::path::Path;

/// The name of this module's routed change.
pub const ROUTE: &str = "guardrail_look";
pub const KIND: &str = "guardrail_look";
const DUE: [&str; 2] = ["look", "recheck"];

fn at<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::at(v, key)
}

fn get(v: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get_default(v, key, &Value::Null)?.clone())
}

fn get_or(v: &Value, key: &str, default: Value) -> Result<Value, Error> {
    Ok(py::get_default(v, key, &default)?.clone())
}

/// `_held(c, project)`: the latest look. 1.40.49 kept no times, but it touched the record only to
/// begin a look or take a report.
fn held(c: &Store, project: &Value) -> Result<Value, Error> {
    let mut held = c.get_id(KIND, project)?.unwrap_or_else(py::dict);
    if py::truthy(&held) {
        let updated = at(&held, "updated")?.clone();
        if let Value::Object(m) = &mut held {
            m.entry("at").or_insert(updated);
        }
    }
    if py::truthy(&get(&held, "done")?) && !py::within(&held, &json!("recorded"))? {
        let updated = at(&held, "updated")?.clone();
        if let Value::Object(m) = &mut held {
            m.insert("recorded".into(), updated.clone());
            m.insert("last".into(), updated);
        }
    }
    Ok(held)
}

/// `_seen(held, pins)`: what agents have already had their say about on this same source.
fn seen(held: &Value, pins: &Map<String, Value>) -> Result<Value, Error> {
    Ok(
        if py::eq(&get(held, "pins")?, &Value::Object(pins.clone())) {
            get_or(held, "seen", json!({}))?
        } else {
            json!({})
        },
    )
}

/// `_mark(q)`: what would make another look at the same source worthwhile.
fn mark(q: &Value) -> Result<Value, Error> {
    let said = get_or(q, "said", json!({}))?;
    Ok(json!([
        at(q, "revision")?,
        at(q, "reason")?,
        get(&said, "standing")?
    ]))
}

/// `_questions(view)`.
fn questions(areas: &Value) -> Result<Map<String, Value>, Error> {
    let Value::Object(areas) = areas else {
        return Err(Error::raised("AttributeError"));
    };
    let mut rows = Map::new();
    for area in areas.values() {
        for q in py::iterate(at(area, "questions")?)? {
            let id = at(&q, "id")?;
            py::hashable(id)?;
            let key = id
                .as_str()
                .ok_or_else(|| Error::new(mw_store::FALLBACK, "a question ID that is not text"))?
                .to_string();
            rows.insert(key, q);
        }
    }
    Ok(rows)
}

/// `len(_due(c, p, view)[0])`: how many questions are worth an agent's time now. An agent will
/// not do better on the same source unless something else about the question changed.
fn due(c: &Store, p: &Value, areas: &Value, steps: &Value) -> Result<usize, Error> {
    let held = held(c, at(p, "id")?)?;
    let rows = questions(areas)?;
    let seen = seen(&held, &super::guardrail_answers::pins(p)?)?;
    let mut due: Vec<Value> = Vec::new();
    for row in py::iterate(steps)? {
        let step = at(&row, "do")?;
        py::hashable(step)?;
        if !DUE.iter().any(|d| py::eq(step, &json!(d))) {
            continue;
        }
        for q in py::iterate(at(&row, "questions")?)? {
            let key = q.as_str().ok_or_else(|| Error::raised("KeyError"))?;
            let question = rows.get(key).ok_or_else(|| Error::raised("KeyError"))?;
            let before = py::value::dict_get(&seen, &q)?
                .cloned()
                .unwrap_or(Value::Null);
            if !py::eq(&before, &mark(question)?) && !due.iter().any(|x| py::eq(x, &q)) {
                due.push(q);
            }
        }
    }
    Ok(due.len())
}

/// `status(c, p, view)`: when an agent last reported, what waits for a look, whether one may start
/// by itself and what went wrong.
pub fn status(c: &Store, p: &Value, areas: &Value, steps: &Value) -> Result<Value, Error> {
    let project = at(p, "id")?;
    let held = held(c, project)?;
    let w = c.get_id(super::standing::WATCH, project)?;
    let mut result = Map::new();
    result.insert("due".into(), json!(due(c, p, areas, steps)?));
    result.insert("last".into(), get(&held, "last")?);
    result.insert("starts_by_itself".into(), json!(false));
    let Some(w) = w.filter(py::truthy) else {
        return Ok(Value::Object(result));
    };
    if py::truthy(&get(&w, "stopped")?) {
        return Ok(Value::Object(result));
    }
    let rest = py::sub(at(&w, "limit")?, at(&w, "used")?)?;
    let left = if py::lt(&json!(0), &rest)? {
        rest
    } else {
        json!(0)
    };
    let system = c.need("system", "instance")?;
    let starts = py::truthy(&left)
        && py::truthy(at(&system, "autonomous")?)
        && !py::truthy(at(&system, "paused")?)
        && !py::truthy(&get(&w, "blocked")?)
        && super::standing::granted(c, project, &w)?;
    let blocked = get(&w, "blocked")?;
    let problem = if py::truthy(&blocked) {
        blocked
    } else {
        get(&w, "failed")?
    };
    let mut approved = Map::new();
    for k in ["profile", "until", "seconds"] {
        approved.insert(k.into(), at(&w, k)?.clone());
    }
    approved.insert("left".into(), left);
    approved.insert("revision".into(), at(&w, "rev")?.clone());
    result.insert("starts_by_itself".into(), json!(starts));
    result.insert("problem".into(), problem);
    result.insert("approved".into(), Value::Object(approved));
    if starts {
        // `_resting(c, w)`: when an agent at its limit may be tried again.
        let profile = c
            .get_id("profile", at(&w, "profile")?)?
            .unwrap_or_else(py::dict);
        let until = super::agent_limit::until(c, &profile, None)?;
        if py::truthy(&until) {
            result.insert("waits_until".into(), until);
        }
    }
    Ok(Value::Object(result))
}

/// Whether `schedule(c)` could do anything: an approved project is due for a check. When it
/// could, Python does it.
pub fn scheduled(c: &Store) -> Result<bool, Error> {
    let system = c.need("system", "instance")?;
    if !py::truthy(at(&system, "autonomous")?) || py::truthy(at(&system, "paused")?) {
        return Ok(false);
    }
    Ok(!c.all(super::standing::WATCH)?.is_empty())
}

/// `attempt(c, step, project)`: take one step. A failure undoes only that step and is returned as
/// the reason.
pub fn attempt(
    c: &mut Store,
    project: &Value,
    step: impl FnOnce(&mut Store, &Value) -> Result<(), Error>,
) -> Result<Option<String>, Error> {
    let sql = |c: &Store, q: &str| c.db().execute_batch(q).map_err(py::sql_error);
    sql(c, "SAVEPOINT guardrail_watch")?;
    let outcome = match step(c, project) {
        Ok(()) => Ok(None),
        Err(e)
            if py::is_error(&e)
                || [
                    "OSError",
                    "ValueError",
                    "TypeError",
                    "KeyError",
                    "TimeoutExpired",
                ]
                .iter()
                .any(|cls| py::raised(&e, cls)) =>
        {
            sql(c, "ROLLBACK TO guardrail_watch").map(|()| {
                Some(match &e.exception {
                    Some(name) => name.clone(),
                    None => e.text().to_string(),
                })
            })
        }
        Err(e) => Err(e),
    };
    let released = sql(c, "RELEASE guardrail_watch");
    let outcome = outcome?;
    released?;
    Ok(outcome)
}

/// `_withhold(folder, skipped)`: leave out what an agent's container would refuse. One such file
/// would stop every examination.
fn withhold(folder: &Path, mut skipped: Vec<String>) -> Result<Vec<String>, Error> {
    let mut files = Vec::new();
    let mut stack = vec![folder.to_path_buf()];
    while let Some(dir) = stack.pop() {
        for entry in std::fs::read_dir(&dir).map_err(|e| py::os_error(&e))? {
            let path = entry.map_err(|e| py::os_error(&e))?.path();
            let kind = std::fs::symlink_metadata(&path).map_err(|e| py::os_error(&e))?;
            if kind.is_dir() {
                stack.push(path);
            } else if std::fs::metadata(&path).is_ok_and(|m| m.is_file()) {
                files.push(path);
            }
        }
    }
    files.sort();
    for path in files {
        let name = path
            .strip_prefix(folder)
            .map_err(|_| Error::raised("ValueError"))?
            .to_string_lossy()
            .into_owned();
        let data = std::fs::read(&path).map_err(|e| py::os_error(&e))?;
        if super::delivery_checks::PRIVATE.is_match(&name)
            || super::delivery_checks::SECRET.is_match(&data)
        {
            std::fs::remove_file(&path).map_err(|e| py::os_error(&e))?;
            skipped.push(name);
        }
    }
    Ok(skipped)
}

/// What `export` says: which files were left out of each repository, and which repositories
/// cannot be read and why.
pub type Exported = (Map<String, Value>, Map<String, Value>);

/// `export(p, pins, root)`: write the source an agent may read. Say which files were left out and
/// which repositories cannot be read.
/// `most`: how many left-out files it names by repository; None names them all.
pub fn export(
    p: &Value,
    pins: &Map<String, Value>,
    root: &Path,
    most: Option<usize>,
) -> Result<Exported, Error> {
    let mut left_out = Map::new();
    let mut unread = Map::new();
    let Value::Object(mirrors) = at(p, "mirrors")? else {
        return Err(Error::raised("TypeError"));
    };
    let mut repos: Vec<&String> = mirrors.keys().collect();
    repos.sort();
    for repo in repos {
        let here = root.join("source").join(repo);
        let tried = (|| -> Result<Vec<String>, Error> {
            require(pins.contains_key(repo), "source_unavailable", "")?;
            std::fs::DirBuilder::new()
                .recursive(false)
                .create(root.join("source"))
                .or_else(|e| {
                    if e.kind() == std::io::ErrorKind::AlreadyExists {
                        Ok(())
                    } else {
                        Err(e)
                    }
                })
                .and_then(|()| std::fs::create_dir(&here))
                .map_err(|e| py::os_error(&e))?;
            let revision = match &pins[repo] {
                Value::String(s) => s.clone(),
                _ => return Err(Error::new(mw_store::FALLBACK, "a pin that is not text")),
            };
            let skipped = super::intake::export(p, repo, &revision, &here)?;
            withhold(&here, skipped)
        })();
        let skipped = match tried {
            Ok(s) => s,
            Err(e) if py::is_error(&e) || py::raised(&e, "TimeoutExpired") => {
                // Half a repository looks like a whole one with files missing.
                let _ = std::fs::remove_dir_all(&here);
                let code = if e.exception.is_none() {
                    e.code.clone()
                } else {
                    "source_unavailable".to_string()
                };
                unread.insert(repo.clone(), json!(code));
                continue;
            }
            Err(e) => return Err(e),
        };
        if !skipped.is_empty() {
            let mut names = skipped.clone();
            names.sort();
            if let Some(most) = most {
                names.truncate(most);
            }
            left_out.insert(
                repo.clone(),
                json!({"count": skipped.len(), "names": names}),
            );
        }
    }
    require(
        unread.len() < mirrors.len(),
        "source_unavailable",
        "None of this project's source can be read.",
    )?;
    Ok((left_out, unread))
}
