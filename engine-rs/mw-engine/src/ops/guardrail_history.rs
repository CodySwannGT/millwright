//! `engine/guardrail_history.py`: read existing project incidents and compare the two releases
//! behind an attributed escape. Helper-only: `guardrails.report` calls `breakages`.

use crate::py;
use mw_core::digest;
use mw_store::{Error, Store};
use serde_json::{Value, json};

pub const LIMIT: usize = 24;

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// `except (Error, KeyError, TypeError, ValueError, OSError)`, never a fallback to Python.
fn caught(e: &Error) -> bool {
    py::is_error(e)
        || ["KeyError", "TypeError", "ValueError", "OSError"]
            .iter()
            .any(|cls| py::raised(e, cls))
}

/// `c.read(h)`: TypeError for a reference that is not text, as `re.fullmatch` raises.
fn read(c: &Store, h: &Value) -> Result<Vec<u8>, Error> {
    match h {
        Value::String(s) => c.read_artifact(s),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `_recent(c, project, kind, field, value)`: the newest rows first, and whether more exist.
fn recent(
    c: &Store,
    project: &str,
    kind: &str,
    filter: Option<(&str, &str)>,
) -> Result<(Vec<Value>, bool), Error> {
    let mut query =
        String::from("SELECT data FROM records WHERE kind=? AND json_extract(data,'$.project')=?");
    let mut args: Vec<rusqlite::types::Value> =
        vec![kind.to_string().into(), project.to_string().into()];
    if let Some((field, value)) = filter {
        query.push_str(" AND json_extract(data, ?)=?");
        args.push(format!("$.{field}").into());
        args.push(value.to_string().into());
    }
    query.push_str(" ORDER BY rowid DESC LIMIT ?");
    args.push((LIMIT as i64 + 1).into());
    let mut stmt = c.db().prepare(&query).map_err(py::sql_error)?;
    let rows = stmt
        .query_map(rusqlite::params_from_iter(args), |r| r.get::<_, String>(0))
        .map_err(py::sql_error)?;
    let mut out = Vec::new();
    for row in rows {
        out.push(mw_store::stored(&row.map_err(py::sql_error)?)?);
    }
    let more = out.len() > LIMIT;
    out.truncate(LIMIT);
    Ok((out, more))
}

/// `_manifest(c, project, key)`.
fn manifest(c: &Store, project: &Value, key: &Value) -> Result<Option<Value>, Error> {
    let r = c.need_value("release", key)?;
    let m = py::at(&r, "manifest")?;
    let same = py::eq(py::at(&r, "project")?, py::at(m, "project")?)
        && py::eq(py::at(m, "project")?, project);
    if same {
        let d = json!(hash(m)?);
        let id = py::at(&r, "id")?;
        if py::eq(&d, id) && py::eq(id, key) {
            return Ok(Some(m.clone()));
        }
    }
    Ok(None)
}

/// `_witness(c, item, snapshot)`: read the original observation via the event timeline index.
fn witness(c: &Store, item: &Value, snapshot: &Value) -> Result<bool, Error> {
    let id = py::sql_param(py::at(item, "id")?)?;
    let row: Option<String> = match c.db().query_row(
        "SELECT data FROM events WHERE kind='escape' AND id=? ORDER BY seq LIMIT 1",
        rusqlite::params![id],
        |r| r.get(0),
    ) {
        Ok(s) => Some(s),
        Err(rusqlite::Error::QueryReturnedNoRows) => None,
        Err(e) => return Err(py::sql_error(e)),
    };
    let Some(row) = row else {
        return Ok(false);
    };
    let state = py::at(item, "state")?;
    if !(py::eq(state, &json!("open")) || py::eq(state, &json!("cleared"))) {
        return Ok(false);
    }
    let event = mw_store::stored(&row)?;
    let original = py::at(&event, "body")?;
    if !py::eq(py::at(original, "state")?, &json!("open")) || hash(original)? != hash(snapshot)? {
        return Ok(false);
    }
    // Clearing a finding acknowledges that event. It does not replace the observation.
    let fields = [
        "id", "project", "check", "release", "pins", "incident", "trace", "recorded", "runs",
    ];
    let expected = hash(&json!([
        py::at(item, "project")?,
        py::at(item, "check")?,
        py::at(item, "release")?
    ]))?;
    if !py::eq(py::at(item, "id")?, &json!(expected)) {
        return Ok(false);
    }
    let mine: Vec<Value> = fields
        .iter()
        .map(|k| py::at(item, k).cloned())
        .collect::<Result<_, _>>()?;
    let theirs: Vec<Value> = fields
        .iter()
        .map(|k| py::at(original, k).cloned())
        .collect::<Result<_, _>>()?;
    Ok(hash(&Value::Array(mine))? == hash(&Value::Array(theirs))?)
}

/// `_pair(c, item)`: a release boundary can contain many edits. Do not attribute it to a commit or
/// a tool.
fn pair(c: &Store, item: &Value) -> Result<Option<Value>, Error> {
    match pair_inner(c, item) {
        Err(e) if caught(&e) => Ok(None),
        other => other,
    }
}

fn pair_inner(c: &Store, item: &Value) -> Result<Option<Value>, Error> {
    let project = py::at(item, "project")?;
    let trace = c.need_value("assurance_trace", py::at(item, "trace")?)?;
    let incident = c.need_value("ticket", py::at(item, "incident")?)?;
    let ne = |a: &Value, b: &Value| !py::eq(a, b);
    let none = Value::Null;
    if ne(py::at(&trace, "id")?, py::at(item, "trace")?)
        || ne(py::at(&trace, "project")?, project)
        || ne(py::at(&trace, "check")?, py::at(item, "check")?)
        || ne(py::at(&trace, "state")?, &json!("finished"))
        || ne(py::at(&trace, "outcome")?, &json!("escape"))
        || ne(py::at(&trace, "responsible")?, py::at(item, "release")?)
        || ne(py::at(&trace, "runs")?, py::at(item, "runs")?)
        || !witness(c, item, py::at(&trace, "escape")?)?
        || ne(py::at(&incident, "project")?, project)
        || ne(py::at(&incident, "id")?, py::at(item, "incident")?)
        || ne(py::get(&incident, "source", &none)?, &json!("assurance"))
        || ne(py::get(&incident, "kind", &none)?, &json!("incident"))
        || ne(py::get(&incident, "episode", &none)?, py::at(item, "id")?)
    {
        return Ok(None);
    }
    let Some(bad) = manifest(c, project, py::at(item, "release")?)? else {
        return Ok(None);
    };
    if ne(py::at(&bad, "pins")?, py::at(item, "pins")?)
        || !py::truthy(py::get(&bad, "previous", &none)?)
    {
        return Ok(None);
    }
    let Some(prior) = manifest(c, project, py::at(&bad, "previous")?)? else {
        return Ok(None);
    };
    if py::eq(py::at(&prior, "pins")?, py::at(&bad, "pins")?) {
        return Ok(None);
    }
    let mut logs = Vec::new();
    let steps = [
        (py::at(&bad, "previous")?.clone(), &prior, "passed"),
        (py::at(item, "release")?.clone(), &bad, "failed"),
    ];
    for (release, manifest, state) in steps {
        let mut rows = Vec::new();
        for row in py::iterate(py::at(&trace, "runs")?)? {
            if py::eq(py::at(&row, "release")?, &release) {
                rows.push(row);
            }
        }
        if rows.len() != 1 {
            return Ok(None);
        }
        let row = &rows[0];
        let state = json!(state);
        if ne(py::at(row, "state")?, &state)
            || ne(py::at(row, "observed")?, &state)
            || ne(py::at(row, "pins")?, py::at(manifest, "pins")?)
            || (py::eq(&state, &json!("passed")) && ne(py::get(row, "rc", &none)?, &json!(0)))
        {
            return Ok(None);
        }
        let log = py::get(row, "log_ref", &none)?;
        if !py::truthy(log) || read(c, log)?.is_empty() {
            return Ok(None);
        }
        logs.push(log.clone());
    }
    Ok(Some(json!({
        "previous": py::at(&bad, "previous")?, "previous_pins": py::at(&prior, "pins")?,
        "pins": py::at(&bad, "pins")?, "passed_log": logs[0], "failed_log": logs[1],
    })))
}

/// `breakages(c, project)`.
pub fn breakages(c: &Store, project: &str) -> Result<Value, Error> {
    let (escapes, more_escapes) = recent(c, project, "escape", None)?;
    let (incidents, more_incidents) = recent(c, project, "ticket", Some(("kind", "incident")))?;
    let (withdrawn, more_withdrawn) = recent(c, project, "release", Some(("state", "withdrawn")))?;
    let none = Value::Null;
    let mut records = Vec::new();
    for item in &escapes {
        let boundary = pair(c, item)?;
        let check = py::get(item, "check", &none)?;
        let attribution = if boundary.as_ref().is_some_and(py::truthy) {
            "release_pair"
        } else {
            "unconfirmed"
        };
        records.push(json!({
            "id": py::get(item, "id", &none)?, "recorded": py::get(item, "recorded", &none)?,
            "state": py::get(item, "state", &none)?, "incident": py::get(item, "incident", &none)?,
            "release": py::get(item, "release", &none)?,
            "check": if py::truthy(check) { json!(hash(check)?) } else { Value::Null },
            "boundary": boundary, "attribution": attribution,
        }));
    }
    // A withdrawn release or an incident is a lead, never a finding by itself.
    let ids = |rows: &[Value]| -> Result<Vec<Value>, Error> {
        rows.iter().map(|r| py::at(r, "id").cloned()).collect()
    };
    Ok(json!({
        "limit": LIMIT, "order": "last_write_first", "escapes": records,
        "incidents": ids(&incidents)?, "withdrawn": ids(&withdrawn)?,
        "truncated": {"escapes": more_escapes, "incidents": more_incidents, "withdrawn": more_withdrawn},
    }))
}
