//! Port of `engine/friction.py`: advisory scheduler observations. No admission, policy or routing
//! authority. Owns `friction.review`; `observe` (called by the scheduler in `work.py`) and `report`
//! (called by `guidance.py`) are ported here for their callers.

use super::Owner;
use crate::py;
use mw_core::{digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, now, require, safe};
use serde_json::{Map, Value, json};
use std::collections::BTreeSet;

pub const OWNER: Owner = Owner {
    module: "friction",
    ops: &["friction.review"],
    calls: &[],
    handle,
};

const QUEUE: &[&str] = &["submitted", "ready", "repair", "refined"];
const HISTORY: usize = 16;
const TICKETS: i64 = 512;
const SAMPLES: usize = 64;

/// Never put ticket-supplied fragments or unrecognized strings in telemetry.
const CATEGORIES: &[(&str, &[&str])] = &[
    (
        "authorization",
        &[
            "authorization",
            "scope_denied",
            "profile_denied",
            "controller_advice_only",
            "start_waiting",
            "start_outside",
            "start_not_chosen",
            "start_ready_is_default",
            "start_budget",
            "start_risk",
            "start_chain",
            "prepare_not_approved",
        ],
    ),
    ("hold", &["held", "on_hold"]),
    ("inventory", &["incomplete_inventory"]),
    (
        "tracker",
        &["tracker_incomplete", "reconciliation", "start_unread"],
    ),
    (
        "requirements",
        &[
            "missing_value",
            "missing_scope",
            "missing_acceptance",
            "missing_risk",
            "unverified_acceptance",
            "source_changed",
            "invalid_scope",
            "missing_recovery",
            "missing_budget",
            "prd_revision",
            "prd_coverage",
        ],
    ),
    ("attempt_limit", &["attempt_limit"]),
    (
        "worker",
        &["revoked", "commission_required", "no_agent", "agent_stuck"],
    ),
    (
        "capacity",
        &[
            "capacity",
            "worker_busy",
            "machine_busy",
            "start_day",
            "agent_limit",
        ],
    ),
    ("verification", &["ci_backpressure"]),
];

fn key_error() -> Error {
    Error::raised("KeyError")
}

/// `d[key]` for a dict, raising KeyError (TypeError when `d` is not a dict).
fn item<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    match d {
        Value::Object(m) => m.get(key).ok_or_else(key_error),
        _ => Err(Error::raised("TypeError")),
    }
}

fn item_mut<'a>(d: &'a mut Value, key: &str) -> Result<&'a mut Value, Error> {
    match d {
        Value::Object(m) => m.get_mut(key).ok_or_else(key_error),
        _ => Err(Error::raised("TypeError")),
    }
}

fn object_mut(v: &mut Value) -> Result<&mut Map<String, Value>, Error> {
    v.as_object_mut().ok_or_else(|| Error::raised("TypeError"))
}

/// An integer this module stored itself. Anything else would need Python's arithmetic.
fn int(v: &Value) -> Result<i64, Error> {
    match v {
        Value::Number(n) if n.is_i64() => Ok(n.as_i64().unwrap_or_default()),
        Value::Bool(b) => Ok(i64::from(*b)),
        _ => Err(Error::new(
            FALLBACK,
            "friction value outside integer arithmetic",
        )),
    }
}

/// `d[key] += amount` on an integer counter.
fn add(d: &mut Value, key: &str, amount: i64) -> Result<(), Error> {
    let slot = item_mut(d, key)?;
    *slot = json!(int(slot)? + amount);
    Ok(())
}

/// `Counter[key] += amount`: a missing key counts as zero and is inserted even for zero.
fn count(group: &mut Map<String, Value>, key: &str, amount: i64) -> Result<(), Error> {
    let old = match group.get(key) {
        Some(v) => int(v)?,
        None => 0,
    };
    group.insert(key.to_string(), json!(old + amount));
    Ok(())
}

pub fn category(reason: &str) -> &'static str {
    if [
        ":unknown dependency",
        ":declined dependency",
        ":not integrated",
        ":absent from target",
    ]
    .iter()
    .any(|s| reason.ends_with(s))
    {
        return "dependency";
    }
    if reason.starts_with("decision:") || reason.starts_with("question:") {
        return "decision";
    }
    if reason.starts_with("conflict:") {
        return "conflict";
    }
    CATEGORIES
        .iter()
        .find(|(_, reasons)| reasons.contains(&reason))
        .map(|(name, _)| *name)
        .unwrap_or("other")
}

fn keys(m: &Value) -> Result<BTreeSet<String>, Error> {
    Ok(m.as_object()
        .ok_or_else(|| Error::raised("AttributeError"))?
        .keys()
        .cloned()
        .collect())
}

/// Update only on edges. One category can continue through another category's resolution.
pub fn advance(
    row: &mut Value,
    categories: &BTreeSet<String>,
    ticket_rev: &Value,
    generation: &Value,
    at: i64,
    outcome: &str,
) -> Result<bool, Error> {
    let opened = keys(item(row, "open")?)?;
    let missing = Value::Null;
    let changed = !py::eq(py::get_or(row, "ticket_rev", &missing), ticket_rev)
        || !py::eq(py::get_or(row, "generation", &missing), generation);
    if !changed && *categories == opened {
        return Ok(false);
    }
    // sorted(opened.keys() - categories)
    for code in opened.difference(categories) {
        let entry = object_mut(item_mut(row, "open")?)?
            .shift_remove(code)
            .ok_or_else(key_error)?;
        let totals = item_mut(item_mut(row, "counts")?, code)?;
        add(totals, outcome, 1)?;
        let mut elapsed = Some(at - int(item(&entry, "started")?)?);
        if elapsed.is_some_and(|e| e < 0) || !py::eq(item(&entry, "generation")?, generation) {
            elapsed = None;
            add(totals, "unmeasured", 1)?;
        } else if let Some(e) = elapsed {
            add(totals, "delay_seconds", e)?;
            add(totals, "delayed", i64::from(e > 0))?;
        }
        let ended = py::merge(
            &entry,
            json!({"ended": at, "outcome": outcome, "seconds": elapsed}),
        );
        item_mut(row, "history")?
            .as_array_mut()
            .ok_or_else(|| Error::raised("AttributeError"))?
            .push(ended);
    }
    let history = item(row, "history")?
        .as_array()
        .ok_or_else(|| Error::raised("TypeError"))?;
    let kept = history[history.len().saturating_sub(HISTORY)..].to_vec();
    row["history"] = Value::Array(kept);
    let opened = keys(item(row, "open")?)?;
    for code in categories.difference(&opened) {
        let counts = object_mut(item_mut(row, "counts")?)?;
        let totals = counts.entry(code.clone()).or_insert_with(|| {
            json!({"episodes": 0, "cleared": 0, "cancelled": 0, "departed": 0, "delay_seconds": 0,
                   "delayed": 0, "unmeasured": 0, "necessary": 0, "avoidable": 0})
        });
        add(totals, "episodes", 1)?;
        add(row, "sequence", 1)?;
        let episode = item(row, "sequence")?.clone();
        object_mut(item_mut(row, "open")?)?.insert(
            code.clone(),
            json!({"category": code, "episode": episode, "started": at, "generation": generation}),
        );
    }
    let m = object_mut(row)?;
    m.insert("ticket_rev".into(), ticket_rev.clone());
    m.insert("generation".into(), generation.clone());
    Ok(true)
}

/// Sample the scheduler's own eligibility check, never a status or explain request.
pub fn observe(c: &mut Store, t: &Value, reasons: &[String]) -> Result<(), Error> {
    let missing = Value::Null;
    let state = item(t, "state")?;
    let active = py::contains(&json!(QUEUE), state)
        && !py::truthy(py::get_or(t, "attempt", &missing))
        && !py::truthy(py::get_or(t, "external_closed", &missing));
    let key = digest(&json!([c.instance, item(t, "project")?, item(t, "id")?]))
        .map_err(|_| Error::raised("ValueError"))?;
    let row = c.get("friction", &key)?;
    let has_open = row
        .as_ref()
        .is_some_and(|r| r.get("open").is_some_and(py::truthy));
    if !active && !has_open {
        if let Some(r) = &row {
            item(r, "open")?;
        }
        return Ok(());
    }
    let system = c.need("system", "instance")?;
    if !py::truthy(item(&system, "autonomous")?) || py::truthy(item(&system, "paused")?) {
        return Ok(());
    }
    let mut row = match row {
        Some(r) => r,
        None => json!({"project": item(t, "project")?, "ticket": item(t, "id")?, "open": {},
                       "history": [], "counts": {}, "sequence": 0}),
    };
    let categories: BTreeSet<String> = if active {
        reasons.iter().map(|r| category(r).to_string()).collect()
    } else {
        BTreeSet::new()
    };
    let cancelled = py::contains(&json!(["cancelled", "rejected"]), state)
        || py::truthy(py::get_or(t, "external_closed", &missing));
    let outcome = if active {
        "cleared"
    } else if cancelled {
        "cancelled"
    } else {
        "departed"
    };
    let mut stamp = now();
    if cancelled {
        let updated = int(item(t, "updated")?)?;
        if updated < stamp {
            stamp = updated;
        }
    }
    let ticket_rev = item(t, "rev")?.clone();
    let generation = item(&system, "rev")?.clone();
    if advance(
        &mut row,
        &categories,
        &ticket_rev,
        &generation,
        stamp,
        outcome,
    )? {
        let expected = match row.get("rev") {
            Some(v) => int(v)?,
            None => 0,
        };
        let data = row.as_object().cloned().unwrap_or_default();
        c.put("friction", &key, &data, Some(expected))?;
    }
    Ok(())
}

/// Bound materialization and response size. Surface incomplete coverage explicitly.
pub fn report(c: &mut Store, project: &str) -> Result<Value, Error> {
    safe(project)?;
    let system = c.need("system", "instance")?;
    let mode = if py::truthy(item(&system, "paused")?) {
        "paused"
    } else if py::truthy(item(&system, "autonomous")?) {
        "autonomous"
    } else {
        "manual"
    };
    let texts: Vec<String> = {
        let mut stmt = c
            .db()
            .prepare(
                "SELECT data FROM records WHERE kind='friction' AND json_extract(data,'$.project')=? \
                 ORDER BY rowid DESC LIMIT ?",
            )
            .map_err(storage)?;
        let rows = stmt
            .query_map((project, TICKETS + 1), |r| r.get::<_, String>(0))
            .map_err(storage)?;
        rows.collect::<Result<_, _>>().map_err(storage)?
    };
    let sysrev = item(&system, "rev")?.clone();
    let mut groups: Map<String, Value> = Map::new();
    let (mut current, mut historical, mut affected, mut repeated, mut pending, mut total) =
        (0i64, 0i64, 0i64, 0i64, 0i64, 0i64);
    let mut samples: Vec<Value> = Vec::new();
    let at = now();
    let missing = Value::Null;
    for text in texts.iter().take(TICKETS as usize) {
        let row = mw_store::stored(text)?;
        let mut observed = mode == "autonomous" && py::eq(item(&row, "generation")?, &sysrev);
        let open_truthy = py::truthy(item(&row, "open")?);
        if open_truthy && observed {
            let ticket = match item(&row, "ticket")? {
                Value::String(s) => c.get("ticket", s)?,
                _ => return Err(Error::new(FALLBACK, "non-text ticket key")),
            };
            let rev = ticket
                .as_ref()
                .and_then(|t| t.get("rev"))
                .cloned()
                .unwrap_or(Value::Null);
            observed = py::eq(&rev, item(&row, "ticket_rev")?);
        }
        current += i64::from(open_truthy && observed);
        pending += i64::from(open_truthy && !observed);
        let counts = item(&row, "counts")?
            .as_object()
            .ok_or_else(|| Error::raised("AttributeError"))?;
        affected += i64::from(!counts.is_empty());
        historical += i64::from(py::truthy(item(&row, "history")?));
        let mut any_repeat = false;
        for v in counts.values() {
            if int(item(v, "episodes")?)? > 1 {
                any_repeat = true;
                break;
            }
        }
        repeated += i64::from(any_repeat);
        let open = item(&row, "open")?;
        for (code, counts) in counts {
            let group = groups
                .entry(code.clone())
                .or_insert_with(|| json!({}))
                .as_object_mut()
                .ok_or_else(|| Error::raised("TypeError"))?;
            // Counter.update(mapping): add each value, inserting keys in the mapping's order.
            for (k, v) in counts
                .as_object()
                .ok_or_else(|| Error::raised("TypeError"))?
            {
                count(group, k, int(v)?)?;
            }
            let episodes = int(item(counts, "episodes")?)?;
            let is_open = py::contains(open, &json!(code));
            count(group, "affected_tickets", 1)?;
            count(group, "repeated_tickets", i64::from(episodes > 1))?;
            count(group, "repeat_episodes", episodes - 1)?;
            count(group, "current_tickets", i64::from(is_open && observed))?;
            count(
                group,
                "unreviewed",
                episodes - int(item(counts, "necessary")?)? - int(item(counts, "avoidable")?)?,
            )?;
            if is_open && observed {
                let opened = item(open, code)?;
                let started = int(item(opened, "started")?)?;
                if at >= started && py::eq(item(opened, "generation")?, &sysrev) {
                    count(group, "open_age_seconds", at - started)?;
                } else {
                    count(group, "age_unknown", 1)?;
                }
            }
            count(
                group,
                "unconfirmed_tickets",
                i64::from(is_open && !observed),
            )?;
            count(
                group,
                "historical_tickets",
                i64::from(episodes > i64::from(is_open)),
            )?;
            total += episodes;
        }
        let open_items: Vec<&Value> = open
            .as_object()
            .ok_or_else(|| Error::raised("AttributeError"))?
            .values()
            .collect();
        let history = item(&row, "history")?
            .as_array()
            .ok_or_else(|| Error::raised("TypeError"))?;
        for entry in open_items.into_iter().chain(history.iter().rev()) {
            if samples.len() >= SAMPLES {
                break;
            }
            let fallback = json!(if observed { "open" } else { "unconfirmed" });
            let outcome = py::get_or(entry, "outcome", &fallback).clone();
            let started = item(entry, "started")?;
            let measurable = py::eq(item(entry, "generation")?, &sysrev) && at >= int(started)?;
            let age = if outcome == json!("open") && measurable {
                json!(at - int(started)?)
            } else {
                Value::Null
            };
            samples.push(json!({
                "id": item(&row, "id")?, "rev": item(&row, "rev")?,
                "category": item(entry, "category")?, "episode": item(entry, "episode")?,
                "started": started, "ended": py::get_or(entry, "ended", &missing),
                "outcome": outcome, "seconds": py::get_or(entry, "seconds", &missing),
                "open_age_seconds": age,
                "classification": py::get_or(entry, "classification", &missing),
            }));
        }
    }
    let n = texts.len() as i64;
    Ok(json!({
        "advisory": true, "mode": mode,
        "coverage": if mode == "autonomous" && n > 0 { "observed" } else { "unobserved" },
        "sampled_tickets": n.min(TICKETS), "truncated": n > TICKETS,
        "affected_tickets": affected, "current_tickets": current, "unconfirmed_tickets": pending,
        "historical_tickets": historical, "repeated_tickets": repeated, "by_category": groups,
        "episodes": samples, "omitted_episodes": total - samples.len() as i64,
    }))
}

fn storage(e: rusqlite::Error) -> Error {
    Error::new("storage", e.to_string())
}

/// Python's `str.strip()`: Unicode whitespace plus the ASCII separators \x1c-\x1f.
fn strip(s: &str) -> &str {
    s.trim_matches(|ch: char| ch.is_whitespace() || ('\x1c'..='\x1f').contains(&ch))
}

fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    require(c.role == "owner", "denied", "")?;
    let wanted = [
        "project",
        "id",
        "episode",
        "expected",
        "classification",
        "evidence",
    ];
    let args = a.as_object().ok_or_else(|| Error::raised("TypeError"))?;
    require(
        op == "friction.review"
            && args.len() == wanted.len()
            && wanted.iter().all(|k| args.contains_key(*k)),
        "invalid_review",
        "",
    )?;
    let (label, evidence) = (&args["classification"], &args["evidence"]);
    let ok = label
        .as_str()
        .is_some_and(|l| l == "avoidable" || l == "necessary")
        && is_int(&args["episode"])
        && is_int(&args["expected"])
        && evidence
            .as_str()
            .is_some_and(|e| !strip(e).is_empty() && e.len() <= 2048);
    require(ok, "invalid_review", "")?;
    let label = label.as_str().unwrap_or_default();
    let evidence = evidence.as_str().unwrap_or_default();
    let id = safe_value(&args["id"])?;
    let row = c.get("friction", &id)?;
    let Some(mut row) = row.filter(py::truthy) else {
        return Err(Error::new("scope", ""));
    };
    let stored_project = item(&row, "project")?.clone();
    let project = safe_value(&args["project"])?;
    require(stored_project == json!(project), "scope", "")?;
    require(
        py::eq(item(&row, "rev")?, &args["expected"]),
        "stale_revision",
        "",
    )?;
    // next(i for i in (*row["open"].values(), *row["history"]) if i["episode"] == a["episode"])
    enum Place {
        Open(String),
        History(usize),
    }
    let mut place = None;
    for (k, v) in item(&row, "open")?
        .as_object()
        .ok_or_else(|| Error::raised("AttributeError"))?
    {
        if py::eq(item(v, "episode")?, &args["episode"]) {
            place = Some(Place::Open(k.clone()));
            break;
        }
    }
    if place.is_none() {
        let history = item(&row, "history")?
            .as_array()
            .ok_or_else(|| Error::raised("TypeError"))?;
        for (i, v) in history.iter().enumerate() {
            if py::eq(item(v, "episode")?, &args["episode"]) {
                place = Some(Place::History(i));
                break;
            }
        }
    }
    let Some(place) = place else {
        return Err(Error::new("unknown_episode", ""));
    };
    let found = match &place {
        Place::Open(k) => item(item(&row, "open")?, k)?.clone(),
        Place::History(i) => row["history"][*i].clone(),
    };
    let code = match item(&found, "category")? {
        Value::String(s) => s.clone(),
        _ => return Err(key_error()),
    };
    let previous = found.get("classification").cloned();
    {
        let totals = item_mut(item_mut(&mut row, "counts")?, &code)?;
        if let Some(prev) = previous.filter(py::truthy) {
            match prev.as_str() {
                Some(p) => add(totals, p, -1)?,
                None => return Err(Error::new(FALLBACK, "unhashable classification")),
            }
        }
        add(totals, label, 1)?;
    }
    let sha = sha256_hex(strip(evidence).as_bytes());
    let target = match &place {
        Place::Open(k) => item_mut(item_mut(&mut row, "open")?, k)?,
        Place::History(i) => &mut row["history"][*i],
    };
    let target = object_mut(target)?;
    target.insert("classification".into(), json!(label));
    target.insert("evidence".into(), json!(sha));
    let episode = target.get("episode").cloned().unwrap_or(Value::Null);
    let expected = int(&args["expected"])?;
    let row_id = item(&row, "id")?.clone();
    let saved = c.put(
        "friction",
        row_id.as_str().unwrap_or_default(),
        row.as_object().ok_or_else(|| Error::raised("TypeError"))?,
        Some(expected),
    )?;
    Ok(json!({
        "id": row_id, "rev": saved["rev"], "episode": episode, "classification": label,
        "evidence_sha256": sha, "advisory": true,
    }))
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn categories_match_python() {
        // friction.category(...) vectors from Python 3.14.
        for (reason, want) in [
            ("held", "hold"),
            ("x:unknown dependency", "dependency"),
            ("decision:a", "decision"),
            ("question:b", "decision"),
            ("conflict:c", "conflict"),
            ("capacity", "capacity"),
            ("missing_budget", "requirements"),
            ("ci_backpressure", "verification"),
            ("revoked", "worker"),
            ("attempt_limit", "attempt_limit"),
            ("reconciliation", "tracker"),
            ("incomplete_inventory", "inventory"),
            ("scope_denied", "authorization"),
            ("zzz", "other"),
            ("", "other"),
            ("decision:x:not integrated", "dependency"),
            ("conflict:x:absent from target", "dependency"),
            (":declined dependency", "dependency"),
            ("Held", "other"),
        ] {
            assert_eq!(category(reason), want, "{reason}");
        }
    }

    #[test]
    fn strip_matches_python() {
        assert_eq!(strip(" \x1c x \x1f"), "x");
        assert_eq!(strip("\u{3000}\u{2028}"), "");
        assert_eq!(strip("\u{a0}a b\t\n"), "a b");
        assert_eq!(strip("\u{200b}"), "\u{200b}");
    }
}
