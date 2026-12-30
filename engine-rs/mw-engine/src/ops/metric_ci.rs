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
pub(crate) fn fromisoformat(s: &str) -> Result<Option<i64>, ()> {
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
fn unassigned(_job: &Value) -> Result<bool, Error> {
    Err(crate::pending("ci_timing.unassigned"))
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
fn carried(
    _attempt: &Value,
    _created: &Value,
    _start: &Value,
    _end: &Value,
) -> Result<bool, Error> {
    Err(crate::pending("ci_timing.carried"))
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

#[cfg(test)]
mod tests {
    //! Vectors recorded from `engine/metric_ci.py` and `datetime.fromisoformat` under Python 3.14
    //! with `MW_SHADOW_CLOCK=1767000000` (2025-12-29T09:20:00Z). The ISO strings are a sample of
    //! 16,458 generated forms (mutations, week dates, compact forms, non-ASCII separators, offsets
    //! with seconds and fractions) on which this port and CPython's C implementation agreed.
    use super::*;
    use mw_core::canonical;

    const CLOCK: i64 = 1_767_000_000;

    fn clock() -> i64 {
        CLOCK
    }

    /// Python's outcome: `{"ok": result}`, `{"error": core.Error code}` or `{"raised": type name}`.
    fn outcome(r: Result<Value, Error>) -> Value {
        match r {
            Ok(v) => json!({"ok": v}),
            Err(e) => match e.exception {
                Some(name) => json!({"raised": name}),
                None => json!({"error": e.code}),
            },
        }
    }

    fn same(rust: &Value, python: &Value, what: &str) {
        assert_eq!(
            canonical(rust).unwrap(),
            canonical(python).unwrap(),
            "{what}"
        );
    }

    fn unported(r: &Result<Value, Error>) -> bool {
        matches!(r, Err(e) if e.code == mw_store::FALLBACK)
    }

    fn vectors() -> Value {
        serde_json::from_str(VECTORS).unwrap()
    }

    #[test]
    fn fromisoformat_matches_the_c_implementation() {
        let cases: Vec<(String, Value)> = serde_json::from_str(ISO).unwrap();
        assert!(cases.len() > 300);
        for (s, want) in cases {
            let got = match fromisoformat(&s) {
                Err(()) => json!("E"),
                Ok(None) => json!("N"),
                Ok(Some(us)) => json!(us),
            };
            assert_eq!(got, want, "{s:?}");
        }
    }

    #[test]
    fn stamps_between_numbers_and_heads() {
        let v = vectors();
        for case in v["stamp"].as_array().unwrap() {
            same(
                &stamp_with(&case[0], &clock),
                &case[1],
                &case[0].to_string(),
            );
        }
        for case in v["between"].as_array().unwrap() {
            same(&outcome(between(&case[0], &case[1])), &case[2], "between");
        }
        for case in v["number"].as_array().unwrap() {
            same(
                &outcome(number(&case[0]).map(Value::from)),
                &case[1],
                "number",
            );
        }
        for case in v["head"].as_array().unwrap() {
            same(&outcome(head(&case[0]).map(Value::from)), &case[1], "head");
        }
    }

    #[test]
    fn facts_proofs_and_reconciliation() {
        let v = vectors();
        for case in v["fact"].as_array().unwrap() {
            let a = &case[0];
            let identity = a[2].as_array().unwrap();
            let got = fact(&a[0], a[1].as_str().unwrap(), identity, &a[3], &a[4], &a[5]);
            same(&outcome(got), &case[1], "fact");
        }
        for case in v["timing_proof"].as_array().unwrap() {
            same(
                &outcome(timing_proof(&case[1], &case[0]).map(Value::from)),
                &case[2],
                "proof",
            );
        }
        for case in v["reconcile"].as_array().unwrap() {
            let got = reconcile_timing(&case[0], &case[1], &case[2]);
            same(&outcome(got), &case[3], "reconcile");
        }
    }

    #[test]
    fn minimize_checks_scope_before_the_unported_reader() {
        // Python's reduction continues into ci_timing.unassigned, which is not in Rust yet.
        for case in vectors()["minimize"].as_array().unwrap() {
            let a = &case[0];
            let got = minimize(&a[0], &a[1], &a[2], &a[3]);
            if case[1].get("ok").is_some() {
                assert!(unported(&got), "{got:?}");
            } else {
                same(&outcome(got), &case[1], "minimize");
            }
        }
    }

    #[test]
    fn attempt_facts_match_until_a_timed_job() {
        let mut served = 0;
        for case in vectors()["attempt_facts"].as_array().unwrap() {
            let a = &case[0];
            let jobs = a[5].as_array().unwrap();
            let got = attempt_facts(&a[0], &a[1], &a[2], &a[3], &a[4], jobs, Some(&a[6]))
                .map(Value::from);
            // A job that is not skipped reaches ci_timing.carried, which is not in Rust yet.
            if unported(&got) {
                assert!(jobs.iter().any(|j| j["conclusion"] != "skipped"));
                assert!(case[1].get("ok").is_some());
            } else {
                served += 1;
                same(&outcome(got), &case[1], "attempt_facts");
            }
        }
        assert!(served >= 5);
        let jobs = [json!({"id": 1})];
        let none = Value::Null;
        assert!(
            actions(
                &json!("demo"),
                &json!(1),
                &json!(1),
                &json!(1),
                &none,
                &jobs,
                None
            )
            .is_err()
        );
    }

    #[test]
    fn review_intervals() {
        for case in vectors()["review"].as_array().unwrap() {
            let a = &case[0];
            let list = |i: usize| a[i].as_array().unwrap().clone();
            let got = review_with(&a[0], &a[1], &a[2], &list(3), &list(4), &list(5), &clock)
                .map(|(facts, report)| json!([facts, report]));
            same(&outcome(got), &case[1], &a[2].to_string());
        }
    }

    const VECTORS: &str = r#"{"attempt_facts":[[["demo",9,5,2,"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",[{"conclusion":"skipped","created":100,"end":160,"job_id":"11","runner":"r","start":null,"suite":"s"},{"conclusion":"skipped","created":null,"end":null,"job_id":"12","runner":"r","start":150,"suite":"s"}],77],{"ok":[{"amount":1,"at":160,"id":"1306b45fb15acbb3e61efdab7425ef67be105aba47ddfd9c7e6a04ad98174411","metric":"ci.job","project":"demo","tags":{"attempt":"2","conclusion":"skipped","head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","job_id":"11","repository":"9","run_id":"5","runner":"r","suite":"s","workflow":"77"}},{"amount":1,"at":150,"id":"b974e7cf90e562b9cecd0bf79b5e6becba98a9cf5328e0df9fa99234e410d247","metric":"ci.job","project":"demo","tags":{"attempt":"2","conclusion":"skipped","head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","job_id":"12","repository":"9","run_id":"5","runner":"r","suite":"s","workflow":"77"}},{"amount":1,"at":160,"id":"d00fd87c8cc44f951682326e55fc66bf040c8e60e17391f98c1856b61d9ca130","metric":"ci.retry","project":"demo","tags":{"attempt":"2","head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","repository":"9","run_id":"5","workflow":"77"}}]}],[["demo",9,5,1,"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",[{"conclusion":"skipped","created":100,"end":160,"job_id":"11","runner":"r","start":null,"suite":"s"}],null],{"ok":[{"amount":1,"at":160,"id":"83dd8a88812347e1b4b4b0e91719c933cba3445d51dd66308db78418fecb3610","metric":"ci.job","project":"demo","tags":{"attempt":"1","conclusion":"skipped","head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","job_id":"11","repository":"9","run_id":"5","runner":"r","suite":"s"}},{"amount":0,"at":160,"id":"35aa03d38397c6ae5e13a82a2e434b95b466fe85a12a2e4d67303ff543cceba9","metric":"ci.retry","project":"demo","tags":{"attempt":"1","head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","repository":"9","run_id":"5"}}]}],[["demo",9,5,1,"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",[],null],{"error":"ci_missing_or_duplicate_jobs"}],[["demo",9,5,1,"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",[{"conclusion":"skipped","created":100,"end":160,"job_id":"11","runner":"r","start":null,"suite":"s"},{"conclusion":"skipped","created":100,"end":160,"job_id":"11","runner":"r","start":null,"suite":"s"}],null],{"error":"ci_missing_or_duplicate_jobs"}],[["demo",9,5,1,"x",[{"conclusion":"skipped","created":100,"end":160,"job_id":"11","runner":"r","start":null,"suite":"s"}],null],{"error":"ci_head"}],[["demo",9,5,1,"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",[{"conclusion":"skipped","created":null,"end":null,"job_id":"11","runner":"r","start":null,"suite":"s"}],null],{"error":"ci_missing_timestamp"}]],"between":[[1,5,{"ok":4}],[5,1,{"ok":null}],[null,5,{"ok":null}],[0,5,{"ok":null}],[5,5,{"ok":0}],[3,null,{"ok":null}],[2,2.5,{"ok":0.5}]],"fact":[[["demo","ci.job",[1,2],100,1,{"x":"y"}],{"ok":{"amount":1,"at":100,"id":"f4a99bf49693ee35e4429ce418e485d6ba2a8e201447e058c95e878985a7d25f","metric":"ci.job","project":"demo","tags":{"x":"y"}}}],[["demo","ci.job",[],null,1,{}],{"error":"ci_missing_timestamp"}],[["bad/id","ci.job",[],5,null,{}],{"error":"invalid_id"}],[[7,"ci.job",[],5,1,{}],{"error":"invalid_id"}]],"head":[["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",{"ok":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}],["AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",{"error":"ci_head"}],["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",{"error":"ci_head"}],["gggggggggggggggggggggggggggggggggggggggg",{"error":"ci_head"}],[null,{"error":"ci_head"}],[1,{"error":"ci_head"}]],"minimize":[[[{"completed_at":"2025-12-29T09:01:00Z","conclusion":"skipped","created_at":"2025-12-29T09:00:00Z","head_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":11,"labels":["b","a","b"],"name":"lint","run_attempt":2,"run_id":5,"started_at":null,"status":"completed"},5,2,"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],{"ok":{"conclusion":"skipped","created":1766998800,"end":1766998860,"job_id":"11","runner":"0473ef2dc0d324ab659d3580c1134e9d812035905c4781fdd6d529b0c6860e13","start":null,"suite":"386d871cb483b21095fac2f33f7767d6fd7a6b20a223fc0430c4205388c0ff71"}}],[[{"completed_at":"2025-12-29T09:01:00Z","conclusion":"skipped","created_at":"2025-12-29T09:00:00Z","head_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":11,"labels":["b","a","b"],"name":"lint","run_attempt":2,"run_id":6,"started_at":null,"status":"completed"},5,2,"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],{"error":"ci_job_scope"}],[[{"completed_at":"2025-12-29T09:01:00Z","conclusion":"skipped","created_at":"2025-12-29T09:00:00Z","head_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":11,"labels":["b","a","b"],"name":"lint","run_attempt":null,"run_id":5,"started_at":null,"status":"completed"},5,2,"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],{"ok":{"conclusion":"skipped","created":1766998800,"end":1766998860,"job_id":"11","runner":"0473ef2dc0d324ab659d3580c1134e9d812035905c4781fdd6d529b0c6860e13","start":null,"suite":"386d871cb483b21095fac2f33f7767d6fd7a6b20a223fc0430c4205388c0ff71"}}],[[{"completed_at":"2025-12-29T09:01:00Z","conclusion":"skipped","created_at":"2025-12-29T09:00:00Z","head_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":11,"labels":["b","a","b"],"name":"lint","run_attempt":2,"run_id":5,"started_at":null,"status":"queued"},5,2,"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],{"error":"ci_job_scope"}],[[{"completed_at":"2025-12-29T09:01:00Z","conclusion":"weird","created_at":"2025-12-29T09:00:00Z","head_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":11,"labels":["b","a","b"],"name":"lint","run_attempt":2,"run_id":5,"started_at":null,"status":"completed"},5,2,"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],{"error":"ci_job_scope"}],[[{"completed_at":"2025-12-29T09:01:00Z","conclusion":"skipped","created_at":"2025-12-29T09:00:00Z","head_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":11,"labels":"x","name":"lint","run_attempt":2,"run_id":5,"started_at":null,"status":"completed"},5,2,"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],{"error":"ci_job_metadata"}],[[{"completed_at":"2025-12-29T09:01:00Z","conclusion":"skipped","created_at":"2025-12-29T09:00:00Z","head_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":11,"labels":["b","a","b"],"name":null,"run_attempt":2,"run_id":5,"started_at":null,"status":"completed"},5,2,"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],{"error":"ci_job_metadata"}],[[{"completed_at":"2025-12-29T09:01:00Z","conclusion":["x"],"created_at":"2025-12-29T09:00:00Z","head_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":11,"labels":["b","a","b"],"name":"lint","run_attempt":2,"run_id":5,"started_at":null,"status":"completed"},5,2,"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],{"raised":"TypeError"}]],"number":[[1,{"ok":"1"}],[0,{"error":"ci_identity"}],[-1,{"error":"ci_identity"}],[9223372036854775807,{"ok":"9223372036854775807"}],[9223372036854775808,{"error":"ci_identity"}],[true,{"error":"ci_identity"}],["1",{"error":"ci_identity"}],[1.0,{"error":"ci_identity"}],[null,{"error":"ci_identity"}]],"reconcile":[[{"amount":0,"at":100,"id":"25fde5226611e20eefc8834e18cfb35bdb9a723f8d4e49b12413fdb7b7e0f324","metric":"ci.job_seconds","project":"demo","tags":{"conclusion":"cancelled","proof":"3180ddd51f595697f57888ba3a1448fb43cb677915e50f8fd21ab6b10017b4d1","reason":"runner_unassigned"}},{"hash":"pppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppp","revision":1},"h",{"ok":{"amount":0,"at":100,"id":"25fde5226611e20eefc8834e18cfb35bdb9a723f8d4e49b12413fdb7b7e0f324","metric":"ci.job_seconds","project":"demo","revision":2,"supersedes":"pppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppp","tags":{"conclusion":"cancelled","proof":"3180ddd51f595697f57888ba3a1448fb43cb677915e50f8fd21ab6b10017b4d1","reason":"runner_unassigned"}}}],[{"amount":0,"at":100,"id":"25fde5226611e20eefc8834e18cfb35bdb9a723f8d4e49b12413fdb7b7e0f324","metric":"ci.job_seconds","project":"demo","tags":{"conclusion":"cancelled","proof":"3180ddd51f595697f57888ba3a1448fb43cb677915e50f8fd21ab6b10017b4d1","reason":"runner_unassigned"}},{"hash":"h","revision":2},"h",{"ok":{"amount":0,"at":100,"id":"25fde5226611e20eefc8834e18cfb35bdb9a723f8d4e49b12413fdb7b7e0f324","metric":"ci.job_seconds","project":"demo","revision":2,"tags":{"conclusion":"cancelled","proof":"3180ddd51f595697f57888ba3a1448fb43cb677915e50f8fd21ab6b10017b4d1","reason":"runner_unassigned"}}}],[{"amount":0,"at":100,"id":"25fde5226611e20eefc8834e18cfb35bdb9a723f8d4e49b12413fdb7b7e0f324","metric":"ci.job_seconds","project":"demo","tags":{"conclusion":"cancelled","proof":"3180ddd51f595697f57888ba3a1448fb43cb677915e50f8fd21ab6b10017b4d1","reason":"runner_unassigned"}},{"hash":"x","revision":2},"h",{"ok":{"amount":0,"at":100,"id":"25fde5226611e20eefc8834e18cfb35bdb9a723f8d4e49b12413fdb7b7e0f324","metric":"ci.job_seconds","project":"demo","tags":{"conclusion":"cancelled","proof":"3180ddd51f595697f57888ba3a1448fb43cb677915e50f8fd21ab6b10017b4d1","reason":"runner_unassigned"}}}],[{"amount":0,"at":100,"id":"25fde5226611e20eefc8834e18cfb35bdb9a723f8d4e49b12413fdb7b7e0f324","metric":"ci.job_seconds","project":"demo","tags":{"conclusion":"cancelled","proof":"3180ddd51f595697f57888ba3a1448fb43cb677915e50f8fd21ab6b10017b4d1","reason":"runner_unassigned"}},{"hash":"qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq","revision":1},"h",{"ok":{"amount":0,"at":100,"id":"25fde5226611e20eefc8834e18cfb35bdb9a723f8d4e49b12413fdb7b7e0f324","metric":"ci.job_seconds","project":"demo","tags":{"conclusion":"cancelled","proof":"3180ddd51f595697f57888ba3a1448fb43cb677915e50f8fd21ab6b10017b4d1","reason":"runner_unassigned"}}}],[{"amount":0,"at":100,"id":"25fde5226611e20eefc8834e18cfb35bdb9a723f8d4e49b12413fdb7b7e0f324","metric":"ci.job_seconds","project":"demo","tags":{"conclusion":"success"}},{"hash":"h","revision":2},"h",{"ok":{"amount":0,"at":100,"id":"25fde5226611e20eefc8834e18cfb35bdb9a723f8d4e49b12413fdb7b7e0f324","metric":"ci.job_seconds","project":"demo","tags":{"conclusion":"success"}}}],[{"amount":0,"at":100,"id":"25fde5226611e20eefc8834e18cfb35bdb9a723f8d4e49b12413fdb7b7e0f324","metric":"ci.job_seconds","project":"demo","revision":2,"tags":{"conclusion":"cancelled","proof":"3180ddd51f595697f57888ba3a1448fb43cb677915e50f8fd21ab6b10017b4d1","reason":"runner_unassigned"}},{"hash":"h","revision":2},"h",{"ok":{"amount":0,"at":100,"id":"25fde5226611e20eefc8834e18cfb35bdb9a723f8d4e49b12413fdb7b7e0f324","metric":"ci.job_seconds","project":"demo","revision":2,"tags":{"conclusion":"cancelled","proof":"3180ddd51f595697f57888ba3a1448fb43cb677915e50f8fd21ab6b10017b4d1","reason":"runner_unassigned"}}}]],"review":[[["demo",9,{"created_at":"2025-12-01T00:00:00Z","draft":false,"head":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"merged_at":null,"number":42,"state":"open","user":{"id":1}},[{"created_at":"2025-12-01T01:00:00Z","event":"review_requested","id":100},{"created_at":"2025-12-02T00:00:00Z","event":"convert_to_draft","id":101},{"created_at":"2025-12-03T00:00:00Z","event":"ready_for_review","id":102},{"created_at":"garbage","event":"labeled","id":103}],[{"commit_id":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","id":200,"state":"CHANGES_REQUESTED","submitted_at":"2025-12-01T02:00:00Z","user":{"id":2,"type":"User"}},{"commit_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":201,"state":"APPROVED","submitted_at":"2025-12-02T12:00:00Z","user":{"id":3,"type":"Bot"}},{"commit_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":203,"state":"APPROVED","submitted_at":"2025-12-04T00:00:00Z","user":{"id":3,"type":"Bot"}},{"commit_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":204,"state":"COMMENTED","submitted_at":"2025-12-04T00:00:00Z","user":{"id":3}},{"commit_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":205,"state":"APPROVED","submitted_at":"2025-12-04T00:00:00Z","user":{"id":1}},{"commit_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":206,"state":"APPROVED","submitted_at":null,"user":{"id":4,"type":"Org"}}],[{"completed_at":"2025-12-04T01:00:00Z","conclusion":"success","head_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":300,"started_at":"2025-12-04T00:30:00Z","status":"completed"},{"conclusion":"skipped","head_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":301,"status":"completed"},{"head_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":302,"status":"in_progress"},{"completed_at":null,"conclusion":"failure","head_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":303,"status":"completed"}]],{"ok":[[{"amount":1,"at":1764554400,"id":"fa50009488e4a411b95b584d23149f284fd7b70c4a9d6d9fcbd51bd96b9c3beb","metric":"review.decision","project":"demo","tags":{"actor":"user","head":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","pull":"42","repository":"9","review_id":"200","round":"1","state":"changes_requested"}},{"amount":7200,"at":1764554400,"id":"6d0319e66564939fff2bec2f8e62b335f1c14c48a1c8d0393bbe3ad9a3b804b6","metric":"review.wait_seconds","project":"demo","tags":{"actor":"user","head":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","pull":"42","repository":"9","review_id":"200","round":"1","state":"changes_requested"}},{"amount":165600,"at":1764720000,"id":"226642aeed951d05d1520e4f426036dd4544e872ea3edd1a9acb3064ab833036","metric":"review.author_seconds","project":"demo","tags":{"pull":"42","repository":"9","round":"2"}},{"amount":1,"at":1764806400,"id":"6a023140f7b69a0837dc5f25badccae9710dfa2cadc2b4a9ad6f6f30dec92ffd","metric":"review.decision","project":"demo","tags":{"actor":"bot","head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","pull":"42","repository":"9","review_id":"203","round":"2","state":"approved"}},{"amount":86400,"at":1764806400,"id":"25f14a3329a8215a98e8f9c69256b37ec0aaa0f76e90b26b51cc28ca0e4af1c0","metric":"review.wait_seconds","project":"demo","tags":{"actor":"bot","head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","pull":"42","repository":"9","review_id":"203","round":"2","state":"approved"}},{"amount":259200,"at":1764806400,"id":"18a19baf607122ae706a6e251e0420fc2b62faee0a512fa4e87167cd8fe0030a","metric":"review.approval_seconds","project":"demo","tags":{"actor":"bot","head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","pull":"42","repository":"9","review_id":"203","round":"2","state":"approved"}},{"amount":1800,"at":1764810000,"id":"f88eddf4bc980c019d4e7a16fa4e35ffcfdbaa117f67caa3bf1dc345aa75758e","metric":"review.check_seconds","project":"demo","tags":{"check_id":"300","head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","repository":"9","state":"success"}}],{"author_seconds":null,"head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","ignored":3,"incomplete":2,"number":42,"observed":1767000000,"open_seconds":null,"rounds":2}]}],[["demo",9,{"created_at":"2025-12-01T00:00:00Z","draft":false,"head":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"merged_at":"2025-12-05T00:00:00Z","number":42,"state":"closed","user":{"id":1}},[{"created_at":"2025-12-01T03:00:00Z","event":"review_requested","id":110},{"created_at":"2025-12-01T06:00:00Z","event":"closed","id":111},{"created_at":"2025-12-01T07:00:00Z","event":"reopened","id":112}],[{"commit_id":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","id":210,"state":"CHANGES_REQUESTED","submitted_at":"2025-12-01T02:00:00Z","user":{"id":2,"type":"User"}},{"commit_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":211,"state":"APPROVED","submitted_at":"2025-12-01T05:00:00Z","user":{"id":2,"type":"User"}}],[]],{"ok":[[{"amount":1,"at":1764554400,"id":"d6bbcb4bc17852846c8f3226fa25682a4573accb76a5ac6d740b8587b8da74ee","metric":"review.decision","project":"demo","tags":{"actor":"user","head":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","pull":"42","repository":"9","review_id":"210","round":"1","state":"changes_requested"}},{"amount":7200,"at":1764554400,"id":"334344cd290d1aa4652fec900a227faed665dc48c3baac44506fd401edb69228","metric":"review.wait_seconds","project":"demo","tags":{"actor":"user","head":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","pull":"42","repository":"9","review_id":"210","round":"1","state":"changes_requested"}},{"amount":3600,"at":1764558000,"id":"358e8c1d3539ad2f40db12db7ac2d2ebd7c2b08a7289461c79b8dc7b1fb0617e","metric":"review.author_seconds","project":"demo","tags":{"pull":"42","repository":"9","round":"2"}},{"amount":1,"at":1764565200,"id":"61f2a21b915a814f929e37e0bfeddf1dfddbc4c20a3a07a90983d3e83caeec92","metric":"review.decision","project":"demo","tags":{"actor":"user","head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","pull":"42","repository":"9","review_id":"211","round":"2","state":"approved"}},{"amount":7200,"at":1764565200,"id":"27e912d8fbeaa73dd6f21c366fb27537304f529491b7a7a0fd54941b865bd6fe","metric":"review.wait_seconds","project":"demo","tags":{"actor":"user","head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","pull":"42","repository":"9","review_id":"211","round":"2","state":"approved"}},{"amount":18000,"at":1764565200,"id":"877ed5cb2fe31b86ad6a015872de6cc4b02d9608b2f8ab3dbb724716cd49d03f","metric":"review.approval_seconds","project":"demo","tags":{"actor":"user","head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","pull":"42","repository":"9","review_id":"211","round":"2","state":"approved"}},{"amount":327600,"at":1764892800,"id":"44e9f1e06d40d5b4debea9cd2a5d604447f94ef9fad72b2b503d191162919525","metric":"review.merge_seconds","project":"demo","tags":{"head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","pull":"42","repository":"9"}}],{"author_seconds":null,"head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","ignored":0,"incomplete":0,"number":42,"observed":1767000000,"open_seconds":null,"rounds":3}]}],[["demo",9,{"created_at":"2025-12-01T00:00:00Z","draft":true,"head":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"merged_at":null,"number":42,"state":"open","user":{"id":1}},[],[{"commit_id":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","id":210,"state":"CHANGES_REQUESTED","submitted_at":"2025-12-01T02:00:00Z","user":{"id":2,"type":"User"}},{"commit_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":211,"state":"APPROVED","submitted_at":"2025-12-01T05:00:00Z","user":{"id":2,"type":"User"}}],[]],{"ok":[[],{"author_seconds":null,"head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","ignored":2,"incomplete":0,"number":42,"observed":1767000000,"open_seconds":null,"rounds":0}]}],[["demo",9,{"created_at":"2025-12-01T00:00:00Z","draft":"no","head":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"merged_at":null,"number":42,"state":"open","user":{"id":1}},[],[],[]],{"error":"review_readiness"}],[["demo",9,{"created_at":null,"draft":false,"head":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"merged_at":null,"number":42,"state":"open","user":{"id":1}},[],[],[]],{"error":"review_readiness"}],[["demo",9,{"created_at":"2025-12-01T00:00:00Z","draft":false,"head":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"merged_at":null,"number":42,"state":"open","user":{"id":1}},[{"created_at":"2025-11-01T00:00:00Z","event":"closed","id":1}],[],[]],{"error":"review_timeline"}],[["demo",9,{"created_at":"2025-12-01T00:00:00Z","draft":false,"head":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"merged_at":null,"number":42,"state":"open","user":{"id":1}},[{"created_at":"2025-12-01T00:00:00Z","event":"closed","id":1},{"created_at":"2025-12-01T00:00:00Z","event":"reopened","id":1}],[],[]],{"error":"review_duplicate"}],[["demo",9,{"created_at":"2025-12-01T00:00:00Z","draft":false,"head":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"merged_at":null,"number":42,"state":"open","user":null},[],[],[]],{"error":"review_author"}],[["demo",9,{"created_at":"2025-12-01T00:00:00Z","draft":false,"head":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"merged_at":null,"number":42,"state":"open","user":{"id":-1}},[],[],[]],{"error":"ci_identity"}],[["demo",9,{"created_at":"2025-12-01T00:00:00Z","draft":false,"head":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"merged_at":null,"number":42,"state":"open","user":{"id":1}},[],[],[{"head_sha":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}]],{"error":"github_check_head"}],[["demo",9,{"created_at":"2025-12-01T00:00:00Z","draft":false,"head":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"merged_at":null,"number":42,"state":"open","user":{"id":1}},[],[],[{"completed_at":"2025-12-04T01:00:00Z","conclusion":"odd","head_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":5,"status":"completed"}]],{"error":"review_check_state"}],[["demo",9,{"created_at":"2025-12-01T00:00:00Z","draft":false,"head":{"sha":"zz"},"merged_at":null,"number":42,"state":"open","user":{"id":1}},[],[],[]],{"error":"ci_head"}],[["demo",9,{"created_at":"2025-12-01T00:00:00Z","draft":false,"head":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"merged_at":null,"number":42,"state":"open","user":{"id":1}},[{"event":["x"]}],[],[]],{"raised":"TypeError"}],[["demo",9,{"created_at":"2025-12-01T00:00:00Z","draft":false,"head":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"merged_at":null,"number":42,"state":"open","user":{"id":1}},[],[{"commit_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","id":9,"state":"APPROVED","submitted_at":"2025-12-02T00:00:00Z","user":{"id":5,"type":["x"]}}],[]],{"raised":"TypeError"}],[["demo",9,{"created_at":"2025-12-01T00:00:00Z","draft":true,"head":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"merged_at":null,"number":42,"state":"open","user":{"id":1}},[{"created_at":"2025-12-02T00:00:00Z","event":"ready_for_review","id":7}],[{"commit_id":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","id":8,"state":"APPROVED","submitted_at":"2025-12-03T00:00:00Z","user":{"id":5}}],[]],{"ok":[[{"amount":1,"at":1764720000,"id":"810ad4023c58d6e7d8de9c9383b482479586d8e70a540422b8559c4263d26002","metric":"review.decision","project":"demo","tags":{"actor":"unknown","head":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","pull":"42","repository":"9","review_id":"8","round":"1","state":"approved"}},{"amount":86400,"at":1764720000,"id":"1242237c3c364ad54637167e4232695f6b8ebeed1ef78290173a0b62cdcfe9f5","metric":"review.wait_seconds","project":"demo","tags":{"actor":"unknown","head":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","pull":"42","repository":"9","review_id":"8","round":"1","state":"approved"}},{"amount":86400,"at":1764720000,"id":"5ae99e5b5dfb387dacf8e8809e4bbbaf56cbdd2d8d1f9e8f1e29601e3bd1347b","metric":"review.approval_seconds","project":"demo","tags":{"actor":"unknown","head":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","pull":"42","repository":"9","review_id":"8","round":"1","state":"approved"}}],{"author_seconds":null,"head":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","ignored":0,"incomplete":0,"number":42,"observed":1767000000,"open_seconds":null,"rounds":1}]}]],"stamp":[["2025-12-29T10:00:00Z",null],["2025-12-29T10:00:00.999999Z",null],["2026-12-29T10:00:00Z",null],["2025-12-29T10:00:00",null],["1970-01-01T00:00:00Z",null],["1970-01-01T00:00:00.000001Z",0],["1969-12-31T23:59:59Z",null],["2025-12-29T05:00:00-05:00",null],["2025-12-29T10:00:00Z\u00e9",null],["20251229T100000Z",null],["2025-W52-1T10:00Z",1766397600],["2025-12-29T24:00:00Z",null],["2025-12-29 10:00:00.5+01:00",1766998800],["2025-12-29T10:00:00+0100",1766998800],["garbage",null],["",null],[null,null],[5,null],["2025-12-29T10:00:00ZZ",null],["2026-01-01T00:00:00Z",null],["2025-12-29T09:20:00Z",1767000000]],"timing_proof":[[{"amount":0,"at":100,"id":"25fde5226611e20eefc8834e18cfb35bdb9a723f8d4e49b12413fdb7b7e0f324","metric":"ci.job_seconds","project":"demo","tags":{"conclusion":"cancelled","proof":"3180ddd51f595697f57888ba3a1448fb43cb677915e50f8fd21ab6b10017b4d1","reason":"runner_unassigned"}},"pppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppp",{"ok":"3180ddd51f595697f57888ba3a1448fb43cb677915e50f8fd21ab6b10017b4d1"}]]}"#;

    const ISO: &str = r#"[["2024-01-02T03:04:05+00:00",1704164645000000],["2024-01-02T03:04:05.123456-05:30",1704184445123456],["20240102T030405Z",1704164645000000],["2024-W01-1T00:00","N"],["2024W011T0000+0100",1704063600000000],["2024-W53","E"],["2020-W53-7","N"],["2024-02-29T24:00:00Z",1709251200000000],["2023-12-31T24:00+01:00",1704063600000000],["2024-01-02 03:04:05,5+01:02:03.5",1704160922000000],["2024-01-02T03","N"],["2024-01-02T0304","N"],["2024-01-02T030405.1234567+00",1704164645123456],["9999-12-31T23:59:59.999999+00:00",253402300799999999],["0001-01-01T00:00:00+01:00",-62135600400000000],["2024-06-30T12:00:00-23:59:59.999999",1719835199999999],["2024-01-01","N"],["2024W01","N"],["2024-W01","N"],["2024-W011","E"],["2024W0112","E"],["2024-01-01T12:+00:00",1704110400000000],["2024-01-01T1200001","E"],["2024-01-01T12:00:00.","E"],["2024-01-01T12.5","E"],["2024-01-01T12:00Z",1704110400000000],["2024-01-01T12:00:00Z\u0000",1704110400000000],["2025-12-29T10:00:00Z",1767002400000000],["1969-02-18T12:03:50.56+18:60",-27413769440000],["2024-01-01T12:+00:90",1704105000000000],["2024W01\uff1112","N"],["2025W337 22:55:10.769760342+10:60",1755431710769760],["2024-01-01\u00e9","E"],["2024W011\u00e912","N"],["2024-01-01\ud83d\ude0012:00","N"],["2024-01-01T12:00+23:59:59.999999",1704024000000001],["2024-01-01T12:00+24:00","E"],["2024-01-01T12:00+00:00:00.9999999",1704110400000000],["2024-01-01T12:00+00:99:99.999999",1704104360000001],["2024-01-02T03040512354567+00",1704164645123545],["1970W217T06:06:20-00:00",12377180000000],["2024-08-20T22:01:15.825706819Z",1724191275825706],["9714-08-24 05:01:39.923827831+05",244397347299923827],["0001W357 10:49:53+05:30:15.25",-62114496022250000],["0002W241T19:38:56+05",-62090184064000000],["2026W011T0000++010Z","E"],["0274-00-24 09:48:47.92411+05:30:15.25","E"],["2024-01\u00e9-01T52.5","E"],["2224-:53","E"],["0002-05-26 12:00:41","N"],["2025-11-20T08:16:32+05",1763608592000000],["202,0-W53-9","E"],["0001-13-02T07:18:00-0530","E"],["024-01-01T12:+00:05","E"],["20240-W01-1T010:00","E"],["2024-W01,100:00","E"],["0002W123T11:29:22.573+00:00",-62097280237427000],["2023-12-310T24:00+01:00","E"],["0240\u00000T030405Z","E"],["204-01-01T12\u0000:00Z","E"],["2024-W081","E"],["0002-06-24 14:11:59","N"],["20824-02-29T24:00:00Z","E"],["1969W214T22:53:16-00:00",-19271204000000],["202-W2-29T10:00:00Z","E"],["52024-06-30T12:00:0-2 3:59:59.999999","E"],["4503W276T24:42:49+00:00","E"],["2224W+Z11T0000+0100","E"],["0002-09-22T07:12:53-0530",-62081205427000000],["20\uff114-W08","E"],["224-01-01T14:00Z","E"],["2024-0T-01T12:0Z","E"],["0001W425 06:44:54+00:00",-62110430106000000],["202-07-01T1,2.5","E"],["0001W278 07:57:20.980829-0530","E"],["20401-01T12:00:00\u0000","E"],["1970-02-04T05:29:37.58407535-0530",2977177584075],["2024-01-01T12: 00:00T\u0000","E"],["2024-W01-1T.0:00","E"],["1970-13-01 19:29:18.1+05","E"],["202TW0113\uff110000+0100","E"],["1969-12-25T11:15:49+10:03",-600431000000],["20W4-01-02T030405.1234567+00","E"],["2024-01-02 03:04:05,5+01.:02:03.5","E"],["20520-W53-7","E"],["9999W040 07:40:53+05","E"],["2000-02-28T16:53:29+13:49",951707069000000],["1752-01-30T19:22:26.6150Z",-6876851853385000],["22024W01","E"],["20W4-01\u00e9-01W","E"],["7055-09-18 13:13:44+05:30:15.25",160489583008750000],["2000-09-16T14:25:11+05",969096311000000],["2024-02-29T4:0,00Z","E"],["0664W494 15:57:29+05",-41183816551000000],["202\uff114-01-02T0304","E"],["0002-10-24 10:20:25.40-0530",-62078429374600000],["2074-0,01T12:00Z","E"],["0002-07-03T02:57:14","N"],["3020-W53-7","E"],["2000W541T19:43:28.58548","E"],["2025-01-16 08:32:53.870-0530",1737036173870000],["9999-22-31T23:59:59.999999+00\uff1100","E"],["2025W442T09:14:12-0530",1761662652000000],["2024-W531","E"],["2024-01-02 T03","E"],["2024W011T0000+010 ","E"],["2024606-01T12:00:00Z\u0000","E"],["2024-01302T0304","E"],["2024-01-01T142:00T30.","E"],["2023-62-31T24:00+1:70","E"],["2000-02-02T22:17:33.6101219+02:39",949520313610121],["Z0001-0-01T00:00:00+01:00","E"],["2023-12-31T24:00+1:3Z00","E"],["0184W243 01:30:37.20161Z",-56346877762798390],["20Z5-12-29T10:00:00Z","E"],["2024-01-01T19:+00:00",1704135600000000],["2025W178T06:50:21-0530","E"],["2025-00-19T00:46:52.0-00:00","E"],["2024-01-0:1T12:00:00Z","E"],["202411W-01T12:00Z","E"],["2024-01-01T1200:005Z","E"],["2:024-W53","E"],["0002W272 10:33:21.1Z",-62088297998900000],["1969-13-11T06:28:08.5-0530","E"],["2025-12-29T10:00:0-","E"],["2024-W01+-011T12:+00:00","E"],["2,24-53","E"],["2024-01-042T03:07:05.123456-05:30","E"],["1970W260T03:09:41.4468+05:30:15.25","E"],["2024W9172","E"],["2024-W01-51T00:00","E"],["0001901-01T00,00:00+01:00","E"],["9999-12-29T06:26:32-00:00",253402064792000000],["0002W473T13:34:45+18:09",-62076170055000000],["2044-018-01T2:00:00.","E"],["20Z240W0112","E"],["2024-01-02 0::074:05,5+01:02:03.5","E"],["2024-01-02T703:04:05.12345-05:230","E"],[":999-12-31T23:59:59.999999+00:00","E"],["2024-01-1Z T1200001","E"],["22\uff11-W53","E"],["2025-01-24T20:35:17+06:09",1737728777000000],["22-W\u00e911","E"],["20249-1-02T030405.1234567+00","E"],["0002W095T20:27:13+00:00",-62098889567000000],["025-11-2.T10:00:00Z","E"],["2024-001T12.5","E"],["2024W0711T0000+0100","E"],["T902W0112","E"],["9999-1-31T23 :59:59.999999+00:00","E"],["0002-12-25T13:06:06.6982931-00:00",-62073082433301707],["0002-08-09T09:03:55.56379+05",-62085038164436210],["Z2024-1-53","E"],["2024-01-02 03:04:05,5+01:02:93.5W","E"],["9\u000099-12-31T23:59:59.9\u00009999900:00","E"],["21024-0W01","E"],["9999T2-31T23:59:59.999999+00:00","E"],["20240172T030405Z","E"],["2024-01-01T12 5","E"],["2024-06-30T12:00:00-23:59:59.99999Z","E"],["9999-12-3122Z:59:59.999999+02:00","E"],["2024-01-0Z5","E"],["0001-01-01T70:00:006+01:0","E"],["2024-01-Z01T12:00:050W.","E"],["2.40102T030405 ","E"],["2T24-01-02T03:04:05.123456-05:30","E"],["1969-12-01 13:16:48.33+00:27",-2632211670000],["2024\uff11-W01-1T00:0\u00e9","E"],["0002-06-17T18:12:12.5754129+05:30:15.25",-62089586282674588],["202-01-024T0304","E"],["2024-01-01T12000Z",1704110400000000],["1969W448T14:23:59+00:00","E"],["2023-1Z-31T24:00+01:00","E"],["2024-0Z-02T0Z3","E"],["2024-06-30\uff11T12:00:00-23:59:59.999999","E"],["2025-01-1T1200001","E"],["0024-01-01T12.5","E"],["2-24-01-01T12:+00:00","E"],["20242-01-01T12006001","E"],["2024-1-020304","E"],["20324W01","E"],["2024-01-00T03 4","E"],["1970-06-00T07:14:21.57172915+05:30:15.25","E"],["2024-Z1-02T0304","E"],["204 -01-01TT2:00:00.","E"],["2024-01-01\u000012:00:00Z\u0000",1704110400000000],["2024-T1-02T0304","E"],["2024-0102T-3+04:05.123456-05:30","E"],["9999W082T09:02:53.6346+23:49",253375290833634600],["2024-06-21 10:54:55+00:00",1718967295000000],["2020-W53\uff11","E"],["1970W218T14:42:05+05","E"],["02024-01-01T12:00Z","E"],["20.240102T03.005Z","E"],["1970W230T13:00:12.13+05:30:15.25","E"],["2020-W\uff115-7","E"],["9999-03-31 04:55:06.2-0530",253378491906200000],["20204-W01","E"],[".024-01-02T03:04:505+00:00","E"],["2024W440T03:29:00.14263559Z","E"],["224-1-01T12:+00:0Z","E"],["2000-04-11 21:25:51+00:00",955488351000000],["2024-0+-02T0304","E"],["2024-01-01T\u0000200:00Z\u0000","E"],[" 2024-0101T12:00:00","E"],["1970W024T22:39:56.79+00:00",686396790000],["2024-W01-15T00:000","E"],["2025W544T08:08:15+00:00","E"],["2024-02-29T24+00::0Z","E"],["2:4W0\uff111","E"],["20924-01-02T00405.124567+00","E"],["2024-01-02T0-3:04:5+00:00","E"],["1969W295T21:17:19+00:00",-14352161000000],["9999W438 08:23:12+18:01","E"],["2025-12-79T10:00:00Z","E"],["2\u00e924Z-01-01T12.5","E"],["9999-00-29T18:01:26.455701+00:00","E"],["9999-12-31T23:Z59:59.99,9999+00:00","E"],["0002-01-04T12:14:20.99586093+08:38",-62103788619004140],["2024906-30T12:700:00-23:59:59.999999","E"],["9999-912-31T23:9:59.999999+00:00","E"],["204W1","E"],["2024-0630T1:00:00-23:859:59.999999","E"],["2024-0Z-29T24:00:0+0Z","E"],["2024-0\u00e91-01T712:+00:00","E"],["2024-08-01","N"],["1870W412T03:39:31.35068918Z",-3131209228649311],["2024W278T16:56:02.52+05","E"],["6046-09-16T18:18:27.4940+05",128648524707494000],["2024-1-01T12:+,000","E"],["0002-09-30 10:40:38.500+00:24",-62080523001500000],["2000-12-00T04:57:21-00:00","E"],["0002W060T16:36:06-0530","E"],["202\u0000-01-01T12:+080:00","E"],["20240102T03040+Z","E"],["2+024-01-02T03:04:05+00:0\u00e9","E"],["1969-05-29T18:23:19+09:55",-18718301000000],["2024-01-02T503:04:05+00:00","E"],["2024-01-01T12:00+09:23",1704076620000000],["2024-01-01T12:00+3869","E"],["\u0000024-01-01T12:00:00+05:30","E"],["20\u00df4-W01T12","E"],["2024-01-01T12:00+66:28","E"],["2024W0\u00e911T12","E"],["2024-01-01T12:00+3805","E"],["2024-01-01T12:00-8955:36","E"],["2024-01- 01T12:00","E"],["2024-01-01T12:00+2059",1704034860000000],["2024-01-01T12:00-00:08",1704110880000000],["2024-01-01T12:00-9781","E"],["2024-01-01T12:00+64:16","E"],["2024-01-01T12:00-24:36:18","E"],["2024-01-01T12:00-8115","E"],["2024-01-01T12:00-89:10.2285587","E"],["2024-W01-1T1\u0000","E"],["2024-01-01T12:00+5025","E"],["2024-01-01T12:00+45:74:60","E"],["2024-W01\uff11-1T12","E"],["2024-0\u00df1-01T12:00","E"],["2024-W01-\u00df1T12","E"],["2024-W01T1T2","E"],["2024-01-01T12:00-5714","E"],["2024-01-01T12:00+3025","E"],["2024-01-01T12:00+6228","E"],["2024-01-01T12:00+3865","E"],["2024-01-01T12:00-77:46:97","E"],["2024-01-01T12:00-31:29","E"],["2024-W01-1T\ud83d\ude002","E"],["2024-01-01T12:00+72:30","E"],["20240\u008001T1200","E"],["2024-0 1-01T23:59:59.5-01:00","E"],["2024-01-01T12:00+98:66","E"],["2024W011\ud83d\ude0012","N"],["2024-01-01T12:00-88:11","E"],["2024-01-01T12:00+63:41","E"],["2024\u00df01-01T12:00:00+05:30","E"],["2024-01-0 1T12:00:00+05:30","E"],["2024W011\uff11T12","E"],["2024-01-01T12:00-48:60.0892095","E"],["2024-01-01T12:00+32:77:13.76","E"],["2024-01-01T12:00-30","E"],["2024T01-01T23:59:59.5-01:00","E"],["2024-01-01T12:00-9160","E"],["2024-01-01T12:00+7691","E"],["2024-01-01T12:00-86","E"],["2024-01-01T12:00-0888",1704144480000000],["2024W01T\u00802","E"],["2024\u00800101T1200","E"],["20240101 1200","N"],["2024-01-01T12:00-6723:01.7794329","E"],["2024-01-01T12:00-08:02",1704139320000000],["2024-01-01T12:00+92:32","E"],["2024-01-01T12:00-1775",1704176100000000],["2024-01-01T12:00\ud83d\ude00:00+05:30","E"],["2024-01-01T12:00-10:26:01",1704147961000000],["2024-01-01T12:00+9570:71.76113","E"],["2024T-01-01T12:00:00+05:30","E"],["2024-W\u00801-1T12","E"],["2024-01-01T12:00-85:97:97","E"],["2024-01-01 T23:59:59.5-01:00","E"],["2024-01-01\u000023:59:59.5-01:00",1704157199500000],["2024-01-01T12:00-38:05","E"],["2024-W01 -1T12","E"],["2024-01-01T12:00-28:90","E"],["2024-01-01T12:00+91:74:87.41","E"],["2024-01-01T12:00-7926","E"],["2024-01-01T\ud83d\ude003:59:59.5-01:00","E"],["2024-01-01T12:00-8282","E"],["2024-01-01T12:00-89:60","E"],["2024-01-01T12:00+26:60","E"],["2024-01-01T12:00-06:90",1704137400000000],["2024-01-01T12:00+3864","E"],["2024-01-01T12:00-10:42.3160670","E"],["2024-W\u00001-1T12","E"],["2024-01-01T12:00+93:98","E"],["2024-01-01T12:00-7437:11.743106","E"],["2024-01-01T12:00+9835:67.22","E"],["2024-W01T12\u0000","N"],["\u00002024W01T12","E"],["2024-W01-1\uff1112","N"],["2024-01-01T12:00-7916","E"],["2024-01-01T12:00+29","E"],["2024-01-01T12:00+4884","E"],["2024-01-01T12:00:00+05:T30","E"],["2024-01-01T12:00+94:96","E"],["2024-W01-1T\u00e92","E"],["2024-01-01T12:00+82:99:33.564","E"],["2024-01-01T23:59:5\ud83d\ude00.5-01:00","E"]]"#;
}
