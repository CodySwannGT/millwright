//! Port of `engine/metric_events.py`: pure projections of committed observations. Never read
//! current state to explain a past event. Helper-only: `metric_store.refresh` projects each journal
//! row through `facts`, `metrics` reads `METRICS` and `INSTALLATION`, and `ops_health` samples the
//! host with `host_sample`.
//!
//! Python's `facts` is a generator: an exception raised while producing a fact reaches the caller
//! only after the facts before it. `facts` here returns those facts and the error separately, so
//! `metric_store.refresh` raises at the same point Python does (and not at all when it stops at a
//! page boundary first). `outcome_evidence.facts` is eager in Rust: for evidence rows an error is
//! raised before any of that row's facts.

use super::outcome_evidence;
use crate::py;
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store};
use rusqlite::types::ValueRef;
use rusqlite::{Connection, params_from_iter};
use serde_json::{Map, Value, json};
use std::path::Path;

/// `_HOST`: name, unit and description, in Python's order.
pub const HOST: &[(&str, &str, &str)] = &[
    (
        "host.free_bytes",
        "bytes",
        "Available bytes on the controller volume",
    ),
    (
        "host.available_bytes",
        "bytes",
        "Available host memory where reported by the OS",
    ),
    ("host.load", "load", "One-minute OS load average"),
    (
        "host.cpu_seconds",
        "seconds",
        "Host busy CPU counter since boot, across all CPUs",
    ),
    (
        "host.io_bytes",
        "bytes",
        "Host block input and output counter since boot",
    ),
    (
        "host.peak_bytes",
        "bytes",
        "Peak RSS of the sampled scheduler command",
    ),
];

/// `_ADMIN`.
pub const ADMIN: &[(&str, &str, &str)] = &[
    (
        "factory.pause",
        "count",
        "Admission pauses started, by declared reason, including planned maintenance",
    ),
    (
        "factory.pause_seconds",
        "seconds",
        "Closed admission pauses. No inference of idle worker time",
    ),
    (
        "factory.slots",
        "slots",
        "Configured factory capacity on change",
    ),
    (
        "worker.slots",
        "slots",
        "Configured enabled worker capacity on change, before qualification",
    ),
];

/// The controller measures after `_ADMIN`, `_HOST` and `outcome_evidence.METRICS` in `METRICS`.
const EVENTS: &[(&str, &str, &str)] = &[
    (
        "ticket.created",
        "count",
        "Submitted tickets, including proposals",
    ),
    (
        "ticket.authorized",
        "count",
        "Authorizations, including renewed authorization after revocation",
    ),
    (
        "ticket.started",
        "count",
        "Distinct tickets reaching a first reservation",
    ),
    (
        "ticket.completed",
        "count",
        "Tickets reaching completed state, including internal work",
    ),
    (
        "ticket.first_pass",
        "fraction",
        "Among completed tickets, completed on first attempt",
    ),
    (
        "ticket.lead_seconds",
        "seconds",
        "Submission to completion, including pre-authorization time",
    ),
    (
        "ticket.stage_seconds",
        "seconds",
        "Time spent in each closed ticket stage, including external waits",
    ),
    ("ticket.hold", "count", "Ticket hold flags set"),
    (
        "ticket.hold_seconds",
        "seconds",
        "Closed ticket holds. May overlap other waits",
    ),
    ("ticket.suspended", "count", "Transitions into suspension"),
    ("ticket.cancelled", "count", "Cancelled tickets"),
    ("ticket.rejected", "count", "Rejected proposals"),
    (
        "ticket.checkpoint",
        "count",
        "Attempts handing off a saved workspace",
    ),
    (
        "ticket.resumed",
        "count",
        "Attempts begun with a saved checkpoint, including failed restores",
    ),
    (
        "ticket.restore_seconds",
        "seconds",
        "Confirmed checkpoint restore and revalidation runtime",
    ),
    (
        "queue.initial_seconds",
        "seconds",
        "Submission to first reservation",
    ),
    (
        "queue.authorized_seconds",
        "seconds",
        "Latest authorization to first reservation, including blockers",
    ),
    (
        "queue.block_seconds",
        "seconds",
        "Observed scheduler block per category. Categories may overlap",
    ),
    ("attempt.started", "count", "Execution leases opened"),
    (
        "attempt.retry",
        "count",
        "Attempts beyond the first, including resumptions",
    ),
    (
        "attempt.slot_seconds",
        "seconds",
        "Reservation to settlement, including unsuccessful attempts",
    ),
    (
        "attempt.peak_bytes",
        "bytes",
        "Settled peak workspace storage debit",
    ),
    (
        "worker.checkout_seconds",
        "seconds",
        "Successful workspace preparation, before checkpoint restoration",
    ),
    (
        "worker.launch_seconds",
        "seconds",
        "Client exchange and response processing, including failures",
    ),
    (
        "worker.assignment_bytes",
        "bytes",
        "Serialized assignment supplied to the worker, excluding output",
    ),
    (
        "cost.cash_usd",
        "USD",
        "Confirmed net cash on an attempt, excluding estimates and reservations",
    ),
    (
        "cost.equivalent_usd",
        "USD",
        "Fully priced API equivalent, separate from actual cash",
    ),
    (
        "cost.forecast_usd",
        "USD",
        "API equivalent forecast frozen at first reservation",
    ),
    ("usage.quota", "units", "Settled units of allowance"),
    (
        "usage.compute_seconds",
        "seconds",
        "Settled compute debit, defaulting to elapsed time without a compute report",
    ),
    (
        "usage.input_tokens",
        "tokens",
        "Reported uncached input tokens",
    ),
    ("usage.output_tokens", "tokens", "Reported output tokens"),
    ("usage.read_tokens", "tokens", "Reported cached reads"),
    ("usage.write_tokens", "tokens", "Reported cached writes"),
    (
        "verification.seconds",
        "seconds",
        "Protected verification runtime, including failed and unavailable runs",
    ),
    (
        "verification.passed",
        "fraction",
        "Successful protected verification runs",
    ),
    (
        "check.seconds",
        "seconds",
        "Elapsed per executed check. Cached checks excluded",
    ),
    (
        "check.passed",
        "fraction",
        "Independent check passes. Cached checks excluded",
    ),
    ("check.cached", "fraction", "Reused check results"),
    (
        "control.detected",
        "fraction",
        "Seeded controls caught with at least one hit",
    ),
    (
        "quality.defects",
        "count",
        "Confirmed defects per graded rule and case",
    ),
    (
        "quality.uncovered",
        "count",
        "Confirmed defects lacking another protected rule per case",
    ),
    (
        "quality.false_positives",
        "count",
        "Graded findings without a confirmed defect",
    ),
    (
        "quality.review_seconds",
        "seconds",
        "Reported review effort per case and rule",
    ),
    (
        "quality.pack_seconds",
        "seconds",
        "Measured pack execution time, counted once per scan and pack",
    ),
    (
        "intervention.answer",
        "count",
        "Decision answers by self-declared respondent class",
    ),
    (
        "intervention.wait_seconds",
        "seconds",
        "Wall time from pending decision to recorded answer",
    ),
    (
        "delivery.verified",
        "count",
        "Completed ticket with matching proof and release receipt, net of escapes",
    ),
    (
        "delivery.escape",
        "count",
        "Tickets with a linked incident or confirmed follow-up correction",
    ),
    ("incident.opened", "count", "Recorded incidents"),
    (
        "guidance.bytes",
        "bytes",
        "Optional instructions delivered to a client",
    ),
    (
        "guidance.acknowledged",
        "fraction",
        "Delivery acknowledgements for optional guidance",
    ),
    (
        "learning.trial",
        "count",
        "Completed controller evaluations, by verdict",
    ),
    (
        "learning.seconds",
        "seconds",
        "Elapsed controller evaluation time",
    ),
    (
        "learning.experiment",
        "count",
        "Experiment transitions, by resulting state",
    ),
];

/// `METRICS`: `{**_ADMIN, **_HOST, **outcome_evidence.METRICS, ...}` in Python's order.
pub fn metrics() -> Vec<(&'static str, &'static str, &'static str)> {
    let mut out: Vec<(&str, &str, &str)> = Vec::new();
    for group in [ADMIN, HOST, outcome_evidence::METRICS, EVENTS] {
        for &(name, unit, text) in group {
            match out.iter_mut().find(|(n, _, _)| *n == name) {
                Some(slot) => *slot = (name, unit, text),
                None => out.push((name, unit, text)),
            }
        }
    }
    out
}

/// `name in METRICS`.
pub fn is_metric(name: &str) -> bool {
    [ADMIN, HOST, outcome_evidence::METRICS, EVENTS]
        .iter()
        .any(|g| g.iter().any(|(n, _, _)| *n == name))
}

/// `name in INSTALLATION`: `frozenset(_ADMIN) | frozenset(_HOST)`.
pub fn installation(name: &str) -> bool {
    ADMIN.iter().chain(HOST).any(|(n, _, _)| *n == name)
}

/// `KINDS`, in the order Python lists them (a frozenset there: membership only).
pub fn kinds() -> Vec<&'static str> {
    let mut out = vec!["system", "telemetry"];
    out.extend(outcome_evidence::KINDS.iter().map(|(_, k)| *k));
    out.extend([
        "worker",
        "ticket",
        "attempt",
        "workspace",
        "worker_span",
        "reservation",
        "checkpoint_restored",
        "verification",
        "question",
        "friction",
        "quality_case",
        "quality_scan",
        "guidance_receipt",
        "experiment",
        "evaluation",
        "correction",
        "incident",
    ]);
    out
}

/// `/proc` and OS counters as Python reads them; a missing counter stays missing.
fn sample_into(home: &Path, sample: &mut Map<String, Value>) -> Result<(), Error> {
    sample.insert(
        "host.free_bytes".into(),
        json!(super::metric_store::free_bytes(home)? as u64),
    );
    let mut load = [0f64; 3];
    // SAFETY: getloadavg writes at most 3 doubles into `load`.
    #[allow(unsafe_code)]
    let n = unsafe { libc::getloadavg(load.as_mut_ptr(), 3) };
    if n != 3 {
        return Err(Error::raised("OSError"));
    }
    sample.insert("host.load".into(), json!(load[0]));
    // SAFETY: getrusage fills one rusage struct.
    #[allow(unsafe_code)]
    let rss = unsafe {
        let mut usage: libc::rusage = std::mem::zeroed();
        libc::getrusage(libc::RUSAGE_SELF, &mut usage);
        usage.ru_maxrss as i64
    };
    // Peak RSS of this process: macOS reports bytes, Linux KiB (Python's sys.platform test).
    let peak = if cfg!(target_os = "macos") {
        rss
    } else {
        rss * 1024
    };
    sample.insert("host.peak_bytes".into(), json!(peak));
    if cfg!(target_os = "linux") {
        let value = |_: std::num::ParseIntError| Error::raised("ValueError");
        let read = |p: &str| std::fs::read_to_string(p).map_err(|e| py::value::os_error(&e));
        let stat = read("/proc/stat")?;
        let first = stat.split_inclusive('\n').next().unwrap_or("");
        let fields = py::split(first);
        let mut counters = Vec::new();
        for f in fields.iter().skip(1).take(8) {
            counters.push(f.parse::<i64>().map_err(value)?);
        }
        let busy: i64 = counters.iter().take(3).sum::<i64>() + counters.iter().skip(5).sum::<i64>();
        // SAFETY: sysconf has no preconditions.
        #[allow(unsafe_code)]
        let tick = unsafe { libc::sysconf(libc::_SC_CLK_TCK) };
        if tick == 0 {
            return Err(Error::raised("ZeroDivisionError"));
        }
        sample.insert(
            "host.cpu_seconds".into(),
            py::truediv(&json!(busy), &json!(tick))?,
        );
        for line in py::splitlines(&read("/proc/meminfo")?) {
            if line.starts_with("MemAvailable:") {
                let parts = py::split(line);
                let kib = parts
                    .get(1)
                    .ok_or_else(|| Error::raised("IndexError"))?
                    .parse::<i64>()
                    .map_err(value)?;
                sample.insert("host.available_bytes".into(), json!(kib * 1024));
            }
        }
        let mut io: Vec<(String, String)> = Vec::new();
        for line in py::splitlines(&read("/proc/vmstat")?) {
            let parts = py::split(line);
            if parts.len() != 2 {
                return Err(Error::raised("ValueError"));
            }
            match io.iter_mut().find(|(k, _)| k == parts[0]) {
                Some(slot) => slot.1 = parts[1].to_string(),
                None => io.push((parts[0].to_string(), parts[1].to_string())),
            }
        }
        let counter = |name: &str| -> Result<i64, Error> {
            io.iter()
                .find(|(k, _)| k == name)
                .ok_or_else(|| Error::raised("KeyError"))?
                .1
                .trim()
                .parse::<i64>()
                .map_err(value)
        };
        let total = counter("pgpgin")? + counter("pgpgout")?;
        sample.insert("host.io_bytes".into(), json!(total * 1024));
    }
    Ok(())
}

/// `host_sample(home)`: one local sample per interval. Unavailable OS counters stay missing. The
/// values describe this process and host at the time of the call, so Rust and Python differ.
pub fn host_sample(home: &Path) -> Result<Value, Error> {
    let mut sample = Map::new();
    if let Err(e) = sample_into(home, &mut sample) {
        let caught = [
            "OSError",
            "IndexError",
            "ValueError",
            "KeyError",
            "ZeroDivisionError",
        ]
        .iter()
        .any(|c| py::raised(&e, c));
        if !caught {
            return Err(e);
        }
    }
    Ok(Value::Object(sample))
}

/// `idle_seconds()`: idle time of all processors since the start of the system. None where it
/// cannot be read. On Linux the wait for a disk does not count: more work would wait there too. A
/// Mac counts it as idle and does not say how much it was. Shadow builds read the comparison clock,
/// as `engine-rs/shadow/python_entry.py` makes Python's, since idle time is never reproducible.
pub fn idle_seconds() -> Option<f64> {
    if let Some(clock) = mw_store::shadow_clock() {
        return Some(clock as f64);
    }
    // SAFETY: sysconf reads a constant.
    #[allow(unsafe_code)]
    let tick = unsafe { libc::sysconf(libc::_SC_CLK_TCK) };
    if tick <= 0 {
        return None;
    }
    idle_ticks().map(|ticks| ticks as f64 / tick as f64)
}

#[cfg(target_os = "macos")]
#[allow(unsafe_code)]
unsafe extern "C" {
    // <mach/mach_port.h>, in libSystem; the libc crate does not declare it.
    fn mach_port_deallocate(
        task: libc::mach_port_t,
        name: libc::mach_port_t,
    ) -> libc::kern_return_t;
}

#[cfg(target_os = "macos")]
fn idle_ticks() -> Option<u64> {
    // user, system, idle, nice
    let mut ticks = [0u32; 4];
    let mut size: libc::mach_msg_type_number_t = 4;
    // SAFETY: host_statistics writes at most `size` integers into `ticks`; the host port is given
    // back, since each mach_host_self adds a reference.
    #[allow(unsafe_code, deprecated)]
    let failed = unsafe {
        let host = libc::mach_host_self();
        let failed = libc::host_statistics(
            host,
            libc::HOST_CPU_LOAD_INFO,
            ticks.as_mut_ptr().cast(),
            &mut size,
        );
        mach_port_deallocate(libc::mach_task_self(), host);
        failed
    };
    (failed == 0).then_some(u64::from(ticks[2]))
}

#[cfg(not(target_os = "macos"))]
fn idle_ticks() -> Option<u64> {
    let text = std::fs::read_to_string("/proc/stat").ok()?;
    let first = text.split_inclusive('\n').next()?;
    py::split(first).get(4)?.parse().ok()
}

/// `free_cores(c, host)`: processors that were idle over the last minute or so. Where that is not
/// known, what the load leaves. The load also counts work that waits, so it makes a machine look
/// busier than it is.
pub fn free_cores(c: &Store, host: &Value) -> Result<Value, Error> {
    let cores = json!(super::work::cpu_count());
    let idle = idle_seconds();
    let when = json!(mw_store::now());
    let telemetry = c.get("telemetry", "scheduler")?.unwrap_or_else(py::dict);
    let seen = py::get(&telemetry, "idle", &json!([]))?.clone();
    for pair in py::iterate(&seen)? {
        let items = py::iterate(&pair)?;
        let [then, before] = items.as_slice() else {
            return Err(Error::raised("ValueError"));
        };
        let Some(idle) = idle else { continue };
        let idle = json!(idle);
        let gap = py::sub(&when, then)?;
        if py::le(&json!(20), &gap)? && py::le(&gap, &json!(180))? && py::le(before, &idle)? {
            let rate = py::truediv(&py::sub(&idle, before)?, &gap)?;
            return Ok(if py::lt(&rate, &cores)? { rate } else { cores });
        }
    }
    py::sub(&cores, py::get(host, "host.load", &json!(0))?)
}

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// `_SAFE.fullmatch(s) and ".." not in s`.
fn plain(s: &str) -> bool {
    let b = s.as_bytes();
    !b.is_empty()
        && b.len() <= 100
        && b[0].is_ascii_alphanumeric()
        && b.iter()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'.' | b'_' | b'-'))
        && !s.contains("..")
}

/// `_tag(value)`: only explicitly selected IDs or controlled categories reach this helper.
pub fn tag(value: &Value) -> Result<String, Error> {
    let text = match value {
        Value::String(s) => Some(s.clone()),
        Value::Number(n) if n.is_i64() || n.is_u64() => Some(n.to_string()),
        _ => None,
    };
    if let Some(t) = text
        && plain(&t)
    {
        return Ok(t);
    }
    dig(value)
}

/// `_elapsed(start, end)`.
fn elapsed(start: &Value, end: i64) -> Value {
    match start {
        Value::Number(n) if n.is_i64() => {
            let s = n.as_i64().unwrap_or(-1);
            if 0 <= s && s <= end {
                json!(end - s)
            } else {
                Value::Null
            }
        }
        _ => Value::Null,
    }
}

/// `d.get(key)`, AttributeError unless `d` is a dict.
fn get(d: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get_opt(d, key)?.cloned().unwrap_or(Value::Null))
}

/// `d.get(key, default)`.
fn get_or(d: &Value, key: &str, default: Value) -> Result<Value, Error> {
    Ok(py::get_opt(d, key)?.cloned().unwrap_or(default))
}

/// `d[key]`.
fn at(d: &Value, key: &str) -> Result<Value, Error> {
    py::at(d, key).cloned()
}

/// `int(x)` for a stored value.
fn int(v: &Value) -> Result<Value, Error> {
    match v {
        Value::Bool(b) => Ok(json!(i64::from(*b))),
        Value::Number(n) if n.is_i64() || n.is_u64() => Ok(v.clone()),
        Value::Number(n) => {
            let f = n.as_f64().unwrap_or(f64::NAN).trunc();
            if f.abs() < 9.0e18 {
                Ok(json!(f as i64))
            } else {
                Err(Error::new(FALLBACK, "integer outside Rust's exact range"))
            }
        }
        // int("12") parses Python's integer literal grammar: rare in stored flags.
        Value::String(_) => Err(Error::new(FALLBACK, "int() of a string")),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `len(x)`.
fn len(v: &Value) -> Result<i64, Error> {
    match v {
        Value::Array(a) => Ok(a.len() as i64),
        Value::Object(m) => Ok(m.len() as i64),
        Value::String(s) => Ok(py::len(s) as i64),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `set(iterable)`: hashed members, with 1, 1.0 and True as one member.
fn set(iterable: &Value) -> Result<Vec<Value>, Error> {
    let mut out: Vec<Value> = Vec::new();
    for x in py::iterate(iterable)? {
        py::hashable(&x)?;
        if !out.iter().any(|y| py::eq(y, &x)) {
            out.push(x);
        }
    }
    Ok(out)
}

/// `a.intersection(iterable)` (and `intersection_update`): members of `a` also in `iterable`.
fn intersection(a: &[Value], iterable: &Value) -> Result<Vec<Value>, Error> {
    let other = py::iterate(iterable)?;
    let mut out: Vec<Value> = Vec::new();
    for x in &other {
        py::hashable(x)?;
        if a.iter().any(|y| py::eq(y, x)) && !out.iter().any(|y| py::eq(y, x)) {
            out.push(x.clone());
        }
    }
    Ok(out)
}

fn sql(e: rusqlite::Error) -> Error {
    py::sql_error(e)
}

fn loads(text: &str) -> Result<Value, Error> {
    py::json::loads_str(text).map_err(|e| match e {
        py::json::Loads::Invalid(name) => Error::raised(name),
        py::json::Loads::Unrepresentable => Error::new(FALLBACK, "journal row Rust cannot read"),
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

/// Keyword names `fact` takes itself: a spread label with one of these names is a TypeError.
const PARAMETERS: &[&str] = &["self", "metric", "amount", "at", "key"];

/// Facts projected so far from one journal row, and the exception Python's generator would raise
/// after them, if any.
#[derive(Debug, Default)]
pub struct Projected {
    pub facts: Vec<Value>,
    pub error: Option<Error>,
}

/// `_Event`: one journal row as the measurement boundary sees it.
pub struct Event<'a> {
    db: &'a Connection,
    projection: Option<&'a Connection>,
    kind: String,
    id: String,
    seq: i64,
    at: i64,
    body: Value,
    project: Value,
    out: Vec<Value>,
}

type Tags = Vec<(String, Value)>;

fn kw(pairs: &[(&str, Value)]) -> Tags {
    pairs
        .iter()
        .map(|(k, v)| ((*k).to_string(), v.clone()))
        .collect()
}

/// `dict(a, **b)` / `f(**a, **b)` keyword spreading: a repeated name is a TypeError.
fn spread(mut a: Tags, b: &Tags) -> Result<Tags, Error> {
    for (k, v) in b {
        if a.iter().any(|(x, _)| x == k) {
            return Err(Error::raised("TypeError"));
        }
        a.push((k.clone(), v.clone()));
    }
    Ok(a)
}

/// `dict.update`: replace in place or append.
fn update(a: &mut Tags, b: Tags) {
    for (k, v) in b {
        match a.iter_mut().find(|(x, _)| *x == k) {
            Some(slot) => slot.1 = v,
            None => a.push((k, v)),
        }
    }
}

impl<'a> Event<'a> {
    pub fn new(
        db: &'a Connection,
        projection: Option<&'a Connection>,
        row: &Map<String, Value>,
    ) -> Result<Event<'a>, Error> {
        let field = |k: &str| row.get(k).ok_or_else(|| Error::raised("IndexError"));
        let text = |v: &Value| -> Result<String, Error> {
            v.as_str()
                .map(str::to_string)
                .ok_or_else(|| Error::new(FALLBACK, "journal column is not text"))
        };
        let number = |v: &Value| -> Result<i64, Error> {
            v.as_i64()
                .ok_or_else(|| Error::new(FALLBACK, "journal column is not an integer"))
        };
        let kind = text(field("kind")?)?;
        let id = text(field("id")?)?;
        let seq = number(field("seq")?)?;
        let at = number(field("at")?)?;
        let data = match field("data")? {
            Value::String(s) => loads(s)?,
            _ => return Err(Error::raised("TypeError")),
        };
        let body = at_value(&data, "body")?;
        let project = get(&body, "project")?;
        Ok(Event {
            db,
            projection,
            kind,
            id,
            seq,
            at,
            body,
            project,
            out: Vec::new(),
        })
    }

    /// `find(kind, key, first=...)`: the latest (or first) body before this event, or `{}`.
    fn find(&self, kind: &str, key: &Value, first: bool) -> Result<Value, Error> {
        // All supporting reads use the (kind, id, seq) timeline index as of the source event.
        let order = if first { "asc" } else { "desc" };
        let query = format!(
            "select data from events where kind=? and id=? and seq<? order by seq {order} limit 1"
        );
        let args = [
            rusqlite::types::Value::Text(kind.into()),
            py::sql_param(key)?,
            rusqlite::types::Value::Integer(self.seq),
        ];
        let mut stmt = self.db.prepare(&query).map_err(sql)?;
        let mut rows = stmt.query(params_from_iter(args.iter())).map_err(sql)?;
        match rows.next().map_err(sql)? {
            Some(r) => match column(r.get_ref(0).map_err(sql)?)? {
                Value::String(s) => at_value(&loads(&s)?, "body"),
                _ => Err(Error::raised("TypeError")),
            },
            None => Ok(json!({})),
        }
    }

    fn find_id(&self, kind: &str, key: &str) -> Result<Value, Error> {
        self.find(kind, &json!(key), false)
    }

    /// `since(field, value, kind=..., key=...)`: the start of the previous continuous stage.
    fn since(
        &self,
        field: &str,
        value: &Value,
        kind: Option<&str>,
        key: Option<&Value>,
    ) -> Result<Value, Error> {
        // Find the beginning of the previous continuous stage, even if other fields changed.
        // A long run of edits is left unmeasured rather than truncating a duration.
        let kind = match kind {
            Some(k) if !k.is_empty() => k.to_string(),
            _ => self.kind.clone(),
        };
        let key = match key {
            Some(k) if py::truthy(k) => py::sql_param(k)?,
            _ => rusqlite::types::Value::Text(self.id.clone()),
        };
        let args = [
            rusqlite::types::Value::Text(format!("$.body.{field}")),
            rusqlite::types::Value::Text(kind),
            key,
            rusqlite::types::Value::Integer(self.seq),
        ];
        let mut stmt = self
            .db
            .prepare(
                "select at,json_extract(data,?) from events where kind=? and id=? \
                 and seq<? order by seq desc limit 33",
            )
            .map_err(sql)?;
        let mut rows = stmt.query(params_from_iter(args.iter())).map_err(sql)?;
        let mut start: Option<Value> = None;
        let mut i = 0;
        while let Some(r) = rows.next().map_err(sql)? {
            let when = column(r.get_ref(0).map_err(sql)?)?;
            let prior = column(r.get_ref(1).map_err(sql)?)?;
            if !py::eq(&prior, value) {
                break;
            }
            let bound = match &start {
                Some(s) => s.clone(),
                None => json!(self.at),
            };
            if i == 32 || py::lt(&bound, &when)? {
                return Ok(Value::Null);
            }
            start = Some(when);
            i += 1;
        }
        Ok(elapsed(start.as_ref().unwrap_or(&Value::Null), self.at))
    }

    /// `fact(metric, amount=1, at=None, key=None, **tags)`.
    fn make(
        &self,
        metric: &str,
        amount: Value,
        at: Option<Value>,
        key: Option<Value>,
        tags: Tags,
    ) -> Result<Value, Error> {
        let valid = match &amount {
            Value::Number(n) => match n.as_i64() {
                Some(i) => (0..=1_000_000_000_000_000_000).contains(&i),
                None if n.is_u64() => false,
                None => {
                    let f = n.as_f64().unwrap_or(f64::NAN);
                    (0.0..=1e18).contains(&f)
                }
            },
            _ => false,
        };
        let amount = if valid { amount } else { Value::Null };
        let key = match key {
            Some(k) if !k.is_null() => k,
            _ => json!(self.id),
        };
        let id = dig(&json!([metric, key]))?;
        let at = match at {
            Some(a) if !a.is_null() => a,
            _ => json!(self.at),
        };
        let mut labels = Map::new();
        for (k, v) in tags {
            if !v.is_null() {
                labels.insert(k, json!(tag(&v)?));
            }
        }
        Ok(json!({
            "project": self.project, "metric": metric, "id": id, "at": at, "amount": amount,
            "tags": labels,
        }))
    }

    /// `yield fact`, keeping only facts `facts` lets through: scoped to a project, or installation-wide.
    fn emit(&mut self, fact: Value) {
        let scoped = py::truthy(&fact["project"]);
        let wide = fact["metric"].as_str().is_some_and(installation);
        if scoped || wide {
            self.out.push(fact);
        }
    }

    fn yield_fact(
        &mut self,
        metric: &str,
        amount: Value,
        at: Option<Value>,
        key: Option<Value>,
        tags: Tags,
    ) -> Result<(), Error> {
        let fact = self.make(metric, amount, at, key, tags)?;
        self.emit(fact);
        Ok(())
    }

    fn system(&mut self) -> Result<(), Error> {
        if self.id != "instance" {
            return Ok(());
        }
        let prior = self.find_id(&self.kind.clone(), &self.id.clone())?;
        let seq = Some(json!(self.seq));
        if !py::eq(&get(&self.body, "slots")?, &get(&prior, "slots")?) {
            let slots = get(&self.body, "slots")?;
            self.yield_fact("factory.slots", slots, None, seq.clone(), vec![])?;
        }
        let now = py::truthy(&get(&self.body, "paused")?);
        let before = py::truthy(&get(&prior, "paused")?);
        if now != before {
            if py::truthy(&at(&self.body, "paused")?) {
                let reason = get_or(&self.body, "pause_reason", json!("unknown"))?;
                self.yield_fact(
                    "factory.pause",
                    json!(1),
                    None,
                    seq,
                    kw(&[("reason", reason)]),
                )?;
            } else {
                let seconds = self.since("paused", &json!(true), None, None)?;
                let reason = get_or(&prior, "pause_reason", json!("unknown"))?;
                self.yield_fact(
                    "factory.pause_seconds",
                    seconds,
                    None,
                    seq,
                    kw(&[("reason", reason)]),
                )?;
            }
        }
        Ok(())
    }

    fn telemetry(&mut self) -> Result<(), Error> {
        let host = get(&self.body, "host")?;
        if self.id == "scheduler" && host.is_object() {
            for (name, _, _) in HOST {
                let amount = get(&host, name)?;
                self.yield_fact(name, amount, None, Some(json!(self.seq)), vec![])?;
            }
        }
        Ok(())
    }

    fn worker(&mut self) -> Result<(), Error> {
        let prior = self.find_id(&self.kind.clone(), &self.id.clone())?;
        let mut changed = false;
        for k in ["generation", "slots", "enabled"] {
            if !py::eq(&get(&prior, k)?, &get(&self.body, k)?) {
                changed = true;
                break;
            }
        }
        if changed {
            let amount = if py::truthy(&get(&self.body, "enabled")?) {
                get(&self.body, "slots")?
            } else {
                json!(0)
            };
            let tags = kw(&[
                ("worker", json!(self.id)),
                ("generation", get(&self.body, "generation")?),
            ]);
            self.yield_fact("worker.slots", amount, None, Some(json!(self.seq)), tags)?;
        }
        Ok(())
    }

    fn ticket(&mut self) -> Result<(), Error> {
        let t = self.body.clone();
        let old = self.find_id("ticket", &self.id.clone())?;
        let risk = get(&t, "risk")?;
        let known = ["routine", "high", "critical", "low", "medium"]
            .iter()
            .any(|r| py::eq(&risk, &json!(r)));
        let labels = kw(&[
            ("ticket", json!(self.id)),
            ("role", get(&t, "role")?),
            ("cohort", json!(super::economy::class(&t)?)),
            ("risk", if known { risk } else { json!("other") }),
        ]);
        let seq = Some(json!(self.seq));
        if !py::truthy(&old) {
            self.yield_fact("ticket.created", json!(1), None, None, labels.clone())?;
        }
        if py::truthy(&get(&t, "authorized")?) && !py::truthy(&get(&old, "authorized")?) {
            self.yield_fact(
                "ticket.authorized",
                json!(1),
                None,
                seq.clone(),
                labels.clone(),
            )?;
        }
        if py::truthy(&get(&t, "hold")?) && !py::truthy(&get(&old, "hold")?) {
            self.yield_fact("ticket.hold", json!(1), None, seq.clone(), labels.clone())?;
        } else if py::truthy(&get(&old, "hold")?) && !py::truthy(&get(&t, "hold")?) {
            let seconds = self.since("hold", &json!(true), None, None)?;
            self.yield_fact(
                "ticket.hold_seconds",
                seconds,
                None,
                seq.clone(),
                labels.clone(),
            )?;
        }
        if py::truthy(&get(&old, "attempt")?)
            && py::truthy(&get(&t, "checkpoint")?)
            && !py::eq(&at(&t, "checkpoint")?, &get(&old, "checkpoint")?)
        {
            let attempt = at(&old, "attempt")?;
            let tags = spread(kw(&[("attempt", attempt.clone())]), &labels)?;
            self.yield_fact("ticket.checkpoint", json!(1), None, Some(attempt), tags)?;
        }
        if py::lt(
            &get_or(&old, "tries", json!(0))?,
            &get_or(&t, "tries", json!(0))?,
        )? {
            let attempt = get(&t, "attempt")?;
            if py::eq(&at(&t, "tries")?, &json!(1)) {
                let tags = spread(kw(&[("attempt", attempt.clone())]), &labels)?;
                self.yield_fact("ticket.started", json!(1), None, None, tags)?;
                let waited = elapsed(&get(&t, "created")?, self.at);
                self.yield_fact("queue.initial_seconds", waited, None, None, labels.clone())?;
                let authorized = self.since("authorized", &json!(true), None, None)?;
                self.yield_fact(
                    "queue.authorized_seconds",
                    authorized,
                    None,
                    None,
                    labels.clone(),
                )?;
                let frozen = get(&t, "frozen")?;
                let frozen = py::or(&frozen, &json!({})).clone();
                let forecast = get(&frozen, "api_equivalent")?;
                self.yield_fact("cost.forecast_usd", forecast, None, None, labels.clone())?;
            } else {
                let tags = spread(kw(&[("attempt", attempt.clone())]), &labels)?;
                self.yield_fact("attempt.retry", json!(1), None, Some(attempt.clone()), tags)?;
            }
            if py::truthy(&get(&t, "checkpoint")?) {
                let tags = spread(kw(&[("attempt", attempt.clone())]), &labels)?;
                self.yield_fact("ticket.resumed", json!(1), None, Some(attempt), tags)?;
            }
        }
        let state = at(&t, "state")?;
        if py::eq(&state, &get(&old, "state")?) {
            return Ok(());
        }
        if py::truthy(&old) {
            let stage = at(&old, "state")?;
            let seconds = self.since("state", &stage, None, None)?;
            let tags = spread(
                kw(&[
                    ("stage", stage),
                    ("outcome", state.clone()),
                    ("attempt", get(&old, "attempt")?),
                ]),
                &labels,
            )?;
            self.yield_fact("ticket.stage_seconds", seconds, None, seq.clone(), tags)?;
        }
        for terminal in ["cancelled", "rejected", "suspended"] {
            if py::eq(&state, &json!(terminal)) {
                self.yield_fact(
                    &format!("ticket.{terminal}"),
                    json!(1),
                    None,
                    seq.clone(),
                    labels.clone(),
                )?;
                break;
            }
        }
        if py::eq(&get(&old, "state")?, &json!("completed")) && py::truthy(&get(&old, "release")?) {
            self.verified(&old, true)?;
        }
        if py::eq(&state, &json!("completed")) {
            self.yield_fact("ticket.completed", json!(1), None, None, labels.clone())?;
            let lead = elapsed(&get(&t, "created")?, self.at);
            self.yield_fact("ticket.lead_seconds", lead, None, None, labels.clone())?;
            if py::truthy(&get(&t, "tries")?) {
                let spared = t.get("spared").cloned().unwrap_or(json!(0));
                let first = i64::from(py::eq(&py::sub(&at(&t, "tries")?, &spared)?, &json!(1)));
                self.yield_fact(
                    "ticket.first_pass",
                    json!(first),
                    None,
                    None,
                    labels.clone(),
                )?;
            }
            if py::truthy(&get(&t, "release")?) {
                self.verified(&t, false)?;
            }
        }
        Ok(())
    }

    fn verified(&mut self, t: &Value, escaped: bool) -> Result<(), Error> {
        let release = self.find("release", &get(t, "release")?, false)?;
        let m = get_or(&release, "manifest", json!({}))?;
        let proof = self.find("verification", &get(&m, "run")?, false)?;
        let state = get(&release, "state")?;
        let ok = (py::eq(&state, &json!("active")) || py::eq(&state, &json!("retired")))
            && py::truthy(&get(&release, "receipt")?)
            && py::eq(&get(t, "state")?, &json!("completed"))
            && {
                let id = at(t, "id")?;
                let ticket = get(&m, "ticket")?;
                py::eq(&id, &ticket) && py::eq(&ticket, &get(&proof, "ticket")?)
            }
            && {
                let project = get(&release, "project")?;
                py::eq(&self.project, &project) && py::eq(&project, &get(&proof, "project")?)
            }
            && py::truthy(&get(&proof, "passed")?)
            && py::truthy(&get(&m, "candidate")?)
            && py::eq(&at(&m, "candidate")?, &get(&proof, "candidate")?);
        if ok {
            // Later hold edits may update the ticket without changing its completion time.
            let id = at(t, "id")?;
            let age = if escaped {
                self.since("state", &json!("completed"), Some("ticket"), Some(&id))?
            } else {
                json!(0)
            };
            let when = if age.is_null() {
                at(t, "updated")?
            } else {
                py::sub(&json!(self.at), &age)?
            };
            let tags = kw(&[
                ("ticket", id.clone()),
                ("run", at(&m, "run")?),
                ("release", at(t, "release")?),
            ]);
            self.yield_fact(
                "delivery.verified",
                json!(i64::from(!escaped)),
                Some(when),
                Some(id),
                tags,
            )?;
        }
        Ok(())
    }

    fn incident(&mut self) -> Result<(), Error> {
        let ticket = get(&self.body, "ticket")?;
        let t = self.find("ticket", &ticket, false)?;
        self.yield_fact(
            "incident.opened",
            json!(1),
            None,
            None,
            kw(&[("ticket", ticket)]),
        )?;
        if py::truthy(&t) && py::eq(&get(&t, "project")?, &self.project) {
            self.escape(&t)?;
        }
        Ok(())
    }

    fn correction(&mut self) -> Result<(), Error> {
        // Release note amendments are editorial. Only a correction linked to a ticket is an escape.
        if py::truthy(&get(&self.body, "report")?) {
            let t = self.find_id("ticket", &self.id.clone())?;
            if py::truthy(&t) && py::eq(&get(&t, "project")?, &self.project) {
                self.escape(&t)?;
            }
        }
        Ok(())
    }

    fn escape(&mut self, t: &Value) -> Result<(), Error> {
        let id = at(t, "id")?;
        let tags = kw(&[("ticket", id.clone()), ("reason", json!(self.kind))]);
        self.yield_fact("delivery.escape", json!(1), None, Some(id), tags)?;
        self.verified(t, true)
    }

    fn friction(&mut self) -> Result<(), Error> {
        let b = self.body.clone();
        let prior = self.find_id("friction", &self.id.clone())?;
        // `{x["episode"]: x for x in prior.get("history", [])}`
        let mut previous: Vec<(Value, Value)> = Vec::new();
        for x in py::iterate(&get_or(&prior, "history", json!([]))?)? {
            let episode = py::at(&x, "episode")?.clone();
            py::hashable(&episode)?;
            match previous.iter_mut().find(|(k, _)| py::eq(k, &episode)) {
                Some(slot) => slot.1 = x,
                None => previous.push((episode, x)),
            }
        }
        for item in py::iterate(&at(&b, "history")?)? {
            let episode = py::at(&item, "episode")?.clone();
            py::hashable(&episode)?;
            let known = previous
                .iter()
                .find(|(k, _)| py::eq(k, &episode))
                .map(|(_, v)| v.clone())
                .unwrap_or(Value::Null);
            if !py::eq(&known, &item) {
                let tags = kw(&[
                    ("ticket", at(&b, "ticket")?),
                    ("reason", at(&item, "category")?),
                    ("outcome", at(&item, "outcome")?),
                    ("classification", get(&item, "classification")?),
                ]);
                let seconds = at(&item, "seconds")?;
                let ended = at(&item, "ended")?;
                self.yield_fact(
                    "queue.block_seconds",
                    seconds,
                    Some(ended),
                    Some(json!([self.id, episode])),
                    tags,
                )?;
            }
        }
        Ok(())
    }

    fn question(&mut self) -> Result<(), Error> {
        if py::eq(&get(&self.body, "state")?, &json!("answered"))
            && !py::eq(
                &get(&self.find_id("question", &self.id.clone())?, "state")?,
                &json!("answered"),
            )
        {
            let tags = kw(&[(
                "respondent",
                get_or(&self.body, "respondent_kind", json!("unknown"))?,
            )]);
            self.yield_fact("intervention.answer", json!(1), None, None, tags.clone())?;
            let waited = self.since("state", &json!("pending"), None, None)?;
            self.yield_fact("intervention.wait_seconds", waited, None, None, tags)?;
        }
        Ok(())
    }

    fn worker_tags(x: &Value) -> Result<Tags, Error> {
        let route = get_or(x, "route", json!({}))?;
        Ok(kw(&[
            ("attempt", get(x, "id")?),
            ("ticket", get(x, "ticket")?),
            ("worker", get(x, "worker")?),
            ("generation", get(x, "generation")?),
            ("profile", get(&route, "profile")?),
            ("revision", get(&route, "profile_revision")?),
            ("role", get(&route, "role")?),
            ("provider", get(&route, "provider")?),
            ("model", get(&route, "model")?),
            ("cohort", get(&route, "comparable")?),
        ]))
    }

    fn attempt(&mut self) -> Result<(), Error> {
        let x = self.body.clone();
        if py::eq(&at(&x, "rev")?, &json!(1)) {
            self.project = get(&get_or(&x, "route", json!({}))?, "project")?;
            let tags = Self::worker_tags(&x)?;
            self.yield_fact("attempt.started", json!(1), None, None, tags)?;
        }
        Ok(())
    }

    fn workspace(&mut self) -> Result<(), Error> {
        if py::eq(&at(&self.body, "rev")?, &json!(1)) {
            let labels = Self::worker_tags(&self.find_id("attempt", &self.id.clone())?)?;
            let seconds = get(&self.body, "prepare_seconds")?;
            self.yield_fact("worker.checkout_seconds", seconds, None, None, labels)?;
        }
        Ok(())
    }

    fn checkpoint_restored(&mut self) -> Result<(), Error> {
        let labels = Self::worker_tags(&self.find_id("attempt", &self.id.clone())?)?;
        let seconds = get(&self.body, "seconds")?;
        self.yield_fact("ticket.restore_seconds", seconds, None, None, labels)
    }

    fn worker_span(&mut self) -> Result<(), Error> {
        let mut labels = Self::worker_tags(&self.find_id("attempt", &self.id.clone())?)?;
        let kind = if py::truthy(&at(&self.body, "replay")?) {
            "return"
        } else {
            "local"
        };
        update(&mut labels, kw(&[("kind", json!(kind))]));
        let seconds = at(&self.body, "seconds")?;
        self.yield_fact("worker.launch_seconds", seconds, None, None, labels.clone())?;
        let bytes = at(&self.body, "assignment_bytes")?;
        self.yield_fact("worker.assignment_bytes", bytes, None, None, labels)
    }

    fn reservation(&mut self) -> Result<(), Error> {
        let r = self.body.clone();
        if !py::eq(&at(&r, "status")?, &json!("settled")) {
            return Ok(());
        }
        let mut labels = Self::worker_tags(&self.find_id("attempt", &self.id.clone())?)?;
        let observed = get_or(&r, "observed", json!({}))?;
        let pricing = get(&get_or(&r, "forecast", json!({}))?, "pricing")?;
        update(
            &mut labels,
            kw(&[
                ("outcome", get(&observed, "outcome")?),
                ("coverage", get(&r, "coverage")?),
                ("price", json!(dig(&pricing)?)),
                ("effort", get(&observed, "effort")?),
                ("model", get(&observed, "model")?),
            ]),
        );
        // Late usage and credits revise this attempt. Never count the reservation as a second settlement.
        let mut when = py::add(
            &get_or(&r, "at", json!(self.at))?,
            &get_or(&r, "elapsed", json!(0))?,
        )?;
        let elapsed = if py::lt(&json!(0), &when)? && py::le(&when, &json!(self.at))? {
            get(&r, "elapsed")?
        } else {
            Value::Null
        };
        if elapsed.is_null() {
            when = json!(self.at);
        }
        let known =
            py::eq(&get(&r, "coverage")?, &json!("reported")) && !py::truthy(&get(&r, "unpriced")?);
        let debit = get_or(&r, "debit", json!({}))?;
        let mut values: Vec<(String, Value)> = vec![
            (
                "attempt.slot_seconds".into(),
                get_or(&r, "slot_elapsed", elapsed)?,
            ),
            ("attempt.peak_bytes".into(), get(&debit, "storage")?),
            ("cost.cash_usd".into(), get(&r, "net_cash")?),
            (
                "cost.equivalent_usd".into(),
                if known {
                    get(&r, "equivalent")?
                } else {
                    Value::Null
                },
            ),
            ("usage.quota".into(), get(&debit, "quota")?),
            ("usage.compute_seconds".into(), get(&debit, "compute")?),
        ];
        for kind in ["input", "output", "read", "write"] {
            let usage = get_or(&r, "usage", json!({}))?;
            values.push((format!("usage.{kind}_tokens"), get(&usage, kind)?));
        }
        for (name, amount) in values {
            self.yield_fact(&name, amount, Some(when.clone()), None, labels.clone())?;
        }
        Ok(())
    }

    fn verification(&mut self) -> Result<(), Error> {
        let b = self.body.clone();
        let candidate = self.find("candidate", &get(&b, "candidate")?, false)?;
        let tags = kw(&[
            ("ticket", at(&b, "ticket")?),
            ("candidate", get(&b, "candidate")?),
            ("attempt", get(&candidate, "attempt")?),
            ("tree", get(&candidate, "source_tree")?),
            ("run", json!(self.id)),
            (
                "policy",
                get(&get_or(&b, "manifest", json!({}))?, "policy")?,
            ),
        ]);
        let outcome = spread(kw(&[("outcome", at(&b, "state")?)]), &tags)?;
        let seconds = get(&b, "seconds")?;
        self.yield_fact("verification.seconds", seconds, None, None, outcome.clone())?;
        let passed = int(&at(&b, "passed")?)?;
        let outcome = spread(kw(&[("outcome", at(&b, "state")?)]), &tags)?;
        self.yield_fact("verification.passed", passed, None, None, outcome)?;
        for (i, check) in py::iterate(&get_or(&b, "tests", json!([]))?)?
            .iter()
            .enumerate()
        {
            let part = spread(
                kw(&[
                    ("rule", get(check, "rule")?),
                    ("outcome", get(check, "state")?),
                ]),
                &tags,
            )?;
            let cached = py::truthy(&get(check, "cached")?);
            let key = json!([self.id, i]);
            self.yield_fact(
                "check.cached",
                json!(i64::from(cached)),
                None,
                Some(key.clone()),
                part.clone(),
            )?;
            if cached {
                continue;
            }
            let seconds = get(check, "elapsed")?;
            self.yield_fact(
                "check.seconds",
                seconds,
                None,
                Some(key.clone()),
                part.clone(),
            )?;
            let passed = i64::from(py::eq(&get(check, "state")?, &json!("passed")));
            self.yield_fact("check.passed", json!(passed), None, Some(key), part.clone())?;
            for (j, control) in py::iterate(&get_or(check, "controls", json!([]))?)?
                .iter()
                .enumerate()
            {
                let detected = py::eq(&get(control, "outcome")?, &json!("detected"))
                    && py::lt(&json!(0), &get_or(control, "hits", json!(0))?)?;
                self.yield_fact(
                    "control.detected",
                    json!(i64::from(detected)),
                    None,
                    Some(json!([self.id, i, j])),
                    part.clone(),
                )?;
            }
        }
        Ok(())
    }

    fn quality_scan(&mut self) -> Result<(), Error> {
        let seconds = at(&self.body, "seconds")?;
        let Value::Object(packs) = &seconds else {
            return Err(Error::raised("AttributeError"));
        };
        for (pack, amount) in packs {
            let tags = kw(&[
                ("suite", json!(pack)),
                ("candidate", get(&self.body, "candidate")?),
                ("policy", get(&self.body, "policy")?),
            ]);
            self.yield_fact(
                "quality.pack_seconds",
                amount.clone(),
                None,
                Some(json!([self.id, pack])),
                tags,
            )?;
        }
        Ok(())
    }

    fn quality_case(&mut self) -> Result<(), Error> {
        let body = self.body.clone();
        let row = at(&body, "row")?;
        let first = self.find(&self.kind.clone(), &json!(self.id), true)?;
        let observed = py::or(&first, &body).clone();
        // `tags` carries `at=`: it is the fact time, not a label.
        let tags = kw(&[
            ("rule", at(&body, "rule")?),
            ("case", at(&row, "case")?),
            ("policy", at(&row, "policy")?),
        ]);
        let when = Some(at(&observed, "updated")?);
        let defects = get(&row, "defects")?;
        let graded = !defects.is_null();
        let count = if graded {
            json!(len(&defects)?)
        } else {
            Value::Null
        };
        self.yield_fact("quality.defects", count, when.clone(), None, tags.clone())?;
        let covered_by = get(&body, "covered_by")?;
        let mut covered = set(&get_or(&row, "covered", json!([]))?)?;
        if !covered.is_empty() {
            let key = dig(&json!([at(&row, "case")?, covered_by]))?;
            let other = self.find_id(&self.kind.clone(), &key)?;
            let defects = get(&get_or(&other, "row", json!({}))?, "defects")?;
            covered = intersection(&covered, py::or(&defects, &json!([])))?;
        }
        let uncovered = if graded {
            json!(len(&defects)? - covered.len() as i64)
        } else {
            Value::Null
        };
        let labels = spread(kw(&[("covered_by", covered_by)]), &tags)?;
        self.yield_fact("quality.uncovered", uncovered, when.clone(), None, labels)?;
        // A corrected protected review also changes the unique catches of
        // other rules on this case. Supersede only those dependent receipts.
        if let Some(projection) = self.projection
            && py::lt(&json!(1), &get_or(&body, "rev", json!(1))?)?
        {
            let args = [
                py::sql_param(&self.project)?,
                rusqlite::types::Value::Text(tag(&at(&row, "case")?)?),
                rusqlite::types::Value::Text(tag(&at(&body, "rule")?)?),
            ];
            let mut related = Vec::new();
            {
                let mut stmt = projection
                    .prepare(
                        "SELECT tags,at FROM facts WHERE origin='' AND
                project=? AND metric='quality.uncovered' AND json_extract(tags,'$.case')=?
                AND json_extract(tags,'$.covered_by')=?",
                    )
                    .map_err(sql)?;
                let mut rows = stmt.query(params_from_iter(args.iter())).map_err(sql)?;
                while let Some(r) = rows.next().map_err(sql)? {
                    related.push((
                        column(r.get_ref(0).map_err(sql)?)?,
                        column(r.get_ref(1).map_err(sql)?)?,
                    ));
                }
            }
            for (stored, known_at) in related {
                let labels = match &stored {
                    Value::String(s) => loads(s)?,
                    _ => return Err(Error::raised("TypeError")),
                };
                let key = dig(&json!([at(&row, "case")?, at(&labels, "rule")?]))?;
                let prior = get_or(&self.find_id(&self.kind.clone(), &key)?, "row", json!({}))?;
                if !get(&prior, "defects")?.is_null() {
                    let overlap = intersection(
                        &set(&get_or(&prior, "covered", json!([]))?)?,
                        py::or(&defects, &json!([])),
                    )?;
                    let amount = json!(len(&at(&prior, "defects")?)? - overlap.len() as i64);
                    let Value::Object(labels) = labels else {
                        return Err(Error::raised("TypeError"));
                    };
                    let mut spread_tags = Vec::new();
                    for (k, v) in labels {
                        if PARAMETERS.contains(&k.as_str()) {
                            return Err(Error::raised("TypeError"));
                        }
                        spread_tags.push((k, v));
                    }
                    self.yield_fact(
                        "quality.uncovered",
                        amount,
                        Some(known_at.clone()),
                        Some(json!(key)),
                        spread_tags,
                    )?;
                }
            }
        }
        let positives = if graded {
            json!(len(&at(&row, "findings")?)? - len(&defects)?)
        } else {
            Value::Null
        };
        self.yield_fact(
            "quality.false_positives",
            positives,
            when.clone(),
            None,
            tags.clone(),
        )?;
        let review = get(&row, "review_seconds")?;
        self.yield_fact("quality.review_seconds", review, when, None, tags)
    }

    fn guidance_receipt(&mut self) -> Result<(), Error> {
        let mut tags = Vec::new();
        for k in ["ticket", "attempt", "lesson", "profile", "revision"] {
            tags.push((k.to_string(), get(&self.body, k)?));
        }
        let bytes = at(&self.body, "bytes")?;
        self.yield_fact("guidance.bytes", bytes, None, None, tags.clone())?;
        let acknowledged = int(&at(&self.body, "acknowledged")?)?;
        self.yield_fact("guidance.acknowledged", acknowledged, None, None, tags)
    }

    fn evaluation(&mut self) -> Result<(), Error> {
        let b = self.body.clone();
        let tags = kw(&[
            ("ticket", get(&b, "ticket")?),
            ("suite", get(&b, "suite")?),
            ("outcome", at(&at(&b, "result")?, "verdict")?),
        ]);
        self.yield_fact("learning.trial", json!(1), None, None, tags.clone())?;
        let seconds = get(&b, "seconds")?;
        self.yield_fact("learning.seconds", seconds, None, None, tags)
    }

    fn experiment(&mut self) -> Result<(), Error> {
        let b = self.body.clone();
        let state = at(&b, "state")?;
        if !py::eq(
            &state,
            &get(&self.find_id("experiment", &self.id.clone())?, "state")?,
        ) {
            let tags = kw(&[
                ("ticket", get(&b, "ticket")?),
                ("experiment", json!(self.id)),
                ("outcome", state),
            ]);
            self.yield_fact(
                "learning.experiment",
                json!(1),
                None,
                Some(json!(self.seq)),
                tags,
            )?;
        }
        Ok(())
    }

    fn project_row(&mut self) -> Result<(), Error> {
        match self.kind.as_str() {
            "system" => self.system(),
            "telemetry" => self.telemetry(),
            "worker" => self.worker(),
            "ticket" => self.ticket(),
            "attempt" => self.attempt(),
            "workspace" => self.workspace(),
            "worker_span" => self.worker_span(),
            "reservation" => self.reservation(),
            "checkpoint_restored" => self.checkpoint_restored(),
            "verification" => self.verification(),
            "question" => self.question(),
            "friction" => self.friction(),
            "quality_case" => self.quality_case(),
            "quality_scan" => self.quality_scan(),
            "guidance_receipt" => self.guidance_receipt(),
            "experiment" => self.experiment(),
            "evaluation" => self.evaluation(),
            "correction" => self.correction(),
            "incident" => self.incident(),
            _ => Err(Error::raised("AttributeError")),
        }
    }
}

/// `body["x"]` of a parsed journal row.
fn at_value(v: &Value, key: &str) -> Result<Value, Error> {
    py::at(v, key).cloned()
}

impl outcome_evidence::Event for Event<'_> {
    fn kind(&self) -> &str {
        &self.kind
    }
    fn id(&self) -> Value {
        json!(self.id)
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
        self.make(metric, amount, Some(at), key, tags)
    }
}

/// `facts(c, event)`: only whitelisted fields on known controller events cross the measurement
/// boundary. `db` is the committed journal snapshot (`c.db`), `projection` the observation store.
pub fn facts(
    db: &Connection,
    projection: Option<&Connection>,
    event: &Map<String, Value>,
) -> Projected {
    let kind = event.get("kind").and_then(Value::as_str).unwrap_or("");
    if !kinds().contains(&kind) {
        return Projected::default();
    }
    let mut row = match Event::new(db, projection, event) {
        Ok(row) => row,
        Err(e) => {
            return Projected {
                facts: vec![],
                error: Some(e),
            };
        }
    };
    match get(&row.body, "deleted") {
        Ok(d) if py::truthy(&d) => return Projected::default(),
        Ok(_) => {}
        Err(e) => {
            return Projected {
                facts: vec![],
                error: Some(e),
            };
        }
    }
    let evidence = outcome_evidence::KINDS
        .iter()
        .any(|(_, k)| *k == row.kind.as_str());
    let error = if evidence {
        match outcome_evidence::facts(&row) {
            Ok(found) => {
                for fact in found {
                    row.emit(fact);
                }
                None
            }
            Err(e) => Some(e),
        }
    } else {
        row.project_row().err()
    };
    Projected {
        facts: row.out,
        error,
    }
}

#[cfg(test)]
mod tests {
    //! `facts` on synthetic journals against outcomes recorded from `engine/metric_events.py` by
    //! vectors/gen_metric_events.py (Python 3.14), and `_tag` and the catalog against the same run.
    use super::*;

    const SCHEMA: &str = "CREATE TABLE events(seq INTEGER PRIMARY KEY,kind TEXT,id TEXT,actor TEXT,
        at INTEGER,data TEXT,prev TEXT,hash TEXT);
        CREATE INDEX timeline ON events(kind,id,seq);";

    fn outcome(p: Projected) -> Value {
        let facts = Value::Array(p.facts);
        match p.error {
            None => json!({"ok": facts}),
            Some(e) => match e.exception {
                Some(name) => json!({"facts": facts, "raised": name}),
                None => json!({"facts": facts, "error": e.code}),
            },
        }
    }

    #[test]
    fn facts_match_python() {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/vectors/metric_events.json");
        let all: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
        let catalog: Vec<Value> = metrics().iter().map(|(n, u, d)| json!([n, u, d])).collect();
        assert_eq!(
            mw_core::canonical(&Value::Array(catalog)).unwrap(),
            mw_core::canonical(&all["metrics"]).unwrap()
        );
        let mut sorted: Vec<&str> = kinds();
        sorted.sort();
        assert_eq!(json!(sorted), all["kinds"]);
        for case in all["tags"].as_array().unwrap() {
            let got = match tag(&case[0]) {
                Ok(t) => json!(t),
                Err(e) => json!({"raised": e.exception}),
            };
            assert_eq!(got, case[1], "_tag({})", case[0]);
        }
        let cases = all["journals"].as_array().unwrap();
        assert!(cases.len() > 30);
        for (n, case) in cases.iter().enumerate() {
            let db = Connection::open_in_memory().unwrap();
            db.execute_batch(SCHEMA).unwrap();
            let projection = Connection::open_in_memory().unwrap();
            projection
                .execute_batch(super::super::metric_store::SCHEMA)
                .unwrap();
            for f in case["projection"].as_array().unwrap() {
                super::super::metric_store::materialize(
                    &projection,
                    "",
                    "controller",
                    f,
                    1,
                    &json!(1),
                )
                .unwrap();
            }
            for (i, e) in case["events"].as_array().unwrap().iter().enumerate() {
                let data =
                    mw_core::canonical(&json!({"schema": 1, "request": "r", "instance": "i",
                    "body": e[2]}))
                    .unwrap();
                db.execute(
                    "insert into events(seq,kind,id,actor,at,data,prev,hash) values(?,?,?,?,?,?,?,?)",
                    rusqlite::params![i as i64 + 1, e[0].as_str().unwrap(), e[1].as_str().unwrap(),
                        "owner", e[3].as_i64().unwrap(), data, "", ""],
                )
                .unwrap();
            }
            let mut stmt = db
                .prepare("select * from events order by seq desc limit 1")
                .unwrap();
            let mut rows = stmt.query([]).unwrap();
            let row = super::super::metric_store::row_dict(rows.next().unwrap().unwrap()).unwrap();
            let got = facts(&db, Some(&projection), &row);
            assert_eq!(
                mw_core::canonical(&outcome(got)).unwrap(),
                mw_core::canonical(&case["expect"]).unwrap(),
                "case {n}: {}",
                case["name"]
            );
        }
    }

    #[test]
    fn host_sample_reads_this_host() {
        let dir = std::env::temp_dir();
        let s = host_sample(&dir).unwrap();
        assert!(s["host.free_bytes"].as_u64().is_some());
        assert!(s["host.load"].is_number());
        assert!(s["host.peak_bytes"].as_i64().unwrap() > 0);
    }
}
