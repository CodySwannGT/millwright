//! Port of `engine/metric_ci.py`: reduce provider metadata to immutable, repository-bound
//! observations. Only selected timing fields, enumerations and opaque identities leave the reader.
//! Helper-only (no operations). `ci_timing` is not ported yet: its two calls are `pending`.

use crate::py;
use mw_core::digest;
use mw_store::{Error, require, safe};
use serde_json::{Map, Value, json};

pub const METRICS: &[(&str, (&str, &str))] = &[
    (
        "ci.job",
        (
            "count",
            "Completed job records, including skipped and cancelled",
        ),
    ),
    (
        "ci.queue_seconds",
        ("seconds", "Job creation to start, including scheduling"),
    ),
    (
        "ci.job_seconds",
        (
            "seconds",
            "Observed runner execution time across jobs, including concurrent jobs",
        ),
    ),
    (
        "ci.span_seconds",
        (
            "seconds",
            "First timed job creation to last completion in one attempt",
        ),
    ),
    (
        "ci.first_failure_seconds",
        (
            "seconds",
            "First timed job creation to first failed job completion",
        ),
    ),
    (
        "ci.retry",
        (
            "count",
            "One per workflow attempt beyond the initial attempt",
        ),
    ),
    (
        "review.decision",
        ("count", "Independent submitted approval or change request"),
    ),
    (
        "review.wait_seconds",
        ("seconds", "Round opening to first independent decision"),
    ),
    (
        "review.author_seconds",
        (
            "seconds",
            "Changes requested to next explicit request or readiness",
        ),
    ),
    (
        "review.approval_seconds",
        ("seconds", "First ready event to first independent approval"),
    ),
    (
        "review.merge_seconds",
        (
            "seconds",
            "Latest observed approval on merged head to merge",
        ),
    ),
    (
        "review.check_seconds",
        ("seconds", "Completed check span on the inspected PR head"),
    ),
];

pub const CONCLUSIONS: &[&str] = &[
    "success",
    "failure",
    "cancelled",
    "timed_out",
    "neutral",
    "skipped",
    "stale",
    "action_required",
    "startup_failure",
];
pub const FAILURES: &[&str] = &["failure", "timed_out", "startup_failure"];
pub const TRANSITIONS: &[&str] = &[
    "ready_for_review",
    "review_requested",
    "convert_to_draft",
    "reopened",
    "closed",
];

type Clock<'a> = &'a dyn Fn() -> i64;

/// `x in {...}` for a set of strings: unhashable values raise TypeError.
fn member(v: &Value, set: &[&str]) -> Result<bool, Error> {
    match v {
        Value::Array(_) | Value::Object(_) => Err(Error::raised("TypeError")),
        Value::String(s) => Ok(set.contains(&s.as_str())),
        _ => Ok(false),
    }
}

/// `x in ("a", "b")`: a tuple compares by equality and never hashes.
fn among(v: &Value, items: &[&str]) -> bool {
    v.as_str().is_some_and(|s| items.contains(&s))
}

/// `d.get(key)` on a dict; AttributeError for anything that is not one.
fn get<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    match d {
        Value::Object(m) => Ok(m.get(key).unwrap_or(&Value::Null)),
        _ => Err(Error::raised("AttributeError")),
    }
}

/// `d[key]`: KeyError when missing, TypeError when `d` cannot be subscripted by a string.
fn item<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    match d {
        Value::Object(m) => m.get(key).ok_or_else(|| Error::raised("KeyError")),
        _ => Err(Error::raised("TypeError")),
    }
}

pub fn stamp(value: &Value) -> Value {
    stamp_with(value, &mw_store::now)
}

/// `stamp` with the clock it reads, called exactly where Python calls `now()`.
fn stamp_with(value: &Value, now: Clock) -> Value {
    let Value::String(s) = value else {
        return Value::Null;
    };
    let Ok(Some(micros)) = fromisoformat(&s.replace('Z', "+00:00")) else {
        return Value::Null;
    };
    if micros <= 0 {
        return Value::Null;
    }
    // Beyond 2**53 microseconds (year 2255) the timestamp is far past any clock: Python's result is
    // None whatever the rounding. Below it, int / int is one correctly rounded float division.
    if micros >= 1 << 53 {
        let _ = now();
        return Value::Null;
    }
    let ts = micros as f64 / 1e6;
    if ts <= now() as f64 {
        json!(ts.trunc() as i64)
    } else {
        Value::Null
    }
}

/// CPython's C `datetime.fromisoformat`: `Ok(Some(us))` for an aware result (UTC microseconds since
/// the epoch), `Ok(None)` for a valid naive one, `Err(())` where Python raises ValueError.
#[allow(clippy::result_unit_err)] // `Err` is Python's ValueError; there is nothing more to say.
pub fn fromisoformat(s: &str) -> Result<Option<i64>, ()> {
    let mut chars: Vec<char> = s.chars().collect();
    if chars.len() < 7 {
        return Err(());
    }
    // `_sanitize_isoformat_str`: one non-ASCII character at a possible separator position (7, 8
    // or 10, the first found) reads as the separator `T`.
    for pos in [7, 8, 10] {
        if pos > chars.len() {
            break;
        }
        if chars.get(pos).is_some_and(|c| !c.is_ascii()) {
            chars[pos] = 'T';
            break;
        }
    }
    let s: String = chars.into_iter().collect();
    let b = s.as_bytes();
    let len = b.len();
    let sep = separator(b).ok_or(())?;
    let (year, month, day) = parse_date(b, sep)?;
    let (mut hour, mut minute, mut second, mut micro, mut offset) = (0, 0, 0, 0, None);
    if len > sep {
        let t = parse_time(b, sep + 1, len)?;
        (hour, minute, second, micro, offset) = (t.0, t.1, t.2, t.3, t.4);
    }
    let (mut year, mut month, mut day) = (year, month, day);
    if hour == 24 && month <= 12 {
        let dim = days_in_month(year, month);
        if day <= dim {
            if minute == 0 && second == 0 && micro == 0 {
                hour = 0;
                day += 1;
                if day > dim {
                    day = 1;
                    month += 1;
                    if month > 12 {
                        month = 1;
                        year += 1;
                    }
                }
            } else {
                return Err(());
            }
        }
    }
    let valid = (1..=9999).contains(&year)
        && (1..=12).contains(&month)
        && day >= 1
        && day <= days_in_month(year, month)
        && (0..=23).contains(&hour)
        && (0..=59).contains(&minute)
        && (0..=59).contains(&second);
    if !valid {
        return Err(());
    }
    let Some(offset) = offset else {
        return Ok(None);
    };
    let days = i64::from(ordinal(year, month, day)) - 719_163;
    let seconds = days * 86_400 + i64::from(hour * 3600 + minute * 60 + second);
    Ok(Some(seconds * 1_000_000 + i64::from(micro) - offset))
}

fn at(b: &[u8], i: usize) -> u8 {
    b.get(i).copied().unwrap_or(0)
}

fn digits(b: &[u8], p: &mut usize, n: usize) -> Option<i32> {
    let mut v = 0i32;
    for _ in 0..n {
        let d = at(b, *p).wrapping_sub(b'0');
        *p += 1;
        if d > 9 {
            return None;
        }
        v = v * 10 + i32::from(d);
    }
    Some(v)
}

/// `_find_isoformat_datetime_separator`; `None` where C returns -1 (always invalid after).
fn separator(b: &[u8]) -> Option<usize> {
    let len = b.len();
    if len == 7 {
        return Some(7);
    }
    let digit = |i: usize| at(b, i).is_ascii_digit();
    if at(b, 4) == b'-' {
        if at(b, 5) == b'W' {
            if len < 8 {
                return None;
            }
            if len > 8 && at(b, 8) == b'-' {
                if len == 9 {
                    return None;
                }
                if len > 10 && digit(10) {
                    return Some(8);
                }
                return Some(10);
            }
            return Some(8);
        }
        return Some(10);
    }
    if at(b, 4) == b'W' {
        let mut idx = 7;
        while idx < len && digit(idx) {
            idx += 1;
        }
        if idx < 9 {
            return Some(idx);
        }
        return Some(if idx % 2 == 0 { 7 } else { 8 });
    }
    Some(8)
}

fn parse_date(b: &[u8], len: usize) -> Result<(i32, i32, i32), ()> {
    let mut p = 0;
    let year = digits(b, &mut p, 4).ok_or(())?;
    let uses_separator = at(b, p) == b'-';
    if uses_separator {
        p += 1;
    }
    if at(b, p) == b'W' {
        p += 1;
        let week = digits(b, &mut p, 2).ok_or(())?;
        let weekday = if p < len {
            if uses_separator {
                let c = at(b, p);
                p += 1;
                if c != b'-' {
                    return Err(());
                }
            }
            digits(b, &mut p, 1).ok_or(())?
        } else {
            1
        };
        return iso_to_ymd(year, week, weekday);
    }
    let month = digits(b, &mut p, 2).ok_or(())?;
    if uses_separator {
        let c = at(b, p);
        p += 1;
        if c != b'-' {
            return Err(());
        }
    }
    let day = digits(b, &mut p, 2).ok_or(())?;
    Ok((year, month, day))
}

/// `parse_hh_mm_ss_ff` between `start` and `end`: the fields and whether more text follows.
fn hh_mm_ss_ff(b: &[u8], start: usize, end: usize) -> Result<([i32; 4], bool), ()> {
    let mut vals = [0i32; 4];
    let mut p = start;
    let mut has_separator = true;
    for i in 0..3 {
        vals[i] = digits(b, &mut p, 2).ok_or(())?;
        let c = at(b, p);
        p += 1;
        if i == 0 {
            has_separator = c == b':';
        }
        if p >= end {
            return Ok((vals, c != 0));
        } else if has_separator && c == b':' {
            if i == 2 {
                return Err(());
            }
            continue;
        } else if c == b'.' || c == b',' {
            if i < 2 {
                return Err(());
            }
            break;
        } else if !has_separator {
            p -= 1;
        } else {
            return Err(());
        }
    }
    let to_parse = (end - p).min(6);
    vals[3] = digits(b, &mut p, to_parse).ok_or(())?;
    const CORRECTION: [i32; 5] = [100_000, 10_000, 1000, 100, 10];
    if to_parse < 6 {
        vals[3] *= CORRECTION[to_parse - 1];
    }
    while at(b, p).is_ascii_digit() {
        p += 1;
    }
    Ok((vals, at(b, p) != 0))
}

type Time = (i32, i32, i32, i32, Option<i64>);

/// `parse_isoformat_time`: fields and the UTC offset in microseconds, if any.
fn parse_time(b: &[u8], start: usize, end: usize) -> Result<Time, ()> {
    let mut tz = start;
    loop {
        if matches!(at(b, tz), b'Z' | b'+' | b'-') {
            break;
        }
        tz += 1;
        if tz >= end {
            break;
        }
    }
    let (t, more) = hh_mm_ss_ff(b, start, tz)?;
    if tz == end {
        return if more {
            Err(())
        } else {
            Ok((t[0], t[1], t[2], t[3], None))
        };
    }
    if at(b, tz) == b'Z' {
        return if at(b, tz + 1) != 0 {
            Err(())
        } else {
            Ok((t[0], t[1], t[2], t[3], Some(0)))
        };
    }
    let sign: i64 = if at(b, tz) == b'-' { -1 } else { 1 };
    let (z, more) = match hh_mm_ss_ff(b, tz + 1, end) {
        Ok(r) => r,
        Err(()) => return Err(()),
    };
    if more {
        return Err(());
    }
    // `tzinfo_from_isoformat_results`: whole seconds of zero mean UTC, whatever the fraction.
    let seconds = i64::from(z[0]) * 3600 + i64::from(z[1]) * 60 + i64::from(z[2]);
    if seconds == 0 {
        return Ok((t[0], t[1], t[2], t[3], Some(0)));
    }
    let offset = sign * (seconds * 1_000_000 + i64::from(z[3]));
    // `timezone(offset)`: strictly within a day; the fields themselves are not range-checked.
    if offset.abs() >= 86_400_000_000 {
        return Err(());
    }
    Ok((t[0], t[1], t[2], t[3], Some(offset)))
}

fn is_leap(year: i32) -> bool {
    year % 4 == 0 && (year % 100 != 0 || year % 400 == 0)
}

fn days_in_month(year: i32, month: i32) -> i32 {
    const DAYS: [i32; 13] = [0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
    if month == 2 && is_leap(year) {
        29
    } else {
        DAYS.get(month as usize).copied().unwrap_or(0)
    }
}

fn days_before_year(year: i32) -> i32 {
    let y = year - 1;
    y * 365 + y / 4 - y / 100 + y / 400
}

fn days_before_month(year: i32, month: i32) -> i32 {
    (1..month).map(|m| days_in_month(year, m)).sum()
}

fn ordinal(year: i32, month: i32, day: i32) -> i32 {
    days_before_year(year) + days_before_month(year, month) + day
}

/// `ord_to_ymd`; ordinals outside 0001-01-01..9999-12-31 give an invalid year.
fn ord_to_ymd(ord: i32) -> (i32, i32, i32) {
    if ord < 1 {
        return (0, 1, 1);
    }
    if ord > ordinal(9999, 12, 31) {
        return (10_000, 1, 1);
    }
    let mut year = (ord - 1) / 366 + 1;
    while ordinal(year + 1, 1, 1) <= ord {
        year += 1;
    }
    let mut month = 1;
    while month < 12 && ordinal(year, month + 1, 1) <= ord {
        month += 1;
    }
    (year, month, ord - ordinal(year, month, 1) + 1)
}

fn iso_to_ymd(year: i32, week: i32, day: i32) -> Result<(i32, i32, i32), ()> {
    if !(1..=9999).contains(&year) {
        return Err(());
    }
    if week <= 0 || week >= 53 {
        let mut out_of_range = true;
        if week == 53 {
            let first_weekday = (ordinal(year, 1, 1) + 6) % 7;
            if first_weekday == 3 || (first_weekday == 2 && is_leap(year)) {
                out_of_range = false;
            }
        }
        if out_of_range {
            return Err(());
        }
    }
    if day <= 0 || day >= 8 {
        return Err(());
    }
    let first = ordinal(year, 1, 1);
    let first_weekday = (first + 6) % 7;
    let mut monday = first - first_weekday;
    if first_weekday > 3 {
        monday += 7;
    }
    Ok(ord_to_ymd(monday + (week - 1) * 7 + day - 1))
}

/// `b - a if a and b and b >= a else None`.
pub fn between(a: &Value, b: &Value) -> Result<Value, Error> {
    if py::truthy(a)
        && py::truthy(b)
        && py::cmp(b, a).ok_or_else(|| Error::raised("TypeError"))? != std::cmp::Ordering::Less
    {
        py::sub(b, a)
    } else {
        Ok(Value::Null)
    }
}

/// `str(value)` of a positive 63-bit integer identity.
pub fn number(value: &Value) -> Result<String, Error> {
    let ok = match value {
        Value::Number(n) => n.as_i64().is_some_and(|i| i > 0),
        _ => false,
    };
    require(ok, "ci_identity", "")?;
    Ok(py::str(value))
}

pub fn head(value: &Value) -> Result<String, Error> {
    let ok = value.as_str().is_some_and(|s| {
        s.len() == 40
            && s.bytes()
                .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
    });
    require(ok, "ci_head", "")?;
    Ok(value.as_str().unwrap_or_default().to_string())
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

pub fn fact(
    project: &Value,
    metric: &str,
    identity: &[Value],
    at: &Value,
    amount: &Value,
    tags: &Value,
) -> Result<Value, Error> {
    require(!at.is_null(), "ci_missing_timestamp", "")?;
    match project.as_str() {
        Some(p) => safe(p)?,
        None => return Err(Error::new("invalid_id", "")),
    }
    let mut key = vec![json!(metric)];
    key.extend(identity.iter().cloned());
    Ok(json!({
        "project": project, "metric": metric, "id": hash(&Value::Array(key))?, "at": at,
        "amount": amount, "tags": tags,
    }))
}

/// Omit names, step data, logs and labels from the on-disk page cursor.
pub fn minimize(job: &Value, run_id: &Value, attempt: &Value, sha: &Value) -> Result<Value, Error> {
    let or = |key: &str, default: &Value| -> Result<Value, Error> {
        get(job, key)?;
        Ok(py::get_or(job, key, default).clone())
    };
    let run_attempt = or("run_attempt", attempt)?;
    let scoped = py::eq(&or("run_id", run_id)?, run_id)
        && (py::eq(&run_attempt, attempt) || run_attempt.is_null())
        && py::eq(&or("head_sha", sha)?, sha)
        && get(job, "status")? == "completed"
        && member(get(job, "conclusion")?, CONCLUSIONS)?;
    require(scoped, "ci_job_scope", "")?;
    let labels = py::or(get(job, "labels")?, &json!([])).clone();
    let ok = match &labels {
        Value::Array(a) => a.iter().all(Value::is_string) && get(job, "name")?.is_string(),
        _ => false,
    };
    require(ok, "ci_job_metadata", "")?;
    let runner = match &labels {
        Value::Array(a) if !a.is_empty() => {
            let mut set: Vec<&str> = a.iter().filter_map(Value::as_str).collect();
            set.sort_unstable();
            set.dedup();
            hash(&json!(set))?
        }
        _ => "unknown".to_string(),
    };
    let row = json!({
        "job_id": number(item(job, "id")?)?,
        "conclusion": item(job, "conclusion")?,
        "runner": runner,
        "suite": hash(item(job, "name")?)?,
        "created": stamp(get(job, "created_at")?),
        "start": stamp(get(job, "started_at")?),
        "end": stamp(get(job, "completed_at")?),
    });
    let mut row = row;
    if unassigned(job)? {
        row["unassigned"] = json!(true);
    }
    Ok(row)
}

/// `ci_timing.unassigned(job)`.
fn unassigned(job: &Value) -> Result<bool, Error> {
    super::ci_timing::unassigned(job)
}

pub fn timing_proof(prior_hash: &Value, row: &Value) -> Result<String, Error> {
    let mut tags = Map::new();
    if let Value::Object(m) = item(row, "tags")? {
        for (k, v) in m {
            if k != "proof" {
                tags.insert(k.clone(), v.clone());
            }
        }
    } else {
        return Err(Error::raised("AttributeError"));
    }
    hash(&json!([
        prior_hash,
        item(row, "project")?,
        item(row, "id")?,
        item(row, "metric")?,
        item(row, "at")?,
        item(row, "amount")?,
        tags
    ]))
}

/// A corrected collection can be a first observation or a rescan of the original clocks.
pub fn reconcile_timing(row: &Value, old: &Value, stamp: &Value) -> Result<Value, Error> {
    let tags = item(row, "tags")?;
    let candidate = among(
        item(row, "metric")?,
        &["ci.job_seconds", "ci.queue_seconds"],
    ) && get(tags, "conclusion")? == "cancelled"
        && get(tags, "reason")? == "runner_unassigned"
        && !py::contains(row, &json!("revision"))
        && !py::contains(row, &json!("supersedes"));
    if !candidate {
        return Ok(row.clone());
    }
    if py::eq(item(old, "revision")?, &json!(2)) && py::eq(item(old, "hash")?, stamp) {
        return Ok(py::merge(row, json!({"revision": 2})));
    }
    if py::eq(item(old, "revision")?, &json!(1))
        && py::eq(
            get(tags, "proof")?,
            &json!(timing_proof(item(old, "hash")?, row)?),
        )
    {
        return Ok(py::merge(
            row,
            json!({"revision": 2, "supersedes": item(old, "hash")?}),
        ));
    }
    Ok(row.clone())
}

fn first_truthy<'a>(j: &'a Value, keys: &[&str]) -> Result<&'a Value, Error> {
    let mut v = item(j, keys[0])?;
    for k in &keys[1..] {
        if py::truthy(v) {
            break;
        }
        v = item(j, k)?;
    }
    Ok(v)
}

/// `ci_timing.carried(attempt, created, start, end)`.
fn carried(attempt: &Value, created: &Value, start: &Value, end: &Value) -> Result<bool, Error> {
    super::ci_timing::carried(attempt, created, start, end)
}

pub fn attempt_facts(
    project: &Value,
    repository_id: &Value,
    run_id: &Value,
    attempt: &Value,
    sha: &Value,
    jobs: &[Value],
    workflow: Option<&Value>,
) -> Result<Vec<Value>, Error> {
    let mut scope = json!({
        "repository": number(repository_id)?, "run_id": number(run_id)?,
        "attempt": number(attempt)?, "head": head(sha)?,
    });
    if let Some(w) = workflow.filter(|w| !w.is_null()) {
        scope["workflow"] = json!(number(w)?);
    }
    let key = vec![repository_id.clone(), run_id.clone(), attempt.clone()];
    let mut ids: Vec<&Value> = Vec::new();
    for j in jobs {
        let id = item(j, "job_id")?;
        if !ids.iter().any(|x| py::eq(x, id)) {
            ids.push(id);
        }
    }
    require(
        !jobs.is_empty() && ids.len() == jobs.len(),
        "ci_missing_or_duplicate_jobs",
        "",
    )?;
    let mut out = Vec::new();
    let (mut timed, mut failed): (Vec<&Value>, Vec<Value>) = (Vec::new(), Vec::new());
    for j in jobs {
        let mut tags = scope.clone();
        for k in ["job_id", "conclusion", "runner", "suite"] {
            tags[k] = item(j, k)?.clone();
        }
        let job_id = match item(j, "job_id")? {
            Value::String(s) => s.parse::<i64>().map_err(|_| Error::raised("ValueError"))?,
            v => v.as_i64().ok_or_else(|| Error::raised("TypeError"))?,
        };
        let mut job = key.clone();
        job.push(json!(job_id));
        let at = first_truthy(j, &["end", "start", "created"])?;
        out.push(fact(project, "ci.job", &job, at, &json!(1), &tags)?);
        if item(j, "conclusion")? == "skipped" {
            continue;
        }
        if carried(
            attempt,
            item(j, "created")?,
            item(j, "start")?,
            item(j, "end")?,
        )? {
            continue;
        }
        timed.push(j);
        if member(item(j, "conclusion")?, FAILURES)? {
            failed.push(item(j, "end")?.clone());
        }
        let wait = between(item(j, "created")?, item(j, "start")?)?;
        let work = between(item(j, "start")?, item(j, "end")?)?;
        let queued = get(j, "unassigned")? == &Value::Bool(true)
            && py::eq(&wait, &json!(0))
            && !work.is_null()
            && py::cmp(&work, &json!(0)) == Some(std::cmp::Ordering::Greater);
        for (metric, seconds, corrected) in [
            ("ci.queue_seconds", &wait, &work),
            ("ci.job_seconds", &work, &json!(0)),
        ] {
            let mut row = fact(project, metric, &job, at, seconds, &tags)?;
            if queued {
                let subset: Map<String, Value> = ["metric", "id", "at", "amount", "tags"]
                    .iter()
                    .map(|k| (k.to_string(), row[*k].clone()))
                    .collect();
                let prior = hash(&Value::Object(subset))?;
                row["amount"] = corrected.clone();
                row["tags"] = py::merge(&tags, json!({"reason": "runner_unassigned"}));
                row["tags"]["proof"] = json!(timing_proof(&json!(prior), &row)?);
            }
            out.push(row);
        }
    }
    let ats = jobs
        .iter()
        .map(|j| first_truthy(j, &["end", "start", "created"]))
        .collect::<Result<Vec<_>, _>>()?;
    let at = py::extreme(ats, true)?.clone();
    let retry = py::cmp(attempt, &json!(1)) == Some(std::cmp::Ordering::Greater);
    out.push(fact(
        project,
        "ci.retry",
        &key,
        &at,
        &json!(i64::from(retry)),
        &scope,
    )?);
    if !timed.is_empty() {
        let mut valid = true;
        for j in &timed {
            if between(item(j, "created")?, item(j, "end")?)?.is_null() {
                valid = false;
                break;
            }
        }
        let start = if valid {
            let created = timed
                .iter()
                .map(|j| item(j, "created"))
                .collect::<Result<Vec<_>, _>>()?;
            py::extreme(created, false)?.clone()
        } else {
            Value::Null
        };
        let span = if valid {
            let ends = timed
                .iter()
                .map(|j| item(j, "end"))
                .collect::<Result<Vec<_>, _>>()?;
            py::sub(py::extreme(ends, true)?, &start)?
        } else {
            Value::Null
        };
        out.push(fact(project, "ci.span_seconds", &key, &at, &span, &scope)?);
        if !failed.is_empty() {
            let delay = if failed.iter().all(py::truthy) {
                between(&start, py::extreme(&failed, false)?)?
            } else {
                Value::Null
            };
            out.push(fact(
                project,
                "ci.first_failure_seconds",
                &key,
                &at,
                &delay,
                &scope,
            )?);
        }
    }
    Ok(out)
}

pub fn actions(
    project: &Value,
    repository_id: &Value,
    run_id: &Value,
    attempt: &Value,
    sha: &Value,
    jobs: &[Value],
    workflow: Option<&Value>,
) -> Result<Vec<Value>, Error> {
    let jobs = jobs
        .iter()
        .map(|j| minimize(j, run_id, attempt, sha))
        .collect::<Result<Vec<_>, _>>()?;
    attempt_facts(
        project,
        repository_id,
        run_id,
        attempt,
        sha,
        &jobs,
        workflow,
    )
}

/// One timeline or review event: (at, order, id, kind, details).
type Event = (i64, i64, String, String, Value);

fn int(v: &Value) -> i64 {
    v.as_i64().unwrap_or_default()
}

/// Conservative PR-level intervals. A later push never rewrites a prior decision's head.
pub fn review(
    project: &Value,
    repository_id: &Value,
    pr: &Value,
    timeline: &[Value],
    reviews: &[Value],
    checks: &[Value],
) -> Result<(Vec<Value>, Value), Error> {
    review_with(
        project,
        repository_id,
        pr,
        timeline,
        reviews,
        checks,
        &mw_store::now,
    )
}

#[allow(clippy::too_many_lines)]
fn review_with(
    project: &Value,
    repository_id: &Value,
    pr: &Value,
    timeline: &[Value],
    reviews: &[Value],
    checks: &[Value],
    now: Clock,
) -> Result<(Vec<Value>, Value), Error> {
    let stamp = |v: &Value| stamp_with(v, now);
    let pr_number = item(pr, "number")?;
    let key = vec![repository_id.clone(), pr_number.clone()];
    let tags = json!({"repository": number(repository_id)?, "pull": number(pr_number)?});
    let current = head(item(item(pr, "head")?, "sha")?)?;
    let created = stamp(get(pr, "created_at")?);
    require(
        py::truthy(&created) && get(pr, "draft")?.is_boolean(),
        "review_readiness",
        "",
    )?;
    let created = int(&created);
    let mut events: Vec<Event> = Vec::new();
    let mut facts = Vec::new();
    let (mut ignored, mut unknown) = (0i64, 0i64);
    for entry in timeline {
        let kind = get(entry, "event")?;
        if member(kind, TRANSITIONS)? {
            let at = stamp(get(entry, "created_at")?);
            require(
                py::truthy(&at) && int(&at) >= created,
                "review_timeline",
                "",
            )?;
            let sid = number(item(entry, "id")?)?;
            events.push((
                int(&at),
                0,
                sid,
                kind.as_str().unwrap_or_default().to_string(),
                Value::Null,
            ));
        }
    }
    let mut sids: Vec<&String> = events.iter().map(|e| &e.2).collect();
    sids.sort();
    sids.dedup();
    require(sids.len() == events.len(), "review_duplicate", "")?;
    let mut changes: Vec<&Event> = events
        .iter()
        .filter(|e| e.3 == "ready_for_review" || e.3 == "convert_to_draft")
        .collect();
    changes.sort_by(|a, b| (a.0, a.1, &a.2, &a.3).cmp(&(b.0, b.1, &b.2, &b.3)));
    let initial_draft = match changes.first() {
        Some(e) => e.3 == "ready_for_review",
        None => item(pr, "draft")?.as_bool().unwrap_or_default(),
    };
    let user = py::or(get(pr, "user")?, &json!({})).clone();
    let author = get(&user, "id")?.clone();
    let author_ok = py::truthy(&author) && !number(&author)?.is_empty();
    require(author_ok, "review_author", "")?;
    for entry in reviews {
        let state = item(entry, "state")?;
        let user = py::or(get(entry, "user")?, &json!({})).clone();
        if !among(state, &["APPROVED", "CHANGES_REQUESTED"]) || py::eq(get(&user, "id")?, &author) {
            ignored += 1;
            continue;
        }
        let at = stamp(get(entry, "submitted_at")?);
        if !py::truthy(get(&user, "id")?)
            || !py::truthy(&at)
            || int(&at) < created
            || !py::truthy(get(entry, "commit_id")?)
        {
            unknown += 1;
            continue;
        }
        let actor = match get(&user, "type")? {
            Value::Array(_) | Value::Object(_) => return Err(Error::raised("TypeError")),
            Value::String(s) if s == "Bot" => "bot",
            Value::String(s) if s == "User" => "user",
            _ => "unknown",
        };
        let details = json!({
            "actor": actor,
            "state": state.as_str().unwrap_or_default().to_lowercase(),
            "review_id": number(item(entry, "id")?)?,
            "head": head(item(entry, "commit_id")?)?,
        });
        let sid = details["review_id"]
            .as_str()
            .unwrap_or_default()
            .to_string();
        events.push((int(&at), 1, sid, "decision".into(), details));
    }

    let mut opening = if initial_draft { None } else { Some(created) };
    let mut first = opening;
    let (mut draft, mut closed) = (initial_draft, false);
    let (mut approval, mut requested): (Option<i64>, Option<i64>) = (None, None);
    let mut approved = false;
    let mut rounds = i64::from(opening.is_some());
    let mut ordered: Vec<&Event> = events.iter().collect();
    ordered.sort_by_key(|e| (e.0, e.1, e.2.parse::<i64>().unwrap_or_default()));
    // Python's truthiness of an optional timestamp: None and 0 are false.
    let set = |v: Option<i64>| v.filter(|x| *x != 0);
    for (at, _, sid, kind, data) in ordered {
        let at = *at;
        if kind == "closed" || kind == "convert_to_draft" {
            if kind == "closed" {
                closed = true;
                requested = None;
            } else {
                draft = true;
            }
            opening = None;
        } else if kind == "decision" {
            if draft || closed {
                ignored += 1;
                continue;
            }
            let mut item_tags = py::merge(&tags, data.clone());
            item_tags["round"] = json!(rounds.to_string());
            let mut ident = key.clone();
            ident.push(json!(sid));
            facts.push(fact(
                project,
                "review.decision",
                &ident,
                &json!(at),
                &json!(1),
                &item_tags,
            )?);
            if let Some(open) = set(opening) {
                facts.push(fact(
                    project,
                    "review.wait_seconds",
                    &ident,
                    &json!(at),
                    &json!(at - open),
                    &item_tags,
                )?);
                opening = None;
            }
            if data["state"] == "changes_requested" {
                requested = set(requested).or(Some(at));
                approval = None;
            } else {
                requested = None;
                if data["head"] == current.as_str() {
                    approval = Some(at);
                }
                if let (false, Some(f)) = (approved, set(first)) {
                    facts.push(fact(
                        project,
                        "review.approval_seconds",
                        &ident,
                        &json!(at),
                        &json!(at - f),
                        &item_tags,
                    )?);
                    approved = true;
                }
            }
        } else {
            if kind == "reopened" {
                closed = false;
            }
            if kind == "ready_for_review" {
                draft = false;
            }
            if closed || draft || set(opening).is_some() {
                continue;
            }
            rounds += 1;
            first = Some(set(first).unwrap_or(at));
            opening = Some(at);
            if let Some(r) = set(requested) {
                let mut ident = key.clone();
                ident.push(json!(sid));
                let round_tags = py::merge(&tags, json!({"round": rounds.to_string()}));
                facts.push(fact(
                    project,
                    "review.author_seconds",
                    &ident,
                    &json!(at),
                    &json!(at - r),
                    &round_tags,
                )?);
                requested = None;
            }
        }
    }
    let opt = |v: Option<i64>| v.map_or(Value::Null, |x| json!(x));

    let merged = stamp(get(pr, "merged_at")?);
    if py::truthy(&merged) && set(approval).is_some() {
        let mut ident = key.clone();
        ident.push(json!(current));
        facts.push(fact(
            project,
            "review.merge_seconds",
            &ident,
            &merged,
            &between(&opt(approval), &merged)?,
            &py::merge(&tags, json!({"head": current})),
        )?);
    }
    for check in checks {
        require(
            get(check, "head_sha")? == current.as_str(),
            "github_check_head",
            "",
        )?;
        if get(check, "status")? != "completed" || get(check, "conclusion")? == "skipped" {
            continue;
        }
        let end = stamp(get(check, "completed_at")?);
        if !py::truthy(&end) {
            unknown += 1;
            continue;
        }
        let check_id = number(item(check, "id")?)?;
        let state = get(check, "conclusion")?;
        require(member(state, CONCLUSIONS)?, "review_check_state", "")?;
        facts.push(fact(
            project,
            "review.check_seconds",
            &[repository_id.clone(), json!(check_id), end.clone()],
            &end,
            &between(&stamp(get(check, "started_at")?), &end)?,
            &json!({"repository": tags["repository"], "check_id": check_id, "head": current, "state": state}),
        )?);
    }
    let observed = now();
    let mut report = json!({
        "number": item(pr, "number")?, "head": current, "observed": observed, "rounds": rounds,
        "ignored": ignored, "incomplete": unknown,
    });
    let open = item(pr, "state")? == "open";
    report["open_seconds"] = if open {
        between(&opt(opening), &json!(observed))?
    } else {
        Value::Null
    };
    report["author_seconds"] = if open {
        between(&opt(requested), &json!(observed))?
    } else {
        Value::Null
    };
    Ok((facts, report))
}
