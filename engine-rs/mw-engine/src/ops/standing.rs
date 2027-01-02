//! `engine/standing.py`: rolling evidence for standing objectives. No network or model work on the
//! observation path. Helper-only: `economy_learn`, `readiness` and `feedback_readiness` call it.

use crate::py;
use mw_core::digest;
use mw_store::{Error, Store, now, require};
use serde_json::{Map, Value, json};
use std::cmp::Ordering;

pub const STATISTICS: &[&str] = &["rate", "p50", "p95", "p99", "mean", "min", "max", "sum"];

/// `core.safe(s)` for a value of any type.
fn safe(v: &Value) -> Result<&str, Error> {
    match v {
        Value::String(s) => {
            mw_store::safe(s)?;
            Ok(s)
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

fn gt(a: &Value, b: &Value) -> Result<bool, Error> {
    Ok(py::ordering(a, b)? == Ordering::Greater)
}

/// Python `set(...)` membership over hashable values.
fn set_of(items: &[Value]) -> Result<Vec<Value>, Error> {
    let mut out: Vec<Value> = Vec::new();
    for x in items {
        py::hashable(x)?;
        if !out.iter().any(|y| py::eq(x, y)) {
            out.push(x.clone());
        }
    }
    Ok(out)
}

fn member(set: &[Value], x: &Value) -> Result<bool, Error> {
    py::hashable(x)?;
    Ok(set.iter().any(|y| py::eq(x, y)))
}

pub fn numeric(o: &Value) -> Result<bool, Error> {
    let empty = json!({});
    let spec = py::get_default(o, "standing", &empty)?;
    let rate = json!("rate");
    Ok(!py::eq(py::get_default(spec, "statistic", &rate)?, &rate))
}

pub fn validate(c: &Store, o: &Value) -> Result<(), Error> {
    let spec = py::at(o, "standing")?;
    let ok = (|| -> Result<bool, Error> {
        let Value::Object(fields) = spec else {
            return Ok(false);
        };
        if !fields
            .keys()
            .all(|k| ["seconds", "statistic", "protect", "advisor"].contains(&k.as_str()))
        {
            return Ok(false);
        }
        let seconds = fields.get("seconds").unwrap_or(&Value::Null);
        if !(is_int(seconds) && gt(seconds, &json!(0))? && py::lt(seconds, &json!(1i64 << 53))?) {
            return Ok(false);
        }
        let statistic = fields.get("statistic").cloned().unwrap_or(json!("rate"));
        if !statistic.as_str().is_some_and(|s| STATISTICS.contains(&s)) {
            return Ok(false);
        }
        let Value::Object(om) = o else {
            return Err(Error::raised("TypeError"));
        };
        if !om.contains_key("target") {
            return Ok(false);
        }
        if !gt(py::get_default(o, "freshness", &json!(86400))?, &json!(0))? {
            return Ok(false);
        }
        if !py::lt(py::at(o, "window")?, &json!(1i64 << 53))? {
            return Ok(false);
        }
        if !(py::truthy(py::at(o, "guardrails")?)
            && py::truthy(py::at(o, "stop")?)
            && py::truthy(py::at(o, "privacy")?))
        {
            return Ok(false);
        }
        if py::eq(py::at(o, "denominator")?, py::at(o, "metric")?) {
            return Ok(false);
        }
        let guardrails = set_of(&py::iterate(py::at(o, "guardrails")?)?)?;
        let reserved = set_of(&[
            json!("eligible"),
            json!("exposure"),
            json!("refund"),
            json!("click"),
            py::at(o, "metric")?.clone(),
            py::at(o, "denominator")?.clone(),
        ])?;
        if guardrails
            .iter()
            .any(|g| reserved.iter().any(|r| py::eq(g, r)))
        {
            return Ok(false);
        }
        let fixed = [
            json!("eligible"),
            json!("exposure"),
            json!("refund"),
            json!("click"),
        ];
        if member(&fixed, py::at(o, "denominator")?)? {
            return Ok(false);
        }
        Ok(!numeric(o)?
            || (py::eq(py::at(o, "window")?, &json!(0))
                && !py::truthy(py::get_default(o, "weighted", &Value::Null)?)))
    })()?;
    require(ok, "invalid_standing_objective", "")?;
    let none = json!([]);
    let protected = py::get_default(spec, "protect", &none)?;
    let valid = match protected {
        Value::Array(items) => {
            items.iter().all(Value::is_string) && set_of(items)?.len() == items.len()
        }
        _ => false,
    };
    require(valid, "invalid_protection", "")?;
    let mut seen: Vec<String> = Vec::new();
    let mut pending: Vec<Value> = py::iterate(protected)?;
    while let Some(next) = pending.pop() {
        let key = safe(&next)?.to_string();
        require(
            !py::eq(&json!(key), py::at(o, "id")?),
            "objective_cycle",
            "",
        )?;
        if seen.contains(&key) {
            continue;
        }
        seen.push(key.clone());
        let other = c.get("objective", &key)?.unwrap_or_else(py::dict);
        require(
            py::eq(
                py::get_default(&other, "project", &Value::Null)?,
                py::at(o, "project")?,
            ) && py::truthy(py::get_default(&other, "standing", &Value::Null)?),
            "invalid_protection",
            "",
        )?;
        let nested = py::get_default(py::at(&other, "standing")?, "protect", &none)?;
        pending.extend(py::iterate(nested)?);
    }
    if let Some(a) = spec.get("advisor") {
        let ok = (|| -> Result<bool, Error> {
            let Value::Object(m) = a else {
                return Ok(false);
            };
            let mut keys: Vec<&str> = m.keys().map(String::as_str).collect();
            keys.sort_unstable();
            if keys != ["limit", "profile", "revision", "seconds", "until"] {
                return Ok(false);
            }
            for k in ["revision", "limit", "seconds", "until"] {
                if !(is_int(&m[k]) && gt(&m[k], &json!(0))?) {
                    return Ok(false);
                }
            }
            Ok(gt(&m["until"], &json!(now()))? && advisor_available(c, o)?)
        })()?;
        require(ok, "invalid_advisor", "")?;
    }
    Ok(())
}

pub fn index(c: &Store) -> Result<(), Error> {
    // Partial expression indexes also work on existing v1 controllers. No ledger rewrite.
    c.db()
        .execute(
            "CREATE INDEX IF NOT EXISTS measurement_time ON records(
        json_extract(data,'$.objective'), json_extract(data,'$.revision'), json_extract(data,'$.at'))
        WHERE kind='measurement'",
            [],
        )
        .map_err(py::sql_error)?;
    c.db()
        .execute(
            "CREATE INDEX IF NOT EXISTS measurement_subject ON records(
        json_extract(data,'$.objective'), json_extract(data,'$.revision'),
        json_extract(data,'$.release'), json_extract(data,'$.subject')) WHERE kind='measurement'",
            [],
        )
        .map_err(py::sql_error)?;
    Ok(())
}

pub fn check_event(
    c: &Store,
    o: &Value,
    row: &Value,
    trial: &Value,
    subject: &Value,
) -> Result<(), Error> {
    if !numeric(o)? {
        return Ok(());
    }
    let ok = (|| -> Result<bool, Error> {
        // `row["kind"] in {o["metric"], *o["guardrails"]}`: the left operand is read first.
        let kind = py::at(row, "kind")?;
        let mut kinds = set_of(&[py::at(o, "metric")?.clone()])?;
        kinds.extend(set_of(&py::iterate(py::at(o, "guardrails")?)?)?);
        Ok(member(&kinds, kind)?
            && py::eq(py::at(row, "cohort")?, py::at(o, "cohort")?)
            && (!py::eq(py::at(row, "kind")?, py::at(o, "metric")?)
                || py::within(row, &json!("amount"))?))
    })()?;
    require(ok, "measurement_schema", "")?;
    // One value per release and sample identity. Replays with the original ID were checked by the caller.
    if py::eq(py::at(row, "kind")?, py::at(o, "metric")?) {
        let params = [
            py::at(o, "id")?,
            py::at(o, "rev")?,
            py::at(row, "release")?,
            subject,
            trial,
            py::at(row, "kind")?,
        ]
        .iter()
        .map(|v| py::sql_param(v))
        .collect::<Result<Vec<_>, _>>()?;
        let mut stmt = c
            .db()
            .prepare(
                "SELECT 1 FROM records WHERE kind='measurement'
            AND json_extract(data,'$.objective')=? AND json_extract(data,'$.revision')=?
            AND json_extract(data,'$.release')=? AND json_extract(data,'$.subject')=?
            AND json_extract(data,'$.experiment') IS ? AND json_extract(data,'$.kind')=? LIMIT 1",
            )
            .map_err(py::sql_error)?;
        let duplicate = stmt
            .exists(rusqlite::params_from_iter(params))
            .map_err(py::sql_error)?;
        require(!duplicate, "measurement_conflict", "")?;
    }
    Ok(())
}

/// `rows(c, o, since)`: the stored measurements, parsed (Python returns a generator over a query
/// that has already run).
pub fn rows(c: &Store, o: &Value, since: Option<&Value>) -> Result<Vec<Value>, Error> {
    // `since is not None`: an explicit null is no bound.
    let since = since.filter(|v| !v.is_null());
    // Use the time index for recent sample IDs. Join back to the same subject's earlier
    // eligibility and first exposure, even if they predate the recent interval.
    let mut sql = String::from(
        "SELECT data FROM records WHERE kind='measurement'
        AND json_extract(data,'$.objective')=? AND json_extract(data,'$.revision')=?",
    );
    let mut args = vec![py::at(o, "id")?.clone(), py::at(o, "rev")?.clone()];
    if let Some(since) = since {
        if numeric(o)? {
            sql.push_str(" AND json_extract(data,'$.at')>?");
            args.push(since.clone());
        } else {
            sql = String::from(
                "WITH recent AS (
                SELECT DISTINCT json_extract(data,'$.release') AS rel, json_extract(data,'$.subject') AS person
                FROM records WHERE kind='measurement' AND json_extract(data,'$.objective')=?
                AND json_extract(data,'$.revision')=? AND json_extract(data,'$.at')>?)
                SELECT data FROM recent CROSS JOIN records WHERE kind='measurement'
                AND json_extract(data,'$.objective')=? AND json_extract(data,'$.revision')=?
                AND json_extract(data,'$.release')=recent.rel AND json_extract(data,'$.subject')=recent.person",
            );
            args = vec![
                args[0].clone(),
                args[1].clone(),
                since.clone(),
                args[0].clone(),
                args[1].clone(),
            ];
        }
    }
    let params = args
        .iter()
        .map(py::sql_param)
        .collect::<Result<Vec<_>, _>>()?;
    let mut stmt = c.db().prepare(&sql).map_err(py::sql_error)?;
    let found = stmt
        .query_map(rusqlite::params_from_iter(params), |r| {
            r.get::<_, String>(0)
        })
        .map_err(py::sql_error)?;
    let mut out = Vec::new();
    for text in found {
        out.push(mw_store::stored(&text.map_err(py::sql_error)?)?);
    }
    Ok(out)
}

/// A hashable value as a dict key: Python's `1`, `1.0` and `True` are the same key.
fn hash_key(v: &Value) -> Result<String, Error> {
    py::hashable(v)?;
    Ok(match v {
        Value::Bool(b) => format!("n{}", u8::from(*b)),
        Value::Number(n) => match (n.as_i64(), n.as_u64(), n.as_f64()) {
            (Some(i), _, _) => format!("n{i}"),
            (None, Some(u), _) => format!("n{u}"),
            (_, _, Some(f)) if f.fract() == 0.0 && f.abs() < 9.2e18 => format!("n{}", f as i64),
            (_, _, Some(f)) => format!("f{}", py::float_repr(f)),
            _ => "?".into(),
        },
        Value::String(s) => format!("s{s}"),
        Value::Null => "None".into(),
        _ => unreachable!(),
    })
}

/// The tuple key `(release, subject)`.
fn pair_key(release: &Value, subject: &Value) -> Result<String, Error> {
    let (a, b) = (hash_key(release)?, hash_key(subject)?);
    Ok(format!("{}:{a}{b}", a.len()))
}

/// `a + b` for numbers: int + int stays int, anything with a float is a float.
fn add(a: &Value, b: &Value) -> Result<Value, Error> {
    let int = |v: &Value| match v {
        Value::Bool(x) => Some(i64::from(*x)),
        Value::Number(n) => n.as_i64(),
        _ => None,
    };
    let float = |v: &Value| match v {
        Value::Bool(x) => Some(f64::from(u8::from(*x))),
        Value::Number(n) => n.as_f64(),
        _ => None,
    };
    if let (Some(x), Some(y)) = (int(a), int(b)) {
        return x
            .checked_add(y)
            .map(|s| json!(s))
            .ok_or_else(|| Error::new(mw_store::FALLBACK, "integer beyond 64 bits"));
    }
    match (float(a), float(b)) {
        (Some(x), Some(y)) => serde_json::Number::from_f64(x + y)
            .map(Value::Number)
            .ok_or_else(|| Error::new(mw_store::FALLBACK, "non-finite float")),
        _ => Err(Error::raised("TypeError")),
    }
}

type Window = (Vec<Value>, Vec<(Value, i64)>, Option<Value>);

pub fn rate_window(
    o: &Value,
    events: &[Value],
    start: &Value,
    end: &Value,
) -> Result<Window, Error> {
    // Dicts keyed by (release, subject): insertion order and first key object, as Python keeps.
    let mut anchors: Vec<(String, Value)> = Vec::new();
    let mut eligibility: Vec<(String, Value)> = Vec::new();
    let mut guards: Vec<(String, Value, Vec<String>)> = Vec::new();
    for key in py::iterate(py::at(o, "guardrails")?)? {
        let h = hash_key(&key)?;
        match guards.iter_mut().find(|g| g.0 == h) {
            Some(g) => g.2.clear(),
            None => guards.push((h, key, Vec::new())),
        }
    }
    for row in events {
        let release = py::at(row, "release")?;
        let subject = py::at(row, "subject")?;
        let kind = py::at(row, "kind")?;
        if py::eq(kind, &json!("exposure")) || py::eq(kind, &json!("eligible")) {
            let times = if py::eq(kind, &json!("exposure")) {
                &mut anchors
            } else {
                &mut eligibility
            };
            let at = py::at(row, "at")?;
            let key = pair_key(release, subject)?;
            let current = times
                .iter()
                .find(|t| t.0 == key)
                .map(|t| t.1.clone())
                .unwrap_or_else(|| at.clone());
            // min(a, b) keeps a unless b < a.
            let least = if py::lt(at, &current)? {
                at.clone()
            } else {
                current
            };
            match times.iter_mut().find(|t| t.0 == key) {
                Some(t) => t.1 = least,
                None => times.push((key, least)),
            }
        }
        let kh = hash_key(kind)?;
        if let Some(pos) = guards.iter().position(|g| g.0 == kh)
            && gt(py::at(row, "at")?, start)?
        {
            // Safety observations take effect immediately, including during maturation.
            let key = pair_key(release, subject)?;
            if !guards[pos].2.contains(&key) {
                guards[pos].2.push(key);
            }
        }
    }
    let mut times = eligibility;
    for (k, v) in anchors {
        match times.iter_mut().find(|t| t.0 == k) {
            Some(t) => t.1 = v,
            None => times.push((k, v)),
        }
    }
    let mut cohort: Vec<String> = Vec::new();
    for (k, at) in &times {
        if py::lt(start, at)? && py::le(at, end)? {
            cohort.push(k.clone());
        }
    }
    let mut pending: Vec<Value> = Vec::new();
    for (_, stamp) in &times {
        if gt(stamp, end)? {
            pending.push(add(stamp, py::at(o, "window")?)?);
        }
    }
    let mut chosen: Vec<Value> = Vec::new();
    for r in events {
        let key = pair_key(py::at(r, "release")?, py::at(r, "subject")?)?;
        if cohort.contains(&key) {
            chosen.push(r.clone());
        }
    }
    let mut next: Option<Value> = None;
    for p in pending {
        next = match next {
            Some(m) if !py::lt(&p, &m)? => Some(m),
            _ => Some(p),
        };
    }
    let counts = guards
        .into_iter()
        .map(|(_, k, v)| (k, v.len() as i64))
        .collect();
    Ok((chosen, counts, next))
}

pub fn annotate(o: &Value, result: &Value, start: &Value, end: &Value) -> Result<Value, Error> {
    let mut condition = "unknown";
    let state = py::at(result, "state")?;
    if py::eq(state, &json!("guardrail")) {
        condition = "guardrail";
    } else if py::eq(state, &json!("measured")) {
        let estimate = py::at(result, "estimate")?;
        let target = py::at(o, "target")?;
        let met = if py::eq(py::at(result, "direction")?, &json!("maximize")) {
            py::ordering(estimate, target)? != Ordering::Less
        } else {
            py::le(estimate, target)?
        };
        condition = if met { "holding" } else { "drift" };
    }
    let rate = json!("rate");
    let mut standing = Map::new();
    standing.insert("condition".into(), json!(condition));
    standing.insert("target".into(), py::at(o, "target")?.clone());
    standing.insert("start_exclusive".into(), start.clone());
    standing.insert("end_inclusive".into(), end.clone());
    standing.insert(
        "statistic".into(),
        py::get_default(py::at(o, "standing")?, "statistic", &rate)?.clone(),
    );
    let Value::Object(_) = result else {
        return Err(Error::raised("TypeError"));
    };
    Ok(py::merge(result, json!({"standing": standing})))
}

/// Higher-priority outcomes must be holding before a dependent experiment can proceed.
pub fn blocked(
    c: &Store,
    o: &Value,
    mut observe: impl FnMut(&Value) -> Result<Value, Error>,
) -> Result<Option<Value>, Error> {
    let (empty, none) = (json!({}), json!([]));
    let spec = py::get_default(o, "standing", &empty)?;
    let mut pending = py::iterate(py::get_default(spec, "protect", &none)?)?;
    let mut seen: Vec<String> = Vec::new();
    let mut missing: Option<Value> = None;
    while let Some(key) = pending.pop() {
        let h = hash_key(&key)?;
        if seen.contains(&h) {
            continue;
        }
        seen.push(h);
        let other = py::context_get(c, "objective", &key)?.unwrap_or_else(py::dict);
        if !py::eq(
            py::get_default(&other, "project", &Value::Null)?,
            py::at(o, "project")?,
        ) || !py::truthy(py::get_default(&other, "standing", &Value::Null)?)
        {
            missing = Some(json!("unavailable"));
            continue;
        }
        let observed = observe(&other)?;
        let status = py::at(py::at(&observed, "standing")?, "condition")?.clone();
        if py::eq(&status, &json!("drift")) || py::eq(&status, &json!("guardrail")) {
            return Ok(Some(status));
        }
        if !py::eq(&status, &json!("holding")) {
            missing = Some(status);
        }
        let nested = py::get_default(py::at(&other, "standing")?, "protect", &none)?;
        pending.extend(py::iterate(nested)?);
    }
    Ok(missing)
}

/// `economy_learn.outcome(c, o)`.
fn outcome(c: &Store, o: &Value) -> Result<Value, Error> {
    super::economy_learn::outcome(c, o, None, false, None)
}

pub fn experiment_blocker(
    c: &Store,
    o: &Value,
    current: Option<&Value>,
) -> Result<Option<&'static str>, Error> {
    if !py::truthy(py::get_default(o, "standing", &Value::Null)?) {
        return Ok(None);
    }
    let current = match current {
        Some(v) if py::truthy(v) => v.clone(),
        _ => outcome(c, o)?,
    };
    let condition = py::at(py::at(&current, "standing")?, "condition")?;
    if py::eq(condition, &json!("unknown")) {
        return Ok(Some("observation_required"));
    }
    if py::eq(py::at(&current, "state")?, &json!("guardrail")) {
        return Ok(Some("guardrail"));
    }
    if py::eq(
        py::at(py::at(&current, "standing")?, "condition")?,
        &json!("holding"),
    ) {
        return Ok(Some("objective_met"));
    }
    if blocked(c, o, |other| outcome(c, other))?.is_some_and(|v| py::truthy(&v)) {
        return Ok(Some("protected_objective"));
    }
    Ok(None)
}

/// A standing objective keeps monitoring active even without a hand-written mission.
pub fn watch(c: &Store, project: &Value) -> Result<(), Error> {
    let mut declared = false;
    for m in c.all("mission")? {
        if py::eq(py::at(&m, "project")?, project) && py::truthy(py::at(&m, "active")?) {
            declared = true;
            break;
        }
    }
    let mut monitored = false;
    for o in c.all("objective")? {
        if py::eq(py::at(&o, "project")?, project)
            && py::truthy(py::get_default(&o, "standing", &Value::Null)?)
        {
            monitored = true;
            break;
        }
    }
    let key = |c: &Store| py::context_get(c, "mission_watch", project);
    if !(declared || monitored) {
        if key(c)?.is_some_and(|v| py::truthy(&v)) {
            c.delete("mission_watch", id_text(project)?)?;
        }
    } else if !key(c)?.is_some_and(|v| py::truthy(&v)) {
        let mut data = Map::new();
        data.insert("due".into(), json!(now()));
        c.put("mission_watch", id_text(project)?, &data, None)?;
    }
    Ok(())
}

/// A record ID written through `c.put`/`c.delete`: Python's `str(id)` in the event row. Only
/// string IDs are written by the callers; anything else stays with Python.
fn id_text(v: &Value) -> Result<&str, Error> {
    v.as_str()
        .ok_or_else(|| Error::new(mw_store::FALLBACK, "non-string record ID"))
}

pub fn advisor_available(c: &Store, o: &Value) -> Result<bool, Error> {
    let project = py::at(o, "project")?;
    granted(c, project, py::at(py::at(o, "standing")?, "advisor")?)
}

/// `granted(c, project, a)`: an owner approved this exact profile for advice on this project,
/// without a metered cost, until a set time.
pub fn granted(c: &Store, project: &Value, a: &Value) -> Result<bool, Error> {
    let p = c
        .get("profile", safe(py::at(a, "profile")?)?)?
        .unwrap_or_else(py::dict);
    let allowed = py::get_default(
        py::at(&c.need_id("project", project)?, "policy")?,
        "profiles",
        &Value::Null,
    )?
    .clone();
    let get = |k: &str| py::get_default(&p, k, &Value::Null);
    if !(py::eq(get("rev")?, py::at(a, "revision")?)
        && py::truthy(get("authorized")?)
        && py::truthy(get("enabled")?)
        && !py::truthy(get("metered")?)
        && !py::eq(get("provider")?, &json!("offline")))
    {
        return Ok(false);
    }
    let none = json!([]);
    if !py::within(py::get_default(&p, "roles", &none)?, &json!("foreman"))? {
        return Ok(false);
    }
    if py::truthy(get("projects")?) && !py::within(py::at(&p, "projects")?, project)? {
        return Ok(false);
    }
    if py::truthy(&allowed) && !py::within(&allowed, py::at(a, "profile")?)? {
        return Ok(false);
    }
    let zero = json!(0);
    let expires = py::get_default(&p, "expires", &zero)?;
    let until = py::at(a, "until")?;
    let least = if py::lt(until, expires)? {
        until
    } else {
        expires
    };
    gt(least, &json!(now()))
}

/// `examines(t)`: whether this advisory work only reads the project and reports
/// (guardrail_look or ticket_prepare).
pub fn examines(t: &Value) -> bool {
    matches!(t.get("consultation"), Some(Value::Object(_)))
}

/// `prepares(t)`: whether this advisory work gets one ticket ready (ticket_prepare).
pub fn prepares(t: &Value) -> bool {
    matches!(t.get("consultation"), Some(Value::Object(m))
        if m.contains_key("prepares") && !m.contains_key("judges"))
}

/// `judges(t)`: whether this advisory work looks at one finished change (second_look).
pub fn judges(t: &Value) -> bool {
    matches!(t.get("consultation"), Some(Value::Object(m)) if m.contains_key("judges"))
}

/// `looks(t)`.
pub fn looks(t: &Value) -> bool {
    examines(t) && !prepares(t) && !judges(t)
}

/// `look_approved(c, t)`: the approval an examination started under must still stand, unchanged.
pub fn look_approved(c: &Store, t: &Value) -> Result<bool, Error> {
    let project = py::at(t, "project")?;
    let w = c.get_id(WATCH, project)?;
    let s = c.need("system", "instance")?;
    let given = py::at(t, "consultation")?;
    let Some(w) = w.filter(py::truthy) else {
        return Ok(false);
    };
    if py::truthy(py::get_default(&w, "stopped", &Value::Null)?)
        || !py::truthy(py::at(&s, "autonomous")?)
        || py::truthy(py::at(&s, "paused")?)
    {
        return Ok(false);
    }
    for (k, v) in given
        .as_object()
        .ok_or_else(|| Error::raised("TypeError"))?
    {
        if !py::eq(w.get(k.as_str()).unwrap_or(&Value::Null), v) {
            return Ok(false);
        }
    }
    if !py::eq(py::at(t, "profile")?, py::at(&w, "profile")?)
        || py::truthy(py::get_default(t, "profiles", &Value::Null)?)
    {
        return Ok(false);
    }
    let given_budget = py::at(t, "budget")?;
    let budget = json!({"cash": 0, "seconds": py::at(&w, "seconds")?});
    Ok(py::eq(given_budget, &budget) && granted(c, project, &w)?)
}

/// `look_overtaken(c, t)`: somebody began or reported a look after this one was queued.
pub fn look_overtaken(c: &Store, t: &Value) -> Result<bool, Error> {
    let latest = c
        .get_id("guardrail_look", py::at(t, "project")?)?
        .unwrap_or_else(py::dict);
    let after = py::get_default(py::at(t, "consultation")?, "after", &Value::Null)?;
    if py::eq(after, py::get_default(&latest, "rev", &json!(0))?) {
        return Ok(false);
    }
    let look = py::get_default(t, "look", &Value::Null)?;
    Ok(!py::truthy(look) || !py::eq(look, py::get_default(&latest, "look", &Value::Null)?))
}

/// `WATCH`: guardrail_look's approval for an agent to examine a project by itself.
pub const WATCH: &str = "guardrail_watch";

/// `work.queue_consultation(c, a, monitor=..., observation=...)`.
fn queue_consultation(
    c: &mut Store,
    a: &Value,
    monitor: &Value,
    observation: &Value,
) -> Result<Value, Error> {
    super::work::queue_consultation(c, a, monitor, observation)
}

/// A separate, bounded owner grant may queue one advisory attempt per incident.
pub fn queue_advice(c: &mut Store, gap: &Value, check: &Value) -> Result<Option<Value>, Error> {
    let s = c.need("system", "instance")?;
    if !py::truthy(py::at(&s, "autonomous")?)
        || py::truthy(py::at(&s, "paused")?)
        || !py::eq(py::at(check, "kind")?, &json!("objective"))
        || !(py::eq(py::at(check, "reason")?, &json!("objective_drift"))
            || py::eq(py::at(check, "reason")?, &json!("guardrail_breach")))
    {
        return Ok(None);
    }
    let o = need(c, "objective", py::at(check, "id")?)?;
    let empty = json!({});
    let a = py::get_default(
        py::get_default(&o, "standing", &empty)?,
        "advisor",
        &Value::Null,
    )?
    .clone();
    if !py::truthy(&a) || !advisor_available(c, &o)? {
        return Ok(None);
    }
    let ticket = need(c, "ticket", py::at(gap, "ticket")?)?;
    if !py::eq(py::at(&ticket, "rev")?, &json!(1))
        || !py::eq(py::at(&ticket, "state")?, &json!("submitted"))
    {
        return Ok(None);
    }
    let key = digest(&json!([py::at(&o, "id")?, py::at(&o, "rev")?]))
        .map_err(|_| Error::raised("ValueError"))?;
    let usage = c.get("advisor_usage", &key)?.unwrap_or_else(py::dict);
    let used = py::get_default(&usage, "count", &json!(0))?.clone();
    if py::ordering(&used, py::at(&a, "limit")?)? != Ordering::Less {
        return Ok(None);
    }
    let m = py::at(py::at(check, "evidence")?, "measurement")?;
    let binding = json!({
        "id": py::at(&o, "id")?, "revision": py::at(&o, "rev")?,
        "gap": py::at(gap, "id")?, "issue": py::at(&ticket, "id")?,
    });
    let mut observation = Map::new();
    for k in [
        "estimate",
        "denominator",
        "direction",
        "breaches",
        "period",
        "standing",
    ] {
        observation.insert(k.into(), py::at(m, k)?.clone());
    }
    let request = json!({
        "project": py::at(&o, "project")?, "tickets": [py::at(&ticket, "id")?],
        "profile": py::at(&a, "profile")?,
        "consult": "Assess this standing outcome. Identify uncertainty and suggest the smallest useful investigation.",
        "budget": {"cash": 0, "seconds": py::at(&a, "seconds")?},
    });
    let task = queue_consultation(c, &request, &binding, &Value::Object(observation))?;
    let mut data = Map::new();
    data.insert("count".into(), add(&used, &json!(1))?);
    c.put("advisor_usage", &key, &data, None)?;
    Ok(Some(py::at(&task, "id")?.clone()))
}

/// `c.need(kind, id)` for an ID of any type.
fn need(c: &Store, kind: &str, id: &Value) -> Result<Value, Error> {
    py::context_get(c, kind, id)?
        .ok_or_else(|| Error::new("missing", format!("{kind} {} not found", py::str(id))))
}

pub fn current_advice(c: &Store, task: &Value) -> Result<bool, Error> {
    let link = py::at(task, "monitor")?;
    let o = need(c, "objective", py::at(link, "id")?)?;
    let gap = py::context_get(c, "mission_gap", py::at(link, "gap")?)?.unwrap_or_else(py::dict);
    let s = c.need("system", "instance")?;
    let stop = !py::truthy(py::at(&s, "autonomous")?)
        || py::truthy(py::at(&s, "paused")?)
        || !py::eq(py::at(&o, "rev")?, py::at(link, "revision")?)
        || !advisor_available(c, &o)?
        || !py::eq(
            py::get_default(&gap, "ticket", &Value::Null)?,
            py::at(link, "issue")?,
        )
        || !py::truthy(py::get_default(&gap, "active", &Value::Null)?)
        || !py::eq(
            py::at(&need(c, "ticket", py::at(link, "issue")?)?, "rev")?,
            &json!(1),
        )
        || !py::eq(
            py::at(task, "profile")?,
            py::at(py::at(py::at(&o, "standing")?, "advisor")?, "profile")?,
        )
        || py::truthy(py::get_default(task, "profiles", &Value::Null)?)
        || !py::eq(
            py::at(task, "budget")?,
            &json!({"cash": 0, "seconds": py::at(py::at(py::at(&o, "standing")?, "advisor")?, "seconds")?}),
        );
    if stop {
        return Ok(false);
    }
    let observed = outcome(c, &o)?;
    let condition = py::at(py::at(&observed, "standing")?, "condition")?;
    Ok(py::eq(condition, &json!("drift")) || py::eq(condition, &json!("guardrail")))
}
