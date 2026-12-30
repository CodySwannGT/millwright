//! Port of `engine/feedback.py`: ticket-linked external work, prospective predictions and
//! resumable evidence. Owns `feedback.usage`, `feedback.plan`, `feedback.report`, `handoff.note` and
//! `handoff.packet`; `prediction`, `external`, `coverage`, `shared`, `identity`, `counter`,
//! `native_streams` and `usage(metered=True)` are also called by economy, prospective, knowledge,
//! improvement and readiness.
//!
//! `handoff.packet` needs `knowledge.pins`, which is not in Rust yet (`pending`).

use super::Owner;
use super::{economy, economy_routes, outcome_evidence};
use crate::py;
use mw_core::{digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, require, safe};
use serde_json::{Map, Value, json};
use std::cmp::Ordering;

pub const OWNER: Owner = Owner {
    module: "feedback",
    ops: &[
        "feedback.usage",
        "feedback.plan",
        "feedback.report",
        "handoff.note",
        "handoff.packet",
    ],
    calls: &[],
    handle,
};

const STAGES: [&str; 4] = ["plan", "implement", "review", "repair"];
const NOTE_KINDS: [&str; 5] = ["decision", "failed", "observation", "next", "correction"];

// ---- Python value helpers.

fn item<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::value::getitem(d, key)
}

/// `d.get(key, default)`: AttributeError unless `d` is a dict.
fn get_or(d: &Value, key: &str, default: Value) -> Result<Value, Error> {
    match d {
        Value::Object(m) => Ok(m.get(key).cloned().unwrap_or(default)),
        _ => Err(Error::raised("AttributeError")),
    }
}

fn get(d: &Value, key: &str) -> Result<Value, Error> {
    get_or(d, key, Value::Null)
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// `core.safe(value)` for any JSON value: only strings can be IDs.
fn safe_value(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => {
            safe(s)?;
            Ok(s.clone())
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

/// `type(v) is int`: a JSON integer, never a bool or float. An integral float beyond 64 bits may
/// have been an integer literal Python kept exact; those go to Python.
fn is_int(v: &Value) -> Result<bool, Error> {
    match v {
        Value::Number(n) if n.is_i64() || n.is_u64() => Ok(true),
        Value::Number(n) => {
            let f = n.as_f64().unwrap_or(0.0);
            if f.fract() == 0.0
                && (f >= 18_446_744_073_709_551_616.0 || f < -9_223_372_036_854_775_808.0)
            {
                Err(Error::new(FALLBACK, "integer beyond 64 bits"))
            } else {
                Ok(false)
            }
        }
        _ => Ok(false),
    }
}

/// `set(a)` of a dict as sorted key names, for set equality.
fn keys(a: &Value) -> Vec<&str> {
    let mut k: Vec<&str> = a
        .as_object()
        .map(|m| m.keys().map(String::as_str).collect())
        .unwrap_or_default();
    k.sort_unstable();
    k
}

fn same_keys(a: &Value, want: &[&str]) -> bool {
    let mut w = want.to_vec();
    w.sort_unstable();
    keys(a) == w
}

/// `set(a) - drop == want`.
fn keys_except(a: &Value, drop: &[&str], want: &[&str]) -> bool {
    let mut w = want.to_vec();
    w.sort_unstable();
    let k: Vec<&str> = keys(a).into_iter().filter(|k| !drop.contains(k)).collect();
    k == w
}

/// `a.keys() == b.keys()` for two dicts.
fn dict_keys_eq(a: &Map<String, Value>, b: &Map<String, Value>) -> bool {
    a.len() == b.len() && a.keys().all(|k| b.contains_key(k))
}

/// `c.put(kind, id, data, expected)` where `expected` is a Python int of any size.
fn put_expected(
    c: &Store,
    kind: &str,
    id: &str,
    data: &Map<String, Value>,
    expected: &Value,
) -> Result<Value, Error> {
    match expected.as_i64() {
        Some(e) => c.put(kind, id, data, Some(e)),
        None => {
            let rev = c
                .get(kind, id)?
                .and_then(|v| v.get("rev").cloned())
                .unwrap_or(json!(0));
            Err(Error::new(
                "stale_revision",
                format!("{kind} {id} at {}", py::str(&rev)),
            ))
        }
    }
}

/// `min(items, key=lambda r: (r["ticket_revision"], r["at"]))`: the first smallest.
fn first_attempt(items: &[Value]) -> Result<&Value, Error> {
    let mut best: Option<(&Value, Value)> = None;
    for r in items {
        let key = json!([item(r, "ticket_revision")?, item(r, "at")?]);
        let better = match &best {
            None => true,
            Some((_, k)) => py::lt(&key, k)?,
        };
        if better {
            best = Some((r, key));
        }
    }
    best.map(|b| b.0).ok_or_else(|| Error::raised("ValueError"))
}

/// `int(x)` for the values `assess` can meet.
fn int(v: &Value) -> Result<Value, Error> {
    match v {
        Value::Bool(b) => Ok(json!(i64::from(*b))),
        Value::Number(n) if n.is_i64() || n.is_u64() => Ok(v.clone()),
        Value::Number(n) => {
            let f = n.as_f64().unwrap_or(f64::NAN);
            if !f.is_finite() {
                return Err(Error::raised(if f.is_nan() {
                    "ValueError"
                } else {
                    "OverflowError"
                }));
            }
            let t = f.trunc();
            if t.abs() < 9.2e18 {
                Ok(json!(t as i64))
            } else {
                Err(Error::new(FALLBACK, "integer beyond 64 bits"))
            }
        }
        Value::String(_) => Err(Error::new(FALLBACK, "int() of a string")),
        _ => Err(Error::raised("TypeError")),
    }
}

// ---- feedback.py.

/// `counter(row)`: a token counter with input and output, every count a 63-bit natural.
pub fn counter(row: &Value) -> Result<Value, Error> {
    let ok = match row {
        Value::Object(m) => {
            m.contains_key("input")
                && m.contains_key("output")
                && m.keys().all(|k| economy::KINDS.contains(&k.as_str()))
                && m.values().all(|v| v.as_i64().is_some_and(|i| i >= 0))
        }
        _ => false,
    };
    require(ok, "invalid_counter", "")?;
    py::sum(row.as_object().into_iter().flat_map(|m| m.values()))
}

/// `native_streams(c)`: the stream digests of worker sessions the factory metered itself.
pub fn native_streams(c: &Store) -> Result<Vec<String>, Error> {
    let mut stmt = c
        .db()
        .prepare(
            "SELECT json_extract(data,'$.session') FROM records
           WHERE kind='attempt' AND json_type(data,'$.session')='text'",
        )
        .map_err(py::sql_error)?;
    let rows = stmt
        .query_map([], |r| r.get::<_, String>(0))
        .map_err(py::sql_error)?;
    let mut out: Vec<String> = Vec::new();
    for row in rows {
        let session = row.map_err(py::sql_error)?;
        let h = sha256_hex(format!("codex/{session}").as_bytes());
        if !out.contains(&h) {
            out.push(h);
        }
    }
    Ok(out)
}

fn is_native(workers: &[String], stream: &Value) -> Result<bool, Error> {
    py::value::hashable(stream)?;
    Ok(stream
        .as_str()
        .is_some_and(|s| workers.iter().any(|w| w == s)))
}

fn model_name(m: &str) -> bool {
    let mut chars = m.chars();
    chars.next().is_some_and(|ch| ch.is_ascii_alphanumeric())
        && m.chars().count() <= 128
        && chars.all(|ch| ch.is_ascii_alphanumeric() || "._:/-".contains(ch))
}

/// `identity(a)`: a 64-hex stream digest and a plain model name.
pub fn identity(a: &Value) -> Result<(), Error> {
    let stream = safe_value(item(a, "stream")?)?;
    require(
        stream.len() == 64
            && stream
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)),
        "invalid_stream",
        "",
    )?;
    let model = item(a, "model")?;
    require(model.as_str().is_some_and(model_name), "invalid_model", "")
}

/// `usage(c, t, a, metered=False)`: append one disjoint external interval.
pub fn usage(c: &Store, t: &Value, a: &Value, metered: bool) -> Result<Value, Error> {
    require(
        same_keys(a, &["ticket", "stream", "stage", "model", "start", "end"])
            && STAGES.iter().any(|s| a["stage"] == json!(s)),
        "invalid_usage",
        "",
    )?;
    identity(a)?;
    let stream = a["stream"].as_str().unwrap_or_default().to_string();
    if !metered {
        let meter = c.get("active_meter", &stream)?;
        let managed = meter.as_ref().is_some_and(py::truthy)
            || py::context_get(c, "effort", item(t, "id")?)?
                .as_ref()
                .is_some_and(py::truthy);
        require(!managed, "meter_managed", "")?;
    }
    let (start, end) = (&a["start"], &a["end"]);
    let high = counter(end)?;
    let ok = py::lt(&counter(start)?, &high)? && {
        let (s, e) = (start.as_object(), end.as_object());
        match (s, e) {
            (Some(s), Some(e)) => {
                dict_keys_eq(s, e) && s.iter().all(|(k, v)| py::le(v, &e[k]).unwrap_or(false))
            }
            _ => false,
        }
    };
    require(ok, "invalid_interval", "")?;
    let (s, e) = (start.as_object().unwrap(), end.as_object().unwrap());
    let key = hash(&json!([stream, start, end]))?;
    if let Some(old) = c.get("external_usage", &key)? {
        for (k, v) in a.as_object().unwrap() {
            require(py::eq(item(&old, k)?, v), "interval_conflict", "")?;
        }
        return Ok(old);
    }
    require(!native_streams(c)?.contains(&stream), "worker_session", "")?;
    for prior in c.all("external_usage")? {
        if py::eq(item(&prior, "stream")?, &a["stream"]) {
            let prior_end = item(&prior, "end")?;
            let prior_start = item(&prior, "start")?;
            let ok = match prior_end {
                Value::Object(pe) if dict_keys_eq(pe, s) => {
                    let mut after = true;
                    for k in s.keys() {
                        if !py::le(py::value::getitem(prior_end, k)?, &s[k])? {
                            after = false;
                            break;
                        }
                    }
                    after || {
                        let mut before = true;
                        for k in s.keys() {
                            if !py::le(&e[k], py::value::getitem(prior_start, k)?)? {
                                before = false;
                                break;
                            }
                        }
                        before
                    }
                }
                Value::Object(_) => false,
                _ => return Err(Error::raised("AttributeError")),
            };
            require(ok, "interval_conflict", "")?;
        }
    }
    let mut tokens = Map::new();
    for (k, v) in s {
        tokens.insert(k.clone(), py::sub(&e[k], v)?);
    }
    let tokens = Value::Object(tokens);
    let frozen = get(t, "frozen")?;
    let source = if py::truthy(&frozen) {
        frozen
    } else {
        item(t, "forecast")?.clone()
    };
    let rates = item(&source, "pricing")?.clone();
    let mut row = a.as_object().unwrap().clone();
    row.insert("project".into(), item(t, "project")?.clone());
    row.insert("tokens".into(), tokens.clone());
    row.insert(
        "api_equivalent".into(),
        economy::equivalent(&tokens, &a["model"], &rates)?,
    );
    c.put("external_usage", &key, &row, Some(0))
}

/// `external(c, tickets)`: reported external intervals for these tickets, never worker sessions.
pub fn external(c: &Store, tickets: &[Value]) -> Result<Value, Error> {
    let mut rows = Vec::new();
    for r in c.all("external_usage")? {
        if py::value::member(tickets, item(&r, "ticket")?)? {
            rows.push(r);
        }
    }
    let workers = if rows.is_empty() {
        Vec::new()
    } else {
        native_streams(c)?
    };
    let mut valid = Vec::new();
    for r in &rows {
        if !is_native(&workers, item(r, "stream")?)? {
            valid.push(r);
        }
    }
    let mut counts = Map::new();
    for row in &valid {
        match item(row, "tokens")? {
            Value::Object(m) => {
                for (k, v) in m {
                    let old = counts.get(k).cloned().unwrap_or(json!(0));
                    counts.insert(k.clone(), py::add(&old, v)?);
                }
            }
            _ => return Err(Error::raised("AttributeError")),
        }
    }
    let values = valid
        .iter()
        .map(|r| item(r, "api_equivalent").cloned())
        .collect::<Result<Vec<_>, _>>()?;
    let api = if !values.is_empty() && !values.iter().any(Value::is_null) {
        py::sum(&values)?
    } else {
        Value::Null
    };
    let mut stages: Vec<Value> = Vec::new();
    for r in &valid {
        let s = item(r, "stage")?;
        py::value::hashable(s)?;
        if !stages.iter().any(|x| py::eq(x, s)) {
            stages.push(s.clone());
        }
    }
    let stages = sorted(stages)?;
    Ok(json!({
        "receipts": valid.len(),
        "excluded": rows.len() - valid.len(),
        "measured": if valid.is_empty() { Value::Null } else { Value::Object(counts) },
        "api_equivalent": api,
        "scope": "reported external intervals only",
        "stages": stages,
    }))
}

/// `sorted(items)`: TypeError when Python could not order two of them.
fn sorted(mut items: Vec<Value>) -> Result<Vec<Value>, Error> {
    let mut failed = false;
    items.sort_by(|a, b| {
        py::cmp(a, b).unwrap_or_else(|| {
            failed = true;
            Ordering::Equal
        })
    });
    if failed {
        return Err(Error::raised("TypeError"));
    }
    Ok(items)
}

/// `plan(c, t, a)`: a prediction recorded before the first claim.
pub fn plan(c: &Store, t: &Value, a: &Value) -> Result<Value, Error> {
    let endpoint = get_or(a, "endpoint", json!("completion"))?;
    let wanted = if py::truthy(&get(t, "review_target")?) {
        "review"
    } else {
        "completion"
    };
    require(py::eq(&endpoint, &json!(wanted)), "invalid_prediction", "")?;
    let expected = get_or(a, "expected", json!(0))?;
    let shape = keys_except(
        a,
        &["expected", "endpoint"],
        &["ticket", "revision", "profile", "probability", "tokens"],
    ) && is_int(&expected)?
        && !py::truthy(item(t, "tries")?);
    let state = if shape {
        item(t, "state")?
    } else {
        &Value::Null
    };
    let ok = shape
        && ["submitted", "refined"]
            .iter()
            .any(|s| py::eq(state, &json!(s)))
        && economy::numeric(&a["probability"])
        && py::le(&a["probability"], &json!(1))?
        && py::within(&economy::options(t)?, &json!(safe_value(&a["profile"])?))?;
    require(ok, "invalid_prediction", "")?;
    counter(&a["tokens"])?;
    let p = c.need("profile", a["profile"].as_str().unwrap_or_default())?;
    let mut row = Map::new();
    row.insert("project".into(), item(t, "project")?.clone());
    row.insert("ticket".into(), item(t, "id")?.clone());
    row.insert("version".into(), get_or(t, "version", json!(0))?);
    row.insert("profile".into(), item(&p, "id")?.clone());
    row.insert("profile_revision".into(), item(&p, "rev")?.clone());
    row.insert("model".into(), get(&p, "model")?);
    row.insert("effort".into(), get(&p, "effort")?);
    row.insert("probability".into(), a["probability"].clone());
    row.insert("tokens".into(), a["tokens"].clone());
    if endpoint == json!("review") {
        row.insert("endpoint".into(), endpoint.clone());
    }
    let id = item(t, "id")?.as_str().unwrap_or_default().to_string();
    put_expected(c, "prediction", &id, &row, &expected)
}

/// `prediction(c, t)`: the current prediction, or None when stale.
pub fn prediction(c: &Store, t: &Value) -> Result<Value, Error> {
    let Some(row) = py::context_get(c, "prediction", item(t, "id")?)? else {
        return Ok(Value::Null);
    };
    if py::truthy(&row)
        && py::eq(item(&row, "version")?, &get_or(t, "version", json!(0))?)
        && !py::truthy(item(t, "tries")?)
    {
        let profile = c
            .get_value("profile", item(&row, "profile")?)?
            .unwrap_or(json!({}));
        if py::eq(&get(&profile, "rev")?, item(&row, "profile_revision")?) {
            return Ok(row);
        }
    }
    Ok(Value::Null)
}

/// `coverage(c, project, sample)`: most recent finished implementation tickets, including
/// suspended and cancelled work.
pub fn coverage(c: &Store, project: &Value, sample: &Value) -> Result<Value, Error> {
    let selected: Vec<String> = {
        let mut stmt = c
            .db()
            .prepare(
                "
        SELECT t.id FROM records t WHERE t.kind='ticket'
        AND json_extract(t.data,'$.project')=? AND json_extract(t.data,'$.role')='implementation'
        AND (json_extract(t.data,'$.state') IN ('completed','suspended','cancelled','rejected')
             OR json_extract(t.data,'$.review_handoff') IS NOT NULL)
        AND json_extract(t.data,'$.tries')>0 ORDER BY t.rowid DESC LIMIT ?",
            )
            .map_err(py::sql_error)?;
        let rows = stmt
            .query_map(
                rusqlite::params![py::sql_param(project)?, py::sql_param(sample)?],
                |r| r.get::<_, String>(0),
            )
            .map_err(py::sql_error)?;
        let mut out: Vec<String> = Vec::new();
        for r in rows {
            let id = r.map_err(py::sql_error)?;
            if !out.contains(&id) {
                out.push(id);
            }
        }
        out
    };
    if selected.is_empty() {
        return Ok(json!({
            "sample": 0, "requested": sample, "predicted": 0, "measured": 0, "priced": 0,
            "handoff": 0, "external": 0, "confirmed": 0,
        }));
    }
    let chosen = |v: &Value| -> Result<bool, Error> {
        py::value::hashable(v)?;
        Ok(v.as_str().is_some_and(|s| selected.iter().any(|x| x == s)))
    };
    let mut attempts: Vec<(Value, Vec<Value>)> = Vec::new();
    for r in c.all("reservation")? {
        let ticket = item(&r, "ticket")?.clone();
        if chosen(&ticket)? {
            match attempts.iter_mut().find(|(k, _)| py::eq(k, &ticket)) {
                Some((_, items)) => items.push(r),
                None => attempts.push((ticket, vec![r])),
            }
        }
    }
    let mut notes: Vec<Value> = Vec::new();
    for n in c.all("handoff")? {
        let ticket = item(&n, "ticket")?;
        py::value::hashable(ticket)?;
        notes.push(ticket.clone());
    }
    let workers = native_streams(c)?;
    let mut outside: Vec<Value> = Vec::new();
    for r in c.all("external_usage")? {
        if !is_native(&workers, item(&r, "stream")?)? {
            let ticket = item(&r, "ticket")?;
            py::value::hashable(ticket)?;
            outside.push(ticket.clone());
        }
    }
    let overlap = |set: &[Value]| {
        selected
            .iter()
            .filter(|s| set.iter().any(|v| v.as_str() == Some(s.as_str())))
            .count()
    };
    let (mut predicted, mut measured, mut priced, mut confirmed) = (0, 0, 0, 0);
    let (handoff, external) = (overlap(&notes), overlap(&outside));
    for (_, items) in &attempts {
        let first = first_attempt(items)?;
        predicted += i64::from(py::truthy(&get(first, "prediction")?));
        let mut all = true;
        for r in items {
            let settings = get_or(r, "settings", json!({}))?;
            let model = get_or(&settings, "model", json!({}))?;
            if get(&model, "status")? != json!("confirmed") {
                all = false;
                break;
            }
        }
        confirmed += i64::from(all);
        let mut reported = true;
        for r in items {
            if !py::eq(&get(r, "coverage")?, &json!("reported")) {
                reported = false;
                break;
            }
        }
        if reported {
            measured += 1;
            let mut unpriced = false;
            for r in items {
                if py::truthy(&get(r, "unpriced")?) {
                    unpriced = true;
                    break;
                }
            }
            priced += i64::from(!unpriced);
        }
    }
    Ok(json!({
        "sample": selected.len(), "requested": sample, "predicted": predicted,
        "measured": measured, "priced": priced, "handoff": handoff, "external": external,
        "confirmed": confirmed,
    }))
}

/// `assess(row, items, ticket=None)`: one scored episode.
pub fn assess(row: &Value, items: &[Value], ticket: Option<&Value>) -> Result<Value, Error> {
    let first = first_attempt(items)?;
    let plan = get(first, "prediction")?;
    let mut excluded = Value::Null;
    let review = py::truthy(&plan) && py::eq(&get(&plan, "endpoint")?, &json!("review"));
    let none = Value::Null;
    let ticket = ticket.unwrap_or(&none);
    let handoff = if review {
        get(ticket, "review_handoff")?
    } else {
        Value::Null
    };
    let missed = if review {
        let state = item(ticket, "state")?;
        ["cancelled", "suspended", "rejected"]
            .iter()
            .any(|s| py::eq(state, &json!(s)))
    } else {
        false
    };
    if review && py::truthy(&get(ticket, "review_submission")?) && !py::truthy(&handoff) {
        excluded = json!("review_unobserved");
    } else if py::truthy(item(row, "unused")?)
        || (py::truthy(item(row, "pending")?) && !(py::truthy(&handoff) || missed))
    {
        excluded = json!("pending_or_unused");
    } else if !py::truthy(&plan) {
        excluded = json!("no_prediction");
    } else if !(py::eq(item(&plan, "profile")?, item(row, "profile")?)
        && py::eq(item(&plan, "profile_revision")?, item(row, "revision")?))
    {
        excluded = json!("different_route");
    } else {
        let mut unconfirmed = false;
        for k in ["model", "effort"] {
            if py::truthy(&get(&plan, k)?) {
                let settings = get_or(first, "settings", json!({}))?;
                let setting = get_or(&settings, k, json!({}))?;
                if get(&setting, "status")? != json!("confirmed") {
                    unconfirmed = true;
                    break;
                }
            }
        }
        if unconfirmed {
            excluded = json!("unconfirmed_settings");
        }
    }
    let accepted = item(row, "accepted")?;
    let mut success = if py::truthy(accepted) {
        json!(py::eq(item(row, "attempts")?, &json!(1)))
    } else {
        accepted.clone()
    };
    let mut measured = true;
    for r in items {
        if !py::eq(&get(r, "coverage")?, &json!("reported")) {
            measured = false;
            break;
        }
    }
    let pending = py::truthy(item(row, "pending")?);
    let unused = !pending && py::truthy(item(row, "unused")?);
    let first_pass = if !pending && !unused {
        success.clone()
    } else {
        Value::Null
    };
    let mut score = Map::new();
    score.insert("ticket".into(), item(row, "ticket")?.clone());
    score.insert("first_pass".into(), first_pass);
    score.insert(
        "repaired".into(),
        json!(py::lt(&json!(1), item(row, "attempts")?)?),
    );
    score.insert("corrected".into(), item(row, "corrected")?.clone());
    score.insert("excluded".into(), excluded.clone());
    score.insert("route".into(), item(row, "profile")?.clone());
    score.insert("revision".into(), item(row, "revision")?.clone());
    score.insert("settings".into(), get(first, "settings")?);
    score.insert("recommendation".into(), plan.clone());
    score.insert("attempts".into(), item(row, "sequence")?.clone());
    score.insert(
        "observed_tokens".into(),
        if measured {
            item(row, "tokens")?.clone()
        } else {
            Value::Null
        },
    );
    let factory_tokens = match item(item(first, "forecast")?, "tokens")? {
        Value::Object(m) => py::sum(m.values())?,
        _ => return Err(Error::raised("AttributeError")),
    };
    score.insert("factory_tokens".into(), factory_tokens.clone());
    score.insert(
        "equivalent_usd".into(),
        if py::truthy(item(row, "known")?) {
            item(row, "cost")?.clone()
        } else {
            Value::Null
        },
    );
    for k in ["probability", "squared_error", "error", "factory"] {
        score.insert(k.into(), Value::Null);
    }
    if review {
        let ok = py::truthy(&handoff)
            && py::eq(item(&handoff, "attempt")?, item(first, "id")?)
            && !py::truthy(item(row, "corrected")?);
        success = json!(ok);
        score.insert(
            "review_first_pass".into(),
            if py::truthy(&excluded) {
                Value::Null
            } else {
                success.clone()
            },
        );
    }
    if !py::truthy(&excluded) {
        let probability = item(&plan, "probability")?.clone();
        let diff = py::sub(&probability, &int(&success)?)?;
        let squared = py::mul(&diff, &diff)?;
        score.insert("probability".into(), probability);
        score.insert("squared_error".into(), squared);
        if measured {
            let planned = match item(&plan, "tokens")? {
                Value::Object(m) => py::sum(m.values())?,
                _ => return Err(Error::raised("AttributeError")),
            };
            let observed = item(row, "tokens")?;
            score.insert("error".into(), py::sub(observed, &planned)?);
            score.insert("factory".into(), py::sub(observed, &factory_tokens)?);
        }
    }
    Ok(Value::Object(score))
}

/// `assessment(row)` inside `summarize`.
fn assessment(c: &Store, attempts: &[(Value, Vec<Value>)], row: &Value) -> Result<Value, Error> {
    let ticket = item(row, "ticket")?;
    py::value::hashable(ticket)?;
    let empty = Vec::new();
    let items = attempts
        .iter()
        .find(|(k, _)| py::eq(k, ticket))
        .map(|(_, v)| v)
        .unwrap_or(&empty);
    let mut reviewing = false;
    for r in items {
        let p = get(r, "prediction")?;
        let p = if py::truthy(&p) { p } else { json!({}) };
        if py::eq(&get(&p, "endpoint")?, &json!("review")) {
            reviewing = true;
            break;
        }
    }
    if reviewing {
        let t = c.need_value("ticket", ticket)?;
        assess(row, items, Some(&t))
    } else {
        assess(row, items, None)
    }
}

/// `summarize(c, project, ticket=None)`.
pub fn summarize(c: &mut Store, project: &str, ticket: Option<&str>) -> Result<Value, Error> {
    let pid = json!(project);
    let episodes = economy_routes::history(c, &pid, None)?;
    let mut attempts: Vec<(Value, Vec<Value>)> = Vec::new();
    for r in c.all("reservation")? {
        if py::eq(item(&r, "project")?, &pid) {
            let t = item(&r, "ticket")?.clone();
            py::value::hashable(&t)?;
            match attempts.iter_mut().find(|(k, _)| py::eq(k, &t)) {
                Some((_, items)) => items.push(r),
                None => attempts.push((t, vec![r])),
            }
        }
    }
    if let Some(ticket) = ticket {
        safe(ticket)?;
        let t = c.need("ticket", ticket)?;
        require(item(&t, "project")? == &pid, "wrong_project", "")?;
        let mut episode = None;
        for e in &episodes {
            if item(e, "ticket")? == &json!(ticket) {
                episode = Some(e);
                break;
            }
        }
        let execution = match episode {
            Some(e) if py::truthy(e) => assessment(c, &attempts, e)?,
            _ => Value::Null,
        };
        return Ok(json!({
            "project": project, "ticket": ticket, "grants_execution": false,
            "execution": execution, "external": external(c, &[json!(ticket)])?,
        }));
    }
    let mut groups: Vec<(Value, Vec<Value>)> = Vec::new();
    let mut omitted = Map::new();
    for row in &episodes {
        let assessed = assessment(c, &attempts, row)?;
        let excluded = &assessed["excluded"];
        if py::truthy(excluded) {
            let k = match excluded {
                Value::String(s) => s.clone(),
                _ => return Err(Error::new(FALLBACK, "non-text exclusion")),
            };
            let n = omitted.get(&k).and_then(Value::as_i64).unwrap_or(0);
            omitted.insert(k, json!(n + 1));
        } else {
            let profile = item(row, "profile")?.clone();
            let revision = item(row, "revision")?.clone();
            py::value::hashable(&profile)?;
            py::value::hashable(&revision)?;
            let review = assessed
                .as_object()
                .is_some_and(|m| m.contains_key("review_first_pass"));
            let key = json!([profile, revision, review]);
            match groups.iter_mut().find(|(k, _)| py::eq(k, &key)) {
                Some((_, items)) => items.push(assessed),
                None => groups.push((key, vec![assessed])),
            }
        }
    }
    let mut failed = false;
    groups.sort_by(|a, b| {
        py::cmp(&a.0, &b.0).unwrap_or_else(|| {
            failed = true;
            Ordering::Equal
        })
    });
    if failed {
        return Err(Error::raised("TypeError"));
    }
    let (mut results, mut reviews) = (Vec::new(), Vec::new());
    for (key, group) in &groups {
        let (profile, rev, review) = (&key[0], &key[1], key[2] == json!(true));
        let observed: Vec<&Value> = group.iter().filter(|v| !v["error"].is_null()).collect();
        let endpoint = if review {
            "review_first_pass"
        } else {
            "first_pass"
        };
        let field = |name: &'static str| group.iter().map(move |v| &v[name]);
        let abs_of = |name: &str| -> Result<Vec<Value>, Error> {
            observed.iter().map(|v| py::abs(&v[name])).collect()
        };
        let mut worst: Option<&Value> = None;
        for v in group {
            worst = Some(match worst {
                None => v,
                Some(w) => {
                    if py::lt(&w["squared_error"], &v["squared_error"])? {
                        v
                    } else {
                        w
                    }
                }
            });
        }
        let mut under = 0i64;
        for v in &observed {
            under += i64::from(py::lt(&json!(0), &v["error"])?);
        }
        let score = json!({
            "profile": profile, "revision": rev, "scored": group.len(), "measured": observed.len(),
            "predicted": py::mean(field("probability"))?,
            "first_pass": py::mean(field(endpoint))?,
            "brier": py::mean(field("squared_error"))?,
            "repairs": py::sum(field("repaired"))?,
            "corrections": py::sum(field("corrected"))?,
            "planner_mae": if observed.is_empty() { Value::Null } else { py::mean(&abs_of("error")?)? },
            "factory_mae": if observed.is_empty() { Value::Null } else { py::mean(&abs_of("factory")?)? },
            "underestimates": under,
            "worst": worst.map(|w| w["ticket"].clone()).unwrap_or(Value::Null),
        });
        if review {
            reviews.push(score);
        } else {
            results.push(score);
        }
    }
    let mut unknown = 0i64;
    for row in &episodes {
        unknown += i64::from(!py::truthy(item(row, "known")?));
    }
    let independent = outcome_evidence::summary(c, project, 0, None)?;
    Ok(json!({
        "tickets": episodes.len(), "unpriced_or_missing": unknown, "excluded": omitted,
        "forecasts": results, "review_forecasts": reviews, "grants_execution": false,
        "independent": independent,
    }))
}

/// `shared(c, t)`: the newest shared notes for this ticket version, oldest first.
pub fn shared(c: &Store, t: &Value) -> Result<Vec<Value>, Error> {
    let mut stmt = c
        .db()
        .prepare(
            "
        SELECT data FROM records WHERE kind='handoff' AND json_extract(data,'$.ticket')=?
        AND json_extract(data,'$.share')=1 AND json_extract(data,'$.version')=?
        ORDER BY rowid DESC LIMIT 5",
        )
        .map_err(py::sql_error)?;
    let id = py::sql_param(item(t, "id")?)?;
    let version = py::sql_param(&get_or(t, "version", json!(0))?)?;
    let rows = stmt
        .query_map(rusqlite::params![id, version], |r| r.get::<_, String>(0))
        .map_err(py::sql_error)?;
    let mut notes = Vec::new();
    for r in rows {
        notes.push(mw_store::stored(&r.map_err(py::sql_error)?)?);
    }
    notes.reverse();
    let mut out = Vec::new();
    for n in &notes {
        let mut m = Map::new();
        for k in ["kind", "summary", "evidence", "revision"] {
            m.insert(k.into(), item(n, k)?.clone());
        }
        out.push(Value::Object(m));
    }
    Ok(out)
}

/// `knowledge.pins(c, t)`.
fn knowledge_pins(_c: &Store, _t: &Value) -> Result<Value, Error> {
    Err(crate::pending("knowledge.pins"))
}

/// `packet(c, t)`: a ticket snapshot for a fresh session.
pub fn packet(c: &Store, t: &Value) -> Result<Value, Error> {
    let tid = item(t, "id")?.clone();
    let select = |kind: &str, fields: &str| -> Result<Value, Error> {
        let mut out = Vec::new();
        for r in c.all(kind)? {
            if py::eq(&get(&r, "ticket")?, &tid) {
                let mut m = Map::new();
                for k in fields.split(' ') {
                    m.insert(k.into(), get(&r, k)?);
                }
                out.push(Value::Object(m));
            }
        }
        Ok(Value::Array(out))
    };
    let mut snapshot = Map::new();
    for (k, field) in [
        ("ticket", "id"),
        ("project", "project"),
        ("revision", "rev"),
        ("title", "title"),
        ("outcome", "value"),
        ("acceptance", "acceptance"),
        ("scope", "scope"),
        ("state", "state"),
        ("cause", "cause"),
        ("dependencies", "dependencies"),
        ("rules", "rules"),
    ] {
        snapshot.insert(k.into(), item(t, field)?.clone());
    }
    snapshot.insert("pins".into(), knowledge_pins(c, t)?);
    for k in ["checkpoint", "release", "candidate"] {
        snapshot.insert(k.into(), get(t, k)?);
    }
    snapshot.insert("version".into(), get_or(t, "version", json!(0))?);
    snapshot.insert(
        "notes".into(),
        select(
            "handoff",
            "kind summary evidence session revision version updated share",
        )?,
    );
    py::value::hashable(&tid)?;
    snapshot.insert("usage".into(), external(c, std::slice::from_ref(&tid))?);
    snapshot.insert(
        "attempts".into(),
        select("reservation", "id profile model effort status coverage")?,
    );
    snapshot.insert("checks".into(), select("verification", "id passed run")?);
    snapshot.insert("incidents".into(), select("incident", "id state")?);
    let corrected = py::context_get(c, "correction", &tid)?;
    snapshot.insert(
        "corrected".into(),
        json!(corrected.as_ref().is_some_and(py::truthy)),
    );
    if let Some(effort) = py::context_get(c, "effort", &tid)?
        && py::truthy(&effort)
    {
        snapshot.insert("effort".into(), effort);
    }
    let snapshot = Value::Object(snapshot);
    let d = hash(&snapshot)?;
    Ok(json!({"snapshot": snapshot, "digest": d, "grants_execution": false}))
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    require(c.role == "owner", "denied", "")?;
    if op == "feedback.report" {
        require(
            keys_except(a, &["ticket"], &["project"]),
            "invalid_scope",
            "",
        )?;
        let name = safe_value(item(a, "project")?)?;
        let p = c.need("project", &name)?;
        let project = match item(&p, "id")? {
            Value::String(s) => s.clone(),
            _ => return Err(Error::new(FALLBACK, "non-text project id")),
        };
        if let Some(ticket) = a.get("ticket") {
            let ticket = safe_value(ticket)?;
            return summarize(c, &project, Some(&ticket));
        }
        let pid = json!(project);
        let mut tickets: Vec<Value> = Vec::new();
        for t in c.all("ticket")? {
            if py::eq(item(&t, "project")?, &pid) {
                let id = item(&t, "id")?.clone();
                py::value::hashable(&id)?;
                if !tickets.iter().any(|x| py::eq(x, &id)) {
                    tickets.push(id);
                }
            }
        }
        let summary = summarize(c, &project, None)?;
        let external = external(c, &tickets)?;
        let recent = coverage(c, &pid, &json!(20))?;
        let mut out = summary.as_object().cloned().unwrap_or_default();
        out.insert("project".into(), pid);
        out.insert("external".into(), external);
        out.insert("recent".into(), recent);
        return Ok(Value::Object(out));
    }
    let name = safe_value(item(a, "ticket")?)?;
    let t = c.need("ticket", &name)?;
    if op == "feedback.usage" {
        return usage(c, &t, a, false);
    }
    if op == "handoff.packet" {
        require(same_keys(a, &["ticket"]), "invalid_scope", "")?;
        return packet(c, &t);
    }
    let revision = get(a, "revision")?;
    require(
        is_int(&revision)? && py::eq(&revision, item(&t, "rev")?),
        "stale_revision",
        "",
    )?;
    if op == "feedback.plan" {
        return plan(c, &t, a);
    }
    let summary = &a["summary"];
    let ok = keys_except(
        a,
        &["share"],
        &[
            "ticket", "revision", "kind", "summary", "session", "evidence",
        ],
    ) && get_or(a, "share", json!(false))?.is_boolean()
        && NOTE_KINDS.iter().any(|k| py::eq(&a["kind"], &json!(k)))
        && summary.as_str().is_some_and(|s| {
            let n = py::len(py::strip(s));
            0 < n && n <= 1200 && py::len(s) <= 1200
        })
        && !safe_value(&a["session"])?.is_empty()
        && a["evidence"]
            .as_array()
            .is_some_and(|e| (1..=12).contains(&e.len()))
        && {
            for k in a["evidence"].as_array().unwrap() {
                safe_value(k)?;
            }
            true
        };
    require(ok, "invalid_note", "")?;
    let mut note = a.as_object().cloned().unwrap_or_default();
    note.insert("project".into(), item(&t, "project")?.clone());
    note.insert("version".into(), get_or(&t, "version", json!(0))?);
    note.insert("share".into(), get_or(a, "share", json!(false))?);
    let key = hash(&Value::Object(note.clone()))?;
    match c.get("handoff", &key)? {
        Some(old) if py::truthy(&old) => Ok(old),
        _ => c.put("handoff", &key, &note, Some(0)),
    }
}
