//! Port of `engine/prospective.py`: owner-only forecasts for work outside the native executor. No
//! execution authority. Owns the `PROSPECTIVE` operations (`effort.*`); `report` is also read by
//! `improvement` and `readiness`.

use super::Owner;
use crate::py;
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store, now, require, safe};
use serde_json::{Map, Value, json};

/// `engine/feedback.py` is not in Rust yet: each call sends the request back to Python.
mod feedback {
    use mw_store::{Error, Store};
    use serde_json::Value;

    pub fn identity(_mark: &Value) -> Result<(), Error> {
        Err(crate::pending("feedback.identity"))
    }

    pub fn counter(_row: &Value) -> Result<Value, Error> {
        Err(crate::pending("feedback.counter"))
    }

    pub fn native_streams(_c: &Store) -> Result<Vec<String>, Error> {
        Err(crate::pending("feedback.native_streams"))
    }

    pub fn usage(_c: &Store, _t: &Value, _a: &Value, _metered: bool) -> Result<Value, Error> {
        Err(crate::pending("feedback.usage"))
    }

    pub fn packet(_c: &Store, _t: &Value) -> Result<Value, Error> {
        Err(crate::pending("feedback.packet"))
    }
}

pub const OWNER: Owner = Owner {
    module: "prospective",
    ops: &[
        "effort.start",
        "effort.advance",
        "effort.resume",
        "effort.abandon",
        "effort.report",
    ],
    calls: &["handoff.note"],
    handle,
};

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn at(d: &Value, key: &str) -> Result<Value, Error> {
    py::at(d, key).cloned()
}

fn get(d: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get_opt(d, key)?.cloned().unwrap_or(Value::Null))
}

fn get_or(d: &Value, key: &str, default: Value) -> Result<Value, Error> {
    Ok(py::get_opt(d, key)?.cloned().unwrap_or(default))
}

/// `core.safe(v)` for any value.
fn safe_value(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => {
            safe(s)?;
            Ok(s.clone())
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

/// A record id read from stored data, as text.
fn text_id(v: &Value) -> Result<String, Error> {
    v.as_str()
        .map(String::from)
        .ok_or_else(|| Error::new(FALLBACK, "non-text record id"))
}

/// `type(v) is int`.
fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

/// `set(a) == fields` for a dict.
fn same_keys(a: &Value, fields: &[&str]) -> bool {
    a.as_object()
        .is_some_and(|m| m.len() == fields.len() && m.keys().all(|k| fields.contains(&k.as_str())))
}

/// `a.keys() == b.keys()` for two dicts; AttributeError when either is not a dict.
fn same_key_sets(a: &Value, b: &Value) -> Result<bool, Error> {
    match (a, b) {
        (Value::Object(x), Value::Object(y)) => {
            Ok(x.len() == y.len() && x.keys().all(|k| y.contains_key(k)))
        }
        _ => Err(Error::raised("AttributeError")),
    }
}

/// `x in (options...)` with Python equality.
fn among(v: &Value, options: &[&str]) -> bool {
    options.iter().any(|o| py::eq(v, &json!(o)))
}

/// `c.put(kind, id, data, expected)` with an int `expected`.
fn put(c: &Store, kind: &str, id: &str, data: &Value, expected: &Value) -> Result<Value, Error> {
    let data = data.as_object().cloned().unwrap_or_default();
    match expected {
        Value::Null => c.put(kind, id, &data, None),
        Value::Number(n) if n.is_i64() => c.put(kind, id, &data, n.as_i64()),
        Value::Number(n) if n.is_u64() => {
            require(c.in_transaction(), "unlocked", "")?;
            let rev = c
                .get(kind, id)?
                .and_then(|v| v["rev"].as_i64())
                .unwrap_or(0);
            Err(Error::new(
                "stale_revision",
                format!("{kind} {id} at {rev}"),
            ))
        }
        _ => Err(Error::new(FALLBACK, "non-integer expected revision")),
    }
}

/// `probability(value)`.
pub fn probability(value: &Value) -> Result<Value, Error> {
    let ok = match value {
        Value::Number(n) => match n.as_i64() {
            Some(i) => (0..=1).contains(&i),
            None => n.as_f64().is_some_and(|f| (0.0..=1.0).contains(&f)) && !n.is_u64(),
        },
        _ => false,
    };
    require(ok, "invalid_probability", "")?;
    Ok(value.clone())
}

/// `check_mark(c, mark)`.
pub fn check_mark(c: &Store, mark: &Value) -> Result<(), Error> {
    require(
        same_keys(mark, &["stream", "model", "counts"]),
        "invalid_mark",
        "",
    )?;
    feedback::identity(mark)?;
    feedback::counter(&mark["counts"])?;
    let workers = feedback::native_streams(c)?;
    let stream = &mark["stream"];
    require(
        !workers.iter().any(|w| py::eq(&json!(w), stream)),
        "worker_session",
        "",
    )
}

/// `acquire(c, t, mark)`.
pub fn acquire(c: &Store, t: &Value, mark: &Value) -> Result<(), Error> {
    let stream = at(mark, "stream")?;
    for row in c.all("external_usage")? {
        if py::eq(&at(&row, "stream")?, &stream) {
            let counts = at(mark, "counts")?;
            let end = at(&row, "end")?;
            let mut ok = same_key_sets(&counts, &end)?;
            if ok {
                for (k, v) in end.as_object().into_iter().flatten() {
                    if !py::le(v, &at(&counts, k)?)? {
                        ok = false;
                        break;
                    }
                }
            }
            require(ok, "interval_conflict", "")?;
        }
    }
    let stream = text_id(&stream)?;
    put(
        c,
        "active_meter",
        &stream,
        &json!({"ticket": at(t, "id")?}),
        &json!(0),
    )?;
    Ok(())
}

/// `append_note(c, t, mark, note, kinds, prior)`.
pub fn append_note(
    c: &mut Store,
    t: &Value,
    mark: &Value,
    note: &Value,
    kinds: &[&str],
    prior: Option<&Value>,
) -> Result<Value, Error> {
    let ok = same_keys(note, &["kind", "summary", "evidence"])
        && among(&note["kind"], kinds)
        && note["evidence"].as_array().is_some_and(|e| !e.is_empty());
    require(ok, "invalid_handoff", "")?;
    let mut evidence = match prior {
        Some(p) if py::truthy(p) => vec![p.clone()],
        _ => Vec::new(),
    };
    evidence.extend(note["evidence"].as_array().into_iter().flatten().cloned());
    let args = py::merge(
        note,
        json!({
            "evidence": evidence, "ticket": at(t, "id")?, "revision": at(t, "rev")?,
            "session": at(mark, "stream")?,
        }),
    );
    crate::call(c, "handoff.note", &args)
}

/// `change(c, op, t, a)`: start, advance, resume or abandon one measured effort.
pub fn change(c: &mut Store, op: &str, t: &Value, a: &Value) -> Result<Value, Error> {
    let ticket_value = at(t, "id")?;
    let ticket = text_id(&ticket_value)?;
    if op == "effort.abandon" {
        let item = c.need("effort", &ticket)?;
        let ok = same_keys(a, &["ticket", "expected"])
            && is_int(&a["expected"])
            && among(&at(&item, "state")?, &["active", "paused"]);
        require(ok, "invalid_abandon", "")?;
        if py::eq(&at(&item, "state")?, &json!("active")) {
            let stream = at(&at(&item, "mark")?, "stream")?;
            c.delete("active_meter", &text_id(&stream)?)?;
        }
        return put(
            c,
            "effort",
            &ticket,
            &py::merge(&item, json!({"state": "abandoned"})),
            &a["expected"],
        );
    }
    let mark = get(a, "mark")?;
    check_mark(c, &mark)?;
    if op == "effort.start" {
        let ok = same_keys(
            a,
            &[
                "ticket",
                "revision",
                "group",
                "mark",
                "tokens",
                "probability",
            ],
        ) && is_int(&a["revision"])
            && py::eq(&at(t, "rev")?, &a["revision"])
            && among(&at(t, "state")?, &["submitted", "refined"])
            && !py::truthy(&at(t, "tries")?)
            && {
                let mut used = false;
                for r in c.all("external_usage")? {
                    if py::eq(&at(&r, "ticket")?, &ticket_value) {
                        used = true;
                        break;
                    }
                }
                !used
            };
        require(ok, "invalid_start", "")?;
        feedback::counter(&a["tokens"])?;
        require(
            same_key_sets(&a["tokens"], &at(&mark, "counts")?)?,
            "counter_mismatch",
            "",
        )?;
        let group = safe_value(&a["group"])?;
        let history = at(&report(c, &at(t, "project")?, None)?, "forecasts")?;
        let model = at(&mark, "model")?;
        let mut prior = json!({});
        for r in history.as_array().into_iter().flatten() {
            if py::eq(&at(r, "group")?, &json!(group)) && py::eq(&at(r, "model")?, &model) {
                prior = r.clone();
                break;
            }
        }
        acquire(c, t, &mark)?;
        let item = json!({
            "ticket": ticket_value, "project": at(t, "project")?, "revision": at(t, "rev")?,
            "group": group, "model": model, "tokens": a["tokens"], "started": now(),
            "reference": get(&prior, "median_tokens")?,
            "reference_cases": get_or(&prior, "measured", json!(0))?,
            "probability": probability(&a["probability"])?, "mark": mark, "state": "active",
            "streams": [at(&mark, "stream")?], "reviews": [], "receipts": 0,
        });
        return put(c, "effort", &ticket, &item, &json!(0));
    }
    let mut item = c.need("effort", &ticket)?;
    let expected = get(a, "expected")?;
    let ok = is_int(&expected)
        && py::eq(&a["expected"], &at(&item, "rev")?)
        && py::eq(&at(t, "rev")?, &at(&item, "revision")?);
    require(ok, "stale_revision", "")?;
    if op == "effort.resume" {
        let ok = same_keys(
            a,
            &[
                "ticket",
                "expected",
                "mark",
                "packet",
                "probability",
                "note",
            ],
        ) && py::eq(&at(&item, "state")?, &json!("paused"))
            && !py::within(&at(&item, "streams")?, &at(&mark, "stream")?)?
            && match at(&item, "streams")? {
                Value::Array(s) => s.len() < 32,
                Value::Object(m) => m.len() < 32,
                Value::String(s) => py::len(&s) < 32,
                _ => return Err(Error::raised("TypeError")),
            };
        require(ok, "fresh_session_required", "")?;
        require(
            same_key_sets(&at(&mark, "counts")?, &at(&item, "tokens")?)?,
            "counter_mismatch",
            "",
        )?;
        let packet = feedback::packet(c, t)?;
        require(
            py::eq(&a["packet"], &at(&packet, "digest")?),
            "stale_packet",
            "",
        )?;
        let pause_note = at(&item, "pause_note")?;
        let note = append_note(
            c,
            t,
            &mark,
            &a["note"],
            &["decision", "correction"],
            Some(&pause_note),
        )?;
        acquire(c, t, &mark)?;
        list_mut(&mut item, "streams")?.push(at(&mark, "stream")?);
        let review = json!({
            "packet": a["packet"], "note": at(&note, "id")?, "previous": pause_note,
            "challenge": py::eq(&at(&note, "kind")?, &json!("correction")),
            "model": at(&mark, "model")?, "probability": probability(&a["probability"])?,
        });
        list_mut(&mut item, "reviews")?.push(review);
        set(&mut item, "state", json!("active"));
        set(&mut item, "mark", mark.clone());
    } else {
        let action = get(a, "action")?;
        let extra: &[&str] = match action.as_str() {
            Some("checkpoint") => &[],
            Some("pause") => &["note"],
            Some("seal") => &["tree", "build"],
            _ => &[],
        };
        let mut fields = vec!["ticket", "expected", "action", "mark"];
        fields.extend(extra);
        let ok = among(&action, &["checkpoint", "pause", "seal"])
            && py::eq(&at(&item, "state")?, &json!("active"))
            && same_keys(a, &fields);
        require(ok, "invalid_step", "")?;
        let action = action.as_str().unwrap_or_default().to_string();
        let old = at(&item, "mark")?;
        let mut same = true;
        for k in ["stream", "model"] {
            if !py::eq(&at(&old, k)?, &at(&mark, k)?) {
                same = false;
                break;
            }
        }
        require(same, "wrong_session", "")?;
        if !py::eq(&mark, &old) {
            let interval = json!({
                "ticket": ticket_value, "stage": "implement", "stream": at(&mark, "stream")?,
                "model": at(&mark, "model")?, "start": at(&old, "counts")?,
                "end": at(&mark, "counts")?,
            });
            feedback::usage(c, t, &interval, true)?;
            let receipts = py::add(&at(&item, "receipts")?, &json!(1))?;
            set(&mut item, "receipts", receipts);
            set(&mut item, "mark", mark.clone());
        }
        let paused_at = get_or(&item, "paused_at", json!(0))?;
        require(
            py::lt(&paused_at, &at(&item, "receipts")?)?,
            "empty_interval",
            "",
        )?;
        if action != "checkpoint" {
            c.delete("active_meter", &text_id(&at(&mark, "stream")?)?)?;
        }
        if action == "pause" {
            let note = append_note(c, t, &mark, &a["note"], &["next"], None)?;
            set(&mut item, "state", json!("paused"));
            set(&mut item, "pause_note", at(&note, "id")?);
            let receipts = at(&item, "receipts")?;
            set(&mut item, "paused_at", receipts);
        }
        if action == "seal" {
            let tree = a["tree"].clone();
            require(tree.as_str().is_some_and(tree_text), "invalid_tree", "")?;
            let project = at(t, "project")?;
            let build = safe_value(&a["build"])?;
            let work = dig(&json!([project, build]))?;
            let key = dig(&json!([project, work]))?;
            require(
                !c.get("observed_delivery", &key)?
                    .as_ref()
                    .is_some_and(py::truthy),
                "already_observed",
                "",
            )?;
            put(
                c,
                "effort_build",
                &key,
                &json!({"ticket": ticket_value}),
                &json!(0),
            )?;
            put(
                c,
                "effort_tree",
                &dig(&json!([project, tree]))?,
                &json!({"ticket": ticket_value}),
                &json!(0),
            )?;
            set(&mut item, "state", json!("sealed"));
            set(&mut item, "sealed", json!(now()));
            set(&mut item, "tree", tree);
            set(&mut item, "build", a["build"].clone());
            set(&mut item, "work", json!(work));
        }
    }
    let rev = at(&item, "rev")?;
    put(c, "effort", &ticket, &item, &rev)
}

/// `re.fullmatch("[0-9a-f]{40}([0-9a-f]{24})?", s)`.
fn tree_text(s: &str) -> bool {
    (s.len() == 40 || s.len() == 64) && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// `d[key] = value` on a stored dict, keeping the key's place.
fn set(d: &mut Value, key: &str, value: Value) {
    if let Value::Object(m) = d {
        m.insert(key.into(), value);
    }
}

/// `d[key]` as a list to append to.
fn list_mut<'a>(d: &'a mut Value, key: &str) -> Result<&'a mut Vec<Value>, Error> {
    match d.get_mut(key) {
        Some(Value::Array(a)) => Ok(a),
        Some(_) => Err(Error::raised("AttributeError")),
        None => Err(Error::raised("KeyError")),
    }
}

/// `delivery(c, item)`: the observed delivery of a sealed effort.
pub fn delivery(c: &Store, item: &Value) -> Result<Value, Error> {
    let state = at(item, "state")?;
    if !py::eq(&state, &json!("sealed")) {
        return Ok(json!({"state": state}));
    }
    let project = at(item, "project")?;
    let row = c.get(
        "observed_delivery",
        &dig(&json!([project, at(item, "work")?]))?,
    )?;
    let Some(row) = row.filter(py::truthy) else {
        return Ok(json!({"state": "pending"}));
    };
    if !py::eq(&at(&at(&row, "verify")?, "tree")?, &at(item, "tree")?)
        || py::lt(&at(&row, "at")?, &at(item, "sealed")?)?
    {
        return Ok(json!({"state": "mismatch"}));
    }
    let mut confirmed = false;
    for p in c.all("metric_peer")? {
        let ok = py::eq(&at(&p, "source")?, &json!("evidence"))
            && py::eq(&at(&p, "project")?, &project)
            && py::truthy(&at(&p, "enabled")?)
            && py::eq(&at(&p, "peer")?, &at(&row, "producer")?)
            && py::truthy(&get(&p, "complete")?)
            && py::le(
                &json!(now()),
                &py::add(&at(&p, "observed")?, &at(&p, "freshness")?)?,
            )?;
        if ok {
            confirmed = true;
            break;
        }
    }
    if !confirmed {
        return Ok(json!({"state": "unconfirmed"}));
    }
    let mut out = Map::new();
    for k in ["state", "proof", "release", "recovery", "human", "cause"] {
        out.insert(k.into(), at(&row, k)?);
    }
    Ok(Value::Object(out))
}

/// `(p - success) ** 2`.
fn square_loss(p: &Value, success: bool) -> Result<Value, Error> {
    let d = py::sub(p, &json!(success))?;
    match py::Num::of(&d)? {
        py::Num::Int(_) => py::mul(&d, &d),
        py::Num::Float(x) => py::Num::Float(x.powf(2.0)).value(),
    }
}

/// `evaluate(c, item, rows, workers)`: forecast error and delivery for one effort.
pub fn evaluate(
    c: &Store,
    item: &Value,
    rows: &[Value],
    workers: &[String],
) -> Result<Value, Error> {
    let result = delivery(c, item)?;
    let mut valid = Vec::new();
    for r in rows {
        let stream = at(r, "stream")?;
        py::hashable(&stream)?;
        if !workers.iter().any(|w| py::eq(&json!(w), &stream)) {
            valid.push(r.clone());
        }
    }
    let complete = py::eq(&at(item, "state")?, &json!("sealed"))
        && valid.len() == rows.len()
        && py::eq(&json!(rows.len()), &at(item, "receipts")?)
        && py::eq(
            &at(&c.need_value("ticket", &at(item, "ticket")?)?, "rev")?,
            &at(item, "revision")?,
        );
    // `Counter.update`: keys in order of first appearance.
    let mut actual = Map::new();
    for r in &valid {
        let tokens = at(r, "tokens")?;
        let Value::Object(tokens) = tokens else {
            return Err(Error::raised("TypeError"));
        };
        for (k, v) in tokens {
            let total = match actual.get(&k) {
                Some(old) => py::add(&v, old)?,
                None => v,
            };
            actual.insert(k, total);
        }
    }
    let error = if complete {
        let Value::Object(forecast) = at(item, "tokens")? else {
            return Err(Error::raised("AttributeError"));
        };
        let mut e = Map::new();
        for (k, v) in forecast {
            let observed = actual.get(&k).cloned().unwrap_or(json!(0));
            e.insert(k, py::sub(&observed, &v)?);
        }
        Value::Object(e)
    } else {
        Value::Null
    };
    let mut success: Option<bool> = None;
    if complete
        && among(&at(&result, "state")?, &["delivered", "reversed"])
        && !at(&result, "recovery")?.is_null()
    {
        success = Some(
            py::eq(&at(&result, "state")?, &json!("delivered"))
                && !py::truthy(&at(&result, "recovery")?),
        );
    }
    let loss = |p: &Value| -> Result<Value, Error> {
        match success {
            Some(s) => square_loss(p, s),
            None => Ok(Value::Null),
        }
    };
    let mut costs = Vec::new();
    for r in &valid {
        costs.push(at(r, "api_equivalent")?);
    }
    let api_equivalent = if complete && !costs.iter().any(Value::is_null) {
        py::sum(costs.iter())?
    } else {
        Value::Null
    };
    let mut reviews = Vec::new();
    for r in at(item, "reviews")?.as_array().into_iter().flatten() {
        let l = loss(&at(r, "probability")?)?;
        reviews.push(py::merge(r, json!({"squared_error": l})));
    }
    Ok(json!({
        "ticket": at(item, "ticket")?, "group": at(item, "group")?, "model": at(item, "model")?,
        "forecast": at(item, "tokens")?, "reference": at(item, "reference")?,
        "reference_cases": at(item, "reference_cases")?, "probability": at(item, "probability")?,
        "actual": if valid.is_empty() { Value::Null } else { Value::Object(actual) },
        "error": error, "api_equivalent": api_equivalent, "complete": complete,
        "delivery": result, "without_recovery": success,
        "squared_error": loss(&at(item, "probability")?)?, "reviews": reviews,
    }))
}

/// `sum(d.values())` for a dict of numbers.
fn total(d: &Value) -> Result<Value, Error> {
    match d {
        Value::Object(m) => py::sum(m.values()),
        _ => Err(Error::raised("AttributeError")),
    }
}

fn mean_of(items: Vec<Value>) -> Result<Value, Error> {
    py::mean(items.iter())
}

/// `report(c, project, ticket=None)`: recheck delivery, forecast error and continuation evidence.
pub fn report(c: &Store, project: &Value, ticket: Option<&str>) -> Result<Value, Error> {
    let items = match ticket {
        Some(ticket) => {
            safe(ticket)?;
            let item = c.need("effort", ticket)?;
            require(py::eq(&at(&item, "project")?, project), "wrong_project", "")?;
            vec![item]
        }
        None => {
            let mut out = Vec::new();
            for v in c.all("effort")? {
                if py::eq(&at(&v, "project")?, project) {
                    out.push(v);
                }
            }
            out
        }
    };
    // `rows`: external usage of this project per ticket, keyed by Python equality of the ticket.
    let mut rows: Vec<(Value, Vec<Value>)> = Vec::new();
    if !items.is_empty() {
        for r in c.all("external_usage")? {
            if py::eq(&at(&r, "project")?, project) {
                let t = at(&r, "ticket")?;
                py::hashable(&t)?;
                match rows.iter_mut().find(|(k, _)| py::eq(k, &t)) {
                    Some((_, list)) => list.push(r),
                    None => rows.push((t, vec![r])),
                }
            }
        }
    }
    let workers = if items.is_empty() {
        Vec::new()
    } else {
        feedback::native_streams(c)?
    };
    let mut results = Vec::new();
    for v in &items {
        let t = at(v, "ticket")?;
        py::hashable(&t)?;
        let batch = rows
            .iter()
            .find(|(k, _)| py::eq(k, &t))
            .map(|(_, list)| list.clone())
            .unwrap_or_default();
        results.push(evaluate(c, v, &batch, &workers)?);
    }
    if ticket.is_some() {
        return Ok(py::merge(&results[0], json!({"grants_execution": false})));
    }
    let mut groups: Vec<((Value, Value), Vec<Value>)> = Vec::new();
    for r in &results {
        let key = (at(r, "group")?, at(r, "model")?);
        py::hashable(&key.0)?;
        py::hashable(&key.1)?;
        match groups
            .iter_mut()
            .find(|(k, _)| py::eq(&k.0, &key.0) && py::eq(&k.1, &key.1))
        {
            Some((_, list)) => list.push(r.clone()),
            None => groups.push((key, vec![r.clone()])),
        }
    }
    // `sorted(groups.items())`: by group, then model.
    let mut order: Vec<usize> = (0..groups.len()).collect();
    let mut failed = false;
    order.sort_by(|&i, &j| {
        let (a, b) = (&groups[i].0, &groups[j].0);
        match py::cmp(&a.0, &b.0) {
            Some(std::cmp::Ordering::Equal) => py::cmp(&a.1, &b.1).unwrap_or_else(|| {
                failed = true;
                std::cmp::Ordering::Equal
            }),
            Some(o) => o,
            None => {
                failed = true;
                std::cmp::Ordering::Equal
            }
        }
    });
    if failed && groups.len() > 1 {
        return Err(Error::raised("TypeError"));
    }
    let mut forecasts = Vec::new();
    for i in order {
        let ((group, model), batch) = &groups[i];
        let measured: Vec<&Value> = batch
            .iter()
            .filter(|r| py::truthy(&r["complete"]))
            .collect();
        let scored: Vec<&Value> = batch
            .iter()
            .filter(|r| !r["squared_error"].is_null())
            .collect();
        // Count each work item once, regardless of how many reviewers weighed in.
        let reviewed: Vec<&Value> = scored
            .iter()
            .copied()
            .filter(|r| py::truthy(&r["reviews"]))
            .collect();
        let paired: Vec<&Value> = measured
            .iter()
            .copied()
            .filter(|r| !r["reference"].is_null())
            .collect();
        let without: Vec<Value> = scored
            .iter()
            .map(|r| r["without_recovery"].clone())
            .collect();
        let brier = if scored.is_empty() {
            Value::Null
        } else {
            mean_of(scored.iter().map(|r| r["squared_error"].clone()).collect())?
        };
        let token_mae = if measured.is_empty() {
            Value::Null
        } else {
            let mut v = Vec::new();
            for r in &measured {
                v.push(py::abs(&total(&r["error"])?)?);
            }
            mean_of(v)?
        };
        let mut categories: Vec<String> = Vec::new();
        for r in &measured {
            let Value::Object(e) = &r["error"] else {
                return Err(Error::raised("TypeError"));
            };
            for k in e.keys() {
                if !categories.contains(k) {
                    categories.push(k.clone());
                }
            }
        }
        categories.sort();
        let mut category_mae = Map::new();
        for k in categories {
            let mut v = Vec::new();
            for r in &measured {
                if let Some(x) = r["error"].get(&k) {
                    v.push(py::abs(x)?);
                }
            }
            category_mae.insert(k, mean_of(v)?);
        }
        let paired_mae = if paired.is_empty() {
            Value::Null
        } else {
            let mut v = Vec::new();
            for r in &paired {
                v.push(py::abs(&total(&r["error"])?)?);
            }
            mean_of(v)?
        };
        let reference_mae = if paired.is_empty() {
            Value::Null
        } else {
            let mut v = Vec::new();
            for r in &paired {
                v.push(py::abs(&py::sub(&total(&r["actual"])?, &r["reference"])?)?);
            }
            mean_of(v)?
        };
        let median_tokens = if measured.is_empty() {
            Value::Null
        } else {
            let mut v = Vec::new();
            for r in &measured {
                v.push(total(&r["actual"])?);
            }
            py::median(&v)?
        };
        let review_brier_gain = if reviewed.is_empty() {
            Value::Null
        } else {
            let mut v = Vec::new();
            for r in &reviewed {
                let last = r["reviews"]
                    .as_array()
                    .and_then(|l| l.last())
                    .ok_or_else(|| Error::raised("IndexError"))?;
                v.push(py::sub(&r["squared_error"], &at(last, "squared_error")?)?);
            }
            mean_of(v)?
        };
        forecasts.push(json!({
            "group": group, "model": model, "started": batch.len(), "measured": measured.len(),
            "scored": scored.len(), "without_recovery": py::sum(without.iter())?,
            "brier": brier, "token_mae": token_mae, "category_mae": category_mae,
            "paired": paired.len(), "paired_mae": paired_mae, "reference_mae": reference_mae,
            "median_tokens": median_tokens, "reviewed": reviewed.len(),
            "review_brier_gain": review_brier_gain,
        }));
    }
    let mut states = Map::new();
    for r in &results {
        let state = at(&r["delivery"], "state")?;
        py::hashable(&state)?;
        let key = state
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "non-text delivery state"))?
            .to_string();
        let n = states.get(&key).and_then(Value::as_i64).unwrap_or(0);
        states.insert(key, json!(n + 1));
    }
    let measured = results
        .iter()
        .filter(|r| py::truthy(&r["complete"]))
        .count();
    let scored = results
        .iter()
        .filter(|r| !r["squared_error"].is_null())
        .count();
    Ok(json!({
        "project": project, "started": items.len(), "states": states, "measured": measured,
        "scored": scored, "forecasts": forecasts, "grants_execution": false,
    }))
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    require(c.role == "owner", "denied", "")?;
    if op == "effort.report" {
        let ok = a.as_object().is_some_and(|m| {
            m.contains_key("project") && m.keys().all(|k| k == "project" || k == "ticket")
        });
        require(ok, "invalid_scope", "")?;
        let project = safe_value(&a["project"])?;
        let project = at(&c.need("project", &project)?, "id")?;
        let ticket = match a.get("ticket") {
            Some(t) => Some(safe_value(t)?),
            None => None,
        };
        return report(c, &project, ticket.as_deref());
    }
    let ticket = safe_value(&get(a, "ticket")?)?;
    let t = c.need("ticket", &ticket)?;
    change(c, op, &t, a)
}
