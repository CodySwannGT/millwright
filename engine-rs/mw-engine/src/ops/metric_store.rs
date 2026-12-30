//! `engine/metric_store.py`: rebuildable observations. The controller journal owns all receipts and
//! ordering. Helper-only: `metrics`, `metric_exchange`, `metric_outcomes` and `improvement` read the
//! projection through `opened`.
//!
//! `refresh` keeps Python's CPU budget (`time.process_time()`), which bounds how many events one
//! page projects; Rust may project more per page than Python on the same input, as a faster Python
//! would. `cpu_seconds` in the progress report is this process's own CPU time.

use super::outcome_evidence;
use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Store, now, require};
use rusqlite::types::{Value as Sql, ValueRef};
use rusqlite::{Connection, OpenFlags, OptionalExtension, Row, params_from_iter};
use serde_json::{Map, Value, json};
use std::path::Path;
use std::time::Duration;

pub const PAGE: i64 = 500;
pub const DAY: i64 = 86400;
pub const DETAIL: i64 = 30 * DAY;
pub const SUMMARY: i64 = 90 * DAY;
/// Half of the 64 MiB allowance is reserved for the rollback journal.
pub const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS cursor(seq INTEGER PRIMARY KEY, head TEXT, definition TEXT, instance TEXT,
                                  cpu REAL, pages INTEGER, floor INTEGER);
CREATE TABLE IF NOT EXISTS facts (
  origin TEXT, ref TEXT, project TEXT, source TEXT, metric TEXT, id TEXT,
  at INTEGER, amount REAL, tags TEXT, revision INTEGER, hash TEXT, seq INTEGER,
  PRIMARY KEY(origin,ref)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS lookup ON facts(project,metric,at DESC);
CREATE INDEX IF NOT EXISTS expires ON facts(at);
CREATE INDEX IF NOT EXISTS coverage ON facts(project,json_extract(tags,'$.case'),json_extract(tags,'$.covered_by'))
    WHERE metric='quality.uncovered' AND origin='';
CREATE INDEX IF NOT EXISTS outbound ON facts(project,origin,seq);
CREATE TABLE IF NOT EXISTS daily (
  project TEXT, source TEXT, metric TEXT, day INTEGER, n INTEGER, total REAL, missing INTEGER,
  PRIMARY KEY(project,source,metric,day)
) WITHOUT ROWID;
";

fn sql(e: rusqlite::Error) -> Error {
    // sqlite3.OperationalError and friends: Python reports the exception type.
    match e {
        rusqlite::Error::SqliteFailure(f, _)
            if f.code == rusqlite::ErrorCode::DatabaseBusy
                || f.code == rusqlite::ErrorCode::DatabaseLocked =>
        {
            Error::raised("OperationalError")
        }
        rusqlite::Error::SqliteFailure(f, _) if f.code == rusqlite::ErrorCode::DiskFull => {
            Error::raised("OperationalError")
        }
        rusqlite::Error::SqliteFailure(f, _)
            if f.code == rusqlite::ErrorCode::ConstraintViolation =>
        {
            Error::raised("IntegrityError")
        }
        _ => Error::raised("OperationalError"),
    }
}

fn item<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::value::getitem(v, key)
}

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// A value bound as Python's sqlite3 binds it.
fn bind(v: &Value) -> Result<Sql, Error> {
    Ok(match v {
        Value::Null => Sql::Null,
        Value::Bool(b) => Sql::Integer(i64::from(*b)),
        Value::Number(n) => match (n.as_i64(), n.is_u64()) {
            (Some(i), _) => Sql::Integer(i),
            (None, true) => return Err(Error::raised("OverflowError")),
            _ => Sql::Real(n.as_f64().unwrap_or(f64::NAN)),
        },
        Value::String(s) => Sql::Text(s.clone()),
        _ => return Err(Error::raised("ProgrammingError")),
    })
}

/// A column as Python's sqlite3 returns it.
fn column(v: ValueRef) -> Result<Value, Error> {
    Ok(match v {
        ValueRef::Null => Value::Null,
        ValueRef::Integer(i) => json!(i),
        ValueRef::Real(f) => serde_json::Number::from_f64(f)
            .map(Value::Number)
            .ok_or_else(|| Error::new(FALLBACK, "non-finite stored number"))?,
        ValueRef::Text(t) => Value::String(
            String::from_utf8(t.to_vec()).map_err(|_| Error::raised("OperationalError"))?,
        ),
        ValueRef::Blob(_) => return Err(Error::new(FALLBACK, "bytes column")),
    })
}

/// `dict(row)` for a `sqlite3.Row`.
pub fn row_dict(row: &Row) -> Result<Map<String, Value>, Error> {
    let mut out = Map::new();
    let stmt = row.as_ref();
    for i in 0..stmt.column_count() {
        let name = stmt.column_name(i).map_err(sql)?.to_string();
        out.insert(name, column(row.get_ref(i).map_err(sql)?)?);
    }
    Ok(out)
}

fn rows(db: &Connection, query: &str, args: &[Sql]) -> Result<Vec<Map<String, Value>>, Error> {
    let mut stmt = db.prepare(query).map_err(sql)?;
    let mut found = stmt.query(params_from_iter(args.iter())).map_err(sql)?;
    let mut out = Vec::new();
    while let Some(r) = found.next().map_err(sql)? {
        out.push(row_dict(r)?);
    }
    Ok(out)
}

fn one(db: &Connection, query: &str, args: &[Sql]) -> Result<Option<Map<String, Value>>, Error> {
    Ok(rows(db, query, args)?.into_iter().next())
}

fn scalar(db: &Connection, query: &str) -> Result<Value, Error> {
    db.query_row(query, [], |r| Ok(column(r.get_ref(0)?)))
        .map_err(sql)?
}

fn exec(db: &Connection, query: &str, args: &[Sql]) -> Result<(), Error> {
    db.execute(query, params_from_iter(args.iter()))
        .map_err(sql)
        .map(|_| ())
}

pub fn reference(origin: &str, source: &str, f: &Value) -> Result<String, Error> {
    // Provider-native identities are independent of who collected the data.
    let shared = matches!(source, "github-actions" | "github-review");
    let mut key = if shared {
        py::value::dict_get(item(f, "tags")?, &json!("repository"))?
            .cloned()
            .unwrap_or(Value::Null)
    } else {
        json!(origin)
    };
    let metric = item(f, "metric")?;
    py::value::hashable(metric)?;
    if outcome_evidence::METRICS
        .iter()
        .any(|(name, _, _)| metric.as_str() == Some(name))
    {
        // A project work item or study case can be observed from more than one host.
        key = json!("");
    }
    let identity = if shared {
        provider_id(item(f, "id")?)?
    } else {
        item(f, "id")?.clone()
    };
    dig(&json!([item(f, "project")?, key, source, metric, identity]))
}

pub fn provider_id(value: &Value) -> Result<Value, Error> {
    let Value::String(s) = value else {
        return Err(Error::raised("TypeError"));
    };
    let hex = s.len() == 64 && s.bytes().all(|b| matches!(b, b'a'..=b'f' | b'0'..=b'9'));
    if hex {
        Ok(value.clone())
    } else {
        Ok(json!(dig(value)?))
    }
}

/// `x // DAY` for an int or float `at`.
fn day(at: &Value) -> Result<Value, Error> {
    // An integer above i64 still has a day number; binding it later raises OverflowError.
    if let Some(big) = at.as_u64().filter(|_| at.as_i64().is_none()) {
        return Ok(json!(big / DAY as u64));
    }
    match py::Num::of(at)? {
        py::Num::Int(i) => Ok(json!(py::floordiv(i, DAY))),
        py::Num::Float(x) => py::Num::Float(py::float_floordiv(x, DAY as f64)).value(),
    }
}

pub fn materialize(
    db: &Connection,
    origin: &str,
    source: &str,
    f: &Value,
    seq: i64,
    revision: &Value,
) -> Result<(), Error> {
    let reference = reference(origin, source, f)?;
    let mut picked = Map::new();
    for k in ["metric", "id", "at", "amount", "tags"] {
        picked.insert(k.into(), item(f, k)?.clone());
    }
    let stamp = dig(&Value::Object(picked))?;
    let project = py::or(item(f, "project")?, &json!("")).clone();
    // Expired detail can no longer identify a prior version in a daily
    // bucket. Suppress that bucket until replay rather than counting twice.
    if origin.is_empty() {
        exec(
            db,
            "UPDATE daily SET n=-1 WHERE project=? AND source=? AND metric=? AND day=?",
            &[
                bind(&project)?,
                Sql::Text(source.into()),
                bind(item(f, "metric")?)?,
                bind(&day(item(f, "at")?)?)?,
            ],
        )?;
    }
    let tags = canonical(item(f, "tags")?).map_err(|_| Error::raised("ValueError"))?;
    exec(
        db,
        "INSERT INTO facts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(origin,ref) DO UPDATE SET at=excluded.at,amount=excluded.amount,
                  tags=excluded.tags,revision=excluded.revision,hash=excluded.hash,seq=excluded.seq
                  WHERE excluded.revision>facts.revision",
        &[
            Sql::Text(origin.into()),
            Sql::Text(reference),
            bind(&project)?,
            Sql::Text(source.into()),
            bind(item(f, "metric")?)?,
            bind(item(f, "id")?)?,
            bind(item(f, "at")?)?,
            bind(item(f, "amount")?)?,
            Sql::Text(tags),
            bind(revision)?,
            Sql::Text(stamp),
            Sql::Integer(seq),
        ],
    )
}

pub fn decode(r: &Row) -> Result<Value, Error> {
    let mut d = row_dict(r)?;
    let tags = match d.get("tags") {
        Some(Value::String(s)) => crate::py::json::loads_str(s).map_err(|e| match e {
            crate::py::json::Loads::Invalid(name) => Error::raised(name),
            crate::py::json::Loads::Unrepresentable => {
                Error::new(FALLBACK, "stored tags outside Rust's exact range")
            }
        })?,
        Some(_) => return Err(Error::raised("TypeError")),
        None => return Err(Error::raised("KeyError")),
    };
    d.insert("tags".into(), tags);
    Ok(Value::Object(d))
}

fn int(v: &Value) -> i64 {
    v.as_i64().unwrap_or(0)
}

pub fn prune(db: &Connection, at: i64, floor: i64) -> Result<i64, Error> {
    let cutoff = (at - DETAIL).max(floor);
    let found = rows(
        db,
        "SELECT origin,ref,project,source,metric,at,amount,json_extract(tags,'$.state') AS state FROM facts WHERE at<? LIMIT ?",
        &[Sql::Integer(cutoff), Sql::Integer(PAGE)],
    )?;
    for r in &found {
        let local = !py::truthy(&r["origin"]);
        let recent = py::cmp(&r["at"], &json!(at - SUMMARY))
            .ok_or_else(|| Error::raised("TypeError"))?
            .is_ge();
        let state = &r["state"];
        let counted = !(state == "withdrawn" || state == "outside_cohort");
        if local && recent && counted {
            let missing = i64::from(r["amount"].is_null());
            exec(
                db,
                "INSERT INTO daily VALUES(?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET
                          n=n+1,total=total+excluded.total,missing=missing+excluded.missing WHERE n>=0",
                &[
                    bind(&r["project"])?,
                    bind(&r["source"])?,
                    bind(&r["metric"])?,
                    bind(&day(&r["at"])?)?,
                    Sql::Integer(1),
                    bind(py::or(&r["amount"], &json!(0)))?,
                    Sql::Integer(missing),
                ],
            )?;
        }
        exec(
            db,
            "DELETE FROM facts WHERE origin=? AND ref=?",
            &[bind(&r["origin"])?, bind(&r["ref"])?],
        )?;
    }
    exec(
        db,
        "DELETE FROM daily WHERE day<?",
        &[Sql::Integer(py::floordiv(at - SUMMARY, DAY))],
    )?;
    Ok(found.len() as i64)
}

/// `time.process_time()`.
fn process_time() -> f64 {
    mw_store::process_time()
}

/// `sorted(set(metric_events.KINDS) | {"metric_batch"})`.
fn kinds() -> Result<Vec<String>, Error> {
    let mut out: Vec<String> = super::metric_events::kinds()
        .into_iter()
        .map(String::from)
        .collect();
    out.push("metric_batch".into());
    out.sort();
    out.dedup();
    Ok(out)
}

/// `metric_events.facts(c, event)` for one journal row: the facts Python's generator yields, and
/// the exception it raises after them, if any.
fn facts(
    snapshot: &Connection,
    _instance: &str,
    _home: &Path,
    projection: &Connection,
    event: &Map<String, Value>,
) -> super::metric_events::Projected {
    super::metric_events::facts(snapshot, Some(projection), event)
}

/// The committed journal `refresh` reads: a read-only snapshot of `state.db`, with the instance and
/// home of the request (`c.read`).
pub struct Journal<'a> {
    pub db: &'a Connection,
    pub instance: &'a str,
    pub home: &'a Path,
}

pub fn refresh(c: &Journal, db: &Connection, definition: &Value) -> Result<Value, Error> {
    // Read only committed input, even if an operation calls us before committing.
    let mut last = one(db, "SELECT * FROM cursor", &[])?;
    let mut pos: i64 = 0;
    let at = now();
    let started = process_time();
    if let Some(l) = &last {
        let head =
            c.db.query_row(
                "SELECT hash FROM events WHERE seq=?",
                [bind(&l["seq"])?],
                |r| Ok(column(r.get_ref(0)?)),
            )
            .optional()
            .map_err(sql)?
            .transpose()?;
        let same_head = match &head {
            Some(h) => py::eq(h, &l["head"]),
            None => false,
        };
        if py::eq(&l["definition"], definition)
            && py::eq(&l["instance"], &json!(c.instance))
            && (same_head || !py::truthy(&l["seq"]))
        {
            pos = int(&l["seq"]);
        } else {
            exec(db, "DELETE FROM facts", &[])?;
            exec(db, "DELETE FROM daily", &[])?;
            last = None;
        }
    }
    let end = int(&scalar(c.db, "SELECT coalesce(max(seq),0) FROM events")?);
    let mut high = end.min(pos + PAGE);
    let mut floor = (at - DETAIL).max(last.as_ref().map_or(0, |l| int(&l["floor"])));
    // Keep headroom for a full next page. Under pressure, commit a bounded
    // compaction on its own so a failed write cannot roll back reclamation.
    let limit = int(&scalar(db, "PRAGMA max_page_count")?);
    let used = int(&scalar(db, "PRAGMA page_count")?) - int(&scalar(db, "PRAGMA freelist_count")?);
    let pressure = i128::from(used) * 4 >= i128::from(limit) * 3;
    let mut trimmed = 0;
    if pressure {
        let oldest = rows(
            db,
            "SELECT at FROM facts ORDER BY at LIMIT ?",
            &[Sql::Integer(PAGE)],
        )?;
        if let Some(o) = oldest.last() {
            floor = floor.max(at.min(int(&o["at"]) + 1));
        }
        trimmed = prune(db, at, floor)?;
        if trimmed != 0 {
            high = pos;
        }
    }
    // A very large verification may itself span more than one page.
    exec(
        db,
        "CREATE TABLE IF NOT EXISTS partial (seq INTEGER PRIMARY KEY, consumed INTEGER)",
        &[],
    )?;
    let partial = if last.is_some() {
        one(db, "SELECT * FROM partial", &[])?
    } else {
        None
    };
    if trimmed == 0 {
        exec(db, "DELETE FROM partial", &[])?;
    }
    // Also bound history traversed when journal rows yield no facts.
    let kinds = kinds()?;
    let listed = canonical(&json!(kinds)).map_err(|_| Error::raised("ValueError"))?;
    let events = rows(
        c.db,
        "SELECT * FROM events NOT INDEXED WHERE seq>? AND seq<=? AND kind IN (SELECT value FROM json_each(?)) ORDER BY seq",
        &[Sql::Integer(pos), Sql::Integer(high), Sql::Text(listed)],
    )?;
    let mut projected: i64 = 0;
    for event in &events {
        let seq = int(&event["seq"]);
        if projected >= PAGE || (projected != 0 && process_time() - started > 0.08) {
            high = seq - 1;
            break;
        }
        if event["kind"] == "metric_batch" {
            let data = match &event["data"] {
                Value::String(s) => crate::py::json::loads_str(s)
                    .map_err(|_| Error::new(FALLBACK, "journal row Rust cannot read"))?,
                _ => return Err(Error::raised("TypeError")),
            };
            let info = item(&data, "body")?;
            let count = item(info, "count")?;
            if projected != 0
                && py::cmp(&py::add(&json!(projected), count)?, &json!(PAGE))
                    .ok_or_else(|| Error::raised("TypeError"))?
                    .is_gt()
            {
                high = seq - 1;
                break;
            }
            let blob = item(info, "blob")?
                .as_str()
                .ok_or_else(|| Error::raised("TypeError"))?;
            let bytes = mw_store::read_artifact(c.home, blob)?;
            let batch = crate::py::json::loads(&bytes)
                .map_err(|_| Error::new(FALLBACK, "metric batch Rust cannot read"))?;
            let Value::Array(batch) = batch else {
                return Err(Error::new(FALLBACK, "metric batch is not a list"));
            };
            let origin = item(info, "origin")?
                .as_str()
                .ok_or_else(|| Error::new(FALLBACK, "non-text origin"))?;
            for fact in &batch {
                let recent = py::cmp(item(fact, "at")?, &json!(at - SUMMARY))
                    .ok_or_else(|| Error::raised("TypeError"))?
                    .is_ge();
                if recent {
                    let source = match py::value::dict_get(fact, &json!("source"))? {
                        Some(s) => s,
                        None => item(info, "source")?,
                    };
                    let source = source
                        .as_str()
                        .ok_or_else(|| Error::new(FALLBACK, "non-text source"))?;
                    let revision = py::value::dict_get(fact, &json!("revision"))?
                        .cloned()
                        .unwrap_or(json!(1));
                    materialize(db, origin, source, fact, seq, &revision)?;
                }
                projected += 1;
            }
        } else {
            let found = facts(c.db, c.instance, c.home, db, event);
            let mut stopped = false;
            for (index, fact) in found.facts.iter().enumerate() {
                let index = index as i64;
                if let Some(p) = &partial
                    && seq == int(&p["seq"])
                    && index < int(&p["consumed"])
                {
                    continue;
                }
                if projected >= PAGE {
                    exec(
                        db,
                        "INSERT INTO partial VALUES(?,?)",
                        &[Sql::Integer(seq), Sql::Integer(index)],
                    )?;
                    high = seq - 1;
                    stopped = true;
                    break;
                }
                let recent = py::cmp(item(fact, "at")?, &json!(at - SUMMARY))
                    .ok_or_else(|| Error::raised("TypeError"))?
                    .is_ge();
                if recent {
                    materialize(db, "", "controller", fact, seq, &json!(seq))?;
                }
                projected += 1;
            }
            // Python's generator raises only when asked for the fact after the last one consumed.
            if !stopped && let Some(e) = found.error {
                return Err(e);
            }
            if high < seq {
                break;
            }
        }
    }
    // Finish a backfill before folding expired facts, so later revisions win.
    if trimmed == 0 && high == end {
        trimmed = prune(db, at, floor)?;
    }
    let head =
        c.db.query_row("SELECT hash FROM events WHERE seq=?", [high], |r| {
            Ok(column(r.get_ref(0)?))
        })
        .optional()
        .map_err(sql)?
        .transpose()?;
    let (mut cpu, mut pages) = match &last {
        Some(l) => (
            py::Num::of(&l["cpu"]).map(py::Num::float).unwrap_or(0.0),
            int(&l["pages"]),
        ),
        None => (0.0, 0),
    };
    if last.is_none() || pos != high || projected != 0 || trimmed != 0 {
        cpu += process_time() - started;
        pages += 1;
        exec(db, "DELETE FROM cursor", &[])?;
        exec(
            db,
            "INSERT INTO cursor VALUES(?,?,?,?,?,?,?)",
            &[
                Sql::Integer(high),
                match &head {
                    Some(h) => bind(h)?,
                    None => Sql::Text(String::new()),
                },
                bind(definition)?,
                Sql::Text(c.instance.into()),
                Sql::Real(cpu),
                Sql::Integer(pages),
                Sql::Integer(floor),
            ],
        )?;
    }
    let size = int(&scalar(db, "PRAGMA page_size")?) * int(&scalar(db, "PRAGMA page_count")?);
    Ok(json!({
        "through": high,
        "remaining": end - high,
        "complete": high == end && trimmed < PAGE,
        "projected": projected,
        "pages": pages,
        "cpu_seconds": py::round(cpu, 6),
        "bytes": size,
        "detail_since": floor,
        "truncated": floor > at - DETAIL,
    }))
}

/// `opened(c, definition)`: the projection, refreshed through the committed journal, and the
/// progress report. The projection's write transaction is committed; dropping `Opened` closes it.
pub struct Opened {
    pub db: Connection,
    pub progress: Value,
}

/// `shutil.disk_usage(path).free`.
pub(crate) fn free_bytes(path: &Path) -> Result<u128, Error> {
    use std::os::unix::ffi::OsStrExt;
    let c_path = std::ffi::CString::new(path.as_os_str().as_bytes())
        .map_err(|_| Error::raised("ValueError"))?;
    // SAFETY: statvfs writes one struct into `st` for a valid C string.
    #[allow(unsafe_code)]
    let st = unsafe {
        let mut st: libc::statvfs = std::mem::zeroed();
        if libc::statvfs(c_path.as_ptr(), &mut st) != 0 {
            return Err(py::value::os_error(&std::io::Error::last_os_error()));
        }
        st
    };
    #[allow(clippy::unnecessary_cast)]
    Ok(st.f_bavail as u128 * st.f_frsize as u128)
}

pub fn opened(c: &Store, definition: &Value) -> Result<Opened, Error> {
    let path = c.home.join("observations.sqlite");
    let symlink = path
        .symlink_metadata()
        .is_ok_and(|m| m.file_type().is_symlink());
    require(
        !symlink && free_bytes(&c.home)? > 96 * 1024 * 1024,
        "metrics_pressure",
        "",
    )?;
    let db = Connection::open(&path).map_err(sql)?;
    db.busy_timeout(Duration::from_millis(100)).map_err(sql)?;
    db.execute_batch("PRAGMA page_size=4096").map_err(sql)?;
    require(
        int(&scalar(&db, "PRAGMA page_size")?) == 4096,
        "metric_page_size",
        "",
    )?;
    scalar(&db, "PRAGMA max_page_count=7680")?;
    db.execute_batch("PRAGMA temp_store=MEMORY").map_err(sql)?;
    db.execute_batch(SCHEMA).map_err(sql)?;
    db.execute_batch("BEGIN IMMEDIATE").map_err(sql)?;
    let uri = format!("file://{}?mode=ro", uri_path(&c.home.join("state.db")));
    let snapshot = Connection::open_with_flags(
        uri,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_URI,
    )
    .map_err(sql)?;
    snapshot
        .busy_timeout(Duration::from_millis(100))
        .map_err(sql)?;
    snapshot.execute_batch("BEGIN").map_err(sql)?;
    let journal = Journal {
        db: &snapshot,
        instance: &c.instance,
        home: &c.home,
    };
    let progress = refresh(&journal, &db, definition)?;
    drop(snapshot);
    if !db.is_autocommit() {
        db.execute_batch("COMMIT").map_err(sql)?;
    }
    Ok(Opened { db, progress })
}

/// `Path.as_uri()`'s percent-encoding of an absolute POSIX path.
fn uri_path(p: &Path) -> String {
    use std::os::unix::ffi::OsStrExt;
    let mut out = String::new();
    for &b in p.as_os_str().as_bytes() {
        if b.is_ascii_alphanumeric() || b"/-._~".contains(&b) {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

#[cfg(test)]
mod tests {
    //! `reference`, `provider_id`, `materialize`, `prune` and `decode` against outcomes recorded from
    //! `engine/metric_store.py` by vectors/gen_metric_store.py, on in-memory projections.
    use super::*;

    fn projection() -> Connection {
        let db = Connection::open_in_memory().unwrap();
        db.execute_batch(SCHEMA).unwrap();
        db
    }

    fn dump(db: &Connection) -> Value {
        let mut out = Map::new();
        for (table, order) in [
            ("facts", "origin,ref"),
            ("daily", "project,source,metric,day"),
        ] {
            let found = rows(db, &format!("SELECT * FROM {table} ORDER BY {order}"), &[]).unwrap();
            out.insert(
                table.into(),
                Value::Array(found.into_iter().map(Value::Object).collect()),
            );
        }
        Value::Object(out)
    }

    fn outcome(r: Result<Value, Error>) -> Value {
        match r {
            Ok(v) => json!({"ok": v}),
            Err(e) => match e.exception {
                Some(name) => json!({"raised": name}),
                None => json!({"error": e.code}),
            },
        }
    }

    #[test]
    fn helpers_match_python() {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/vectors/metric_store.json");
        let cases: Vec<Value> =
            serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
        assert!(cases.len() > 20);
        for (n, case) in cases.iter().enumerate() {
            let a = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "reference" => outcome(
                    reference(a[0].as_str().unwrap(), a[1].as_str().unwrap(), &a[2])
                        .map(Value::from),
                ),
                "provider_id" => outcome(provider_id(&a[0])),
                "steps" => {
                    // A sequence of materialize and prune calls, then the projection's rows.
                    let db = projection();
                    let mut result = Ok(Value::Null);
                    for step in a.as_array().unwrap() {
                        let r = match step[0].as_str().unwrap() {
                            "materialize" => materialize(
                                &db,
                                step[1].as_str().unwrap(),
                                step[2].as_str().unwrap(),
                                &step[3],
                                step[4].as_i64().unwrap(),
                                &step[5],
                            )
                            .map(|()| Value::Null),
                            _ => prune(&db, step[1].as_i64().unwrap(), step[2].as_i64().unwrap())
                                .map(Value::from),
                        };
                        if r.is_err() {
                            result = r;
                            break;
                        }
                    }
                    match result {
                        Ok(_) => {
                            let mut decoded = Vec::new();
                            let mut stmt = db
                                .prepare("SELECT * FROM facts ORDER BY origin,ref")
                                .unwrap();
                            let mut q = stmt.query([]).unwrap();
                            while let Some(r) = q.next().unwrap() {
                                decoded.push(decode(r).unwrap());
                            }
                            json!({"ok": {"rows": dump(&db), "decoded": decoded}})
                        }
                        Err(e) => outcome(Err(e)),
                    }
                }
                other => panic!("{other}"),
            };
            assert_eq!(
                canonical(&got).unwrap(),
                canonical(&case["expect"]).unwrap(),
                "case {n}: {}",
                case["fn"]
            );
        }
    }
}
