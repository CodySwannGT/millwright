//! `millwright ci baseline` and `millwright ci observe`: literal ports of `scripts/ci_baseline.py`
//! and `scripts/ci_outcomes.py` as of 1.40.56 (#319's cancelled-before-any-job rule included).
//!
//! They read GitHub Actions through the operator's own `gh` with the same arguments, byte for
//! byte (the `--jq` projection included), keep the same private cache under the operator home, and
//! record through `millwright rpc` as the Python did. Python's exception classes decide which
//! reason a failure reports; `Fail` carries them. `MW_ENGINE=python` still runs the scripts.

use crate::argparse::{Arg, Kind, Parsed, Parser};
use mw_engine::ops::{ci_timing, metric_ci};
use mw_engine::py::{self, Dumps};
use mw_engine::pylib::{json as pyjson, text};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::ffi::OsStr;
use std::io::{Read, Write};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use std::{fs, thread};

mod collect;
pub use collect::main as collect_main;
pub(crate) use collect::same;

/// What GitHub returns at once.
const MAX_RUNS: i128 = 100;
/// What GitHub lists of completed runs at all.
const MAX_LOOKBACK: i128 = 1000;
const RUN: &str = "id,run_attempt,status,conclusion,path,created_at,updated_at,repository_id:.repository.id,repo:.repository.full_name";
const JOB: &str = "id,run_id,run_attempt,status,conclusion,created_at,started_at,completed_at";
const TIMED: [&str; 4] = ["success", "neutral", "failure", "timed_out"];
const EXCLUDED: [&str; 2] = ["skipped", "cancelled"];
/// Nobody allowed it, or nobody took it.
const NEVER_RAN: [&str; 2] = ["action_required", "stale"];
/// Without any job the run could not start, mostly for its workflow file.
const BROKEN: [&str; 2] = ["startup_failure", "failure"];
const BASELINE_RUN: &str = "id,run_attempt,conclusion";
const BASELINE_JOB: &str = concat!(
    "labels,created_at,started_at,completed_at,conclusion,status,run_attempt,",
    "runner_id,runner_group_id,runner_name:(if .runner_name == \"\" then \"\" else null end),",
    "runner_group_name:(if .runner_group_name == \"\" then \"\" else null end),",
    "steps:(if .steps == [] then [] else null end)"
);

/// How a Python exception would leave the script.
#[derive(Debug)]
pub(crate) enum Fail {
    /// `factory_common.Invalid(reason)`.
    Invalid(String),
    /// `ci_baseline.Unavailable`.
    Unavailable,
    /// A built-in exception, by class name.
    Raised(&'static str),
}

pub(crate) type R<T> = Result<T, Fail>;

impl From<mw_store::Error> for Fail {
    fn from(e: mw_store::Error) -> Self {
        for cls in [
            "ValueError",
            "TypeError",
            "KeyError",
            "IndexError",
            "OSError",
            "AttributeError",
        ] {
            if py::raised(&e, cls) {
                return Fail::Raised(cls);
            }
        }
        Fail::Raised("Exception")
    }
}

fn require(ok: bool, reason: &str) -> R<()> {
    if ok {
        Ok(())
    } else {
        Err(Fail::Invalid(reason.to_string()))
    }
}

fn raised(cls: &'static str) -> Fail {
    Fail::Raised(cls)
}

fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// `json.dumps(v)` with Python's defaults (`", "`, `": "`, ASCII).
fn dumps(v: &Value) -> String {
    py::dumps(v, &Dumps::default())
}

/// `factory_common.encode`: sorted keys, no spaces, ASCII.
pub(crate) fn encode(v: &Value) -> Vec<u8> {
    py::dumps(
        v,
        &Dumps {
            sort_keys: true,
            compact: true,
            ..Dumps::default()
        },
    )
    .into_bytes()
}

pub(crate) fn sha(data: &[u8]) -> String {
    Sha256::digest(data)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

/// `type(n) is int and n > 0`.
fn positive(n: Option<&Value>) -> bool {
    n.is_some_and(|v| v.as_i64().is_some_and(|i| i > 0) || v.as_u64().is_some_and(|i| i > 0))
}

/// A Python int in JSON. Beyond 64 bits (never from GitHub's counts) it prints as a float.
fn num(i: i128) -> Value {
    if let Ok(n) = i64::try_from(i) {
        json!(n)
    } else if let Ok(n) = u64::try_from(i) {
        json!(n)
    } else {
        json!(i as f64)
    }
}

fn is_int(v: &Value) -> bool {
    v.is_i64() || v.is_u64()
}

fn int_of(v: &Value) -> i128 {
    v.as_i64()
        .map(i128::from)
        .or_else(|| v.as_u64().map(i128::from))
        .unwrap_or(0)
}

/// `x in {"a", "b"}`: TypeError for an unhashable `x`.
fn in_set(x: &Value, set: &[&str]) -> R<bool> {
    py::hashable(x)?;
    Ok(x.as_str().is_some_and(|s| set.contains(&s)))
}

/// `d.get(key)`, AttributeError when `d` is not a dict.
fn get<'a>(d: &'a Value, key: &str) -> R<&'a Value> {
    Ok(py::get_opt(d, key)?.unwrap_or(&Value::Null))
}

fn class(c: u8, extra: &[u8]) -> bool {
    c.is_ascii_alphanumeric() || extra.contains(&c)
}

/// `factory_common.ID` with `valid`: `[A-Za-z0-9][A-Za-z0-9._-]{0,99}` and no `..`.
fn valid_id(v: &Value) -> bool {
    v.as_str().is_some_and(|s| {
        let b = s.as_bytes();
        !b.is_empty()
            && b.len() <= 100
            && b[0].is_ascii_alphanumeric()
            && b.iter().all(|&c| class(c, b"._-"))
            && !s.contains("..")
    })
}

/// `OWNER/REPO` as `[A-Za-z0-9][A-Za-z0-9<owner>]{0,38}/[A-Za-z0-9_.-]{1,100}`.
fn repo_shape(s: &str, owner: &[u8]) -> bool {
    let Some((o, r)) = s.split_once('/') else {
        return false;
    };
    let (o, r) = (o.as_bytes(), r.as_bytes());
    !o.is_empty()
        && o.len() <= 39
        && o[0].is_ascii_alphanumeric()
        && o.iter().all(|&c| class(c, owner))
        && !r.is_empty()
        && r.len() <= 100
        && r.iter().all(|&c| class(c, b"_.-"))
}

/// A `datetime.fromisoformat` result in UTC microseconds: `Some` when aware.
fn iso_micros(v: &Value) -> Option<Option<i64>> {
    metric_ci::fromisoformat(v.as_str()?).ok()
}

/// `micros / 10**6` as Python's int true division gives it: correctly rounded.
fn seconds(micros: i64) -> f64 {
    let sign = if micros < 0 { "-" } else { "" };
    let m = micros.unsigned_abs();
    format!("{sign}{}.{:06}", m / 1_000_000, m % 1_000_000)
        .parse()
        .unwrap()
}

// ---- subprocesses ----

/// `subprocess.run(cmd, input=, capture_output=True, timeout=)` for other ported helpers: the
/// exit status and standard output, or `None` where Python raises (OSError, TimeoutExpired).
pub(crate) fn run(
    cmd: Command,
    input: Option<Vec<u8>>,
    timeout: Duration,
) -> Option<(Option<i32>, Vec<u8>)> {
    spawn(cmd, input, timeout).ok()
}

fn spawn(mut cmd: Command, input: Option<Vec<u8>>, timeout: Duration) -> R<(Option<i32>, Vec<u8>)> {
    let deadline = Instant::now() + timeout;
    cmd.stdin(if input.is_some() {
        Stdio::piped()
    } else {
        Stdio::null()
    })
    .stdout(Stdio::piped())
    .stderr(Stdio::piped());
    let mut child = cmd.spawn().map_err(|_| raised("OSError"))?;
    if let (Some(data), Some(mut stdin)) = (input, child.stdin.take()) {
        thread::spawn(move || {
            let _ = stdin.write_all(&data);
        });
    }
    let mut stdout = child.stdout.take().unwrap();
    let mut stderr = child.stderr.take().unwrap();
    let out = thread::spawn(move || {
        let mut v = Vec::new();
        let _ = stdout.read_to_end(&mut v);
        v
    });
    thread::spawn(move || {
        let mut v = Vec::new();
        let _ = stderr.read_to_end(&mut v);
    });
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                let out = out.join().unwrap_or_default();
                return Ok((status.code(), out));
            }
            Ok(None) if Instant::now() >= deadline => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(raised("SubprocessError"));
            }
            Ok(None) => thread::sleep(Duration::from_millis(5)),
            Err(_) => return Err(raised("OSError")),
        }
    }
}

// ---- ci_baseline ----

/// `ci_baseline.project(kind, fields)`: the `--jq` projection.
fn project(kind: &str, fields: &str) -> String {
    format!(
        "{{total_count, kind: (.{kind}|type), rows: (if (.{kind}|type) == \"array\" then [.{kind}[] | {{{fields}}}] else null end)}}"
    )
}

/// `ci_baseline.read(result, bound)`.
fn read_page(result: &Value, bound: i128) -> R<(Vec<Value>, i128)> {
    let rows = py::at(result, "rows")?;
    let total = py::at(result, "total_count")?;
    if py::eq(py::at(result, "kind")?, &json!("array"))
        && let Value::Array(rows) = rows
        && rows.len() as i128 <= bound
        && rows.iter().all(Value::is_object)
        && is_int(total)
        && int_of(total) >= rows.len() as i128
    {
        return Ok((rows.clone(), int_of(total) - rows.len() as i128));
    }
    Err(Fail::Unavailable)
}

/// `ci_baseline.page(path, kind, bound, fields=)`: one page through `gh api`.
fn page(path: &str, kind: &str, bound: i128, fields: Option<&str>) -> R<(Vec<Value>, i128)> {
    page_in(path, kind, bound, fields, true)
}

/// `page` as the CLI ran each script: `ci baseline` without `MW_HOME` in its environment.
fn page_in(
    path: &str,
    kind: &str,
    bound: i128,
    fields: Option<&str>,
    home: bool,
) -> R<(Vec<Value>, i128)> {
    let fields = fields.unwrap_or(if kind == "workflow_runs" {
        BASELINE_RUN
    } else {
        BASELINE_JOB
    });
    let mut cmd = Command::new("gh");
    cmd.args([
        "api",
        "--hostname",
        "github.com",
        "--method",
        "GET",
        &format!("{path}&per_page={bound}"),
        "--jq",
        &project(kind, fields),
    ])
    .env("GH_PROMPT_DISABLED", "1")
    .env("GH_NO_UPDATE_NOTIFIER", "1")
    .env("GH_DEBUG", "");
    if !home {
        cmd.env_remove("MW_HOME");
    }
    let (code, out) = spawn(cmd, None, Duration::from_secs(20)).map_err(|_| Fail::Unavailable)?;
    if code != Some(0) {
        return Err(Fail::Unavailable);
    }
    let result: Value = serde_json::from_slice(&out).map_err(|_| Fail::Unavailable)?;
    match read_page(&result, bound) {
        Err(Fail::Raised(_)) => Err(Fail::Unavailable),
        other => other,
    }
}

/// `ci_baseline.interval(start, end)`.
fn interval(start: Option<i64>, end: Option<i64>) -> Option<f64> {
    match (start, end) {
        (Some(s), Some(e)) if e >= s => Some(seconds(e - s)),
        _ => None,
    }
}

/// `ci_baseline.intervals(job)`: (queue, work) seconds, or `None` when the job is not timed.
fn intervals(job: &Value) -> R<Option<(Option<f64>, Option<f64>)>> {
    if !py::eq(get(job, "status")?, &json!("completed"))
        || py::eq(get(job, "conclusion")?, &json!("skipped"))
    {
        return Ok(None);
    }
    let stamp = |k: &str| -> R<Option<i64>> {
        Ok(match iso_micros(get(job, k)?) {
            Some(Some(us)) => Some(us),
            _ => None,
        })
    };
    let (created, mut start, end) = (
        stamp("created_at")?,
        stamp("started_at")?,
        stamp("completed_at")?,
    );
    let v = |x: Option<i64>| x.map_or(Value::Null, |n| json!(n));
    if ci_timing::carried(get(job, "run_attempt")?, &v(created), &v(start), &v(end))? {
        return Ok(None);
    }
    if ci_timing::unassigned(job)? && interval(created, end).is_some() {
        start = end;
    }
    Ok(Some((interval(created, start), interval(start, end))))
}

/// `ci_baseline.timing(values)`.
fn timing(values: &[Value]) -> R<Value> {
    let mut samples: Vec<Value> = values.iter().filter(|x| !x.is_null()).cloned().collect();
    // `sorted` raises TypeError once it meets two values Python cannot order, which it must
    // whenever they are of different kinds.
    if let Some(first) = samples.first() {
        for x in &samples {
            py::ordering(first, x)?;
        }
    }
    samples.sort_by(|a, b| py::cmp(a, b).unwrap_or(std::cmp::Ordering::Equal));
    let n = samples.len();
    let rank = |p: usize| -> Value {
        if n == 0 {
            Value::Null
        } else {
            samples[(n * p).div_ceil(100) - 1].clone()
        }
    };
    let mut m = Map::new();
    m.insert("observed".into(), json!(n));
    m.insert("missing".into(), json!(values.len() - n));
    m.insert("p50".into(), rank(50));
    m.insert("p95".into(), rank(95));
    Ok(Value::Object(m))
}

fn f(x: Option<f64>) -> Value {
    x.map_or(Value::Null, |v| json!(v))
}

/// `metrics(rows)` inside `ci_baseline.summarize`.
fn metrics(rows: &[&Value]) -> R<Map<String, Value>> {
    let mut outcomes: HashMap<Option<String>, i64> = HashMap::new();
    for row in rows {
        let c = get(row, "conclusion")?;
        py::hashable(c)?;
        match c {
            Value::Null => *outcomes.entry(None).or_default() += 1,
            Value::String(s) => *outcomes.entry(Some(s.clone())).or_default() += 1,
            _ => {}
        }
    }
    let count = |k: Option<&str>| json!(outcomes.get(&k.map(str::to_string)).copied().unwrap_or(0));
    let mut timed = Vec::new();
    for j in rows {
        if let Some(pair) = intervals(j)? {
            timed.push(pair);
        }
    }
    let waits: Vec<Value> = timed.iter().map(|(w, _)| f(*w)).collect();
    let times: Vec<Value> = timed.iter().map(|(_, t)| f(*t)).collect();
    let elapsed: Vec<Value> = times.iter().filter(|x| !x.is_null()).cloned().collect();
    let mut m = Map::new();
    m.insert("jobs".into(), json!(rows.len()));
    m.insert("failures".into(), count(Some("failure")));
    m.insert("timed_out".into(), count(Some("timed_out")));
    m.insert("cancelled".into(), count(Some("cancelled")));
    m.insert("skipped".into(), count(Some("skipped")));
    m.insert("missing_conclusions".into(), count(None));
    m.insert(
        "excluded_from_timing".into(),
        json!(rows.len() - timed.len()),
    );
    m.insert("queue_seconds".into(), timing(&waits)?);
    m.insert("duration_seconds".into(), timing(&times)?);
    let total = if elapsed.is_empty() {
        Value::Null
    } else {
        let sum = py::sum(elapsed.iter())?.as_f64().unwrap_or(0.0);
        json!(py::round(sum / 60.0, 3))
    };
    m.insert("total_job_minutes".into(), total);
    Ok(m)
}

/// `ci_baseline.summarize(jobs)`.
fn summarize(jobs: &[Value]) -> R<Map<String, Value>> {
    let mut labels: Vec<(Option<String>, Vec<&Value>)> = Vec::new();
    for job in jobs {
        let names = get(job, "labels")?;
        let mut names: Vec<String> = match names {
            Value::Array(a) if a.iter().all(|x| x.as_str().is_some_and(|s| !s.is_empty())) => {
                a.iter().map(|x| x.as_str().unwrap().to_string()).collect()
            }
            _ => Vec::new(),
        };
        names.sort();
        names.dedup();
        let keys: Vec<Option<String>> = if names.is_empty() {
            vec![None]
        } else {
            names.into_iter().map(Some).collect()
        };
        for name in keys {
            match labels.iter_mut().find(|(k, _)| *k == name) {
                Some((_, rows)) => rows.push(job),
                None => labels.push((name, vec![job])),
            }
        }
    }
    let all: Vec<&Value> = jobs.iter().collect();
    let mut out = metrics(&all)?;
    let missing = labels
        .iter()
        .find(|(k, _)| k.is_none())
        .map_or(0, |(_, rows)| rows.len());
    out.insert("missing_labels".into(), json!(missing));
    labels.sort_by(|a, b| {
        a.0.as_deref()
            .unwrap_or("")
            .cmp(b.0.as_deref().unwrap_or(""))
    });
    let mut by = Vec::new();
    for (name, rows) in &labels {
        let mut m = Map::new();
        m.insert(
            "label".into(),
            name.as_ref().map_or(Value::Null, |n| json!(n)),
        );
        m.extend(metrics(rows)?);
        by.push(Value::Object(m));
    }
    out.insert("by_label".into(), Value::Array(by));
    Ok(out)
}

/// `ci_baseline.observe(repo, limit)`.
fn baseline_observe(repo: &str, limit: i128) -> R<Value> {
    if !repo_shape(repo, b"-")
        || matches!(repo.split('/').nth(1), Some("." | ".."))
        || !(1..=30).contains(&limit)
    {
        return Err(raised("ValueError"));
    }
    let base = format!("/repos/{repo}/actions/runs");
    let (runs, omitted) = page_in(
        &format!("{base}?status=completed&exclude_pull_requests=true"),
        "workflow_runs",
        limit,
        None,
        false,
    )?;
    let mut jobs = Vec::new();
    let (mut unreadable, mut empty, mut truncated) = (0i64, 0i64, 0i128);
    for run in &runs {
        let (key, attempt) = (get(run, "id")?, get(run, "run_attempt")?);
        if [key, attempt].iter().any(|n| !is_int(n) || int_of(n) < 1) {
            unreadable += 1;
            continue;
        }
        let path = format!(
            "{base}/{}/attempts/{}/jobs?page=1",
            int_of(key),
            int_of(attempt)
        );
        match page_in(&path, "jobs", 100, None, false) {
            Ok((rows, more)) => {
                empty += i64::from(rows.is_empty());
                jobs.extend(rows);
                truncated += more;
            }
            Err(Fail::Unavailable) => {
                unreadable += 1;
                continue;
            }
            Err(e) => return Err(e),
        }
    }
    let mut failures = 0;
    for r in &runs {
        failures += i64::from(py::eq(get(r, "conclusion")?, &json!("failure")));
    }
    let mut m = Map::new();
    m.insert("repository".into(), json!(repo));
    m.insert("runs".into(), json!(runs.len()));
    m.insert("limit".into(), num(limit));
    m.insert("runs_omitted".into(), num(omitted));
    m.insert("run_failures".into(), json!(failures));
    m.insert("runs_unreadable".into(), json!(unreadable));
    m.insert("runs_without_jobs".into(), json!(empty));
    m.insert("jobs_omitted_on_readable_pages".into(), num(truncated));
    m.extend(summarize(&jobs)?);
    Ok(Value::Object(m))
}

fn baseline_parser() -> Parser {
    Parser {
        prog: "millwright ci baseline",
        description: "Sample completed GitHub Actions runs with the operator's existing gh access.",
        args: vec![
            Arg {
                dest: "repository",
                flag: "",
                metavar: "OWNER/REPO",
                kind: Kind::Text,
                required: true,
                help: "",
            },
            Arg {
                dest: "limit",
                flag: "--limit",
                metavar: "LIMIT",
                kind: Kind::Int,
                required: false,
                help: "completed runs to inspect (1–30, default 10)",
            },
        ],
        exclusive: &[],
    }
}

/// An exception no `except` clause names: Python prints a traceback and exits 1.
fn uncaught(cls: &str) -> bool {
    eprintln!("Traceback (most recent call last):\n{cls}");
    false
}

/// `ci_baseline.main()`. `Ok(false)` where Python exits non-zero.
pub fn baseline_main(argv: &[String]) -> bool {
    let outcome = match baseline_parser().parse(argv) {
        Ok(Parsed::Help(h)) => {
            print!("{h}");
            return true;
        }
        Err(_) => Err(raised("ValueError")),
        Ok(Parsed::Values(v)) => baseline_observe(
            &Parsed::text(&v, "repository").unwrap_or_default(),
            Parsed::int(&v, "limit").unwrap_or(10),
        ),
    };
    let reason = match outcome {
        Ok(report) => {
            let out = json!({"schema": 1, "ok": true, "result": report});
            println!(
                "{}",
                py::dumps(
                    &out,
                    &Dumps {
                        indent: Some(2),
                        ..Dumps::default()
                    }
                )
            );
            return true;
        }
        Err(Fail::Raised("ValueError")) => "expected_owner_repo_and_limit_1_to_30",
        Err(Fail::Unavailable) => "github_actions_unavailable",
        Err(Fail::Raised(cls)) => return uncaught(cls),
        Err(_) => return uncaught("Exception"),
    };
    println!(
        "{}",
        dumps(&json!({"schema": 1, "ok": false, "reason": reason}))
    );
    false
}

// ---- ci_outcomes ----

struct Args {
    repository: String,
    project: String,
    objective: String,
    limit: i128,
    lookback: Option<i128>,
    workflow: Option<String>,
    record: bool,
    allow_gap: bool,
}

/// The installation's own `millwright`, as `ci_outcomes.rpc` finds it beside `scripts/`.
fn controller(root: &Path) -> PathBuf {
    let exe = root.join("bin/millwright");
    if exe.is_file() {
        exe
    } else {
        root.join("target/release/millwright")
    }
}

/// `ci_outcomes.rpc(op, target=, **args)`.
fn rpc(root: &Path, op: &str, target: Option<&str>, args: Value) -> R<Value> {
    let mut q = json!({"schema": 1, "op": op, "args": args});
    if let Some(t) = target {
        q["target"] = json!(t);
    }
    let mut cmd = Command::new(controller(root));
    cmd.arg("rpc").env_clear();
    for k in ["PATH", "HOME", "MW_HOME"] {
        if let Some(v) = std::env::var_os(k) {
            cmd.env(k, v);
        }
    }
    let (code, out) = spawn(cmd, Some(encode(&q)), Duration::from_secs(90))?;
    let answer: Value = serde_json::from_slice(&out).map_err(|_| raised("ValueError"))?;
    if !py::truthy(get(&answer, "ok")?) {
        let reason = get(&answer, "reason")?;
        return Err(Fail::Invalid(if valid_id(reason) {
            reason.as_str().unwrap().to_string()
        } else {
            "controller_request_failed".into()
        }));
    }
    require(
        code == Some(0) && valid_id(get(&answer, "instance")?),
        "controller_request_failed",
    )?;
    Ok(answer)
}

/// `ci_outcomes.timestamp(raw)`: POSIX seconds of an aware, non-negative ISO time.
fn timestamp(raw: &Value) -> R<f64> {
    if let Some(Some(us)) = iso_micros(raw)
        && us >= 0
    {
        return Ok(seconds(us));
    }
    Err(Fail::Invalid("invalid_github_timestamp".into()))
}

/// `workflow` against `[A-Za-z0-9_.-]{1,100}\.ya?ml` with `valid`.
fn valid_workflow(s: &str) -> bool {
    !s.contains("..")
        && [".yml", ".yaml"].iter().any(|suffix| {
            s.strip_suffix(suffix).is_some_and(|stem| {
                !stem.is_empty() && stem.len() <= 100 && stem.bytes().all(|c| class(c, b"_.-"))
            })
        })
}

/// `set(x) == {"failed"}`.
fn only_failed(x: &Value) -> R<bool> {
    let items = py::iterate(x)?;
    for i in &items {
        py::hashable(i)?;
    }
    Ok(!items.is_empty() && items.iter().all(|i| i.as_str() == Some("failed")))
}

/// `ci_outcomes.binding(args)`: the controller instance and the objective.
fn binding(root: &Path, a: &Args) -> R<(String, Value)> {
    require(
        valid_id(&json!(a.project))
            && valid_id(&json!(a.objective))
            && (1..=MAX_RUNS).contains(&a.limit)
            && repo_shape(&a.repository, b"_-")
            && !a.repository.contains("..")
            && !(a.repository.to_ascii_lowercase().ends_with('.')
                || a.repository.to_ascii_lowercase().ends_with(".git")),
        "invalid_ci_scope_or_limit",
    )?;
    if let Some(lookback) = a.lookback {
        require(
            a.limit <= lookback && lookback <= MAX_LOOKBACK,
            "invalid_ci_lookback",
        )?;
        require(!a.allow_gap, "lookback_cannot_allow_gap")?;
    }
    let mut source = format!("github-actions:{}", a.repository.to_ascii_lowercase());
    if let Some(w) = &a.workflow {
        require(valid_workflow(w), "invalid_workflow_filename")?;
        source = format!("{source}:{w}");
    }
    let r = rpc(
        root,
        "record",
        None,
        json!({"kind": "objective", "id": a.objective}),
    )?;
    let o = py::at(&r, "result")?;
    let expected = [
        ("id", json!(a.objective)),
        ("project", json!(a.project)),
        ("source", json!(source)),
        ("metric", json!("duration_seconds")),
        ("cohort", json!("ci")),
        ("denominator", json!("jobs")),
        ("direction", json!("minimize")),
        ("window", json!(0)),
    ];
    let standing = get(o, "standing")?;
    let empty = json!({});
    let standing = if py::truthy(standing) {
        standing
    } else {
        &empty
    };
    let mut ok = true;
    for (k, v) in &expected {
        if !py::eq(get(o, k)?, v) {
            ok = false;
            break;
        }
    }
    let ok = ok
        && positive(Some(get(o, "rev")?))
        && py::eq(get(standing, "statistic")?, &json!("p95"))
        && positive(Some(get(standing, "seconds")?))
        && only_failed(py::get_default(o, "guardrails", &empty)?)?;
    require(ok, "ci_objective_mismatch")?;
    let instance = py::at(&r, "instance")?
        .as_str()
        .unwrap_or_default()
        .to_string();
    Ok((instance, o.clone()))
}

/// `row[1]` for a cached or fetched job row.
fn second(row: &Value) -> R<Value> {
    match row {
        Value::Array(a) => a.get(1).cloned().ok_or(raised("IndexError")),
        Value::String(s) => s
            .chars()
            .nth(1)
            .map(|c| json!(c.to_string()))
            .ok_or(raised("IndexError")),
        Value::Object(_) => Err(raised("KeyError")),
        _ => Err(raised("TypeError")),
    }
}

/// `ci_outcomes.jobs(base, run, fetch)`: each job as [id, conclusion, seconds, at].
fn jobs(base: &str, run: &Value) -> R<Vec<Value>> {
    let (rid, attempt) = (py::at(run, "id")?, py::at(run, "run_attempt")?);
    let attempt_n = int_of(attempt);
    let (rows, omitted) = page(
        &format!(
            "{base}/runs/{}/attempts/{attempt_n}/jobs?page=1",
            int_of(rid)
        ),
        "jobs",
        100,
        Some(JOB),
    )?;
    require(omitted == 0, "incomplete_job_page")?;
    // GitHub can cancel a queued run before it creates any job, or never start one. Only such a
    // run may have none.
    let conclusion = get(run, "conclusion")?;
    require(
        !rows.is_empty()
            || py::eq(conclusion, &json!("cancelled"))
            || in_set(conclusion, &NEVER_RAN)?
            || in_set(conclusion, &BROKEN)?,
        "run_without_jobs",
    )?;
    let mut minimized = Vec::new();
    for job in &rows {
        let conclusion = get(job, "conclusion")?;
        let ra = get(job, "run_attempt")?;
        let ok = positive(Some(get(job, "id")?))
            && py::eq(get(job, "run_id")?, rid)
            && (ra.is_null() || py::eq(ra, attempt))
            && py::eq(get(job, "status")?, &json!("completed"))
            && (in_set(conclusion, &TIMED)? || in_set(conclusion, &EXCLUDED)?);
        require(ok, "invalid_or_incomplete_job")?;
        let (mut duration, mut at) = (Value::Null, Value::Null);
        if in_set(conclusion, &TIMED)? {
            let start = timestamp(get(job, "started_at")?)?;
            let end = timestamp(get(job, "completed_at")?)?;
            require(start <= end && end <= now(), "invalid_job_timing")?;
            if attempt_n > 1 {
                let created = timestamp(get(job, "created_at")?)?;
                require(created <= now(), "invalid_job_timing")?;
                if ci_timing::carried(attempt, &json!(created), &json!(start), &json!(end))? {
                    minimized.push(json!([py::at(job, "id")?, "carried", null, null]));
                    continue;
                }
                require(created <= start, "invalid_job_timing")?;
            }
            duration = json!(end - start);
            at = json!(end.trunc() as i64);
        }
        minimized.push(json!([py::at(job, "id")?, conclusion, duration, at]));
    }
    Ok(minimized)
}

/// `ci_outcomes.reached(runs, anchor, created)`: where the last recorded run is, or the first one
/// from before it when it is gone or was started again.
fn reached(runs: &[Value], anchor: &Value, created: &Value) -> R<Option<usize>> {
    for (i, r) in runs.iter().enumerate() {
        if py::eq(get(r, "id")?, anchor) {
            return Ok(Some(i));
        }
        let made = get(r, "created_at")?;
        if py::truthy(created) && py::truthy(made) && py::lt(&json!(timestamp(made)?), created)? {
            return Ok(Some(i));
        }
    }
    Ok(None)
}

/// `ci_outcomes.listing(endpoint, bound, done, fetch)`: completed runs, the newest first, until
/// `done`. None when they changed from one page to the next.
fn listing(
    endpoint: &str,
    bound: i128,
    done: &dyn Fn(&[Value]) -> R<bool>,
) -> R<Option<(Vec<Value>, i128)>> {
    let size = bound.min(MAX_RUNS);
    let mut runs: Vec<Value> = Vec::new();
    let mut total = 0;
    for number in 1..=((bound + size - 1) / size) {
        let more_pages = if number > 1 {
            format!("&page={number}")
        } else {
            String::new()
        };
        let (part, more) = page(
            &format!("{endpoint}?status=completed&exclude_pull_requests=true{more_pages}"),
            "workflow_runs",
            size,
            Some(RUN),
        )?;
        let n = part.len() as i128;
        runs.extend(part);
        total = n + more;
        if number == 1 {
            require(
                0 < n && n <= size && (n == size || more == 0),
                "missing_or_incomplete_runs",
            )?;
        } else if n != size && runs.len() as i128 != total {
            return Ok(None);
        }
        if runs.len() as i128 >= bound.min(total) || done(&runs)? {
            break;
        }
    }
    runs.truncate(usize::try_from(bound).unwrap_or(usize::MAX));
    Ok(Some((runs, total)))
}

type Window = (Vec<Value>, i128, Value, bool);

/// `ci_outcomes.run_window(a, endpoint, cache, fetch)`: the runs, how many were left out, the
/// coverage and whether some are missing since the last recorded one.
fn run_window(a: &Args, endpoint: &str, cache: &Value) -> R<Window> {
    let anchor = get(cache, "recorded_head")?.clone();
    let created = get(cache, "recorded_created")?.clone();
    require(
        (anchor.is_null() || positive(Some(&anchor))) && (created.is_null() || created.is_number()),
        "invalid_ci_cache",
    )?;
    let bound = match (anchor.is_null(), a.lookback) {
        (false, Some(l)) => l,
        _ => a.limit,
    };
    let done = |runs: &[Value]| -> R<bool> { Ok(reached(runs, &anchor, &created)?.is_some()) };
    let mut before: Option<Option<(Vec<Value>, i128)>> = None;
    let mut settled = None;
    for _ in 0..5 {
        let found = listing(endpoint, bound, &done)?;
        // One page comes from one moment. Several count only when a second look shows the same.
        if let Some((runs, _)) = &found
            && (runs.len() as i128 <= MAX_RUNS || before.as_ref() == Some(&found))
        {
            settled = found;
            break;
        }
        before = Some(found);
    }
    let Some((runs, total)) = settled else {
        return Err(Fail::Invalid("ci_runs_changed_while_reading".into()));
    };
    let n = runs.len() as i128;
    let repo_id = get(&runs[0], "repository_id")?.clone();
    require(
        positive(Some(&repo_id))
            && py::eq(py::get_default(cache, "repository_id", &repo_id)?, &repo_id),
        "ci_repository_changed",
    )?;
    let mut ids = Vec::new();
    for r in &runs {
        ids.push(get(r, "id")?.clone());
    }
    let distinct = ids.iter().all(|i| positive(Some(i))) && {
        let mut v: Vec<i128> = ids.iter().map(int_of).collect();
        v.sort_unstable();
        v.dedup();
        v.len() == ids.len()
    };
    require(distinct, "invalid_or_unexpected_run")?;
    let position = ids
        .iter()
        .position(|i| py::eq(i, &anchor))
        .map(|p| p as i128 + 1);
    let at = reached(&runs, &anchor, &created)?;
    let gap = !anchor.is_null() && at.is_none();
    // With a gap every run that can still be seen counts, so that as little as possible is
    // missing.
    let count = if gap && a.lookback.is_some() {
        runs.len()
    } else {
        let reach = match position {
            Some(p) if p != 0 => p,
            _ => at.map_or(0, |i| i as i128),
        };
        n.min(a.limit.max(reach)) as usize
    };
    let workflow_path = a
        .workflow
        .as_ref()
        .map(|w| format!(".github/workflows/{w}"));
    for run in &runs[..count] {
        let mut ok = positive(Some(get(run, "run_attempt")?));
        if ok {
            let blank = json!("");
            let repo = py::get_default(run, "repo", &blank)?;
            let Value::String(repo) = repo else {
                return Err(raised("AttributeError"));
            };
            ok = text::lower(repo) == a.repository.to_ascii_lowercase()
                && py::eq(get(run, "repository_id")?, &repo_id)
                && workflow_path
                    .as_ref()
                    .is_none_or(|p| py::eq(get(run, "path").unwrap_or(&Value::Null), &json!(p)))
                && py::eq(get(run, "status")?, &json!("completed"));
            if ok {
                let c = get(run, "conclusion")?;
                ok = in_set(c, &TIMED)?
                    || in_set(c, &EXCLUDED)?
                    || in_set(c, &NEVER_RAN)?
                    || in_set(c, &BROKEN)?;
            }
        }
        require(ok, "invalid_or_unexpected_run")?;
    }
    let mut coverage = Map::new();
    coverage.insert("head".into(), ids[0].clone());
    coverage.insert("previous_head".into(), anchor);
    coverage.insert("position".into(), position.map_or(Value::Null, num));
    coverage.insert("page_runs".into(), json!(runs.len()));
    coverage.insert("lookback".into(), a.lookback.map_or(Value::Null, num));
    Ok((
        runs[..count].to_vec(),
        total - count as i128,
        Value::Object(coverage),
        gap,
    ))
}

type Sample = (
    Map<String, Value>,
    Vec<Value>,
    Map<String, Value>,
    Vec<Value>,
);

/// `ci_outcomes.sample(a, o, cache, fetch, attempts)`: the report, the events, the new cache and
/// the runs. Whoever passes `attempts` keeps what was read before a failure.
fn sample(a: &Args, o: &Value, cache: &Value, attempts: &mut Map<String, Value>) -> R<Sample> {
    let base = format!("/repos/{}/actions", a.repository);
    let endpoint = match &a.workflow {
        Some(w) => format!("{base}/workflows/{w}/runs"),
        None => format!("{base}/runs"),
    };
    let (runs, omitted, coverage, gap) = run_window(a, &endpoint, cache)?;
    let anchor = coverage["previous_head"].clone();
    let seconds = py::at(py::at(o, "standing")?, "seconds")?;
    let cutoff = now().trunc() as i128 - int_of(seconds);
    let repo_id = py::at(&runs[0], "repository_id")?.clone();
    let mut counts: HashMap<String, i128> = HashMap::new();
    let mut seen: Vec<Value> = Vec::new();
    let (mut durations, mut events) = (Vec::new(), Vec::new());
    // The newest run that says whether runs can start, and whether it did.
    let mut newest: Option<(Value, bool)> = None;
    let source = py::at(o, "source")?.clone();
    for run in &runs {
        let (rid, attempt) = (py::at(run, "id")?, py::at(run, "run_attempt")?);
        *counts
            .entry("prior_attempts_outside_sample".into())
            .or_default() += int_of(attempt) - 1;
        let release = sha(&encode(&json!([repo_id, rid, attempt])));
        let updated = timestamp(get(run, "updated_at")?)?;
        let conclusion = py::at(run, "conclusion")?;
        let mut key = sha(&encode(&json!([release, updated, conclusion])));
        if int_of(attempt) > 1 {
            // Older retry projections did not distinguish copied results. Keep the coverage anchor.
            key = sha(&encode(&json!([key, "created_at"])));
        }
        let no_attempts = json!({});
        let cached = py::get_opt(py::get_default(cache, "attempts", &no_attempts)?, &key)?;
        let rows = match cached {
            Some(r) if py::truthy(r) => {
                *counts.entry("cached_attempts".into()).or_default() += 1;
                r.clone()
            }
            // An attempt without jobs is read again every time and never cached.
            _ => Value::Array(jobs(&base, run)?),
        };
        if py::truthy(&rows) {
            attempts.insert(key, rows.clone());
        }
        let items = py::iterate(&rows)?;
        let mut timed = false;
        for row in &items {
            if in_set(&second(row)?, &TIMED)? {
                timed = true;
                break;
            }
        }
        let mut ok = items.is_empty() || timed || in_set(conclusion, &NEVER_RAN)?;
        if !ok && py::eq(conclusion, &json!("cancelled")) {
            for row in &items {
                if py::eq(&second(row)?, &json!("cancelled")) {
                    ok = true;
                    break;
                }
            }
        }
        require(ok, "run_without_timed_jobs")?;
        let broken = items.is_empty() && in_set(conclusion, &BROKEN)?;
        if (!items.is_empty() || broken) && newest.is_none() {
            newest = Some((rid.clone(), broken));
        }
        if items.is_empty() {
            let name = if broken {
                "could_not_start"
            } else if py::eq(conclusion, &json!("cancelled")) {
                "cancelled_before_jobs"
            } else {
                "never_ran"
            };
            *counts.entry(name.into()).or_default() += 1;
        } else if py::eq(conclusion, &json!("failure")) || py::eq(conclusion, &json!("timed_out")) {
            let mut failed = false;
            for row in &items {
                let c = second(row)?;
                if py::eq(&c, &json!("failure")) || py::eq(&c, &json!("timed_out")) {
                    failed = true;
                    break;
                }
            }
            require(failed, "missing_failed_job")?;
        }
        for row in &items {
            let parts = py::iterate(row)?;
            if parts.len() != 4 {
                return Err(raised("ValueError"));
            }
            let (job_id, conclusion, secs, at) = (&parts[0], &parts[1], &parts[2], &parts[3]);
            py::hashable(job_id)?;
            require(!seen.iter().any(|s| py::eq(s, job_id)), "duplicate_job")?;
            seen.push(job_id.clone());
            if in_set(conclusion, &EXCLUDED)? || py::eq(conclusion, &json!("carried")) {
                *counts
                    .entry(conclusion.as_str().unwrap_or_default().to_string())
                    .or_default() += 1;
                continue;
            }
            if py::le(at, &num(cutoff))? {
                *counts.entry("outside_window".into()).or_default() += 1;
                continue;
            }
            durations.push(secs.clone());
            let subject = sha(&encode(&json!([repo_id, job_id])));
            let event = |id: String, kind: &str, amount: Value| {
                json!({"subject": subject, "release": release, "source": source, "cohort": "ci",
                       "at": at, "id": id, "kind": kind, "amount": amount})
            };
            events.push(event(
                format!("{subject}-duration"),
                "duration_seconds",
                secs.clone(),
            ));
            if py::eq(conclusion, &json!("failure")) || py::eq(conclusion, &json!("timed_out")) {
                *counts.entry("failed".into()).or_default() += 1;
                events.push(event(format!("{subject}-failed"), "failed", json!(1)));
            }
        }
    }
    let mut any = false;
    'all: for rows in attempts.values() {
        for row in py::iterate(rows)? {
            if in_set(&second(&row)?, &TIMED)? {
                any = true;
                break 'all;
            }
        }
    }
    require(any, "no_timed_jobs")?;
    let c = |k: &str| num(counts.get(k).copied().unwrap_or(0));
    let mut excluded = Map::new();
    for k in ["skipped", "cancelled", "outside_window"] {
        excluded.insert(k.into(), c(k));
    }
    let mut report = Map::new();
    report.insert("project".into(), json!(a.project));
    report.insert("objective".into(), json!(a.objective));
    report.insert("revision".into(), py::at(o, "rev")?.clone());
    report.insert("source".into(), source.clone());
    report.insert(
        "sample".into(),
        json!("latest_completed_runs_latest_attempt"),
    );
    report.insert("limit".into(), num(a.limit));
    report.insert("runs".into(), json!(runs.len()));
    report.insert("runs_omitted".into(), num(omitted));
    report.insert(
        "prior_attempts_outside_sample".into(),
        c("prior_attempts_outside_sample"),
    );
    report.insert("cached_attempts".into(), c("cached_attempts"));
    report.insert("jobs".into(), json!(seen.len()));
    report.insert("excluded".into(), Value::Object(excluded));
    report.insert("failed".into(), c("failed"));
    report.insert("duration_seconds".into(), timing(&durations)?);
    report.insert("cutoff".into(), num(cutoff));
    report.insert("gap".into(), json!(gap));
    report.insert("recorded".into(), json!(false));
    if a.lookback.is_some() {
        report.insert("coverage".into(), coverage);
    }
    for k in [
        "cancelled_before_jobs",
        "never_ran",
        "could_not_start",
        "carried",
    ] {
        if counts.get(k).copied().unwrap_or(0) != 0 {
            report["excluded"]
                .as_object_mut()
                .unwrap()
                .insert(k.into(), c(k));
        }
    }
    if let Some((rid, true)) = &newest {
        report.insert("newest_could_not_start".into(), rid.clone());
    }
    let mut updated = match cache {
        Value::Object(m) => m.clone(),
        _ => Map::new(),
    };
    updated.insert("repository_id".into(), repo_id);
    updated.insert("attempts".into(), Value::Object(attempts.clone()));
    updated.insert("recorded_head".into(), anchor);
    Ok((report, events, updated, runs))
}

/// `isinstance(exc, ERRORS)`.
fn caught(exc: &Fail) -> bool {
    match exc {
        Fail::Invalid(_) | Fail::Unavailable => true,
        Fail::Raised(cls) => matches!(
            *cls,
            "ValueError"
                | "TypeError"
                | "KeyError"
                | "OSError"
                | "SubprocessError"
                | "AttributeError"
        ),
    }
}

/// `ci_outcomes.reason(exc)`.
fn reason(exc: &Fail) -> String {
    match exc {
        Fail::Invalid(reason) => reason.clone(),
        Fail::Unavailable => "github_actions_unavailable".into(),
        Fail::Raised(_) => "invalid_ci_inputs_or_transport_failure".into(),
    }
}

/// `factory_common.directory()`: the private operator home.
pub(crate) fn directory() -> R<PathBuf> {
    let path = match std::env::var_os("MW_OPERATOR_HOME") {
        Some(p) => PathBuf::from(p),
        None => home().join(".millwright-operator"),
    };
    require(path.is_absolute(), "absolute_operator_home_required")?;
    mkdir(&path, 0o700, true)?;
    private(&path)?;
    Ok(path)
}

/// `Path.home()`: `HOME`, else the password database.
pub(crate) fn home() -> PathBuf {
    if let Some(h) = std::env::var_os("HOME") {
        return PathBuf::from(h);
    }
    // SAFETY: getpwuid returns a static record or null.
    unsafe {
        let pw = libc::getpwuid(libc::getuid());
        if !pw.is_null() {
            let dir = std::ffi::CStr::from_ptr((*pw).pw_dir);
            return PathBuf::from(OsStr::from_bytes(dir.to_bytes()));
        }
    }
    PathBuf::from("~")
}

/// `Path.mkdir(mode, parents=parents, exist_ok=True)`.
pub(crate) fn mkdir(path: &Path, mode: u32, parents: bool) -> R<()> {
    match fs::DirBuilder::new().mode(mode).create(path) {
        Ok(()) => Ok(()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound && parents => {
            match path.parent() {
                Some(parent) if parent != path => mkdir(parent, 0o777, true)?,
                _ => return Err(raised("OSError")),
            }
            mkdir(path, mode, false)
        }
        Err(_) if path.is_dir() => Ok(()),
        Err(_) => Err(raised("OSError")),
    }
}

/// `factory_common.private(path)`.
pub(crate) fn private(path: &Path) -> R<()> {
    let s = fs::symlink_metadata(path).map_err(|_| raised("OSError"))?;
    // SAFETY: getuid cannot fail.
    let uid = unsafe { libc::getuid() };
    require(
        s.file_type().is_dir() && s.uid() == uid && s.mode() & 0o077 == 0,
        "private_operator_directory_required",
    )
}

/// `factory_common.lock(path)`: an exclusive `flock` on the folder, held until dropped.
pub(crate) fn lock(path: &Path) -> R<fs::File> {
    let f = fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
        .open(path)
        .map_err(|_| raised("OSError"))?;
    use std::os::fd::AsRawFd;
    // SAFETY: flock on an open descriptor.
    if unsafe { libc::flock(f.as_raw_fd(), libc::LOCK_EX) } != 0 {
        return Err(raised("OSError"));
    }
    Ok(f)
}

/// Any object in the tree that repeats a key: `object_pairs_hook=unique` refuses it.
pub(crate) fn repeats(j: &pyjson::J) -> bool {
    let mut stack = vec![j];
    while let Some(j) = stack.pop() {
        match j {
            pyjson::J::List(items) => stack.extend(items.iter()),
            pyjson::J::Dict(pairs) => {
                let mut keys = std::collections::HashSet::new();
                for (k, v) in pairs {
                    if !keys.insert(k) {
                        return true;
                    }
                    stack.push(v);
                }
            }
            _ => {}
        }
    }
    false
}

/// `factory_common.read(path)` for a cache file.
fn read(path: &Path) -> R<Value> {
    let ok = path.is_file()
        && !path.is_symlink()
        && fs::metadata(path).is_ok_and(|m| m.len() <= 1024 * 1024);
    require(ok, "invalid_file")?;
    let bytes = fs::read(path).map_err(|_| raised("OSError"))?;
    let decoded = pyjson::decode(&bytes).map_err(|_| raised("ValueError"))?;
    let tree = pyjson::loads(&decoded.text, pyjson::Options::default())
        .map_err(|_| raised("ValueError"))?;
    require(!repeats(&tree), "duplicate_field")?;
    serde_json::from_str(&decoded.text).map_err(|_| raised("ValueError"))
}

/// `factory_common.save(path, data)`: a private temporary file in the same folder, synced, then
/// renamed over the path.
pub(crate) fn save(path: &Path, data: &[u8]) -> R<()> {
    let folder = path.parent().ok_or(raised("OSError"))?;
    for n in 0..100u32 {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.subsec_nanos())
            .unwrap_or(0);
        let tmp = folder.join(format!(
            "tmp{:08x}",
            nanos ^ std::process::id().rotate_left(n)
        ));
        let file = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&tmp);
        let mut file = match file {
            Ok(f) => f,
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(_) => return Err(raised("OSError")),
        };
        let written = file.write_all(data).and_then(|()| file.sync_all());
        drop(file);
        if written.is_err() {
            return Err(raised("OSError"));
        }
        return fs::rename(&tmp, path).map_err(|_| raised("OSError"));
    }
    Err(raised("OSError"))
}

/// `ci_outcomes.observe(a, fetch)`.
fn observe(root: &Path, a: &Args) -> R<Value> {
    let (instance, objective) = binding(root, a)?;
    let folder = directory()?.join(".ci-observe");
    mkdir(&folder, 0o700, false)?;
    private(&folder)?;
    let key = sha(&encode(&json!([
        1,
        instance,
        a.project,
        a.objective,
        py::at(&objective, "rev")?,
        py::at(&objective, "source")?
    ])));
    let path = folder.join(format!("{key}.json"));
    let _lock = lock(&folder)?;
    let mut cache = if fs::metadata(&path).is_ok() {
        read(&path)?
    } else {
        json!({})
    };
    if py::truthy(&cache) {
        let Value::Object(m) = &mut cache else {
            return Err(raised(if cache.is_array() {
                "TypeError"
            } else {
                "AttributeError"
            }));
        };
        let checksum = m.shift_remove("checksum").unwrap_or(Value::Null);
        let expected = sha(&encode(&cache));
        require(py::eq(&checksum, &json!(expected)), "invalid_ci_cache")?;
    }
    let write = json!({"id": a.objective, "revision": py::at(&objective, "rev")?});
    let mut attempts = Map::new();
    let sampled = sample(a, &objective, &cache, &mut attempts).and_then(|found| {
        require(!found.1.is_empty(), "no_timed_jobs_in_standing_window")?;
        require(
            !a.record || !py::truthy(&found.0["gap"]) || a.allow_gap || a.lookback.is_some(),
            "ci_gap_increase_limit_or_explicitly_allow_gap",
        )?;
        Ok(found)
    });
    let (mut report, events, mut updated, runs) = match sampled {
        Ok(found) => found,
        Err(exc) if caught(&exc) => {
            if !attempts.is_empty() {
                let mut known = match &cache {
                    Value::Object(m) => m.clone(),
                    _ => Map::new(),
                };
                let mut all = match py::get_default(&cache, "attempts", &json!({}))? {
                    Value::Object(m) => m.clone(),
                    _ => return Err(raised("TypeError")),
                };
                all.extend(attempts);
                known.insert("attempts".into(), Value::Object(all));
                let checksum = sha(&encode(&Value::Object(known.clone())));
                known.insert("checksum".into(), json!(checksum));
                save(&path, &encode(&Value::Object(known)))?;
            }
            if a.record {
                // Whoever runs this on a schedule may not read its output. The factory shows it
                // instead.
                let args = py::merge(
                    &write,
                    json!({"events": [], "observation": {"state": "failed", "reason": reason(&exc)}}),
                );
                if let Err(e) = rpc(root, "objective.record", Some(&instance), args)
                    && !caught(&e)
                {
                    return Err(e);
                }
            }
            return Err(exc);
        }
        Err(exc) => return Err(exc),
    };
    if a.record {
        // A gap is written down and ends here. Otherwise it would stop every later observation
        // too.
        let mut seen = if py::truthy(&report["gap"]) {
            let last = runs.last().ok_or_else(|| raised("IndexError"))?;
            json!({"state": "gap", "after": py::at(&cache, "recorded_head")?,
                   "before": py::at(last, "id")?})
        } else {
            json!({"state": "complete"})
        };
        // It has no duration to record, so it would be missing without a word.
        if let Some(v) = report.get("newest_could_not_start") {
            seen["newest_could_not_start"] = v.clone();
        }
        let result = rpc(
            root,
            "objective.record",
            Some(&instance),
            py::merge(&write, json!({"events": events, "observation": seen})),
        )?;
        updated.insert("recorded_head".into(), py::at(&runs[0], "id")?.clone());
        let made = get(&runs[0], "created_at")?;
        let created = if py::truthy(made) {
            json!(timestamp(made)?)
        } else {
            Value::Null
        };
        updated.insert("recorded_created".into(), created);
        report.insert("recorded".into(), json!(true));
        report.insert("outcome".into(), py::at(&result, "result")?.clone());
    }
    let updated = Value::Object(updated);
    if !py::eq(&updated, &cache) {
        let mut stored = updated.as_object().unwrap().clone();
        stored.insert("checksum".into(), json!(sha(&encode(&updated))));
        save(&path, &encode(&Value::Object(stored)))?;
    }
    Ok(Value::Object(report))
}

fn observe_parser() -> Parser {
    let opt = |dest, flag, metavar, kind, required, help| Arg {
        dest,
        flag,
        metavar,
        kind,
        required,
        help,
    };
    Parser {
        prog: "millwright ci observe",
        description: "Observe a bounded GitHub Actions job sample for an existing local standing objective.",
        args: vec![
            opt("repository", "", "OWNER/REPO", Kind::Text, true, ""),
            opt("project", "--project", "PROJECT", Kind::Text, true, ""),
            opt(
                "objective",
                "--objective",
                "OBJECTIVE",
                Kind::Text,
                true,
                "",
            ),
            opt(
                "limit",
                "--limit",
                "LIMIT",
                Kind::Int,
                false,
                "latest completed runs, 1–100 (default 30)",
            ),
            opt(
                "lookback",
                "--lookback",
                "LOOKBACK",
                Kind::Int,
                false,
                "extend through the previous recorded head, up to this many runs total (--limit to 1000)",
            ),
            opt(
                "workflow",
                "--workflow",
                "WORKFLOW",
                Kind::Text,
                false,
                "workflow filename, for example checks.yml",
            ),
            opt(
                "record",
                "--record",
                "",
                Kind::Flag,
                false,
                "append this bounded sample to the local objective",
            ),
            opt(
                "allow_gap",
                "--allow-gap",
                "",
                Kind::Flag,
                false,
                "accept missing history since the last recorded head",
            ),
        ],
        exclusive: &[],
    }
}

/// `ci_outcomes.main()`. `root` is the installation that holds `bin/millwright`.
pub fn observe_main(root: &Path, argv: &[String]) -> bool {
    let a = match observe_parser().parse(argv) {
        Ok(Parsed::Help(h)) => {
            print!("{h}");
            return true;
        }
        Err(_) => Err(raised("ValueError")),
        Ok(Parsed::Values(v)) => {
            let text = |k| Parsed::text(&v, k);
            let a = Args {
                repository: text("repository").unwrap_or_default(),
                project: text("project").unwrap_or_default(),
                objective: text("objective").unwrap_or_default(),
                limit: Parsed::int(&v, "limit").unwrap_or(30),
                lookback: Parsed::int(&v, "lookback"),
                workflow: text("workflow"),
                record: Parsed::flag(&v, "record"),
                allow_gap: Parsed::flag(&v, "allow_gap"),
            };
            require(!a.allow_gap || a.record, "allow_gap_requires_record").map(|()| a)
        }
    };
    let reason = match a.and_then(|a| observe(root, &a)) {
        Ok(report) => {
            let out = json!({"schema": 1, "ok": true, "result": report});
            println!(
                "{}",
                py::dumps(
                    &out,
                    &Dumps {
                        indent: Some(2),
                        ..Dumps::default()
                    }
                )
            );
            return true;
        }
        Err(Fail::Raised(cls)) if !caught(&Fail::Raised(cls)) => return uncaught(cls),
        Err(exc) => reason(&exc),
    };
    println!(
        "{}",
        dumps(&json!({"schema": 1, "ok": false, "reason": reason}))
    );
    false
}
