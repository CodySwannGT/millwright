//! Port of `engine/outcome_evidence.py`: project-scoped external observations. No imported ticket,
//! grant or promotion authority. Helper-only: `metric_exchange` ingests pages, `metric_events`
//! projects facts, `metrics` checks release identities and `feedback` summarizes.

use crate::py;
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store, now, require, safe};
use rusqlite::types::ValueRef;
use serde_json::{Map, Value, json};
use std::collections::{BTreeSet, HashMap};

/// `METRICS`: name, unit and description, in Python's order.
pub const METRICS: &[(&str, &str, &str)] = &[
    (
        "release.verified",
        "fraction",
        "Independent releases with matching verification and readback, net of reversals",
    ),
    (
        "release.recovered",
        "fraction",
        "Independent releases needing unplanned recovery, including reversals",
    ),
    (
        "release.human_assisted",
        "fraction",
        "Independent releases with confirmed human help, unknown excluded",
    ),
    (
        "decision.caught",
        "fraction",
        "Defective cases blocked by the decision method",
    ),
    (
        "decision.unsafe",
        "fraction",
        "Defective cases allowed by the decision method",
    ),
    (
        "decision.wrong_hold",
        "fraction",
        "Valid cases blocked by the decision method",
    ),
    (
        "decision.deferred",
        "fraction",
        "Cases referred for investigation by the decision method",
    ),
];

/// `KINDS`: evidence kind to record kind.
pub const KINDS: &[(&str, &str)] = &[
    ("delivery", "observed_delivery"),
    ("decision", "observed_decision"),
];

fn record_kind(kind: &str) -> &'static str {
    KINDS
        .iter()
        .find(|(k, _)| *k == kind)
        .map(|(_, r)| *r)
        .unwrap_or("")
}

fn key_error() -> Error {
    Error::raised("KeyError")
}

fn item<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    match d {
        Value::Object(m) => m.get(key).ok_or_else(key_error),
        _ => Err(Error::raised("TypeError")),
    }
}

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn storage(e: rusqlite::Error) -> Error {
    Error::new("storage", e.to_string())
}

fn hex(s: &str, n: usize) -> bool {
    s.len() == n
        && s.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// `isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value)`.
pub fn fingerprint(value: &Value) -> bool {
    value.as_str().is_some_and(|s| hex(s, 64))
}

/// `core.safe(value)` as a condition inside `require(... and safe(x) ...)`: raises `invalid_id`.
fn safe_value(v: &Value) -> Result<bool, Error> {
    match v {
        Value::String(s) => safe(s).map(|_| true),
        _ => Err(Error::new("invalid_id", "")),
    }
}

fn keys_are(row: &Value, keys: &[&str]) -> bool {
    row.as_object()
        .is_some_and(|m| m.len() == keys.len() && keys.iter().all(|k| m.contains_key(*k)))
}

fn one_of(v: &Value, options: &[&str]) -> bool {
    v.as_str().is_some_and(|s| options.contains(&s))
}

pub fn delivery(row: &Value) -> Result<Value, Error> {
    let ok = keys_are(
        row,
        &[
            "work", "release", "verify", "readback", "recovery", "actor", "human", "cause", "state",
        ],
    ) && fingerprint(&row["work"])
        && safe_value(&row["release"])?
        && one_of(&row["state"], &["delivered", "reversed"]);
    require(ok, "invalid_delivery", "")?;
    let (v, r) = (&row["verify"], &row["readback"]);
    for receipt in [v, r] {
        let ok = keys_are(receipt, &["tree", "artifact", "proof"])
            && receipt["tree"]
                .as_str()
                .is_some_and(|t| hex(t, 40) || hex(t, 64))
            && fingerprint(&receipt["artifact"])
            && fingerprint(&receipt["proof"]);
        require(ok, "invalid_delivery", "")?;
    }
    require(
        py::eq(&v["tree"], &r["tree"])
            && py::eq(&v["artifact"], &r["artifact"])
            && !py::eq(&v["proof"], &r["proof"]),
        "unmatched_delivery",
        "",
    )?;
    let (recovered, actor, cause) = (&row["recovery"], &row["actor"], &row["cause"]);
    require(
        (row["human"].is_boolean() || row["human"].is_null())
            && (recovered.is_boolean() || recovered.is_null()),
        "invalid_assistance",
        "",
    )?;
    require(
        row["state"] != "reversed" || recovered == &json!(true),
        "reversal_requires_recovery",
        "",
    )?;
    if py::truthy(recovered) {
        let ok = one_of(actor, &["agent", "human", "unknown"])
            && safe_value(cause)?
            && (actor != "human" || row["human"] == json!(true));
        require(ok, "invalid_assistance", "")?;
    } else {
        require(actor.is_null() && cause.is_null(), "invalid_assistance", "")?;
    }
    Ok(row["work"].clone())
}

pub fn decision(row: &Value) -> Result<Value, Error> {
    let ok = keys_are(
        row,
        &["study", "design", "case", "truth", "baseline", "candidate"],
    ) && safe_value(&row["study"])?
        && fingerprint(&row["case"])
        && one_of(&row["design"], &["agent", "control"])
        && one_of(&row["truth"], &["defective", "valid"])
        && ["baseline", "candidate"]
            .iter()
            .all(|k| one_of(&row[*k], &["allow", "block", "investigate"]));
    require(ok, "invalid_decision", "")?;
    Ok(json!([row["study"], row["case"]]))
}

/// One parsed evidence item: kind, time, proof, superseded proof, identity and remaining fields.
pub struct Parsed {
    pub kind: String,
    pub at: i64,
    pub proof: Value,
    pub prior: Value,
    pub identity: Value,
    pub data: Value,
}

pub fn parse(entry: &Value, stamp: &Value) -> Result<Parsed, Error> {
    require(entry.is_object(), "invalid_evidence", "")?;
    let mut data = entry.as_object().cloned().unwrap_or_default();
    let mut pop = |k: &str| data.shift_remove(k).unwrap_or(Value::Null);
    let (kind, at, proof) = (pop("kind"), pop("at"), pop("proof"));
    let prior = pop("supersedes");
    let at_ok = matches!(&at, Value::Number(n) if n.is_i64() || n.is_u64());
    let ok = one_of(&kind, &["delivery", "decision"])
        && at_ok
        && py::cmp(&json!(0), &at) == Some(std::cmp::Ordering::Less)
        && match py::cmp(&at, stamp) {
            Some(o) => o != std::cmp::Ordering::Greater,
            None => return Err(Error::raised("TypeError")),
        }
        && fingerprint(&proof)
        && (prior.is_null() || fingerprint(&prior));
    require(ok, "invalid_evidence", "")?;
    let data = Value::Object(data);
    let kind = kind.as_str().unwrap_or_default().to_string();
    let identity = if kind == "delivery" {
        delivery(&data)?
    } else {
        decision(&data)?
    };
    let at = at
        .as_i64()
        .ok_or_else(|| Error::new(FALLBACK, "time beyond 64 bits"))?;
    Ok(Parsed {
        kind,
        at,
        proof,
        prior,
        identity,
        data,
    })
}

/// The exchange has checked the signer, scope, recipient and page sequence.
pub fn ingest(c: &mut Store, page: &Value, reference: &Value) -> Result<Value, Error> {
    let (project, peer) = (item(page, "project")?, item(page, "producer")?);
    let events = item(page, "events")?
        .as_array()
        .ok_or_else(|| Error::raised("TypeError"))?;
    require(events.len() <= 100, "evidence_page_size", "")?;
    let mut accepted = 0usize;
    for entry in events {
        let p = parse(entry, item(page, "at")?)?;
        let key = dig(&json!([project, p.identity]))?;
        let record = record_kind(&p.kind);
        let old = c.get(record, &key)?.filter(py::truthy);
        if p.kind == "delivery" && old.is_none() {
            let (project_text, release) = match (project, &p.data["release"]) {
                (Value::String(a), Value::String(b)) => (a.clone(), b.clone()),
                _ => return Err(Error::new(FALLBACK, "non-text binding")),
            };
            let claimed = c
                .db()
                .prepare(
                    "SELECT 1 FROM records WHERE kind=? AND json_extract(data,'$.project')=?
                   AND json_extract(data,'$.release')=? LIMIT 1",
                )
                .and_then(|mut s| s.exists((record, project_text, release)))
                .map_err(storage)?;
            require(!claimed, "duplicate_release", "")?;
        }
        let body = py::merge(
            &p.data,
            json!({"project": project, "producer": peer, "proof": p.proof, "at": p.at}),
        );
        if let Some(old) = &old {
            let mut same = true;
            for (k, v) in body.as_object().into_iter().flatten() {
                if !py::eq(item(old, k)?, v) {
                    same = false;
                    break;
                }
            }
            if same {
                continue;
            }
        }
        let ok = match &old {
            None => p.prior.is_null(),
            Some(old) => {
                py::eq(item(old, "producer")?, peer)
                    && py::eq(item(old, "at")?, &json!(p.at))
                    && py::eq(&p.prior, item(old, "proof")?)
                    && !py::eq(item(old, "proof")?, &p.proof)
            }
        };
        require(ok, "evidence_conflict", "")?;
        if let Some(old) = &old {
            if p.kind == "delivery" {
                let mut ok = item(old, "state")? != "reversed";
                if ok {
                    for k in ["release", "verify", "readback"] {
                        if !py::eq(item(old, k)?, item(&p.data, k)?) {
                            ok = false;
                            break;
                        }
                    }
                }
                require(ok, "delivery_changed", "")?;
            } else {
                require(
                    py::eq(item(old, "design")?, item(&p.data, "design")?)
                        && py::eq(item(old, "truth")?, item(&p.data, "truth")?),
                    "changed_cohort",
                    "",
                )?;
            }
        }
        let saved = py::merge(&body, json!({ "envelope": reference }));
        c.put(record, &key, saved.as_object().unwrap_or(&Map::new()), None)?;
        accepted += 1;
    }
    Ok(
        json!({"accepted": accepted, "duplicates": events.len() - accepted, "expired": 0,
              "complete": item(page, "complete")?}),
    )
}

/// The measurement view of one stored evidence event (`metric_events._Event`).
pub trait Event {
    fn kind(&self) -> &str;
    fn id(&self) -> Value;
    fn body(&self) -> &Value;
    /// `event.fact(metric, amount, at=at, key=key, **tags)`, with `tags` in keyword order.
    fn fact(
        &self,
        metric: &str,
        amount: Value,
        at: Value,
        key: Option<Value>,
        tags: Vec<(String, Value)>,
    ) -> Result<Value, Error>;
}

/// `int(flag)` for a stored flag, or None.
fn flag_amount(flag: &Value) -> Result<Value, Error> {
    match flag {
        Value::Null => Ok(Value::Null),
        Value::Bool(b) => Ok(json!(i64::from(*b))),
        Value::Number(n) if n.is_i64() || n.is_u64() => Ok(flag.clone()),
        _ => Err(Error::new(FALLBACK, "non-boolean flag")),
    }
}

/// `facts(event)`: every fact the event yields, in order.
pub fn facts(event: &dyn Event) -> Result<Vec<Value>, Error> {
    let entry = event.body();
    let mut tags = vec![
        ("proof".to_string(), item(entry, "proof")?.clone()),
        ("provider".to_string(), item(entry, "producer")?.clone()),
    ];
    let at = item(entry, "at")?.clone();
    let mut out = Vec::new();
    if event.kind() == record_kind("delivery") {
        tags.push(("release".into(), item(entry, "release")?.clone()));
        tags.push(("tree".into(), item(item(entry, "verify")?, "tree")?.clone()));
        tags.push(("actor".into(), item(entry, "actor")?.clone()));
        tags.push(("cause".into(), item(entry, "cause")?.clone()));
        let verified = json!(item(entry, "state")? == "delivered");
        for (key, flag) in [
            ("verified", verified),
            ("recovered", item(entry, "recovery")?.clone()),
            ("human_assisted", item(entry, "human")?.clone()),
        ] {
            out.push(event.fact(
                &format!("release.{key}"),
                flag_amount(&flag)?,
                at.clone(),
                None,
                tags.clone(),
            )?);
        }
    } else {
        let mut cohort = Vec::new();
        for k in ["design", "truth", "baseline", "candidate"] {
            cohort.push(item(entry, k)?.clone());
        }
        let cohort = dig(&Value::Array(cohort))?;
        tags.push(("trial".into(), item(entry, "study")?.clone()));
        tags.push(("method".into(), item(entry, "design")?.clone()));
        tags.push(("case".into(), item(entry, "case")?.clone()));
        tags.push(("cohort".into(), json!(cohort)));
        for arm in ["baseline", "candidate"] {
            let values = grades(entry, arm)?;
            // Exchange identity even outside the denominator. Otherwise opposite labels on two
            // hosts can appear to be two clean, disjoint samples.
            for metric in ["deferred", "caught", "unsafe", "wrong_hold"] {
                let amount = match values.get(metric) {
                    Some(v) => json!(i64::from(v == &json!(true))),
                    None => Value::Null,
                };
                let state = if amount.is_null() {
                    json!("outside_cohort")
                } else {
                    Value::Null
                };
                let mut all = vec![
                    ("role".to_string(), json!(arm)),
                    ("state".to_string(), state),
                ];
                all.extend(tags.iter().cloned());
                out.push(event.fact(
                    &format!("decision.{metric}"),
                    amount,
                    at.clone(),
                    Some(json!([event.id(), arm])),
                    all,
                )?);
            }
        }
    }
    Ok(out)
}

/// A dict key for a SQLite value, with Python's equal-hash rule for 1 and 1.0.
fn alias_key(v: &ValueRef) -> String {
    match v {
        ValueRef::Integer(i) => format!("n:{i}"),
        ValueRef::Real(f) if f.fract() == 0.0 && f.abs() < 9.0e15 => format!("n:{}", *f as i64),
        ValueRef::Real(f) => format!("f:{}", py::float_repr(*f)),
        ValueRef::Text(t) => format!("s:{}", String::from_utf8_lossy(t)),
        ValueRef::Blob(b) => format!("b:{}", String::from_utf8_lossy(b)),
        ValueRef::Null => "none".into(),
    }
}

fn sql_value(v: &ValueRef) -> Value {
    match v {
        ValueRef::Integer(i) => json!(i),
        ValueRef::Real(f) => json!(f),
        ValueRef::Text(t) => json!(String::from_utf8_lossy(t)),
        ValueRef::Blob(b) => json!(String::from_utf8_lossy(b)),
        ValueRef::Null => Value::Null,
    }
}

/// A release can correspond to only one work identity, even across time slices. `unique` holds
/// the candidate fact references; returns the conflicting ones among them and whether the scan
/// stopped at its limit.
pub fn release_conflicts(
    db: &rusqlite::Connection,
    project: &str,
    metric: &str,
    origins: &Value,
    unique: &[String],
) -> Result<(BTreeSet<String>, bool), Error> {
    // Local release labels are hashed on export. Incoming labels are already opaque.
    let mut aliases: HashMap<String, String> = HashMap::new();
    let mut conflicts: BTreeSet<String> = BTreeSet::new();
    let mut stmt = db
        .prepare(
            "SELECT ref,origin,json_extract(tags,'$.release') AS label FROM facts
           WHERE project=? AND metric=? AND origin IN (SELECT value FROM json_each(?)) LIMIT 10001",
        )
        .map_err(storage)?;
    let mut rows = stmt
        .query((project, metric, py::dumps(origins, &py::Dumps::default())))
        .map_err(storage)?;
    let mut i = 0usize;
    while let Some(row) = rows.next().map_err(storage)? {
        if i == 10000 {
            return Ok((unique.iter().cloned().collect(), true));
        }
        i += 1;
        let reference: String = match row.get_ref(0).map_err(storage)? {
            ValueRef::Text(t) => String::from_utf8_lossy(t).into_owned(),
            _ => return Err(Error::new(FALLBACK, "non-text fact reference")),
        };
        let origin = sql_value(&row.get_ref(1).map_err(storage)?);
        let label = row.get_ref(2).map_err(storage)?;
        if !py::truthy(&sql_value(&label)) {
            conflicts.insert(reference);
            continue;
        }
        let alias = if py::truthy(&origin) {
            alias_key(&label)
        } else {
            format!(
                "s:{}",
                dig(&json!([project, "release", sql_value(&label)]))?
            )
        };
        let other = aliases.entry(alias).or_insert_with(|| reference.clone());
        if *other != reference {
            conflicts.insert(reference);
            conflicts.insert(other.clone());
        }
    }
    let wanted: BTreeSet<&String> = unique.iter().collect();
    Ok((
        conflicts
            .into_iter()
            .filter(|r| wanted.contains(r))
            .collect(),
        false,
    ))
}

/// The decision method's grades for one arm, in Python's key order.
pub fn grades(row: &Value, arm: &str) -> Result<Map<String, Value>, Error> {
    let action = item(row, arm)?;
    let mut flags = Map::new();
    flags.insert("deferred".into(), json!(action == "investigate"));
    if item(row, "truth")? == "defective" {
        flags.insert("caught".into(), json!(action == "block"));
        flags.insert("unsafe".into(), json!(action == "allow"));
    } else {
        flags.insert("wrong_hold".into(), json!(action == "block"));
    }
    Ok(flags)
}

/// `Counter.update(mapping)`: an empty counter takes the values as they are (dict.update);
/// otherwise each value is added to the existing count.
fn counter_update(
    counter: &mut Map<String, Value>,
    values: &Map<String, Value>,
) -> Result<(), Error> {
    if counter.is_empty() {
        for (k, v) in values {
            counter.insert(k.clone(), v.clone());
        }
        return Ok(());
    }
    for (k, v) in values {
        let old = counter.get(k).cloned().unwrap_or(json!(0));
        counter.insert(k.clone(), add(v, &old)?);
    }
    Ok(())
}

/// `a + b` for ints and bools.
fn add(a: &Value, b: &Value) -> Result<Value, Error> {
    let n = |v: &Value| match v {
        Value::Bool(x) => Ok(i64::from(*x)),
        Value::Number(n) if n.is_i64() => Ok(n.as_i64().unwrap_or_default()),
        _ => Err(Error::new(FALLBACK, "counter value outside integers")),
    };
    Ok(json!(n(a)? + n(b)?))
}

/// `counter[key] += amount` (a missing key counts as 0).
fn counter_add(counter: &mut Map<String, Value>, key: &str, amount: &Value) -> Result<(), Error> {
    let old = counter.get(key).cloned().unwrap_or(json!(0));
    counter.insert(key.to_string(), add(&old, amount)?);
    Ok(())
}

/// Bound each family separately. Revoked producers cannot establish present readiness.
pub fn summary(
    c: &mut Store,
    project: &str,
    since: i64,
    native: Option<Vec<Value>>,
) -> Result<Value, Error> {
    let mut pins: Map<String, Value> = Map::new();
    for p in c.all("metric_peer")? {
        if item(&p, "source")? == "evidence"
            && item(&p, "project")? == project
            && py::truthy(item(&p, "enabled")?)
        {
            let peer = match item(&p, "peer")? {
                Value::String(s) => s.clone(),
                _ => return Err(Error::new(FALLBACK, "non-text peer")),
            };
            pins.insert(peer, p);
        }
    }
    let mut current: BTreeSet<String> = BTreeSet::new();
    let at = now();
    for (k, p) in &pins {
        if py::truthy(p.get("complete").unwrap_or(&Value::Null)) {
            let (o, f) = (item(p, "observed")?, item(p, "freshness")?);
            match (o.as_i64(), f.as_i64()) {
                (Some(o), Some(f)) if o + f >= at => {
                    current.insert(k.clone());
                }
                (Some(_), Some(_)) => {}
                _ => return Err(Error::new(FALLBACK, "peer times outside integers")),
            }
        }
    }
    let mut truncated: Vec<&str> = Vec::new();
    let peers = py::dumps(
        &Value::Array(pins.keys().map(|k| json!(k)).collect()),
        &py::Dumps::default(),
    );
    let mut observed = |c: &Store, kind: &'static str| -> Result<Vec<Value>, Error> {
        if pins.is_empty() {
            return Ok(Vec::new());
        }
        let mut stmt = c
            .db()
            .prepare(
                "SELECT data FROM records WHERE kind=? AND json_extract(data,'$.project')=?
                AND json_extract(data,'$.producer') IN (SELECT value FROM json_each(?))
                AND json_extract(data,'$.at')>=? ORDER BY json_extract(data,'$.at') DESC, rowid DESC LIMIT 501",
            )
            .map_err(storage)?;
        let texts: Vec<String> = stmt
            .query_map((record_kind(kind), project, &peers, since), |r| r.get(0))
            .map_err(storage)?
            .collect::<Result<_, _>>()
            .map_err(storage)?;
        if texts.len() > 500 {
            truncated.push(kind);
        }
        texts
            .iter()
            .take(500)
            .map(|t| mw_store::stored(t))
            .collect()
    };
    let rows = observed(c, "delivery")?;
    let delivered: Vec<&Value> = rows.iter().filter(|r| r["state"] == "delivered").collect();
    for r in &rows {
        item(r, "state")?;
        item(r, "recovery")?;
        item(r, "human")?;
    }
    let known: Vec<&Value> = rows.iter().filter(|r| !r["recovery"].is_null()).collect();
    let recovered: Vec<&Value> = known
        .iter()
        .copied()
        .filter(|r| py::truthy(&r["recovery"]))
        .collect();
    let human: Vec<&Value> = rows.iter().filter(|r| !r["human"].is_null()).collect();
    let native = match native {
        Some(n) => n,
        None if !delivered.is_empty() => {
            let mut ids = Vec::new();
            for t in c.all("ticket")? {
                if item(&t, "project")? == project {
                    ids.push(item(&t, "id")?.clone());
                }
            }
            ids
        }
        None => Vec::new(),
    };
    let mut local: BTreeSet<String> = BTreeSet::new();
    for ticket in native {
        local.insert(dig(&json!([project, ticket]))?);
    }
    let in_current = |r: &Value| -> Result<bool, Error> {
        Ok(item(r, "producer")?
            .as_str()
            .is_some_and(|p| current.contains(p)))
    };
    let mut distinct = 0usize;
    let mut current_verified = 0usize;
    for r in &delivered {
        let here = in_current(r)?;
        current_verified += usize::from(here);
        if here && !item(r, "work")?.as_str().is_some_and(|w| local.contains(w)) {
            distinct += 1;
        }
    }
    let mut actors: Map<String, Value> = Map::new();
    let mut causes: Vec<(String, i64)> = Vec::new();
    for r in &recovered {
        let actor = item(r, "actor")?
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "non-text actor"))?;
        counter_add(&mut actors, actor, &json!(1))?;
        let cause = item(r, "cause")?
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "non-text cause"))?;
        match causes.iter_mut().find(|(k, _)| k == cause) {
            Some((_, n)) => *n += 1,
            None => causes.push((cause.to_string(), 1)),
        }
    }
    // Counter.most_common(10): by count, ties in first-seen order.
    causes.sort_by_key(|a| std::cmp::Reverse(a.1));
    causes.truncate(10);
    let causes: Map<String, Value> = causes.into_iter().map(|(k, n)| (k, json!(n))).collect();
    let human_assisted = if human.is_empty() {
        Value::Null
    } else {
        let mut total = json!(0);
        for r in &human {
            total = add(&total, &r["human"])?;
        }
        total
    };
    let releases = json!({
        "additional_verified": distinct, "observed": rows.len(), "verified": delivered.len(),
        "reversed": rows.len() - delivered.len(), "current_verified": current_verified,
        "recovered": recovered.len(), "recovery_unknown": rows.len() - known.len(),
        "recovery_fraction": if known.is_empty() { Value::Null }
            else { json!(recovered.len() as f64 / known.len() as f64) },
        "actors": actors, "causes": causes, "human_assisted": human_assisted,
        "human_unknown": rows.len() - human.len(),
    });
    let mut studies: Vec<(Value, Map<String, Value>)> = Vec::new();
    for entry in observed(c, "decision")? {
        let key = json!([
            item(&entry, "producer")?,
            item(&entry, "study")?,
            item(&entry, "design")?
        ]);
        let index = match studies.iter().position(|(k, _)| py::eq(k, &key)) {
            Some(i) => i,
            None => {
                let trial = json!({"producer": key[0], "study": key[1], "design": key[2],
                                   "defective": 0, "valid": 0, "baseline": {}, "candidate": {}});
                studies.push((key.clone(), trial.as_object().cloned().unwrap_or_default()));
                studies.len() - 1
            }
        };
        let here = in_current(&entry)?;
        let trial = &mut studies[index].1;
        let truth = item(&entry, "truth")?
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "non-text truth"))?
            .to_string();
        let old = trial.get(&truth).cloned().ok_or_else(key_error)?;
        trial.insert(truth.clone(), add(&old, &json!(1))?);
        trial.insert("current".into(), json!(here));
        for arm in ["baseline", "candidate"] {
            let grades = grades(&entry, arm)?;
            let counter = trial
                .get_mut(arm)
                .and_then(Value::as_object_mut)
                .ok_or_else(|| Error::raised("TypeError"))?;
            counter_update(counter, &grades)?;
            let action = item(&entry, arm)?;
            counter_add(
                counter,
                &format!("deferred_{truth}"),
                &json!(action == "investigate"),
            )?;
            if truth == "valid" {
                counter_add(counter, "allowed_valid", &json!(action == "allow"))?;
            }
        }
    }
    let n = studies.len();
    let shown: Vec<Value> = studies
        .into_iter()
        .take(20)
        .map(|(_, t)| Value::Object(t))
        .collect();
    Ok(json!({
        "deliveries": releases, "studies": shown, "omitted_studies": n.saturating_sub(20),
        "truncated": truncated, "incomplete_sources": pins.len() - current.len(),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn h(c: char, n: usize) -> String {
        c.to_string().repeat(n)
    }

    fn delivery_row() -> Value {
        json!({"work": h('a', 64), "release": "r1",
               "verify": {"tree": h('b', 40), "artifact": h('c', 64), "proof": h('d', 64)},
               "readback": {"tree": h('b', 40), "artifact": h('c', 64), "proof": h('e', 64)},
               "recovery": null, "actor": null, "human": null, "cause": null, "state": "delivered"})
    }

    /// Outcomes produced by `outcome_evidence.delivery(...)` in Python 3.14.
    #[test]
    fn delivery_matches_python() {
        let base = delivery_row();
        let with = |updates: Value| py::merge(&base, updates);
        let cases: Vec<(Value, Result<Value, &str>)> = vec![
            (base.clone(), Ok(json!(h('a', 64)))),
            (
                with(json!({"state": "reversed"})),
                Err("reversal_requires_recovery"),
            ),
            (
                with(
                    json!({"state": "reversed", "recovery": true, "actor": "agent", "cause": "rollback"}),
                ),
                Ok(json!(h('a', 64))),
            ),
            (
                with(json!({"recovery": true, "actor": "human", "cause": "x", "human": false})),
                Err("invalid_assistance"),
            ),
            (
                with(json!({"recovery": true, "actor": "human", "cause": "x", "human": true})),
                Ok(json!(h('a', 64))),
            ),
            (
                with(json!({"recovery": true, "actor": "robot", "cause": "x"})),
                Err("invalid_assistance"),
            ),
            (
                with(json!({"recovery": true, "actor": "agent", "cause": "../x"})),
                Err("invalid_id"),
            ),
            (
                with(json!({"recovery": false, "actor": "agent"})),
                Err("invalid_assistance"),
            ),
            (with(json!({"human": 1})), Err("invalid_assistance")),
            (with(json!({"release": "bad/release"})), Err("invalid_id")),
            (with(json!({"work": "x"})), Err("invalid_delivery")),
            (with(json!({"state": "lost"})), Err("invalid_delivery")),
            (with(json!({"extra": 1})), Err("invalid_delivery")),
            (
                with(
                    json!({"readback": {"tree": h('b', 40), "artifact": h('c', 64), "proof": h('d', 64)}}),
                ),
                Err("unmatched_delivery"),
            ),
            (
                with(
                    json!({"readback": {"tree": h('f', 64), "artifact": h('c', 64), "proof": h('e', 64)}}),
                ),
                Err("unmatched_delivery"),
            ),
            (
                with(
                    json!({"verify": {"tree": h('b', 41), "artifact": h('c', 64), "proof": h('d', 64)}}),
                ),
                Err("invalid_delivery"),
            ),
            (with(json!({"verify": []})), Err("invalid_delivery")),
        ];
        for (row, want) in cases {
            let got = delivery(&row).map_err(|e| e.code);
            assert_eq!(got, want.map_err(String::from), "{row}");
        }
    }

    /// Outcomes produced by `outcome_evidence.decision(...)` and `parse(...)` in Python 3.14.
    #[test]
    fn decision_and_parse_match_python() {
        let row = json!({"study": "s1", "design": "agent", "case": h('a', 64), "truth": "valid",
                         "baseline": "allow", "candidate": "block"});
        assert_eq!(decision(&row).unwrap(), json!(["s1", h('a', 64)]));
        for (updates, code) in [
            (json!({"design": "other"}), "invalid_decision"),
            (json!({"truth": "maybe"}), "invalid_decision"),
            (json!({"candidate": "skip"}), "invalid_decision"),
            (json!({"case": "A".repeat(64)}), "invalid_decision"),
            (json!({"study": ".."}), "invalid_id"),
        ] {
            assert_eq!(decision(&py::merge(&row, updates)).unwrap_err().code, code);
        }
        let item = py::merge(
            &row,
            json!({"kind": "decision", "at": 100, "proof": h('9', 64)}),
        );
        let p = parse(&item, &json!(100)).unwrap();
        assert_eq!((p.kind.as_str(), p.at), ("decision", 100));
        assert_eq!(p.data, row);
        assert_eq!(p.prior, Value::Null);
        for (updates, stamp) in [
            (json!({"at": 101}), json!(100)),
            (json!({"at": 0}), json!(100)),
            (json!({"at": 50.0}), json!(100)),
            (json!({"at": true}), json!(100)),
            (json!({"kind": "other"}), json!(100)),
            (json!({"proof": "x"}), json!(100)),
            (json!({"supersedes": "x"}), json!(100)),
        ] {
            assert_eq!(
                parse(&py::merge(&item, updates.clone()), &stamp)
                    .err()
                    .map(|e| e.code),
                Some("invalid_evidence".to_string()),
                "{updates}"
            );
        }
        assert_eq!(
            parse(&json!([]), &json!(1)).err().map(|e| e.code),
            Some("invalid_evidence".to_string())
        );
    }

    /// `outcome_evidence.grades(...)` in Python 3.14, keys in order.
    #[test]
    fn grades_match_python() {
        let row = json!({"truth": "defective", "baseline": "allow", "candidate": "investigate"});
        assert_eq!(
            Value::Object(grades(&row, "baseline").unwrap()),
            json!({"deferred": false, "caught": false, "unsafe": true})
        );
        let valid = json!({"truth": "valid", "baseline": "block"});
        assert_eq!(
            serde_json::to_string(&grades(&valid, "baseline").unwrap()).unwrap(),
            r#"{"deferred":false,"wrong_hold":true}"#
        );
    }

    /// `Counter.update` keeps bools on an empty counter and adds afterwards (Python 3.14).
    #[test]
    fn counter_update_matches_python() {
        let mut counter = Map::new();
        let first = grades(
            &json!({"truth": "defective", "baseline": "block"}),
            "baseline",
        )
        .unwrap();
        counter_update(&mut counter, &first).unwrap();
        counter_add(&mut counter, "deferred_defective", &json!(false)).unwrap();
        assert_eq!(
            serde_json::to_string(&counter).unwrap(),
            r#"{"deferred":false,"caught":true,"unsafe":false,"deferred_defective":0}"#
        );
        let second = grades(&json!({"truth": "valid", "baseline": "block"}), "baseline").unwrap();
        counter_update(&mut counter, &second).unwrap();
        assert_eq!(
            serde_json::to_string(&counter).unwrap(),
            r#"{"deferred":0,"caught":true,"unsafe":false,"deferred_defective":0,"wrong_hold":1}"#
        );
    }

    struct Mock {
        kind: &'static str,
        body: Value,
    }

    impl Event for Mock {
        fn kind(&self) -> &str {
            self.kind
        }
        fn id(&self) -> Value {
            json!("ev-1")
        }
        fn body(&self) -> &Value {
            &self.body
        }
        fn fact(
            &self,
            metric: &str,
            amount: Value,
            at: Value,
            key: Option<Value>,
            tags: Vec<(String, Value)>,
        ) -> Result<Value, Error> {
            let tags: Vec<Value> = tags.into_iter().map(|(k, v)| json!([k, v])).collect();
            Ok(json!({"metric": metric, "amount": amount, "at": at, "key": key, "tags": tags}))
        }
    }

    /// `outcome_evidence.facts(event)` in Python 3.14 with an event whose `fact` records its
    /// arguments (keyword tags in order).
    #[test]
    fn facts_match_python() {
        let delivery = json!({"proof": h('1', 64), "producer": "peerA", "release": "r1",
            "verify": {"tree": h('b', 40)}, "actor": "agent", "cause": "rollback",
            "state": "reversed", "recovery": true, "human": null, "at": 5});
        let decision = json!({"proof": h('2', 64), "producer": "peerB", "study": "s1",
            "design": "agent", "case": h('a', 64), "truth": "valid", "baseline": "block",
            "candidate": "investigate", "at": 6});
        for (kind, body, want) in [
            (
                "observed_delivery",
                delivery,
                r#"[{"metric":"release.verified","amount":0,"at":5,"key":null,"tags":[["proof","1111111111111111111111111111111111111111111111111111111111111111"],["provider","peerA"],["release","r1"],["tree","bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"],["actor","agent"],["cause","rollback"]]},{"metric":"release.recovered","amount":1,"at":5,"key":null,"tags":[["proof","1111111111111111111111111111111111111111111111111111111111111111"],["provider","peerA"],["release","r1"],["tree","bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"],["actor","agent"],["cause","rollback"]]},{"metric":"release.human_assisted","amount":null,"at":5,"key":null,"tags":[["proof","1111111111111111111111111111111111111111111111111111111111111111"],["provider","peerA"],["release","r1"],["tree","bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"],["actor","agent"],["cause","rollback"]]}]"#,
            ),
            (
                "observed_decision",
                decision,
                r#"[{"metric":"decision.deferred","amount":0,"at":6,"key":["ev-1","baseline"],"tags":[["role","baseline"],["state",null],["proof","2222222222222222222222222222222222222222222222222222222222222222"],["provider","peerB"],["trial","s1"],["method","agent"],["case","aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],["cohort","5e84ce830d49ae14a5cbb86eb6149be3fc06f233cbc0716c7d1215deb6b79098"]]},{"metric":"decision.caught","amount":null,"at":6,"key":["ev-1","baseline"],"tags":[["role","baseline"],["state","outside_cohort"],["proof","2222222222222222222222222222222222222222222222222222222222222222"],["provider","peerB"],["trial","s1"],["method","agent"],["case","aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],["cohort","5e84ce830d49ae14a5cbb86eb6149be3fc06f233cbc0716c7d1215deb6b79098"]]},{"metric":"decision.unsafe","amount":null,"at":6,"key":["ev-1","baseline"],"tags":[["role","baseline"],["state","outside_cohort"],["proof","2222222222222222222222222222222222222222222222222222222222222222"],["provider","peerB"],["trial","s1"],["method","agent"],["case","aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],["cohort","5e84ce830d49ae14a5cbb86eb6149be3fc06f233cbc0716c7d1215deb6b79098"]]},{"metric":"decision.wrong_hold","amount":1,"at":6,"key":["ev-1","baseline"],"tags":[["role","baseline"],["state",null],["proof","2222222222222222222222222222222222222222222222222222222222222222"],["provider","peerB"],["trial","s1"],["method","agent"],["case","aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],["cohort","5e84ce830d49ae14a5cbb86eb6149be3fc06f233cbc0716c7d1215deb6b79098"]]},{"metric":"decision.deferred","amount":1,"at":6,"key":["ev-1","candidate"],"tags":[["role","candidate"],["state",null],["proof","2222222222222222222222222222222222222222222222222222222222222222"],["provider","peerB"],["trial","s1"],["method","agent"],["case","aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],["cohort","5e84ce830d49ae14a5cbb86eb6149be3fc06f233cbc0716c7d1215deb6b79098"]]},{"metric":"decision.caught","amount":null,"at":6,"key":["ev-1","candidate"],"tags":[["role","candidate"],["state","outside_cohort"],["proof","2222222222222222222222222222222222222222222222222222222222222222"],["provider","peerB"],["trial","s1"],["method","agent"],["case","aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],["cohort","5e84ce830d49ae14a5cbb86eb6149be3fc06f233cbc0716c7d1215deb6b79098"]]},{"metric":"decision.unsafe","amount":null,"at":6,"key":["ev-1","candidate"],"tags":[["role","candidate"],["state","outside_cohort"],["proof","2222222222222222222222222222222222222222222222222222222222222222"],["provider","peerB"],["trial","s1"],["method","agent"],["case","aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],["cohort","5e84ce830d49ae14a5cbb86eb6149be3fc06f233cbc0716c7d1215deb6b79098"]]},{"metric":"decision.wrong_hold","amount":0,"at":6,"key":["ev-1","candidate"],"tags":[["role","candidate"],["state",null],["proof","2222222222222222222222222222222222222222222222222222222222222222"],["provider","peerB"],["trial","s1"],["method","agent"],["case","aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],["cohort","5e84ce830d49ae14a5cbb86eb6149be3fc06f233cbc0716c7d1215deb6b79098"]]}]"#,
            ),
        ] {
            let got = facts(&Mock { kind, body }).unwrap();
            assert_eq!(serde_json::to_string(&got).unwrap(), want, "{kind}");
        }
    }
}
