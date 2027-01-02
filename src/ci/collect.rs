//! `millwright ci collect` (scripts/ci_collect.py): job timing metadata for every observed GitHub
//! Actions attempt, read through the REST API over HTTPS as `http.client` reads it, then previewed,
//! recorded in the enrolled project or written to a signed outbox.
//!
//! The cursor, the quota and the outbox pages are the files Python writes, byte for byte. A page
//! from GitHub that holds a value serde cannot keep exactly (an integer beyond 64 bits, a lone
//! surrogate, `NaN`, an infinity, or nesting deeper than 512) is refused as
//! `invalid_ci_metadata_or_transport`, with the usual minute of backoff; GitHub's API sends none of
//! them. A `Retry-After` or
//! `X-RateLimit-Reset` past 2**63 is kept as 2**63 - 1.

use super::{
    Fail, R, directory, dumps, encode, get, in_set, int_of, is_int, lock, mkdir, now, num, private,
    raised, read, repeats, repo_shape, require, rpc, save, sha, spawn, uncaught, valid_id,
};
use crate::argparse::{Arg, Kind, Parsed, Parser};
use crate::pyj::{self, J, Options};
use mw_engine::ops::{metric_ci, metric_exchange};
use mw_engine::py;
use mw_engine::pylib::{http_client, text};
use serde_json::{Value, json};
use std::fs;
use std::io::Read;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

const DAY: i128 = 86400;
const DAILY_LIMIT: i128 = 150;
const SOURCE: &str = "github-actions";
const TRANSPORT: &str = "invalid_ci_metadata_or_transport";
const STATUSES: [&str; 6] = [
    "completed",
    "requested",
    "pending",
    "queued",
    "waiting",
    "in_progress",
];

struct Args {
    repository: String,
    project: String,
    repository_id: i128,
    days: i128,
    requests: i128,
    rescan: bool,
    app_stdin: bool,
    record: bool,
    /// `--outbox`, `--sign-key` as pathlib keeps them.
    outbox: Option<Pure>,
    sign_key: Option<Pure>,
    producer: Option<String>,
}

/// How an engine error leaves the script: `core.Error` by its text, a built-in exception by class.
/// A value the port declines is refused as Python refuses a parse failure.
fn engine(e: mw_store::Error) -> Fail {
    if e.code == mw_store::FALLBACK {
        return raised("ValueError");
    }
    if e.exception.is_some() {
        return Fail::from(e);
    }
    Fail::Invalid(if e.message.is_empty() {
        e.code
    } else {
        e.message
    })
}

/// `d[key]`: KeyError when missing, TypeError when `d` is not a dict.
fn at<'a>(d: &'a Value, key: &str) -> R<&'a Value> {
    match d {
        Value::Object(m) => m.get(key).ok_or(raised("KeyError")),
        _ => Err(raised("TypeError")),
    }
}

/// `d[key]` for a value this script wrote.
fn at_mut<'a>(d: &'a mut Value, key: &str) -> R<&'a mut Value> {
    match d {
        Value::Object(m) => m.get_mut(key).ok_or(raised("KeyError")),
        _ => Err(raised("TypeError")),
    }
}

/// `v == n` for a Python value and an int, exactly: a float only when it is that whole number.
fn eq_int(v: &Value, n: i128) -> bool {
    match v {
        Value::Bool(b) => i128::from(*b) == n,
        Value::Number(x) => {
            if let Some(i) = x.as_i64() {
                i128::from(i) == n
            } else if let Some(u) = x.as_u64() {
                i128::from(u) == n
            } else {
                let f = x.as_f64().unwrap_or(f64::NAN);
                f.is_finite() && f.fract() == 0.0 && f.abs() < 1e38 && f as i128 == n
            }
        }
        _ => false,
    }
}

/// `x == y` as Python compares JSON values: numbers by value, exactly.
pub(crate) fn same(x: &Value, y: &Value) -> bool {
    match (x, y) {
        (Value::Number(_) | Value::Bool(_), Value::Number(n)) if n.is_i64() || n.is_u64() => {
            eq_int(x, int_of(y))
        }
        (Value::Number(n), Value::Bool(_)) if n.is_i64() || n.is_u64() => eq_int(y, int_of(x)),
        (Value::Bool(_), Value::Bool(_)) => x == y,
        (Value::Bool(b), Value::Number(n)) | (Value::Number(n), Value::Bool(b)) => {
            n.as_f64() == Some(f64::from(u8::from(*b)))
        }
        (Value::Number(a), Value::Number(b)) => a.as_f64() == b.as_f64(),
        (Value::Array(a), Value::Array(b)) => {
            a.len() == b.len() && a.iter().zip(b).all(|(p, q)| same(p, q))
        }
        (Value::Object(a), Value::Object(b)) => {
            a.len() == b.len() && a.iter().all(|(k, v)| b.get(k).is_some_and(|w| same(v, w)))
        }
        _ => x == y,
    }
}

/// `n >= v` for an int and a number Python compares with it; TypeError for anything else.
fn at_least(n: i128, v: &Value) -> R<bool> {
    match v {
        Value::Bool(b) => Ok(n >= i128::from(*b)),
        Value::Number(x) if x.is_i64() || x.is_u64() => Ok(n >= int_of(v)),
        Value::Number(x) => Ok((n as f64) >= x.as_f64().unwrap_or(f64::NAN)),
        _ => Err(raised("TypeError")),
    }
}

/// `len(v)`: TypeError for a value without one.
fn py_len(v: &Value) -> R<i128> {
    Ok(match v {
        Value::String(s) => s.chars().count(),
        Value::Array(a) => a.len(),
        Value::Object(m) => m.len(),
        _ => return Err(raised("TypeError")),
    } as i128)
}

/// `for item in v`, where each item is then subscripted (`item[...]`) or asked `.get(...)`:
/// the list's items, else nothing for an empty dict or string, else `err` as the first string
/// item would raise it. TypeError for a value that is not iterable.
fn items<'a>(v: &'a Value, err: &'static str) -> R<&'a [Value]> {
    match v {
        Value::Array(a) => Ok(a),
        Value::Object(m) if m.is_empty() => Ok(&[]),
        Value::String(s) if s.is_empty() => Ok(&[]),
        Value::Object(_) | Value::String(_) => Err(raised(err)),
        _ => Err(raised("TypeError")),
    }
}

/// `factory_common.valid(pattern, v)` for `[!-~]{1,n}`.
fn visible(s: &str, n: usize) -> bool {
    (1..=n).contains(&s.len()) && s.bytes().all(|b| (b'!'..=b'~').contains(&b)) && !s.contains("..")
}

fn id(s: &str) -> bool {
    valid_id(&json!(s))
}

// ---- paths ----

/// A `pathlib.PurePosixPath`: its root (`""`, `"/"` or `"//"`) and its parts without `.`.
#[derive(Clone)]
struct Pure {
    root: &'static str,
    parts: Vec<Vec<u8>>,
}

impl Pure {
    fn new(s: &str) -> Pure {
        let b = s.as_bytes();
        let root = if b.starts_with(b"//") && !b.starts_with(b"///") {
            "//"
        } else if b.starts_with(b"/") {
            "/"
        } else {
            ""
        };
        let parts = b
            .split(|&c| c == b'/')
            .filter(|p| !p.is_empty() && *p != b".")
            .map(<[u8]>::to_vec)
            .collect();
        Pure { root, parts }
    }

    fn path(&self) -> PathBuf {
        let mut s = self.root.as_bytes().to_vec();
        s.extend(self.parts.join(&b'/'));
        if s.is_empty() {
            s.push(b'.');
        }
        PathBuf::from(std::ffi::OsStr::from_bytes(&s))
    }

    fn parent(&self) -> Pure {
        let mut parent = self.clone();
        parent.parts.pop();
        parent
    }

    /// `path.resolve() == path` for an absolute path: no symbolic link, `.` or `..` anywhere.
    fn resolved(&self) -> bool {
        if self.root != "/" || self.parts.iter().any(|p| p == b"..") {
            return false;
        }
        let mut here = PathBuf::from("/");
        for part in &self.parts {
            here.push(std::ffi::OsStr::from_bytes(part));
            match fs::symlink_metadata(&here) {
                Ok(m) if m.file_type().is_symlink() => return false,
                Ok(_) => {}
                // `realpath` keeps the rest of a path that does not exist as it is.
                Err(_) => return true,
            }
        }
        true
    }
}

/// `ci_token.protected(path)`: a private regular file of at most 16 KiB in a private folder.
fn protected(path: &Pure) -> R<()> {
    private(&path.parent().path())?;
    let p = path.path();
    let ok = path.root == "/"
        && path.resolved()
        && fs::symlink_metadata(&p)
            .map_err(|_| raised("OSError"))?
            .file_type()
            .is_file()
        && {
            let m = fs::metadata(&p).map_err(|_| raised("OSError"))?;
            // SAFETY: getuid cannot fail.
            m.uid() == unsafe { libc::getuid() } && m.mode() & 0o077 == 0 && m.len() <= 16384
        };
    require(ok, "private_ci_file_required")
}

// ---- GitHub ----

/// `json.loads(raw, object_pairs_hook=unique)` for a reply, as a value serde holds exactly.
fn parse(raw: &[u8]) -> R<Value> {
    let o = Options {
        signed_zero: true,
        ..Options::default()
    };
    let j = pyj::loads_bytes(raw, o).ok_or(raised("ValueError"))?;
    require(!repeats(&j), "duplicate_field")?;
    pyj::exact(&j).ok_or(raised("ValueError"))
}

/// `http.client` failures, by the exception class Python raises.
fn transport(f: http_client::Failure) -> Fail {
    raised(match f {
        http_client::Failure::Os => "OSError",
        http_client::Failure::Http => "HTTPException",
        http_client::Failure::Value => "ValueError",
    })
}

/// `time.time()`. Debug builds alone read `MW_DEBUG_CLOCK` instead, so a differential can pin
/// the seconds Python's `time.time` is pinned to; release builds ignore it.
fn time() -> f64 {
    #[cfg(debug_assertions)]
    if let Some(t) = std::env::var("MW_DEBUG_CLOCK")
        .ok()
        .and_then(|v| v.parse::<f64>().ok())
    {
        return t;
    }
    now()
}

/// `int(time.time())`.
fn clock() -> i128 {
    time() as i128
}

/// `int(v)` when `v.isdigit()` for a latin-1 header value, else `None`: ValueError for the
/// superscript digits `isdigit` also accepts, or beyond 4300 digits. Saturates past i128.
fn header_int(v: &str) -> R<Option<i128>> {
    if v.is_empty()
        || !v
            .chars()
            .all(|c| c.is_ascii_digit() || "\u{b2}\u{b3}\u{b9}".contains(c))
    {
        return Ok(None);
    }
    if !v.bytes().all(|c| c.is_ascii_digit()) || v.len() > 4300 {
        return Err(raised("ValueError"));
    }
    Ok(Some(v.bytes().fold(0i128, |n, d| {
        n.saturating_mul(10).saturating_add(i128::from(d - b'0'))
    })))
}

/// The `Reader` with the quota accounting of `collect`'s `get`.
struct Session {
    prefix: String,
    auth: String,
    quota: PathBuf,
    usage: Value,
    calls: i128,
    /// `Throttled.retry` of the failure being raised.
    throttled: Option<i128>,
}

impl Session {
    /// `Reader.__call__(suffix, etag)`: the decoded reply (`null` for 304) and its ETag.
    fn fetch(&mut self, suffix: &str, etag: Option<&str>) -> R<(Value, Option<String>)> {
        let auth = format!("Bearer {}", self.auth);
        let mut headers = vec![
            ("User-Agent", "Millwright-CI"),
            ("Authorization", auth.as_str()),
            ("Accept", "application/vnd.github+json"),
            ("X-GitHub-Api-Version", "2026-03-10"),
        ];
        if let Some(e) = etag {
            headers.push(("If-None-Match", e));
        }
        let target = format!("{}{suffix}", self.prefix);
        let mut response =
            http_client::get("api.github.com", &target, &headers, Duration::from_secs(15))
                .map_err(transport)?;
        if response.status == 304
            && let Some(e) = etag
        {
            return Ok((Value::Null, Some(e.to_string())));
        }
        if matches!(response.status, 403 | 429) {
            // `Throttled(response)`.
            let at = clock();
            let after = header_int(&response.getheader("Retry-After").unwrap_or_default())?;
            let reset = header_int(&response.getheader("X-RateLimit-Reset").unwrap_or_default())?;
            let after = after.map_or(0, |n| at.saturating_add(n));
            let retry = (at + 60)
                .max(after)
                .max(reset.unwrap_or(0))
                .min(i128::from(i64::MAX));
            self.throttled = Some(retry);
            return Err(Fail::Invalid("ci_rate_limited".into()));
        }
        require(response.status == 200, "ci_metadata_unavailable")?;
        let raw = response.read((8 << 20) + 1).map_err(transport)?;
        require(raw.len() <= 8 << 20, "ci_metadata_oversize")?;
        let value = response.getheader("etag");
        let data = parse(&raw)?;
        Ok((data, value.filter(|v| visible(v, 128))))
    }

    /// `collect`'s `get(path, etag)`: count the call before it, and back off after a failure.
    fn get(&mut self, suffix: &str, etag: Option<&str>) -> R<(Value, Option<String>)> {
        self.calls += 1;
        let used = at(&self.usage, "used")?;
        let used = num(int_of(used) + 1);
        self.usage["used"] = used;
        save(&self.quota, &encode(&self.usage))?;
        let outcome = self.fetch(suffix, etag);
        if outcome.is_err() {
            let retry = self.throttled.take().unwrap_or(clock() + 60);
            self.usage["retry"] = num(retry);
            save(&self.quota, &encode(&self.usage))?;
        }
        outcome
    }
}

/// `token(a)`: the CI issuer's grant from standard input, or the GitHub CLI's token.
fn token(a: &Args) -> R<String> {
    let secret: Option<Vec<u8>> = if a.app_stdin {
        let mut raw = Vec::new();
        std::io::stdin()
            .lock()
            .take(16385)
            .read_to_end(&mut raw)
            .map_err(|_| raised("OSError"))?;
        grant(a, &raw)?
    } else {
        let mut cmd = Command::new("gh");
        cmd.args(["auth", "token", "--hostname", "github.com"])
            .env("GH_PROMPT_DISABLED", "1")
            .env("GH_DEBUG", "");
        let out = match spawn(cmd, None, Duration::from_secs(10)) {
            Ok((Some(0), out)) => out,
            _ => return Err(Fail::Invalid("github_auth_unavailable".into())),
        };
        let out = String::from_utf8(out).map_err(|_| raised("ValueError"))?;
        Some(text::strip(&out).as_bytes().to_vec())
    };
    let secret = secret
        .filter(|s| (1..=8192).contains(&s.len()) && s.iter().all(|b| (b'!'..=b'~').contains(b)));
    match secret {
        Some(s) => Ok(String::from_utf8(s).unwrap_or_default()),
        None => Err(Fail::Invalid("ci_token_invalid".into())),
    }
}

/// The grant's checks, in Python's order, on the value exactly as `json.loads` gives it. The
/// token when it is a string (`None` fails `isinstance`).
fn grant(a: &Args, raw: &[u8]) -> R<Option<Vec<u8>>> {
    let decoded = mw_engine::pylib::json::decode(raw).map_err(|_| raised("ValueError"))?;
    let o = Options {
        signed_zero: true,
        ..Options::default()
    };
    let g = mw_engine::pylib::json::loads(&decoded.text, o).map_err(|_| raised("ValueError"))?;
    require(!repeats(&g), "duplicate_field")?;
    let J::Dict(pairs) = &g else {
        return Err(raised("TypeError"));
    };
    let item = |k: &str| -> R<&J> {
        pairs
            .iter()
            .rev()
            .find(|(key, _)| key == k.as_bytes())
            .map(|(_, v)| v)
            .ok_or(raised("KeyError"))
    };
    // A float or int as Python's float compares it with another number.
    let float = |j: &J| -> Option<f64> {
        match j {
            J::Bool(b) => Some(f64::from(u8::from(*b))),
            J::Int(n) | J::Float(n) => {
                format!("{}{}e{}", if n.neg { "-" } else { "" }, n.digits, n.exp)
                    .parse()
                    .ok()
            }
            J::Const("NaN") => Some(f64::NAN),
            J::Const("Infinity") => Some(f64::INFINITY),
            J::Const(_) => Some(f64::NEG_INFINITY),
            _ => None,
        }
    };
    let rid = match item("repository_id")? {
        J::Bool(b) => i128::from(*b) == a.repository_id,
        J::Int(n) => {
            n.exp <= 20
                && format!(
                    "{}{}{}",
                    if n.neg { "-" } else { "" },
                    n.digits,
                    "0".repeat(n.exp as usize)
                )
                .parse::<i128>()
                .is_ok_and(|v| v == a.repository_id)
        }
        j @ J::Float(_) => eq_int(
            &serde_json::Number::from_f64(float(j).unwrap_or(f64::NAN))
                .map(Value::Number)
                .unwrap_or(Value::Null),
            a.repository_id,
        ),
        _ => false,
    };
    let ok = rid
        && matches!(item("repository")?, J::Str(s) if s == a.repository.as_bytes())
        && matches!(item("permissions")?, J::Dict(p)
            if p.len() == 1 && p[0].0 == b"actions" && p[0].1 == J::Str(b"read".to_vec()))
        && {
            let expires = float(item("expires")?).ok_or(raised("TypeError"))?;
            time() + 5.0 < expires && expires <= time() + 3660.0
        };
    require(ok, "ci_token_scope")?;
    Ok(match item("token")? {
        J::Str(s) => Some(s.clone()),
        _ => None,
    })
}

/// `check_identity(a, repo)`.
fn check_identity(a: &Args, repo: &Value) -> R<()> {
    let mut ok = eq_int(at(repo, "id")?, a.repository_id);
    if ok {
        ok = match at(repo, "full_name")? {
            Value::String(s) => text::lower(s) == text::lower(&a.repository),
            _ => return Err(raised("AttributeError")),
        };
    }
    ok = ok && !py::truthy(get(repo, "disabled")?) && !py::truthy(get(repo, "archived")?);
    require(ok, "ci_repository_changed")
}

/// `datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")`, quoted as
/// `urlencode` quotes it.
fn timestamp(at: i128) -> String {
    let (days, secs) = (at.div_euclid(DAY), at.rem_euclid(DAY));
    // Howard Hinnant's civil_from_days.
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = yoe + era * 400 + i128::from(m <= 2);
    format!(
        "{y:04}-{m:02}-{d:02}T{:02}%3A{:02}%3A{:02}Z",
        secs / 3600,
        secs % 3600 / 60,
        secs % 60
    )
}

fn ranges(scan: &mut Value) -> R<&mut Vec<Value>> {
    match at_mut(scan, "ranges")? {
        Value::Array(v) => Ok(v),
        _ => Err(raised("AttributeError")),
    }
}

fn pending(scan: &mut Value) -> R<&mut Vec<Value>> {
    match at_mut(scan, "pending")? {
        Value::Array(v) => Ok(v),
        _ => Err(raised("AttributeError")),
    }
}

/// `x += n` on a counter this script keeps.
fn add(d: &mut Value, key: &str, n: i128) -> R<()> {
    let v = at_mut(d, key)?;
    *v = num(int_of(v) + n);
    Ok(())
}

/// `runs(a, cursor, scan, get)`: one page of the window's runs.
fn runs(a: &Args, cursor: &Value, scan: &mut Value, s: &mut Session) -> R<()> {
    let range = ranges(scan)?.pop().ok_or(raised("IndexError"))?;
    let (lo, hi, page, expected) = match &range {
        Value::Array(r) if r.len() == 4 => {
            (int_of(&r[0]), int_of(&r[1]), int_of(&r[2]), r[3].clone())
        }
        _ => return Err(raised("ValueError")),
    };
    let suffix = format!(
        "/actions/runs?created={}..{}&exclude_pull_requests=true&per_page=100&page={page}",
        timestamp(lo),
        timestamp(hi)
    );
    let cached = match get(cursor, "unchanged")? {
        v if py::truthy(v) => v.clone(),
        _ => json!({}),
    };
    let etag = if same(get(&cached, "suffix")?, &json!(suffix)) {
        get(&cached, "etag")?.as_str().filter(|e| !e.is_empty())
    } else {
        None
    };
    let (data, tag) = s.get(&suffix, etag)?;
    if data.is_null() {
        require(
            etag.is_some() && page == 1 && ranges(scan)?.is_empty(),
            "unexpected_not_modified",
        )?;
        let known = at(cursor, "known")?.clone();
        let count = py_len(&known)?;
        scan["unchanged"] = cached;
        scan["known"] = known;
        scan["cached"] = num(count);
        return Ok(());
    }
    let total = at(&data, "total_count")?;
    let rows = at(&data, "workflow_runs")?;
    require(is_int(total) && int_of(total) >= 0, "ci_run_count")?;
    let total = int_of(total);
    let started = int_of(at(scan, "at")?);
    // GitHub caps filtered searches at 1000. Split by time before claiming coverage.
    if total > 100 && hi > started {
        // Avoid shifting offsets when new runs appear between page requests.
        ranges(scan)?.push(json!([num(lo), num(started), 1, null]));
        return Ok(());
    }
    if total >= 1000 {
        require(lo < hi && page == 1, "ci_window_too_dense")?;
        let mid = (lo + hi).div_euclid(2);
        ranges(scan)?.extend([
            json!([num(lo), num(mid), 1, null]),
            json!([num(mid + 1), num(hi), 1, null]),
        ]);
        return Ok(());
    }
    let expected_ok = expected.is_null() || eq_int(&expected, total);
    require(
        expected_ok && py_len(rows)? == 100.min(total - 100 * (page - 1)),
        "ci_page_changed",
    )?;
    if page * 100 < total {
        ranges(scan)?.push(json!([num(lo), num(hi), num(page + 1), num(total)]));
    } else if page == 1
        && tag.is_some()
        && ranges(scan)?.is_empty()
        && !py::truthy(at(scan, "seen")?)
    {
        scan["unchanged"] = json!({"suffix": suffix, "etag": tag});
    }
    for item in items(rows, "TypeError")? {
        check_identity(a, at(item, "repository")?)?;
        let rid = metric_ci::number(at(item, "id")?).map_err(engine)?;
        let attempt: i128 = metric_ci::number(at(item, "run_attempt")?)
            .map_err(engine)?
            .parse()
            .map_err(|_| raised("ValueError"))?;
        let created = metric_ci::stamp(at(item, "created_at")?);
        let fresh = !at(scan, "seen")?
            .as_object()
            .is_some_and(|m| m.contains_key(&rid));
        require(
            py::truthy(&created) && lo <= int_of(&created) && int_of(&created) <= hi && fresh,
            "ci_page_changed",
        )?;
        at_mut(scan, "seen")?[&rid] = json!(true);
        let status = at(item, "status")?;
        require(in_set(status, &STATUSES)?, "ci_run_status")?;
        let complete = status == "completed";
        if !complete {
            add(scan, "open", 1)?;
        }
        let last = if complete { attempt } else { attempt - 1 };
        let prior = match at(cursor, "known")? {
            Value::Object(m) => m.get(&rid).map_or(0, int_of),
            _ => return Err(raised("AttributeError")),
        };
        require(prior <= attempt, "ci_attempt_regressed")?;
        if last <= prior {
            add(scan, "cached", prior)?;
            at_mut(scan, "known")?[&rid] = num(prior);
            continue;
        }
        let workflow: i128 = metric_ci::number(at(item, "workflow_id")?)
            .map_err(engine)?
            .parse()
            .map_err(|_| raised("ValueError"))?;
        let head = metric_ci::head(at(item, "head_sha")?).map_err(engine)?;
        let run: i128 = rid.parse().map_err(|_| raised("ValueError"))?;
        pending(scan)?.push(json!({
            "run": num(run), "workflow": num(workflow), "head": head,
            "attempt": num(prior + 1), "last": num(last), "page": 1, "total": null, "jobs": [],
        }));
    }
    Ok(())
}

/// `next_attempt(a, scan, get)`: one page of the first pending attempt's jobs, and its facts
/// once every job is in.
fn next_attempt(a: &Args, scan: &mut Value, s: &mut Session) -> R<Vec<Value>> {
    let item = pending(scan)?.first().ok_or(raised("IndexError"))?.clone();
    let (rid, attempt, page) = (
        int_of(at(&item, "run")?),
        int_of(at(&item, "attempt")?),
        int_of(at(&item, "page")?),
    );
    let (data, _) = s.get(
        &format!("/actions/runs/{rid}/attempts/{attempt}/jobs?per_page=100&page={page}"),
        None,
    )?;
    let rows = at(&data, "jobs")?;
    let total = at(&data, "total_count")?;
    let ok = is_int(total)
        && int_of(total) >= 0
        && {
            let known = at(&item, "total")?;
            known.is_null() || eq_int(known, int_of(total))
        }
        && py_len(rows)? == 100.min(int_of(total) - 100 * (page - 1));
    require(ok, "ci_job_page_changed")?;
    let total = int_of(total);
    let mut item = item;
    item["total"] = num(total);
    let head = at(&item, "head")?.clone();
    for row in items(rows, "AttributeError")? {
        require(same(get(row, "run_id")?, &num(rid)), "ci_job_scope")?;
        let job = metric_ci::minimize(row, &num(rid), &num(attempt), &head).map_err(engine)?;
        match at_mut(&mut item, "jobs")? {
            Value::Array(jobs) => jobs.push(job),
            _ => return Err(raised("AttributeError")),
        }
    }
    let jobs = match at(&item, "jobs")? {
        Value::Array(jobs) => jobs.clone(),
        _ => return Err(raised("TypeError")),
    };
    if (jobs.len() as i128) < total {
        add(&mut item, "page", 1)?;
        pending(scan)?[0] = item;
        return Ok(Vec::new());
    }
    // GitHub can finish a run without creating jobs. Keep coverage incomplete,
    // revisit it next time and still collect later attempts in this window.
    let events = if total != 0 {
        metric_ci::attempt_facts(
            &json!(a.project),
            &num(a.repository_id),
            &num(rid),
            &num(attempt),
            &head,
            &jobs,
            Some(at(&item, "workflow")?),
        )
        .map_err(engine)?
    } else {
        Vec::new()
    };
    let missing = if events.is_empty() {
        1
    } else {
        let mut n = 0;
        for f in &events {
            n += i128::from(at(f, "amount")?.is_null());
        }
        n
    };
    add(scan, "missing", missing)?;
    add(scan, "attempts", 1)?;
    if missing != 0 && !has(&item, "incomplete") {
        item["incomplete"] = num(attempt);
    }
    let known = if has(&item, "incomplete") {
        int_of(at(&item, "incomplete")?) - 1
    } else {
        attempt
    };
    at_mut(scan, "known")?[rid.to_string()] = num(known);
    if eq_int(at(&item, "last")?, attempt) {
        pending(scan)?.remove(0);
    } else {
        item["attempt"] = num(attempt + 1);
        item["page"] = json!(1);
        item["total"] = Value::Null;
        item["jobs"] = json!([]);
        pending(scan)?[0] = item;
    }
    Ok(events)
}

fn has(d: &Value, key: &str) -> bool {
    d.as_object().is_some_and(|m| m.contains_key(key))
}

/// Where `publish` sends pages: the controller's instance, or the outbox's public key.
struct Target<'a> {
    root: &'a Path,
    value: Option<String>,
}

/// `publish(a, state, target, events, complete)`.
fn publish(a: &Args, state: &mut Value, t: &Target, events: &[Value], complete: bool) -> R<()> {
    let chunks: Vec<&[Value]> = if events.is_empty() {
        vec![&[]]
    } else {
        events.chunks(480).collect()
    };
    let last = chunks.len() - 1;
    for (index, chunk) in chunks.into_iter().enumerate() {
        let data = json!({
            "project": a.project, "source": SOURCE, "events": chunk,
            "complete": complete && index == last,
        });
        if a.record {
            let mut args = json!({"feed": format!("ci-{}", a.repository_id)});
            for (k, v) in data.as_object().unwrap() {
                args[k] = v.clone();
            }
            let target = t.value.as_deref();
            match rpc(t.root, "metrics.record", target, args.clone()) {
                Err(Fail::Invalid(r)) if r == "metrics_catching_up" => {
                    rpc(t.root, "metrics.scan", target, json!({}))?;
                    rpc(t.root, "metrics.record", target, args)?;
                }
                other => {
                    other?;
                }
            }
        } else if let Some(outbox) = &a.outbox {
            let producer = a.producer.clone().unwrap_or_default();
            let seq = int_of(at(state, "sequence")?) + 1;
            let mut dest = outbox.clone();
            dest.parts
                .push(format!("{producer}-{seq:020}.json").into_bytes());
            let dest = dest.path();
            let mut payload = data.clone();
            payload["schema"] = json!(1);
            payload["producer"] = json!(producer);
            payload["repository_id"] = num(a.repository_id);
            payload["sequence"] = num(seq);
            payload["at"] = num(clock());
            let public = json!(t.value);
            if dest.exists() {
                // Replay after an interrupted cursor update. Don't replace unacknowledged files.
                let prior = read(&dest)?;
                metric_exchange::verify(&public, &prior).map_err(engine)?;
                let mut replay = match at(&prior, "payload")? {
                    Value::Object(m) => Value::Object(m.clone()),
                    _ => return Err(raised("TypeError")),
                };
                replay["at"] = payload["at"].clone();
                require(same(&replay, &payload), "ci_sequence_conflict")?;
            } else {
                let full = dest.is_symlink() || outbox_size(&outbox.path())? >= 32 << 20;
                require(!full, "ci_outbox_full")?;
                let key = a.sign_key.as_ref().map(Pure::path).unwrap_or_default();
                let page = metric_exchange::sign_key(&key, &payload).map_err(engine)?;
                save(&dest, &encode(&page))?;
            }
            state["sequence"] = num(seq);
        }
    }
    Ok(())
}

/// `sum(p.stat().st_size for p in outbox.glob("*.json"))`.
fn outbox_size(outbox: &Path) -> R<u64> {
    let mut total = 0;
    for entry in fs::read_dir(outbox).map_err(|_| raised("OSError"))? {
        let entry = entry.map_err(|_| raised("OSError"))?;
        if entry.file_name().as_bytes().ends_with(b".json") {
            total += fs::metadata(entry.path())
                .map_err(|_| raised("OSError"))?
                .len();
        }
    }
    Ok(total)
}

/// The Ed25519 public key `openssl pkey -pubout` prints, as `destination` accepts it.
fn public_text(s: &str) -> bool {
    let Some(rest) = s.strip_prefix("-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEA") else {
        return false;
    };
    let b = rest.as_bytes();
    b.len() >= 43
        && b[..43]
            .iter()
            .all(|&x| x.is_ascii_alphanumeric() || x == b'+' || x == b'/')
        && matches!(
            &rest[43..],
            "=\n-----END PUBLIC KEY-----" | "=\n-----END PUBLIC KEY-----\n"
        )
}

/// `destination(a)`: the outbox's public key, the controller's instance, or nothing to preview.
fn destination(root: &Path, a: &Args) -> R<Option<String>> {
    let lower = text::lower(&a.repository);
    require(
        id(&a.project)
            && repo_shape(&a.repository, b"-")
            && !a.repository.contains("..")
            && !lower.ends_with('.')
            && !lower.ends_with(".git")
            && 0 < a.repository_id
            && a.repository_id < 1 << 63
            && (1..=29).contains(&a.days)
            && (1..=DAILY_LIMIT).contains(&a.requests),
        "invalid_ci_scope_or_limit",
    )?;
    if let Some(outbox) = &a.outbox {
        require(
            a.sign_key.is_some()
                && a.producer.as_deref().is_some_and(id)
                && outbox.root == "/"
                && outbox.resolved()
                && !a.record,
            "ci_outbox_scope",
        )?;
        let key = a.sign_key.as_ref().unwrap();
        protected(key)?;
        private(&outbox.path())?;
        let mut cmd = Command::new("openssl");
        cmd.args(["pkey", "-in"])
            .arg(key.path())
            .args(["-passin", "pass:", "-pubout"]);
        let public = match spawn(cmd, None, Duration::from_secs(120)) {
            Ok((Some(0), out)) => String::from_utf8(out).map_err(|_| raised("ValueError"))?,
            _ => return Err(Fail::Invalid("ci_signer".into())),
        };
        require(public_text(&public), "ci_signer")?;
        return Ok(Some(public));
    }
    require(
        a.sign_key.is_none() && a.producer.as_deref().is_none_or(str::is_empty),
        "ci_outbox_required",
    )?;
    if a.record {
        let p = rpc(
            root,
            "record",
            None,
            json!({"kind": "project", "id": a.project}),
        )?;
        let result = at(&p, "result")?;
        let dependencies = match result {
            Value::Object(m) => m.get("dependencies").cloned().unwrap_or(json!({})),
            _ => return Err(raised("AttributeError")),
        };
        let sources = match &dependencies {
            Value::Object(m) => m.get("sources").cloned().unwrap_or(json!({})),
            _ => return Err(raised("AttributeError")),
        };
        let Value::Object(sources) = sources else {
            return Err(raised("AttributeError"));
        };
        let mut found = false;
        for s in sources.values() {
            if !eq_int(get(s, "id")?, a.repository_id) {
                continue;
            }
            let repo = match s.as_object().and_then(|m| m.get("repo")) {
                None => String::new(),
                Some(Value::String(r)) => r.clone(),
                Some(_) => return Err(raised("AttributeError")),
            };
            if text::lower(&repo) == lower {
                found = true;
                break;
            }
        }
        require(found, "enrolled_github_repository_required")?;
        return Ok(at(&p, "instance")?.as_str().map(str::to_string));
    }
    Ok(None)
}

/// `checkpoint()`: the cursor with its checksum, when there is a destination to resume.
fn checkpoint(target: bool, path: &Path, state: &Value, scan: Option<&Value>) -> R<()> {
    if !target {
        return Ok(());
    }
    let mut state = state.clone();
    if let Some(scan) = scan {
        state["scan"] = scan.clone();
    }
    let checksum = sha(&encode(&state));
    state["checksum"] = json!(checksum);
    let page = encode(&state);
    require(page.len() <= 1 << 20, "ci_cursor_full")?;
    save(path, &page)
}

/// `drain()`: deliver the staged tail, then forget it.
fn drain(a: &Args, state: &mut Value, t: &Target, path: &Path) -> R<()> {
    let batch = at(state, "flush")?.clone();
    let events = match at(&batch, "events")? {
        Value::Array(e) => e.clone(),
        _ => return Err(raised("TypeError")),
    };
    let complete = py::truthy(at(&batch, "complete")?);
    publish(a, state, t, &events, complete)?;
    state.as_object_mut().unwrap().remove("flush");
    checkpoint(t.value.is_some(), path, state, None)
}

/// `collect(a)`.
fn collect(root: &Path, a: &Args) -> R<Value> {
    let t = Target {
        root,
        value: destination(root, a)?,
    };
    let target = t.value.is_some();
    let parent = directory()?.join(".ci-collect");
    let folder = parent.join(a.repository_id.to_string());
    mkdir(&parent, 0o700, false)?;
    private(&parent)?;
    mkdir(&folder, 0o700, false)?;
    private(&folder)?;
    let _lock = lock(&folder)?;
    let key = sha(&encode(&json!([SOURCE, a.project, a.producer, t.value])));
    let path = folder.join(format!("{key}.json"));
    let quota = folder.join("quota.json");
    let mut usage = if quota.exists() {
        read(&quota)?
    } else {
        json!({})
    };
    let mut state = json!({"sequence": 0, "known": {}});
    if target && path.exists() {
        state = read(&path)?;
        let Value::Object(m) = &mut state else {
            return Err(raised("AttributeError"));
        };
        let checksum = m.remove("checksum").unwrap_or(Value::Null);
        require(
            checksum == json!(sha(&encode(&state))),
            "ci_cursor_integrity",
        )?;
    }
    if a.rescan {
        require(
            target && !py::truthy(get(&state, "flush")?),
            "ci_resume_pending_delivery",
        )?;
        state = json!({"sequence": at(&state, "sequence")?.clone(), "known": {}});
    }
    let start = int_of(at(&state, "sequence")?);
    let now = clock();
    let day = now.div_euclid(DAY);
    if !same(get(&usage, "day")?, &num(day)) {
        let retry = usage
            .as_object()
            .and_then(|m| m.get("retry"))
            .cloned()
            .unwrap_or(json!(0));
        usage = json!({"day": num(day), "used": 0, "retry": retry});
    }
    let limit = a.requests.min(DAILY_LIMIT - int_of(at(&usage, "used")?));
    let retry = usage
        .as_object()
        .and_then(|m| m.get("retry"))
        .cloned()
        .unwrap_or(json!(0));
    require(
        limit > 0 && at_least(now, &retry)?,
        "ci_request_budget_or_backoff",
    )?;
    let mut emitted: i128 = 0;
    let mut s = Session {
        prefix: format!("/repos/{}", a.repository),
        auth: token(a)?,
        quota,
        usage,
        calls: 0,
        throttled: None,
    };

    if has(&state, "flush") {
        drain(a, &mut state, &t, &path)?;
    }
    if !py::truthy(get(&state, "verified")?) {
        let (repo, _) = s.get("", None)?;
        check_identity(a, &repo)?;
        state["verified"] = json!(true);
    }
    let (lower, upper) = ((day - a.days + 1) * DAY, (day + 1) * DAY - 1);
    let mut scan = match state.as_object_mut().unwrap().remove("scan") {
        Some(scan) => scan,
        None => json!({
            "days": num(a.days), "ranges": [[num(lower), num(upper), 1, null]], "pending": [],
            "seen": {}, "known": {}, "since": num(lower), "open": 0, "cached": 0,
            "attempts": 0, "missing": 0, "at": num(now), "batch": [],
        }),
    };
    require(
        eq_int(at(&scan, "days")?, a.days),
        "ci_finish_pending_window",
    )?;
    checkpoint(target, &path, &state, Some(&scan))?;
    while s.calls < limit && !(pending(&mut scan)?.is_empty() && ranges(&mut scan)?.is_empty()) {
        if !pending(&mut scan)?.is_empty() {
            let events = next_attempt(a, &mut scan, &mut s)?;
            emitted += events.len() as i128;
            let batch = match at_mut(&mut scan, "batch")? {
                Value::Array(b) => b,
                _ => return Err(raised("AttributeError")),
            };
            batch.extend(events);
            if batch.len() >= 480 {
                let full = std::mem::take(batch);
                publish(a, &mut state, &t, &full, false)?;
            }
        } else {
            let cursor = state.clone();
            runs(a, &cursor, &mut scan, &mut s)?;
        }
        checkpoint(target, &path, &state, Some(&scan))?;
    }
    let open = int_of(at(&scan, "open")?);
    let missing = int_of(at(&scan, "missing")?);
    let waiting = !(pending(&mut scan)?.is_empty() && ranges(&mut scan)?.is_empty());
    let complete = !waiting && open == 0 && missing == 0;
    if !waiting {
        state["known"] = at(&scan, "known")?.clone();
        state["unchanged"] = if complete {
            get(&scan, "unchanged")?.clone()
        } else {
            Value::Null
        };
    }
    // Stage the exact tail before issuing a receipt. A retry after a crash
    // drains that same page before accumulating data from a later poll.
    let batch = std::mem::replace(at_mut(&mut scan, "batch")?, json!([]));
    state["flush"] = json!({"events": batch, "complete": complete});
    checkpoint(target, &path, &state, waiting.then_some(&scan))?;
    if waiting {
        // `drain`'s checkpoint keeps the scan in the cursor.
        state["scan"] = scan.clone();
    }
    drain(a, &mut state, &t, &path)?;
    let sequence = int_of(at(&state, "sequence")?);
    Ok(json!({
        "project": a.project,
        "repository_id": num(a.repository_id),
        "since": at(&scan, "since")?,
        "scan_started": at(&scan, "at")?,
        "complete": complete,
        "pending": waiting,
        "open": num(open),
        "missing": num(missing),
        "cached": at(&scan, "cached")?,
        "attempts": at(&scan, "attempts")?,
        "requests": num(s.calls),
        "remaining": num(DAILY_LIMIT - int_of(at(&s.usage, "used")?)),
        "events": num(emitted),
        "recorded": a.record,
        "exported": num(sequence - start),
        "sequence": num(sequence),
    }))
}

fn parser() -> Parser {
    let opt = |dest, flag, metavar, kind, required, help| Arg {
        dest,
        flag,
        metavar,
        kind,
        required,
        help,
    };
    Parser {
        prog: "millwright ci collect",
        description: "Collect job timing metadata for every observed GitHub Actions attempt. Preview by default.",
        args: vec![
            opt("repository", "", "OWNER/REPO", Kind::Text, true, ""),
            opt("project", "--project", "PROJECT", Kind::Text, true, ""),
            opt(
                "repository_id",
                "--repository-id",
                "REPOSITORY_ID",
                Kind::Int,
                true,
                "",
            ),
            opt(
                "days",
                "--days",
                "DAYS",
                Kind::Int,
                false,
                "run creation dates in UTC, including today (1-29)",
            ),
            opt(
                "requests",
                "--requests",
                "REQUESTS",
                Kind::Int,
                false,
                "metadata calls per invocation (1-150)",
            ),
            opt(
                "rescan",
                "--rescan",
                "",
                Kind::Flag,
                false,
                "discard the cached scan and re-read all selected attempts",
            ),
            opt(
                "app_stdin",
                "--app-stdin",
                "",
                Kind::Flag,
                false,
                "read the CI issuer's private grant from stdin",
            ),
            opt(
                "record",
                "--record",
                "",
                Kind::Flag,
                false,
                "append to the local enrolled project",
            ),
            opt(
                "outbox",
                "--outbox",
                "OUTBOX",
                Kind::Text,
                false,
                "write signed private pages instead of recording locally",
            ),
            opt(
                "sign_key",
                "--sign-key",
                "SIGN_KEY",
                Kind::Text,
                false,
                "private Ed25519 observation key for outbox",
            ),
            opt(
                "producer",
                "--producer",
                "PRODUCER",
                Kind::Text,
                false,
                "pinned outbox producer identity",
            ),
        ],
        exclusive: &[&["record", "outbox"]],
    }
}

/// `ci_collect.main()`: the exit status. `root` is the installation that holds `bin/millwright`.
pub fn main(root: &Path, argv: &[String]) -> u8 {
    let a = match parser().parse(argv) {
        Ok(Parsed::Help(h)) => {
            print!("{h}");
            return 0;
        }
        Err(_) => Err(raised("ValueError")),
        Ok(Parsed::Values(v)) => {
            let text = |k| Parsed::text(&v, k);
            Ok(Args {
                repository: text("repository").unwrap_or_default(),
                project: text("project").unwrap_or_default(),
                repository_id: Parsed::int(&v, "repository_id").unwrap_or(0),
                days: Parsed::int(&v, "days").unwrap_or(7),
                requests: Parsed::int(&v, "requests").unwrap_or(30),
                rescan: Parsed::flag(&v, "rescan"),
                app_stdin: Parsed::flag(&v, "app_stdin"),
                record: Parsed::flag(&v, "record"),
                outbox: text("outbox").map(|s| Pure::new(&s)),
                sign_key: text("sign_key").map(|s| Pure::new(&s)),
                producer: text("producer"),
            })
        }
    };
    let reason = match a.and_then(|a| collect(root, &a)) {
        Ok(result) => {
            println!(
                "{}",
                dumps(&json!({"schema": 1, "ok": true, "result": result}))
            );
            return 0;
        }
        Err(Fail::Invalid(reason)) => reason,
        Err(Fail::Raised(
            "OSError" | "ValueError" | "KeyError" | "TypeError" | "AttributeError"
            | "SubprocessError" | "HTTPException" | "RecursionError" | "OverflowError",
        )) => TRANSPORT.into(),
        Err(Fail::Raised(cls)) => return u8::from(!uncaught(cls)),
        Err(_) => return u8::from(!uncaught("Exception")),
    };
    println!(
        "{}",
        dumps(&json!({"schema": 1, "ok": false, "reason": reason}))
    );
    2
}
