//! Port of `engine/metrics.py`: bounded, local-first observations. Reports never change grants or
//! promote work. Owns the `metrics.*` operations of `operations.METRICS`; the signed exchange
//! (`metrics.identity`, `share`, `export`, `trust`, `import`) belongs to `metric_exchange`, which is
//! not in Rust yet, so those requests go to Python before any effect.
//!
//! Helpers for other owners: `catalog`, `definition`, `advance`, `project_scope`, `check_fact`,
//! `review_snapshot`, `record`, `recent_by_metric`, `aggregate`, `participants`, `shared_tags`,
//! `feed_gaps`, `view` and `check`.

use super::Owner;
use super::metric_store::{self as store, Opened};
use super::{metric_ci, metric_events, outcome_evidence};
use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Store, now, require, safe};
use rusqlite::types::Value as Sql;
use rusqlite::{Connection, params_from_iter};
use serde_json::{Map, Value, json};
use std::collections::BTreeSet;

pub const OWNER: Owner = Owner {
    module: "metrics",
    ops: &[
        "metrics.catalog",
        "metrics.status",
        "metrics.scan",
        "metrics.otlp",
        "metrics.query",
        "metrics.compare",
        "metrics.explain",
        "metrics.record",
        "metrics.identity",
        "metrics.share",
        "metrics.export",
        "metrics.trust",
        "metrics.import",
    ],
    calls: &[],
    handle,
};

/// `EXTERNAL`: name, unit and description, in Python's order.
pub const EXTERNAL: &[(&str, &str, &str)] = &[
    (
        "intervention.minutes",
        "minutes",
        "Measured active operator time, including external help",
    ),
    (
        "intervention.rescue",
        "count",
        "Confirmed unplanned human rescue",
    ),
    (
        "intervention.recovery_seconds",
        "seconds",
        "Stop to verified recovery, by cause and actor",
    ),
    (
        "intervention.missed",
        "count",
        "Confirmed downstream safety miss",
    ),
    (
        "ticket.external_seconds",
        "seconds",
        "Union of observed external waits per episode",
    ),
    (
        "worker.unassigned_seconds",
        "seconds",
        "Wait without measured idle or concurrent work",
    ),
    (
        "worker.blocked_seconds",
        "seconds",
        "Measured unavailable slot time due to an external wait",
    ),
    (
        "worker.reuse_seconds",
        "seconds",
        "Other productive work during an external wait",
    ),
    (
        "worker.resume_seconds",
        "seconds",
        "Measured context recovery",
    ),
    (
        "worker.tool_seconds",
        "seconds",
        "Measured tool or provider latency",
    ),
    (
        "billing.direct_usd",
        "USD",
        "Matched incremental cash receipt",
    ),
    (
        "billing.allocated_usd",
        "USD",
        "Allocated shared expense with allocation rule",
    ),
    ("billing.unassigned_usd", "USD", "Unattributed residual"),
    (
        "billing.total_usd",
        "USD",
        "Provider total for reconciliation only",
    ),
    (
        "service.deployment",
        "count",
        "Verified production rollout per service",
    ),
    (
        "service.lead_seconds",
        "seconds",
        "Commit to production for a shipped change",
    ),
    (
        "service.failed",
        "fraction",
        "One flag per deployment requiring intervention",
    ),
    (
        "service.rework",
        "fraction",
        "One flag per deployment caused by a production incident",
    ),
    (
        "service.recovery_seconds",
        "seconds",
        "Failed deployment to verified restoration",
    ),
    (
        "outcome.accepted",
        "count",
        "Independently accepted result after observation, corrected on escape",
    ),
    (
        "evaluation.net_seconds",
        "seconds",
        "Measured avoided work after trial overhead",
    ),
];

/// `TAGS`.
pub const TAGS: &[&str] = &[
    "slot",
    "proof",
    "covered_by",
    "stage",
    "generation",
    "tree",
    "candidate",
    "run",
    "classification",
    "respondent",
    "lesson",
    "policy",
    "effort",
    "coverage",
    "actor",
    "cause",
    "reason",
    "outcome",
    "attempt",
    "ticket",
    "host",
    "worker",
    "rule",
    "release",
    "profile",
    "revision",
    "case",
    "runner",
    "service",
    "period",
    "provider",
    "deployment",
    "cohort",
    "method",
    "pool",
    "suite",
    "component",
    "class",
    "price",
    "workflow",
    "repository",
    "run_id",
    "job_id",
    "head",
    "conclusion",
    "pull",
    "state",
    "round",
    "review_id",
    "check_id",
    "origin",
    "grant",
    "kind",
    "allocation",
    "environment",
    "incident",
    "experiment",
    "trial",
    "model",
    "role",
    "risk",
];
pub const PROVIDER: &[&str] = &["github-actions", "github-review"];
pub const SOURCES: &[&str] = &[
    "github-actions",
    "github-review",
    "operator",
    "billing",
    "production",
];

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn canon(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

fn sql(e: rusqlite::Error) -> Error {
    py::sql_error(e)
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

/// `type(v) is int`: the integer, or None for bools, floats and everything else.
fn int_of(v: &Value) -> Option<i128> {
    match v {
        Value::Number(n) => n
            .as_i64()
            .map(i128::from)
            .or_else(|| n.as_u64().map(i128::from)),
        _ => None,
    }
}

fn get(d: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get_opt(d, key)?.cloned().unwrap_or(Value::Null))
}

fn get_or(d: &Value, key: &str, default: Value) -> Result<Value, Error> {
    Ok(py::get_opt(d, key)?.cloned().unwrap_or(default))
}

fn at(d: &Value, key: &str) -> Result<Value, Error> {
    py::at(d, key).cloned()
}

fn has(d: &Value, key: &str) -> bool {
    d.as_object().is_some_and(|m| m.contains_key(key))
}

fn among(v: &Value, options: &[&str]) -> bool {
    options.iter().any(|o| py::eq(v, &json!(o)))
}

/// `re.fullmatch("[a-f0-9]{n}", s)` for each allowed length.
fn hex(s: &str, lengths: &[usize]) -> bool {
    lengths.contains(&s.len()) && s.bytes().all(|b| matches!(b, b'a'..=b'f' | b'0'..=b'9'))
}

/// `str.isdigit()` for the ASCII text `safe` admits (and `isascii() and isdigit()`).
fn ascii_digits(s: &str) -> bool {
    !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit())
}

/// Rows of a query as dicts (`sqlite3.Row`).
fn query(db: &Connection, text: &str, args: &[Sql]) -> Result<Vec<Map<String, Value>>, Error> {
    let mut stmt = db.prepare(text).map_err(sql)?;
    let mut rows = stmt.query(params_from_iter(args.iter())).map_err(sql)?;
    let mut out = Vec::new();
    while let Some(r) = rows.next().map_err(sql)? {
        out.push(store::row_dict(r)?);
    }
    Ok(out)
}

/// Facts of a query, through `metric_store.decode`.
fn decoded(db: &Connection, text: &str, args: &[Sql]) -> Result<Vec<Value>, Error> {
    let mut stmt = db.prepare(text).map_err(sql)?;
    let mut rows = stmt.query(params_from_iter(args.iter())).map_err(sql)?;
    let mut out = Vec::new();
    while let Some(r) = rows.next().map_err(sql)? {
        out.push(store::decode(r)?);
    }
    Ok(out)
}

/// `catalog()`: `{**metric_events.METRICS, **metric_ci.METRICS, **EXTERNAL}` as name to
/// `[unit, description]`, in Python's order.
pub fn catalog() -> Map<String, Value> {
    let mut out = Map::new();
    for (name, unit, text) in metric_events::metrics() {
        out.insert(name.into(), json!([unit, text]));
    }
    for (name, (unit, text)) in metric_ci::METRICS {
        out.insert((*name).into(), json!([unit, text]));
    }
    for (name, unit, text) in EXTERNAL {
        out.insert((*name).into(), json!([unit, text]));
    }
    out
}

fn external(name: &str) -> bool {
    EXTERNAL.iter().any(|(n, _, _)| *n == name)
}

/// `definition()`.
pub fn definition() -> String {
    static DEFINITION: std::sync::OnceLock<String> = std::sync::OnceLock::new();
    DEFINITION
        .get_or_init(|| digest(&json!([1, catalog()])).unwrap_or_default())
        .clone()
}

/// `except (sqlite3.Error, ...)`: the sqlite3 exception classes.
fn sqlite_error(e: &Error) -> bool {
    matches!(
        e.exception.as_deref(),
        Some(
            "OperationalError"
                | "IntegrityError"
                | "ProgrammingError"
                | "DatabaseError"
                | "InterfaceError"
                | "DataError"
                | "NotSupportedError"
                | "InternalError"
        )
    )
}

/// `advance(c)`: optional telemetry may fall behind, but it cannot hold admission.
pub fn advance(c: &Store) -> Result<Value, Error> {
    match store::opened(c, &json!(definition())) {
        Ok(Opened { progress, .. }) => Ok(progress),
        Err(e) if e.code == FALLBACK => Err(e),
        Err(e)
            if py::is_error(&e)
                || sqlite_error(&e)
                || [
                    "OSError",
                    "ValueError",
                    "KeyError",
                    "TypeError",
                    "OverflowError",
                ]
                .iter()
                .any(|cls| py::raised(&e, cls)) =>
        {
            Ok(json!({"complete": false, "reason": "metrics_unavailable"}))
        }
        Err(e) => Err(e),
    }
}

/// `project_scope(c, a)`: the checked project of a request, or "".
pub fn project_scope(c: &Store, a: &Value) -> Result<String, Error> {
    let Some(project) = py::get_opt(a, "project")? else {
        return Ok(String::new());
    };
    let project = safe_value(project)?;
    c.need("project", &project)?;
    Ok(project)
}

/// `check_fact(f, p, source, available, peer)`.
pub fn check_fact(
    f: &Value,
    p: &str,
    source: &str,
    available: &Map<String, Value>,
    peer: bool,
) -> Result<(), Error> {
    let fields = ["project", "metric", "id", "at", "amount", "tags"];
    let shaped = match f {
        Value::Object(m) => {
            fields.iter().all(|k| m.contains_key(*k))
                && m.keys().all(|k| {
                    fields.contains(&k.as_str())
                        || k == "revision"
                        || k == "supersedes"
                        || (peer && k == "source")
                })
                && py::eq(&m["project"], &json!(p))
        }
        _ => false,
    };
    require(shaped, "metric_scope", "")?;
    let name = safe_value(&f["metric"])?;
    require(
        available.contains_key(&name) && !metric_events::installation(&name),
        "invalid_measure",
        "",
    )?;
    let id_ok = match &f["id"] {
        Value::String(s) => {
            (1..=180).contains(&s.chars().count())
                && s.bytes()
                    .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b':' | b'-'))
        }
        _ => false,
    };
    require(id_ok, "metric_identity", "")?;
    let time_ok = int_of(&f["at"]).is_some_and(|t| 0 < t && t <= i128::from(now()) + 30);
    require(time_ok, "metric_time", "")?;
    let amount = &f["amount"];
    let amount_ok = match amount {
        Value::Null => true,
        Value::Number(n) => match int_of(amount) {
            Some(i) => (0..=1_000_000_000_000_000_000).contains(&i),
            None => {
                let x = n.as_f64().unwrap_or(f64::NAN);
                (0.0..=1e18).contains(&x) && x.is_finite()
            }
        },
        _ => false,
    };
    require(amount_ok, "metric_amount", "")?;
    if available[&name][0] == "fraction" {
        require(
            [json!(0), json!(1), Value::Null]
                .iter()
                .any(|v| py::eq(amount, v)),
            "metric_fraction",
            "",
        )?;
    }
    let tags_ok = match &f["tags"] {
        Value::Object(m) if m.len() <= 20 => {
            let mut all = true;
            for (k, v) in m {
                if !TAGS.contains(&k.as_str()) {
                    all = false;
                    break;
                }
                safe_value(v)?;
            }
            all
        }
        _ => false,
    };
    require(tags_ok, "metric_tags", "")?;
    let revision = get_or(f, "revision", json!(1))?;
    require(
        int_of(&revision).is_some_and(|r| (1..1i128 << 63).contains(&r)),
        "metric_revision",
        "",
    )?;
    if has(f, "supersedes") {
        require(
            f["supersedes"].as_str().is_some_and(|s| hex(s, &[64])),
            "metric_revision",
            "",
        )?;
    }
    if PROVIDER.contains(&source) {
        // Tag values passed `safe` above: ASCII, so `isdigit()` means ASCII digits.
        let repository = get_or(&f["tags"], "repository", json!(""))?;
        let digits = match &repository {
            Value::String(s) => ascii_digits(s),
            _ => return Err(Error::raised("AttributeError")),
        };
        require(digits, "metric_repository", "")?;
        let prefix = if source == PROVIDER[0] {
            "ci."
        } else {
            "review."
        };
        require(name.starts_with(prefix), "metric_scope", "")?;
    } else if source == "controller" {
        require(peer && metric_events::is_metric(&name), "metric_scope", "")?;
    } else {
        let expected = if name.starts_with("billing.") {
            "billing"
        } else if name.starts_with("service.") {
            "production"
        } else {
            "operator"
        };
        require(external(&name) && source == expected, "metric_scope", "")?;
    }
    Ok(())
}

/// `review_snapshot(c, project, repository, pull, events)`: reconcile a complete pull request
/// timeline, including dismissed decisions.
pub fn review_snapshot(
    c: &Store,
    project: &str,
    repository: &Value,
    pull: &Value,
    events: &[Value],
) -> Result<Vec<Value>, Error> {
    let source = "github-review";
    let opened = store::opened(c, &json!(definition()))?;
    let state = opened.progress;
    require(py::truthy(&state["complete"]), "metrics_catching_up", "")?;
    let mut previous = Map::new();
    {
        let mut stmt = opened
            .db
            .prepare(
                "SELECT * FROM facts WHERE project=? AND source=? AND origin=''
               AND json_extract(tags,'$.repository')=? AND json_extract(tags,'$.pull')=?",
            )
            .map_err(sql)?;
        let args = [
            Sql::Text(project.into()),
            Sql::Text(source.into()),
            Sql::Text(py::str(repository)),
            Sql::Text(py::str(pull)),
        ];
        let mut rows = stmt.query(params_from_iter(args.iter())).map_err(sql)?;
        while let Some(r) = rows.next().map_err(sql)? {
            let fact = store::decode(r)?;
            let key = fact["ref"]
                .as_str()
                .ok_or_else(|| Error::new(FALLBACK, "non-text fact reference"))?
                .to_string();
            previous.insert(key, fact);
        }
    }
    drop(opened.db);
    let mut fresh = Vec::new();
    for event in events {
        if py::lt(&at(event, "at")?, &state["detail_since"])? {
            continue;
        }
        let mut event = event.clone();
        if let Some(prior) = previous.shift_remove(&store::reference("", source, &event)?) {
            event = py::merge(&event, json!({"revision": at(&prior, "revision")?}));
            let mut changed = false;
            for k in ["at", "amount", "tags"] {
                if !py::eq(&at(&prior, k)?, &at(&event, k)?) {
                    changed = true;
                    break;
                }
            }
            if changed {
                event = py::merge(
                    &event,
                    json!({"revision": py::add(&at(&prior, "revision")?, &json!(1))?,
                           "supersedes": at(&prior, "hash")?}),
                );
            }
        }
        fresh.push(event);
    }
    for old in previous.values() {
        if py::eq(&get(&old["tags"], "state")?, &json!("withdrawn")) {
            continue;
        }
        let tags = py::merge(&old["tags"], json!({"state": "withdrawn"}));
        fresh.push(json!({
            "project": project, "metric": old["metric"], "id": old["id"], "at": old["at"],
            "amount": null, "tags": tags,
            "revision": py::add(&old["revision"], &json!(1))?, "supersedes": old["hash"],
        }));
    }
    Ok(fresh)
}

/// `record(c, a, origin="", stamp=None)`: append a page of scoped observations.
pub fn record(c: &Store, a: &Value, origin: &str, stamp: Option<&Value>) -> Result<Value, Error> {
    let p = project_scope(c, a)?;
    let allowed = ["project", "source", "events", "complete", "feed"];
    require(
        !p.is_empty()
            && a.as_object()
                .is_some_and(|m| m.keys().all(|k| allowed.contains(&k.as_str()))),
        "metric_scope",
        "",
    )?;
    let source = get(a, "source")?;
    require(
        among(&source, SOURCES) || (!origin.is_empty() && source == "factory"),
        "invalid_metric_source",
        "",
    )?;
    let source = source.as_str().unwrap_or_default().to_string();
    let feed = safe_value(&get_or(a, "feed", json!(source))?)?;
    let events = get(a, "events")?;
    let mut complete = get_or(a, "complete", json!(true))?;
    let page_ok = match &events {
        Value::Array(e) => e.len() as i64 <= store::PAGE && complete.is_boolean(),
        _ => false,
    };
    require(page_ok, "invalid_metric_page", "")?;
    let events_list = events.as_array().cloned().unwrap_or_default();
    let available = catalog();
    let (mut prior, mut new, mut expired) = (0i64, Vec::<Value>::new(), 0i64);
    let mut seen: Map<String, Value> = Map::new();
    {
        let opened = store::opened(c, &json!(definition()))?;
        let progress = &opened.progress;
        let db = &opened.db;
        require(py::truthy(&progress["complete"]), "metrics_catching_up", "")?;
        for f in &events_list {
            require(f.is_object(), "invalid_metric_page", "")?;
            let kind = if source == "factory" {
                get(f, "source")?
            } else {
                json!(source)
            };
            let mut kinds: Vec<&str> = SOURCES.to_vec();
            kinds.push("controller");
            require(among(&kind, &kinds), "invalid_metric_source", "")?;
            let kind = kind.as_str().unwrap_or_default().to_string();
            check_fact(f, &p, &kind, &available, source == "factory")?;
            let mut f = f.clone();
            if origin.is_empty() && f["metric"] == "outcome.accepted" {
                let tags = f["tags"].clone();
                let ticket = c.need("ticket", &safe_value(&get(&tags, "ticket")?)?)?;
                let attempt = py::context_get(c, "attempt", &get(&tags, "attempt")?)?
                    .unwrap_or_else(|| json!({}));
                let valid = among(&get(&tags, "class")?, &["review", "product", "production"])
                    && py::eq(&at(&ticket, "project")?, &json!(p))
                    && py::eq(&get(&attempt, "ticket")?, &at(&ticket, "id")?)
                    && !py::truthy(&get(&ticket, "attempt")?)
                    && py::eq(&get(&ticket, "last_attempt")?, &get(&tags, "attempt")?)
                    && {
                        let ended = get_or(&attempt, "ended", json!(0))?;
                        py::lt(&json!(0), &ended)?
                            && py::le(&ended, &f["at"])?
                            && py::le(&f["at"], &json!(now()))?
                    }
                    && (!py::eq(&f["amount"], &json!(1))
                        || !among(
                            &get(&ticket, "state")?,
                            &["cancelled", "suspended", "rejected"],
                        ))
                    && [json!(0), json!(1), Value::Null]
                        .iter()
                        .any(|v| py::eq(&f["amount"], v))
                    && py::eq(
                        &f["id"],
                        &json!(dig(&json!([p, at(&ticket, "id")?, at(&tags, "class")?]))?),
                    )
                    && match get_or(&tags, "proof", json!(""))? {
                        Value::String(s) => hex(&s, &[64]),
                        _ => return Err(Error::raised("TypeError")),
                    };
                require(valid, "invalid_disposition", "")?;
            }
            if py::lt(&f["at"], &progress["detail_since"])? {
                require(stamp.is_some(), "metric_outside_retention", "")?;
                expired += 1;
                complete = json!(false);
                continue;
            }
            let reference = store::reference(origin, &kind, &f)?;
            let mut picked = Map::new();
            for k in ["metric", "id", "at", "amount", "tags"] {
                picked.insert(k.into(), f[k].clone());
            }
            let h = dig(&Value::Object(picked))?;
            if let Some(known) = seen.get(&reference) {
                require(known == &json!(h), "metric_conflict", "")?;
                prior += 1;
                continue;
            }
            seen.insert(reference.clone(), json!(h));
            let old = query(
                db,
                "SELECT revision,hash FROM facts WHERE origin=? AND ref=?",
                &[Sql::Text(origin.into()), Sql::Text(reference)],
            )?
            .into_iter()
            .next()
            .map(Value::Object);
            if let Some(o) = &old
                && source == "github-actions"
                && get(&f["tags"], "reason")? == "runner_unassigned"
            {
                f = metric_ci::reconcile_timing(&f, o, &json!(h))?;
            }
            let rev = get_or(&f, "revision", json!(1))?;
            if let Some(o) = &old
                && py::eq(&o["hash"], &json!(h))
                && (py::eq(&rev, &o["revision"]) || source == "factory")
            {
                prior += 1;
                continue;
            }
            if source == "factory" {
                let newer = match &old {
                    None => true,
                    Some(o) => py::lt(&o["revision"], &rev)?,
                };
                require(newer, "metric_conflict", "")?;
            } else {
                let fresh = old.is_none() && py::eq(&rev, &json!(1)) && !has(&f, "supersedes");
                let next = match &old {
                    Some(o) => {
                        py::eq(&rev, &py::add(&o["revision"], &json!(1))?)
                            && py::eq(&get(&f, "supersedes")?, &o["hash"])
                    }
                    None => false,
                };
                require(fresh || next, "metric_conflict", "")?;
            }
            new.push(f);
        }
    }
    let payload = canon(&Value::Array(new.clone()))?.into_bytes();
    require(payload.len() <= 1024 * 1024, "metric_page_too_large", "")?;
    let receipt = dig(&json!([p, origin, feed, source, events, complete]))?;
    if !new.is_empty() {
        let blob = c.blob(&payload)?;
        let mut batch = Map::new();
        batch.insert("project".into(), json!(p));
        batch.insert("origin".into(), json!(origin));
        batch.insert("source".into(), json!(source));
        batch.insert("count".into(), json!(new.len()));
        batch.insert("blob".into(), json!(blob));
        c.put("metric_batch", &receipt, &batch, Some(0))?;
    }
    let key = dig(&json!([p, origin, feed, source]))?;
    let observed = match stamp {
        Some(s) if py::truthy(s) => s.clone(),
        _ => json!(now()),
    };
    let mut head = Map::new();
    head.insert("project".into(), json!(p));
    head.insert("origin".into(), json!(origin));
    head.insert("source".into(), json!(source));
    head.insert("feed".into(), json!(feed));
    head.insert("receipt".into(), json!(receipt));
    head.insert("complete".into(), complete.clone());
    head.insert("observed".into(), observed.clone());
    let prev = c.get("metric_feed", &key)?.unwrap_or_else(|| json!({}));
    let mut changed = false;
    for (k, v) in &head {
        if k != "observed" && !py::eq(&get(&prev, k)?, v) {
            changed = true;
            break;
        }
    }
    if changed
        || py::le(
            &json!(900),
            &py::sub(&observed, &get_or(&prev, "observed", json!(0))?)?,
        )?
    {
        c.put("metric_feed", &key, &head, None)?;
    }
    Ok(json!({
        "source": source, "project": p, "accepted": new.len(), "duplicates": prior,
        "expired": expired, "complete": complete, "receipt": receipt,
    }))
}

/// `recent_by_metric(c, project, names, since, limit=50)`: sample each series independently so
/// noisy telemetry cannot evict rare outcomes. Returns the groups, the truncated names and
/// whether the projection is complete.
/// `recent_by_metric` result: rows by metric, truncated metrics and whether the feed is complete.
pub type Recent = (Map<String, Value>, BTreeSet<String>, Value);

pub fn recent_by_metric(
    c: &Store,
    project: &str,
    names: &[String],
    since: i64,
    limit: i64,
) -> Result<Recent, Error> {
    require(
        !names.is_empty() && names.len() <= 64 && 0 < limit && limit <= 500,
        "invalid_metric_window",
        "",
    )?;
    let (mut groups, mut truncated) = (Map::new(), BTreeSet::new());
    let opened = store::opened(c, &json!(definition()))?;
    let detail = opened.progress["detail_since"].as_i64().unwrap_or(0);
    for name in names {
        let found = decoded(
            &opened.db,
            "SELECT * FROM facts WHERE project=? AND origin='' AND metric=? AND at>=?
                AND json_extract(tags,'$.state') IS NOT 'withdrawn'
                ORDER BY at DESC,seq DESC,ref LIMIT ?",
            &[
                Sql::Text(project.into()),
                Sql::Text(name.clone()),
                Sql::Integer(since.max(detail)),
                Sql::Integer(limit + 1),
            ],
        )?;
        if !found.is_empty() {
            groups.insert(
                name.clone(),
                Value::Array(found.iter().take(limit as usize).cloned().collect()),
            );
        }
        if found.len() as i64 > limit {
            truncated.insert(name.clone());
        }
    }
    Ok((groups, truncated, opened.progress["complete"].clone()))
}

/// `aggregate(rows)`.
pub fn aggregate(rows: &[Value]) -> Result<Value, Error> {
    let mut samples: Vec<Value> = rows
        .iter()
        .map(|r| at(r, "amount"))
        .collect::<Result<Vec<_>, _>>()?
        .into_iter()
        .filter(|v| !v.is_null())
        .collect();
    for pair in samples.windows(2) {
        py::ordering(&pair[0], &pair[1])?;
    }
    py::sort_by_key(&mut samples, Value::clone);
    let n = samples.len();
    let rank = |k: usize| -> Value {
        if n == 0 {
            return Value::Null;
        }
        let i = ((k * n) as f64 / 100.0).ceil() as usize;
        samples[i - 1].clone()
    };
    let (total, mean) = if n > 0 {
        let mut floats = Vec::with_capacity(n);
        for s in &samples {
            floats.push(py::Num::of(s)?.float());
        }
        let total = crate::pylib::fsum(floats).map_err(|_| Error::raised("OverflowError"))?;
        (
            py::Num::Float(total).value()?,
            py::Num::Float(total / n as f64).value()?,
        )
    } else {
        (Value::Null, Value::Null)
    };
    let times = rows
        .iter()
        .map(|r| at(r, "at"))
        .collect::<Result<Vec<_>, _>>()?;
    let latest = if times.is_empty() {
        Value::Null
    } else {
        py::extreme(&times, true)?.clone()
    };
    Ok(json!({
        "count": rows.len(), "observed": n, "missing": rows.len() - n, "total": total,
        "mean": mean, "p50": rank(50), "p95": rank(95), "p99": rank(99), "latest": latest,
    }))
}

/// `participants(c, project, name=None)`: enabled factory peers for a project.
pub fn participants(
    c: &Store,
    project: &str,
    name: Option<&str>,
) -> Result<Map<String, Value>, Error> {
    let mut peers = Map::new();
    for pin in c.all("metric_peer")? {
        if !py::truthy(&at(&pin, "enabled")?) || !py::eq(&at(&pin, "project")?, &json!(project)) {
            continue;
        }
        if at(&pin, "source")? != "factory" {
            continue;
        }
        if let Some(n) = name
            && !n.is_empty()
            && !py::within(&at(&pin, "metrics")?, &json!(n))?
        {
            continue;
        }
        let seen = get(&pin, "observed")?;
        let current = py::truthy(&seen) && {
            let until = py::add(&seen, &at(&pin, "freshness")?)?;
            py::le(&json!(now()), &until)? && py::truthy(&at(&pin, "complete")?)
        };
        let peer = match at(&pin, "peer")? {
            Value::String(s) => s,
            _ => return Err(Error::new(FALLBACK, "non-text peer name")),
        };
        peers.insert(
            peer,
            json!({"source": pin["source"], "sequence": get_or(&pin, "sequence", json!(0))?,
                   "observed": seen, "current": current}),
        );
    }
    Ok(peers)
}

/// `shared_tags(project, instance, source, tags, metric)`.
pub fn shared_tags(
    project: &str,
    instance: &str,
    source: &Value,
    tags: &Value,
    metric: &str,
) -> Result<Value, Error> {
    let Value::Object(tags) = tags else {
        return Err(Error::raised("AttributeError"));
    };
    let mut out = Map::new();
    if outcome_evidence::METRICS
        .iter()
        .any(|(n, _, _)| *n == metric)
    {
        for (k, v) in tags {
            if !TAGS.contains(&k.as_str()) || k == "provider" {
                continue;
            }
            let categories: &[&str] = match k.as_str() {
                "state" => &["outside_cohort"],
                "role" => &["baseline", "candidate"],
                "method" => &["agent", "control"],
                "actor" => &["human", "agent", "unknown"],
                _ => &[],
            };
            let value = if among(v, categories) {
                v.clone()
            } else {
                json!(dig(&json!([project, k, v]))?)
            };
            out.insert(k.clone(), value);
        }
        return Ok(Value::Object(out));
    }
    let provider = source.as_str().is_some_and(|s| PROVIDER.contains(&s));
    if !provider {
        // Only controlled categories survive in cleartext. Peer-local IDs
        // must stay joinable across observations but never reveal source labels.
        for (k, v) in tags {
            if !TAGS.contains(&k.as_str()) {
                continue;
            }
            let categories: &[&str] = match k.as_str() {
                "role" => &[
                    "implementation",
                    "evaluation",
                    "review",
                    "verification",
                    "planning",
                    "delivery",
                ],
                "risk" => &["routine", "low", "medium", "high", "critical", "other"],
                "class" => &["review", "production", "product"],
                "outcome" => &[
                    "submitted",
                    "ready",
                    "repair",
                    "refined",
                    "rejected",
                    "cancelled",
                    "suspended",
                    "completed",
                ],
                _ => &[],
            };
            if !categories.is_empty() {
                py::hashable(v)?;
            }
            let keep = among(v, categories)
                || (k == "cohort"
                    && match v {
                        Value::String(s) => hex(s, &[64]),
                        _ => return Err(Error::raised("TypeError")),
                    });
            let value = if keep {
                v.clone()
            } else {
                json!(dig(&json!([project, instance, k, v]))?)
            };
            out.insert(k.clone(), value);
        }
        return Ok(Value::Object(out));
    }
    // Keep GitHub's numeric identifiers, hashes and finite categories.
    for (k, v) in tags {
        if !TAGS.contains(&k.as_str()) {
            continue;
        }
        let numeric_key = [
            "repository",
            "job_id",
            "review_id",
            "check_id",
            "workflow",
            "attempt",
            "pull",
            "run_id",
            "round",
        ]
        .contains(&k.as_str());
        let Value::String(s) = v else {
            // `v.isascii()` or `re.fullmatch(..., v)` on a value that is not text.
            return Err(Error::raised(if numeric_key {
                "AttributeError"
            } else {
                "TypeError"
            }));
        };
        let numeric = [
            "repository",
            "job_id",
            "review_id",
            "check_id",
            "workflow",
            "attempt",
            "pull",
            "run_id",
            "round",
        ]
        .contains(&k.as_str())
            && s.is_ascii()
            && py_isdigit(s);
        let known = ["conclusion", "actor", "state"].contains(&k.as_str())
            && [
                "success",
                "failure",
                "timed_out",
                "skipped",
                "neutral",
                "stale",
                "cancelled",
                "startup_failure",
                "action_required",
                "user",
                "bot",
                "unknown",
                "approved",
                "changes_requested",
                "withdrawn",
            ]
            .contains(&s.as_str());
        let value = if numeric || hex(s, &[40, 64]) || known {
            v.clone()
        } else {
            json!(dig(&json!([project, k, v]))?)
        };
        out.insert(k.clone(), value);
    }
    Ok(Value::Object(out))
}

/// `str.isdigit()` for ASCII text.
fn py_isdigit(s: &str) -> bool {
    ascii_digits(s)
}

/// `feed_gaps(c, project, name)`.
pub fn feed_gaps(c: &Store, project: &str, name: &str) -> Result<Vec<String>, Error> {
    let source = if outcome_evidence::METRICS.iter().any(|(n, _, _)| *n == name) {
        "evidence"
    } else {
        match name.split('.').next().unwrap_or("") {
            "ci" => "github-actions",
            "review" => "github-review",
            "billing" => "billing",
            "service" => "production",
            _ => {
                if !external(name) {
                    return Ok(vec![]);
                }
                "operator"
            }
        }
    };
    let mut gaps: BTreeSet<String> = BTreeSet::new();
    for f in c.all("metric_feed")? {
        if py::eq(&at(&f, "project")?, &json!(project))
            && !py::truthy(&at(&f, "origin")?)
            && at(&f, "source")? == source
            && !py::truthy(&at(&f, "complete")?)
        {
            gaps.insert("source_incomplete".into());
        }
    }
    for pin in c.all("metric_peer")? {
        if source == "evidence"
            && py::eq(&at(&pin, "project")?, &json!(project))
            && at(&pin, "source")? == source
            && !py::truthy(&at(&pin, "enabled")?)
            && py::truthy(&get(&pin, "receipt")?)
        {
            gaps.insert("observer_disabled".into());
        }
        if py::eq(&at(&pin, "project")?, &json!(project))
            && py::truthy(&at(&pin, "enabled")?)
            && at(&pin, "source")? == source
        {
            let stale = !py::truthy(&get(&pin, "complete")?) || {
                let until = py::add(
                    &get_or(&pin, "observed", json!(0))?,
                    &at(&pin, "freshness")?,
                )?;
                py::lt(&until, &json!(now()))?
            };
            if stale {
                gaps.insert("source_incomplete".into());
            }
        }
    }
    Ok(gaps.into_iter().collect())
}

/// `view(c, db, progress, project, a)`: one metric over a window, with its gaps.
pub fn view(
    c: &Store,
    db: &Connection,
    progress: &Value,
    project: &str,
    a: &Value,
) -> Result<Value, Error> {
    let keys = [
        "project", "metric", "since", "until", "filters", "group_by", "limit", "offset", "scope",
        "samples", "version",
    ];
    require(
        a.as_object()
            .is_some_and(|m| m.keys().all(|k| keys.contains(&k.as_str()))),
        "invalid_metric_query",
        "",
    )?;
    let name = safe_value(&get(a, "metric")?)?;
    let available = catalog();
    require(
        available.contains_key(&name) && project.is_empty() == metric_events::installation(&name),
        "metric_scope",
        "",
    )?;
    let scope = get_or(a, "scope", json!("local"))?;
    require(
        scope == "local" || (scope == "client" && !project.is_empty()),
        "metric_scope",
        "",
    )?;
    let client = scope == "client";
    let since = get_or(a, "since", progress["detail_since"].clone())?;
    let until = get_or(a, "until", json!(now() + 1))?;
    let group = get(a, "group_by")?;
    let filters = get_or(a, "filters", json!({}))?;
    let limit = get_or(a, "limit", json!(10))?;
    let offset = get_or(a, "offset", json!(0))?;
    let window = {
        let (s, u, l, o) = (
            int_of(&since),
            int_of(&until),
            int_of(&limit),
            int_of(&offset),
        );
        let mut ok = matches!((s, u), (Some(s), Some(u)) if 0 <= s && s < u && u <= i128::from(now()) + 31)
            && l.is_some_and(|l| (1..=100).contains(&l))
            && o.is_some_and(|o| (0..=10000).contains(&o))
            && get_or(a, "samples", json!(true))?.is_boolean();
        if ok {
            match &filters {
                Value::Object(m) if m.len() <= 10 => {
                    for (k, v) in m {
                        safe(k)?;
                        safe_value(v)?;
                    }
                }
                _ => ok = false,
            }
        }
        if ok && !group.is_null() {
            safe_value(&group)?;
        }
        ok
    };
    require(window, "invalid_metric_window", "")?;
    let since = int_of(&since).unwrap_or(0) as i64;
    let until = int_of(&until).unwrap_or(0) as i64;
    let limit = int_of(&limit).unwrap_or(0) as usize;
    let offset = int_of(&offset).unwrap_or(0) as usize;
    let definition = definition();
    require(
        py::eq(
            &get_or(a, "version", json!(definition))?,
            &json!(definition),
        ),
        "metric_definition_changed",
        "",
    )?;
    let pins = if client {
        participants(c, project, Some(&name))?
    } else {
        Map::new()
    };
    let mut gaps = feed_gaps(c, project, &name)?;
    if !py::truthy(&progress["complete"]) {
        gaps.push("projection_behind".into());
    }
    if py::lt(&json!(since), &progress["detail_since"])?
        || (!has(a, "since") && py::truthy(&progress["truncated"]))
    {
        gaps.push("outside_detail_window".into());
    }
    if client {
        if pins.is_empty() {
            gaps.push("no_participants".into());
        }
        if !pins.values().all(|p| py::truthy(&p["current"])) {
            gaps.push("participant_incomplete".into());
        }
    }
    let mut unique: Map<String, Value> = Map::new();
    let mut conflict: BTreeSet<String> = BTreeSet::new();
    let mut duplicates = 0usize;
    let mut origins = vec![json!("")];
    origins.extend(pins.keys().map(|k| json!(k)));
    let origins = Value::Array(origins);
    let evidence = outcome_evidence::METRICS.iter().any(|(n, _, _)| *n == name);
    // Cap every slice before aggregation. Never present a truncated sample as a full result.
    let found = decoded(
        db,
        "SELECT * FROM facts WHERE project=? AND metric=? AND at>=? AND at<?
        AND origin IN (SELECT value FROM json_each(?)) ORDER BY at DESC,ref,origin LIMIT 10001",
        &[
            Sql::Text(project.into()),
            Sql::Text(name.clone()),
            Sql::Integer(since),
            Sql::Integer(until),
            Sql::Text(canon(&origins)?),
        ],
    )?;
    for mut row in found {
        if unique.len() + duplicates >= 10000 {
            gaps.push("narrow_window".into());
            break;
        }
        let key = row["ref"]
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "non-text fact reference"))?
            .to_string();
        let source = row["source"].clone();
        if client
            && !py::truthy(&row["origin"])
            && (source.as_str().is_some_and(|s| PROVIDER.contains(&s)) || evidence)
        {
            row["tags"] = shared_tags(project, &c.instance, &source, &row["tags"], &name)?;
        }
        if let Some(other) = unique.get(&key) {
            duplicates += 1;
            if ["at", "amount", "tags"]
                .iter()
                .any(|k| !py::eq(&row[*k], &other[*k]))
            {
                conflict.insert(key);
            }
        } else {
            unique.insert(key, row);
        }
    }
    // Another observer can place this same provider event outside this
    // slice. Resolve that conflict before reporting either half of a comparison.
    if !pins.is_empty()
        && (name.starts_with("ci.") || name.starts_with("review.") || evidence)
        && !unique.is_empty()
    {
        let refs: Vec<Value> = unique.keys().map(|k| json!(k)).collect();
        for r in query(
            db,
            "
            SELECT ref FROM facts WHERE origin IN (SELECT value FROM json_each(?))
            AND ref IN (SELECT value FROM json_each(?)) AND (at<? OR at>=?)",
            &[
                Sql::Text(canon(&origins)?),
                Sql::Text(canon(&Value::Array(refs))?),
                Sql::Integer(since),
                Sql::Integer(until),
            ],
        )? {
            if let Some(Value::String(s)) = r.get("ref") {
                conflict.insert(s.clone());
            }
        }
    }
    if !pins.is_empty() && evidence && name.starts_with("release.") && !unique.is_empty() {
        let refs: Vec<String> = unique.keys().cloned().collect();
        let (by_release, overflow) =
            outcome_evidence::release_conflicts(db, project, &name, &origins, &refs)?;
        conflict.extend(by_release);
        if overflow {
            gaps.push("release_identity_limit".into());
        }
    }
    if !conflict.is_empty() {
        gaps.push("conflicting_observations".into());
    }
    let mut rows: Vec<Value> = Vec::new();
    let mut groups: Vec<(Value, Vec<Value>)> = Vec::new();
    for (reference, item) in &unique {
        if conflict.contains(reference)
            || among(
                &get(&item["tags"], "state")?,
                &["withdrawn", "outside_cohort"],
            )
        {
            continue;
        }
        let origin = py::or(&item["origin"], &json!("local")).clone();
        let tags = py::merge(
            &item["tags"],
            json!({"origin": origin, "source": item["source"]}),
        );
        let mut matched = true;
        if let Value::Object(m) = &filters {
            for (k, v) in m {
                if !py::eq(&get(&tags, k)?, v) {
                    matched = false;
                    break;
                }
            }
        }
        if !matched {
            continue;
        }
        rows.push(item.clone());
        if py::truthy(&group) {
            let label = get(&tags, group.as_str().unwrap_or_default())?;
            match groups.iter_mut().find(|(k, _)| py::eq(k, &label)) {
                Some((_, members)) => members.push(item.clone()),
                None => groups.push((label, vec![item.clone()])),
            }
        }
    }
    let stats = aggregate(&rows)?;
    if py::truthy(&stats["missing"]) {
        gaps.push("missing_values".into());
    }
    if !py::truthy(&stats["observed"]) {
        gaps.push("unobserved".into());
    }
    let mut breakdown = Vec::new();
    for (k, members) in &groups {
        let mut entry = Map::new();
        entry.insert("value".into(), k.clone());
        if let Value::Object(s) = aggregate(members)? {
            entry.extend(s);
        }
        breakdown.push(Value::Object(entry));
    }
    let items = if py::truthy(&group) {
        &breakdown
    } else {
        &rows
    };
    let page: Vec<Value> = items.iter().skip(offset).take(limit).cloned().collect();
    let mut result = Map::new();
    result.insert(
        "project".into(),
        if project.is_empty() {
            Value::Null
        } else {
            json!(project)
        },
    );
    result.insert("scope".into(), scope.clone());
    result.insert("metric".into(), json!(name));
    result.insert("unit".into(), available[&name][0].clone());
    result.insert("definition".into(), json!(definition));
    result.insert("since".into(), json!(since));
    result.insert("until".into(), json!(until));
    result.insert("filters".into(), filters.clone());
    result.insert("stats".into(), stats.clone());
    result.insert("progress".into(), progress.clone());
    result.insert("participants".into(), Value::Object(pins.clone()));
    result.insert("duplicates".into(), json!(duplicates));
    result.insert("conflicts".into(), json!(conflict.len()));
    result.insert("complete".into(), json!(gaps.is_empty()));
    result.insert("gaps".into(), json!(gaps));
    result.insert(
        "next_offset".into(),
        if offset + limit < items.len() {
            json!(offset + limit)
        } else {
            Value::Null
        },
    );
    if name == "service.deployment" {
        let per_day = if gaps.is_empty() {
            let total = py::mul(&stats["total"], &json!(store::DAY))?;
            py::truediv(&total, &json!(until - since))?
        } else {
            Value::Null
        };
        result.insert("per_day".into(), per_day);
    }
    if py::truthy(&group) {
        result.insert("group_by".into(), group.clone());
        result.insert("groups".into(), Value::Array(page));
    } else if py::truthy(&get_or(a, "samples", json!(true))?) {
        let samples = page
            .into_iter()
            .map(|r| match r {
                Value::Object(m) => Value::Object(
                    m.into_iter()
                        .filter(|(k, _)| !["id", "seq", "project", "metric"].contains(&k.as_str()))
                        .collect(),
                ),
                other => other,
            })
            .collect();
        result.insert("samples".into(), Value::Array(samples));
    }
    Ok(Value::Object(result))
}

/// `explain(c, db, p, a)`: local evidence for one observation.
pub fn explain(db: &Connection, p: &str, a: &Value) -> Result<Value, Error> {
    let shaped = !p.is_empty()
        && a.as_object()
            .is_some_and(|m| m.len() == 2 && m.contains_key("project") && m.contains_key("ref"));
    let ok = shaped
        && match &a["ref"] {
            Value::String(s) => hex(s, &[64]),
            _ => return Err(Error::raised("TypeError")),
        };
    require(ok, "metric_scope", "")?;
    let reference = a["ref"].as_str().unwrap_or_default().to_string();
    let found = decoded(
        db,
        "SELECT * FROM facts WHERE project=? AND origin='' AND ref=?",
        &[Sql::Text(p.into()), Sql::Text(reference)],
    )?;
    let Some(mut f) = found.into_iter().next() else {
        return Err(Error::new("unknown_observation", ""));
    };
    let mut links: Vec<Value> = Vec::new();
    let provider = f["source"].as_str().is_some_and(|s| PROVIDER.contains(&s));
    for k in [
        "ticket",
        "attempt",
        "tree",
        "job_id",
        "run_id",
        "pull",
        "release",
        "experiment",
    ] {
        if !py::within(&f["tags"], &json!(k))? {
            continue;
        }
        let mut matching = Map::new();
        matching.insert(k.into(), at(&f["tags"], k)?);
        if provider {
            if k == "attempt" {
                continue;
            }
            for key in ["repository", "run_id", "attempt", "pull"] {
                if py::within(&f["tags"], &json!(key))? {
                    matching.insert(key.into(), at(&f["tags"], key)?);
                }
            }
        }
        for r in query(
            db,
            "SELECT ref,metric,at,amount FROM facts WHERE project=? AND origin=''
                AND ref!=? AND NOT EXISTS (
                    SELECT 1 FROM json_each(?) AS labels
                    WHERE json_extract(tags,'$.'||labels.key) IS NOT labels.value
                ) ORDER BY at DESC,ref LIMIT 8",
            &[
                Sql::Text(p.into()),
                py::sql_param(&f["ref"])?,
                Sql::Text(canon(&Value::Object(matching))?),
            ],
        )? {
            if !links.iter().any(|link| py::eq(&link["ref"], &r["ref"])) {
                let mut link = r;
                link.insert("via".into(), json!(k));
                links.push(Value::Object(link));
            }
        }
    }
    if let Value::Object(m) = &mut f {
        m.shift_remove("seq");
        m.shift_remove("id");
    }
    links.truncate(24);
    Ok(json!({
        "project": p, "observation": f, "related": links, "basis": "observed_associations",
        "causal_effect": null, "next": "Compare matched cases under independent checks.",
    }))
}

/// `readiness.row(state, reason, owner, action, **evidence)`.
pub type ReadinessRow = fn(&str, &str, &str, &str, Map<String, Value>) -> Value;

/// `from readiness import row`, which `check` runs first.
fn readiness_row() -> Result<ReadinessRow, Error> {
    Err(crate::pending("readiness.row"))
}

/// `check(c, p, need)`: a readiness row for one declared measure.
pub fn check(c: &Store, p: &Value, need: &Value) -> Result<Value, Error> {
    let row = readiness_row()?;
    let attempt = || -> Result<Value, Error> {
        let opened = store::opened(c, &json!(definition()))?;
        let project = at(p, "id")?;
        let project = project
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "non-text project id"))?
            .to_string();
        let mut q = Map::new();
        q.insert("project".into(), json!(project));
        q.insert("metric".into(), at(need, "id")?);
        q.insert("scope".into(), get_or(need, "scope", json!("local"))?);
        q.insert("filters".into(), get_or(need, "filters", json!({}))?);
        q.insert("samples".into(), json!(false));
        view(c, &opened.db, &opened.progress, &project, &Value::Object(q))
    };
    let result = match attempt() {
        Ok(r) => r,
        Err(e)
            if py::is_error(&e)
                || sqlite_error(&e)
                || ["OSError", "ValueError", "KeyError"]
                    .iter()
                    .any(|cls| py::raised(&e, cls)) =>
        {
            return Ok(row(
                "blocked",
                "measure_unavailable",
                "agent",
                "Check the scope and recover the local projection.",
                Map::new(),
            ));
        }
        Err(e) => return Err(e),
    };
    let stats = result["stats"].clone();
    let mut info = Map::new();
    info.insert("stats".into(), stats.clone());
    info.insert("definition".into(), result["definition"].clone());
    info.insert("gaps".into(), result["gaps"].clone());
    info.insert("unit".into(), result["unit"].clone());
    let mut expected: Vec<Value> = Vec::new();
    for x in py::iterate(&get_or(need, "producers", json!([]))?)? {
        if !py::value::member(&expected, &x)? {
            expected.push(x);
        }
    }
    let peers = result["participants"]
        .as_object()
        .cloned()
        .unwrap_or_default();
    let same = expected.len() == peers.len()
        && expected
            .iter()
            .all(|x| x.as_str().is_some_and(|s| peers.contains_key(s)));
    if !expected.is_empty() && !same {
        return Ok(row(
            "blocked",
            "measure_participants_changed",
            "agent",
            "Verify the approved installation list and source receipts.",
            info,
        ));
    }
    if !py::eq(
        &get_or(need, "unit", result["unit"].clone())?,
        &result["unit"],
    ) {
        return Ok(row(
            "blocked",
            "measure_unit_changed",
            "agent",
            "Verify the measurement definition.",
            info,
        ));
    }
    if !py::truthy(&stats["observed"]) {
        return Ok(row(
            "unknown",
            "measure_unobserved",
            "agent",
            "Inspect source coverage and collect qualifying evidence.",
            info,
        ));
    }
    let freshness = get_or(need, "freshness", json!(86400))?;
    let mut stale = false;
    for peer in peers.values() {
        if !py::truthy(&peer["observed"])
            || py::lt(&py::add(&peer["observed"], &freshness)?, &json!(now()))?
        {
            stale = true;
            break;
        }
    }
    if stale
        || !py::truthy(&result["complete"])
        || py::lt(&py::add(&stats["latest"], &freshness)?, &json!(now()))?
        || py::lt(&stats["observed"], &get_or(need, "min_sample", json!(1))?)?
    {
        return Ok(row(
            "partial",
            "measure_incomplete",
            "agent",
            "Reconcile missing sources, freshness and the declared sample.",
            info,
        ));
    }
    Ok(row("ready", "measure_observed", "none", "", info))
}

/// `otlp(report)`: operational gauges only. No project identifiers, group labels or raw evidence.
pub fn otlp(report: &Value) -> Result<Value, Error> {
    let mut points = Vec::new();
    let complete = py::truthy(&report["complete"]);
    for stat in ["observed", "missing", "mean", "p95"] {
        let value = &report["stats"][stat];
        let summary = matches!(stat, "mean" | "p95");
        if value.is_null() || (!complete && summary) {
            continue;
        }
        let measurement = if summary {
            report["unit"].as_str().unwrap_or_default().to_string()
        } else {
            "count".to_string()
        };
        let unit = match measurement.as_str() {
            "seconds" => "s".to_string(),
            "bytes" => "By".to_string(),
            "minutes" => "min".to_string(),
            "fraction" => "1".to_string(),
            "count" => "1".to_string(),
            other => format!("{{{other}}}"),
        };
        let point = json!({
            "timeUnixNano": (i128::from(now()) * 1_000_000_000).to_string(),
            "asDouble": py::Num::Float(py::Num::of(value)?.float()).value()?,
        });
        points.push(json!({
            "name": format!("millwright.{}.{stat}", report["metric"].as_str().unwrap_or_default()),
            "unit": unit,
            "gauge": {"dataPoints": [point]},
        }));
    }
    let scope = json!({"name": "millwright", "version": report["definition"]});
    Ok(json!({"resourceMetrics": [{"scopeMetrics": [{"scope": scope, "metrics": points}]}]}))
}

/// `metric_outcomes.SCORE_METRICS`.
fn score_metrics() -> Result<Value, Error> {
    Err(crate::pending("metric_outcomes.SCORE_METRICS"))
}

/// `dict(a, **updates)`.
fn with(a: &Value, updates: Value) -> Value {
    py::merge(a, updates)
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    if matches!(
        op,
        "metrics.share"
            | "metrics.export"
            | "metrics.identity"
            | "metrics.trust"
            | "metrics.import"
    ) {
        return Err(crate::pending("metric_exchange.handle"));
    }
    let p = project_scope(c, a)?;
    let project = if p.is_empty() { Value::Null } else { json!(p) };
    if op == "metrics.catalog" {
        let score = if p.is_empty() {
            json!([])
        } else {
            score_metrics()?
        };
        let mut breakdowns: Vec<&str> = TAGS.to_vec();
        breakdowns.extend(["source", "origin"]);
        breakdowns.sort();
        breakdowns.dedup();
        let mut measures = Map::new();
        for (k, v) in catalog() {
            if p.is_empty() == metric_events::installation(&k) {
                measures.insert(k, json!({"unit": v[0], "description": v[1]}));
            }
        }
        let scopes = if p.is_empty() {
            json!(["local"])
        } else {
            json!(["local", "client"])
        };
        return Ok(json!({
            "score_metrics": score, "project": project, "definition": definition(),
            "breakdowns": breakdowns, "detail_seconds": store::DETAIL, "limit": 10000,
            "page": store::PAGE, "scopes": scopes,
            "exclusions": ["unobserved", "conflicting_observations", "expired_detail"],
            "collection": "local_journal", "external": "explicit", "measures": measures,
        }));
    }
    if op == "metrics.record" {
        return record(c, a, "", None);
    }
    if op == "metrics.scan" {
        return advance(c);
    }
    let opened = store::opened(c, &json!(definition()))?;
    let (db, progress) = (&opened.db, &opened.progress);
    match op {
        "metrics.status" => {
            let mut feeds = Vec::new();
            for f in c.all("metric_feed")? {
                if !py::truthy(&at(&f, "origin")?) && py::eq(&at(&f, "project")?, &json!(p)) {
                    feeds.push(
                        json!({"source": at(&f, "source")?, "complete": at(&f, "complete")?,
                                      "observed": at(&f, "observed")?}),
                    );
                }
            }
            Ok(json!({
                "project": project, "projection": progress, "feeds": feeds,
                "participants": participants(c, &p, None)?, "definition": definition(),
                "detail_seconds": store::DETAIL, "summary_seconds": store::SUMMARY,
            }))
        }
        "metrics.otlp" => {
            let keys = ["project", "metric", "since", "until"];
            require(
                a.as_object()
                    .is_some_and(|m| m.keys().all(|k| keys.contains(&k.as_str()))),
                "metric_scope",
                "",
            )?;
            otlp(&view(
                c,
                db,
                progress,
                &p,
                &with(a, json!({"samples": false})),
            )?)
        }
        "metrics.query" => view(c, db, progress, &p, a),
        "metrics.explain" => explain(db, &p, a),
        "metrics.compare" => {
            require(
                ["split", "since", "until"].iter().all(|k| has(a, k))
                    && int_of(&a["split"]).is_some(),
                "invalid_metric_window",
                "",
            )?;
            let mut args = with(a, json!({"samples": false}));
            let split = args
                .as_object_mut()
                .and_then(|m| m.shift_remove("split"))
                .unwrap_or(Value::Null);
            let left = view(c, db, progress, &p, &with(&args, json!({"until": split})))?;
            let right = view(c, db, progress, &p, &with(&args, json!({"since": split})))?;
            let comparable = py::truthy(&left["complete"]) && py::truthy(&right["complete"]);
            let difference = if comparable {
                py::sub(&right["stats"]["mean"], &left["stats"]["mean"])?
            } else {
                Value::Null
            };
            Ok(json!({
                "project": p, "before": left, "after": right, "comparable": comparable,
                "difference": difference, "causal_effect": null,
            }))
        }
        _ => Err(Error::new("unknown_operation", "")),
    }
}
