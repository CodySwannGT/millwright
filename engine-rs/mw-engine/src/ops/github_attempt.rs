//! Port of `engine/github_attempt.py`: evidence for one historical push attempt. No write, retry or
//! reporting decision. Helper of `github_actions` for `github.attempt`.
//!
//! `datetime.strptime(..., "%Y-%m-%dT%H:%M:%SZ")` is reproduced for ASCII digits, including the
//! one-digit fields and the case-insensitive literals Python accepts; Python also accepts other
//! Unicode decimal digits there, which this port refuses as a ValueError.

use super::github_actions::{self as actions, at, eq, get, hash, hex, is_int, items, sorted, text};
use super::github_app;
use super::knowledge;
use crate::py;
use mw_store::{Error, Store, require};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};

pub const TERMINAL: &[&str] = &["success", "failure", "cancelled", "skipped"];

/// `type(value) is int and 0 < value < 2**63`.
pub fn positive(value: &Value) -> bool {
    is_int(value) && value.as_i64().is_some_and(|n| n > 0)
}

/// `\.github/workflows/[A-Za-z0-9_][A-Za-z0-9_.-]{0,190}\.ya?ml`, matched in full.
fn workflow_path(path: &str) -> bool {
    let Some(rest) = path.strip_prefix(".github/workflows/") else {
        return false;
    };
    [".yml", ".yaml"].iter().any(|suffix| {
        rest.strip_suffix(suffix).is_some_and(|stem| {
            let b = stem.as_bytes();
            !b.is_empty()
                && b.len() <= 191
                && (b[0].is_ascii_alphanumeric() || b[0] == b'_')
                && b[1..]
                    .iter()
                    .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'.' | b'-'))
        })
    })
}

pub fn arguments(a: &Value) -> Result<(), Error> {
    const KEYS: [&str; 8] = [
        "id",
        "workflow",
        "run",
        "attempt",
        "head",
        "path",
        "caller_sha256",
        "groups",
    ];
    let given = items(a)?;
    let ok = given.len() == KEYS.len()
        && KEYS.iter().all(|k| given.contains_key(*k))
        && ["workflow", "run", "attempt"]
            .iter()
            .all(|k| positive(&a[*k]))
        && a["path"]
            .as_str()
            .is_some_and(|p| !p.contains("..") && workflow_path(p))
        && hex(&a["caller_sha256"], 64)
        && matches!(&a["groups"], Value::Object(g) if (1..=32).contains(&g.len()));
    require(ok, "github_arguments", "")?;
    actions::commit(&a["head"])?;
    for (k, spec) in items(&a["groups"])? {
        mw_store::safe(k)?;
        let ok = match spec {
            Value::Object(m) => {
                m.keys().all(|x| x == "name" || x == "children")
                    && m.get("name").and_then(Value::as_str).is_some_and(|name| {
                        (1..=256).contains(&py::len(name))
                            && py::strip(name) == name
                            && !name.chars().any(|ch| (ch as u32) < 0x20)
                    })
                    && m.get("children").is_none_or(Value::is_boolean)
            }
            _ => false,
        };
        require(ok, "github_arguments", "")?;
    }
    Ok(())
}

fn header(c: &mut Store, app: &Value, a: &Value, base: &str, path: &str) -> Result<Value, Error> {
    let item = actions::get_api(c, app, path, "actions")?;
    for k in ["repository", "head_repository"] {
        let repo = at(&item, k)?;
        let ok = positive(at(repo, "id")?)
            && eq(at(repo, "id")?, at(app, "repository_id")?)
            && eq(at(repo, "full_name")?, at(app, "repository")?);
        require(ok, "github_target_changed", "")?;
    }
    let mut ok = true;
    for (k, arg) in [
        ("workflow_id", "workflow"),
        ("run_attempt", "attempt"),
        ("id", "run"),
    ] {
        if !(positive(at(&item, k)?) && eq(at(&item, k)?, at(a, arg)?)) {
            ok = false;
            break;
        }
    }
    let ok = ok
        && eq(at(&item, "head_branch")?, at(app, "branch")?)
        && at(&item, "event")? == "push"
        && eq(at(&item, "head_sha")?, at(at(&item, "head_commit")?, "id")?)
        && eq(at(at(&item, "head_commit")?, "id")?, at(a, "head")?)
        && eq(at(&item, "path")?, at(a, "path")?)
        && positive(at(&item, "check_suite_id")?)
        && at(&item, "url")? == &json!(format!("{base}/actions/runs/{}", py::str(at(a, "run")?)))
        && at(&item, "workflow_url")?
            == &json!(format!(
                "{base}/actions/workflows/{}",
                py::str(at(a, "workflow")?)
            ))
        && at(&item, "jobs_url")? == &json!(format!("{base}{path}/jobs"));
    require(ok, "github_attempt_target", "")?;
    let message = at(at(&item, "head_commit")?, "message")?;
    let ok = message.is_string()
        && at(&item, "status")? == "completed"
        && at(&item, "conclusion")?
            .as_str()
            .is_some_and(|s| TERMINAL.contains(&s));
    require(ok, "github_attempt_incomplete", "")?;
    let references = get(&item, "referenced_workflows")?.clone();
    if !references.is_null() {
        let ok = match &references {
            Value::Array(list) => list.iter().all(|r| {
                r.is_object()
                    && r.get("path")
                        .and_then(Value::as_str)
                        .is_some_and(|p| !p.is_empty())
                    && r.get("sha").is_some_and(|s| hex(s, 40))
            }),
            _ => false,
        };
        require(ok, "github_attempt_incomplete", "")?;
    }
    // No commit messages, workflow bodies, step output or referenced paths in the receipt.
    let skip = crate::pylib::text::lower(text(message)?).contains("[skip ci]");
    Ok(json!({
        "check_suite": at(&item, "check_suite_id")?, "conclusion": at(&item, "conclusion")?,
        "skip_ci": skip, "references_sha256": hash(&references)?,
    }))
}

/// `base64.b64decode(s, validate=True)`: binascii.Error (a ValueError) unless `s` is strict base64.
fn b64decode_strict(s: &str) -> Result<Vec<u8>, Error> {
    let invalid = || Error::raised("ValueError");
    if !s.is_ascii() {
        return Err(invalid());
    }
    let data = s.trim_end_matches('=');
    let pads = s.len() - data.len();
    let alphabet = |b: u8| b.is_ascii_alphanumeric() || b == b'+' || b == b'/';
    if !data.bytes().all(alphabet) {
        return Err(invalid());
    }
    let ok = match pads {
        0 => data.len().is_multiple_of(4),
        1 => data.len() % 4 == 3,
        2 => data.len() % 4 == 2,
        _ => false,
    };
    if !ok {
        return Err(invalid());
    }
    let value = |b: u8| -> u32 {
        match b {
            b'A'..=b'Z' => u32::from(b - b'A'),
            b'a'..=b'z' => u32::from(b - b'a') + 26,
            b'0'..=b'9' => u32::from(b - b'0') + 52,
            b'+' => 62,
            _ => 63,
        }
    };
    let mut out = Vec::with_capacity(data.len() / 4 * 3 + 2);
    for chunk in data.as_bytes().chunks(4) {
        let mut n = 0u32;
        for (i, b) in chunk.iter().enumerate() {
            n |= value(*b) << (18 - 6 * i);
        }
        let bytes = [(n >> 16) as u8, (n >> 8) as u8, n as u8];
        out.extend_from_slice(&bytes[..chunk.len() - 1]);
    }
    Ok(out)
}

fn hex_lower(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// SHA-1, for Git's blob object ID (`hashlib.sha1(...).hexdigest()`).
pub fn sha1_hex(data: &[u8]) -> String {
    let mut h: [u32; 5] = [0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476, 0xC3D2E1F0];
    let mut message = data.to_vec();
    let bits = (data.len() as u64).wrapping_mul(8);
    message.push(0x80);
    while message.len() % 64 != 56 {
        message.push(0);
    }
    message.extend_from_slice(&bits.to_be_bytes());
    for block in message.chunks(64) {
        let mut w = [0u32; 80];
        for (i, word) in block.chunks(4).enumerate() {
            w[i] = u32::from_be_bytes([word[0], word[1], word[2], word[3]]);
        }
        for i in 16..80 {
            w[i] = (w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16]).rotate_left(1);
        }
        let [mut a, mut b, mut c, mut d, mut e] = h;
        for (i, wi) in w.iter().enumerate() {
            let (f, k) = match i {
                0..=19 => ((b & c) | (!b & d), 0x5A827999),
                20..=39 => (b ^ c ^ d, 0x6ED9EBA1),
                40..=59 => ((b & c) | (b & d) | (c & d), 0x8F1BBCDC),
                _ => (b ^ c ^ d, 0xCA62C1D6),
            };
            let temp = a
                .rotate_left(5)
                .wrapping_add(f)
                .wrapping_add(e)
                .wrapping_add(k)
                .wrapping_add(*wi);
            e = d;
            d = c;
            c = b.rotate_left(30);
            b = a;
            a = temp;
        }
        for (x, y) in h.iter_mut().zip([a, b, c, d, e]) {
            *x = x.wrapping_add(y);
        }
    }
    h.iter().map(|x| format!("{x:08x}")).collect()
}

fn caller(c: &mut Store, app: &Value, a: &Value) -> Result<(), Error> {
    let path = format!(
        "/contents/{}?ref={}",
        py::str(at(a, "path")?),
        py::str(at(a, "head")?)
    );
    let obj = actions::get_api(c, app, &path, "contents")?;
    let ok = at(&obj, "type")? == "file"
        && eq(at(&obj, "path")?, at(a, "path")?)
        && at(&obj, "encoding")? == "base64"
        && at(&obj, "content")?.is_string()
        && positive(at(&obj, "size")?);
    require(ok, "github_caller", "")?;
    let joined: String = py::splitlines(text(at(&obj, "content")?)?).concat();
    let raw = b64decode_strict(&joined)?;
    let mut blob = format!("blob {}\0", raw.len()).into_bytes();
    blob.extend_from_slice(&raw);
    let ok = eq(&json!(raw.len()), at(&obj, "size")?)
        && eq(
            &json!(hex_lower(&Sha256::digest(&raw))),
            at(a, "caller_sha256")?,
        )
        && eq(&json!(sha1_hex(&blob)), at(&obj, "sha")?);
    require(ok, "github_caller", "")
}

/// The jobs of an attempt by ID, in GitHub's order.
pub type Jobs = Vec<(i64, Value)>;

fn jobs(c: &mut Store, app: &Value, a: &Value, base: &str, path: &str) -> Result<Jobs, Error> {
    let rows = actions::pages(c, app, path, "actions", Some("jobs"), 11, false)?;
    require(rows.len() <= 1000, "github_attempt_incomplete", "")?;
    let mut result: Jobs = Vec::new();
    for row in &rows {
        let n = at(row, "id")?;
        let shown = py::str(n);
        let name = at(row, "name");
        let ok = positive(n)
            && positive(at(row, "run_id")?)
            && eq(at(row, "run_id")?, at(a, "run")?)
            && positive(at(row, "run_attempt")?)
            && eq(at(row, "run_attempt")?, at(a, "attempt")?)
            && eq(at(row, "head_sha")?, at(a, "head")?)
            && eq(at(row, "head_branch")?, at(app, "branch")?)
            && at(row, "url")? == &json!(format!("{base}/actions/jobs/{shown}"))
            && at(row, "run_url")?
                == &json!(format!("{base}/actions/runs/{}", py::str(at(a, "run")?)))
            && at(row, "check_run_url")? == &json!(format!("{base}/check-runs/{shown}"))
            && name?.as_str().is_some_and(|s| !py::strip(s).is_empty());
        require(ok, "github_attempt_job", "")?;
        let id = n.as_i64().unwrap_or_default();
        let mut job = Map::new();
        for k in ["name", "status", "conclusion"] {
            job.insert(k.into(), at(row, k)?.clone());
        }
        for k in ["created_at", "completed_at"] {
            if let Some(v) = row.get(k) {
                job.insert(k.into(), v.clone());
            }
        }
        match result.iter_mut().find(|(x, _)| *x == id) {
            Some((_, v)) => *v = Value::Object(job),
            None => result.push((id, Value::Object(job))),
        }
    }
    Ok(result)
}

fn terminal(job: &Value) -> Result<bool, Error> {
    Ok(at(job, "status")? == "completed"
        && at(job, "conclusion")?
            .as_str()
            .is_some_and(|s| TERMINAL.contains(&s)))
}

/// One `strptime` number field: up to `max` ASCII digits, at least one.
fn digits(s: &[u8], i: &mut usize, max: usize) -> Option<u32> {
    let start = *i;
    while *i < s.len() && *i - start < max && s[*i].is_ascii_digit() {
        *i += 1;
    }
    if *i == start {
        return None;
    }
    std::str::from_utf8(&s[start..*i]).ok()?.parse().ok()
}

/// `datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")` as a comparable tuple.
fn strptime(value: &str) -> Option<[u32; 6]> {
    let s = value.as_bytes();
    let mut i = 0;
    let lit = |i: &mut usize, ch: u8| -> Option<()> {
        (s.get(*i)?.to_ascii_uppercase() == ch).then(|| *i += 1)
    };
    // %Y takes exactly four digits.
    let year = {
        let start = i;
        let y = digits(s, &mut i, 4)?;
        (i - start == 4).then_some(y)?
    };
    lit(&mut i, b'-')?;
    let month = digits(s, &mut i, 2)?;
    lit(&mut i, b'-')?;
    let day = digits(s, &mut i, 2)?;
    lit(&mut i, b'T')?;
    let hour = digits(s, &mut i, 2)?;
    lit(&mut i, b':')?;
    let minute = digits(s, &mut i, 2)?;
    lit(&mut i, b':')?;
    let second = digits(s, &mut i, 2)?;
    lit(&mut i, b'Z')?;
    if i != s.len() {
        return None;
    }
    let leap = year % 4 == 0 && (year % 100 != 0 || year % 400 == 0);
    let days = [
        31,
        if leap { 29 } else { 28 },
        31,
        30,
        31,
        30,
        31,
        31,
        30,
        31,
        30,
        31,
    ];
    let ok = year >= 1
        && (1..=12).contains(&month)
        && day >= 1
        && day <= days[(month - 1) as usize]
        && hour <= 23
        && minute <= 59
        && second <= 59;
    ok.then_some([year, month, day, hour, minute, second])
}

fn created(job: &Value) -> Result<[u32; 6], Error> {
    let value = text(at(job, "created_at")?)?;
    strptime(value).ok_or_else(|| Error::raised("ValueError"))
}

fn find(jobs: &Jobs, n: i64) -> Option<&Value> {
    jobs.iter().find(|(x, _)| *x == n).map(|(_, v)| v)
}

fn same_jobs(a: &Jobs, b: &Jobs) -> bool {
    a.len() == b.len() && a.iter().all(|(n, v)| find(b, *n).is_some_and(|w| eq(v, w)))
}

fn reconcile(
    c: &mut Store,
    app: &Value,
    a: &Value,
    base: &str,
    meta: &Value,
    all_jobs: &Jobs,
) -> Result<(&'static str, Jobs), Error> {
    if all_jobs.is_empty() {
        require(
            at(meta, "conclusion")? == "cancelled",
            "github_attempt_incomplete",
            "",
        )?;
        return Ok(("empty_cancelled", Vec::new()));
    }
    let mut all_terminal = true;
    for (_, job) in all_jobs {
        if !terminal(job)? {
            all_terminal = false;
            break;
        }
    }
    if all_terminal {
        return Ok(("attempt", all_jobs.clone()));
    }
    // A successful run can retain an obsolete queued job. Never take the latest
    // attempt as a replacement for history. Require all completed IDs to agree.
    let mut finished: Jobs = Vec::new();
    for (n, job) in all_jobs {
        if terminal(job)? {
            finished.push((*n, job.clone()));
        }
    }
    let ok = at(meta, "conclusion")? == "success"
        && finished.len() == all_jobs.len() - 1
        && finished.iter().all(|(_, v)| {
            v["conclusion"]
                .as_str()
                .is_some_and(|s| s == "success" || s == "skipped")
        });
    require(ok, "github_attempt_incomplete", "")?;
    let old = all_jobs
        .iter()
        .find(|(n, _)| find(&finished, *n).is_none())
        .map(|(_, v)| v.clone())
        .ok_or_else(|| Error::raised("ValueError"))?;
    let mut matches = Vec::new();
    for (_, j) in &finished {
        if eq(at(j, "name")?, at(&old, "name")?) {
            matches.push(j.clone());
        }
    }
    let ok = at(&old, "status")? == "queued"
        && at(&old, "conclusion")?.is_null()
        && at(&old, "completed_at")?.is_null()
        && matches.len() == 1
        && at(&matches[0], "conclusion")? == "success"
        && created(&old)? < created(&matches[0])?;
    require(ok, "github_attempt_incomplete", "")?;
    let path = format!(
        "/actions/runs/{}/jobs?filter=latest",
        py::str(at(a, "run")?)
    );
    let current = jobs(c, app, a, base, &path)?;
    require(
        same_jobs(&current, &finished),
        "github_attempt_incomplete",
        "",
    )?;
    Ok(("latest", current))
}

fn summarize(groups: &Value, accepted: &Jobs) -> Result<Value, Error> {
    let groups = items(groups)?;
    let mut counts: Vec<(String, Vec<(String, i64)>)> =
        groups.keys().map(|k| (k.clone(), Vec::new())).collect();
    let mut exact: Vec<String> = Vec::new();
    let mut other = 0;
    for (_, job) in accepted {
        let name = text(at(job, "name")?)?;
        let mut matched = Vec::new();
        for (k, spec) in groups {
            let spec_name = text(at(spec, "name")?)?;
            if name == spec_name
                || (py::truthy(get(spec, "children")?)
                    && name.starts_with(&format!("{spec_name} / ")))
            {
                matched.push(k.clone());
            }
        }
        if matched.is_empty() {
            other += 1;
            continue;
        }
        require(matched.len() == 1, "github_attempt_ambiguous", "")?;
        let k = matched.remove(0);
        if name == text(at(&groups[&k], "name")?)? && !exact.contains(&k) {
            exact.push(k.clone());
        }
        let shown = text(at(job, "conclusion")?)?.to_string();
        let counter = &mut counts
            .iter_mut()
            .find(|(x, _)| *x == k)
            .unwrap_or_else(|| unreachable!())
            .1;
        match counter.iter_mut().find(|(x, _)| *x == shown) {
            Some((_, n)) => *n += 1,
            None => counter.push((shown, 1)),
        }
    }
    for k in &exact {
        let total: i64 = counts
            .iter()
            .find(|(x, _)| x == k)
            .map(|(_, v)| v.iter().map(|(_, n)| n).sum())
            .unwrap_or(0);
        require(total == 1, "github_attempt_ambiguous", "")?;
    }
    let mut out_groups = Map::new();
    let mut missing = Vec::new();
    for (k, counter) in &counts {
        let m: Map<String, Value> = counter.iter().map(|(x, n)| (x.clone(), json!(n))).collect();
        if m.is_empty() {
            missing.push(json!(k));
        }
        out_groups.insert(k.clone(), Value::Object(m));
    }
    Ok(json!({
        "groups": out_groups, "other": other, "missing": sorted(missing)?,
        "observed": accepted.len(),
    }))
}

fn jobs_value(jobs: &Jobs) -> Vec<Value> {
    let mut rows: Vec<&(i64, Value)> = jobs.iter().collect();
    rows.sort_by_key(|(n, _)| *n);
    rows.into_iter().map(|(n, v)| json!([n, v])).collect()
}

pub fn observe(c: &mut Store, app: &Value, a: &Value) -> Result<Value, Error> {
    arguments(a)?;
    let base = format!(
        "{}/repos/{}",
        github_app::ORIGIN,
        text(at(app, "repository")?)?
    );
    let path = format!(
        "/actions/runs/{}/attempts/{}",
        py::str(at(a, "run")?),
        py::str(at(a, "attempt")?)
    );
    let steps = (|| -> Result<_, Error> {
        let meta = header(c, app, a, &base, &path)?;
        caller(c, app, a)?;
        let raw = jobs(c, app, a, &base, &format!("{path}/jobs"))?;
        let (basis, selected) = reconcile(c, app, a, &base, &meta, &raw)?;
        let facts = summarize(at(a, "groups")?, &selected)?;
        require(
            eq(&meta, &header(c, app, a, &base, &path)?),
            "github_attempt_changed",
            "",
        )?;
        Ok((meta, raw, basis, selected, facts))
    })();
    let (meta, raw, basis, selected, facts) = match steps {
        Err(e)
            if [
                "AttributeError",
                "KeyError",
                "TypeError",
                "ValueError",
                "RecursionError",
            ]
            .iter()
            .any(|cls| py::raised(&e, cls)) =>
        {
            return Err(Error::new("github_attempt_incomplete", ""));
        }
        other => other?,
    };
    let mut result = Map::new();
    for k in [
        "id",
        "workflow",
        "run",
        "attempt",
        "head",
        "path",
        "caller_sha256",
    ] {
        result.insert(k.into(), at(a, k)?.clone());
    }
    for part in [&meta, &facts] {
        for (k, v) in items(part)? {
            result.insert(k.clone(), v.clone());
        }
    }
    let mut selected_ids: Vec<i64> = selected.iter().map(|(n, _)| *n).collect();
    selected_ids.sort_unstable();
    for (k, v) in [
        ("repository_id", at(app, "repository_id")?.clone()),
        ("binding_revision", at(app, "rev")?.clone()),
        ("project", at(app, "project")?.clone()),
        ("branch", at(app, "branch")?.clone()),
        ("instance", json!(c.instance)),
        ("basis", json!(basis)),
        (
            "superseded",
            json!(raw.len() as i64 - selected.len() as i64),
        ),
        ("groups_sha256", json!(hash(at(a, "groups")?)?)),
        ("grants_execution", json!(false)),
    ] {
        result.insert(k.into(), v);
    }
    let result = Value::Object(result);
    let evidence = hash(&json!([result, jobs_value(&raw), selected_ids]))?;
    let mut out = items(&result)?.clone();
    out.insert("evidence_sha256".into(), json!(evidence));
    Ok(Value::Object(out))
}

/// `safe(query["id"])` for `github_reports.observation`.
pub fn safe_id(v: &Value) -> Result<String, Error> {
    knowledge::safe(v)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sha1_matches_hashlib() {
        assert_eq!(sha1_hex(b""), "da39a3ee5e6b4b0d3255bfef95601890afd80709");
        assert_eq!(
            sha1_hex(b"blob 6\0hello\n"),
            "ce013625030ba8dba906f756967f9e9ca394464a"
        );
        let long = vec![b'a'; 1000];
        assert_eq!(sha1_hex(&long), "291e9a6c66994949b57ba5e650361e98fc36b1ba");
    }

    #[test]
    fn strict_base64_matches_python() {
        for (s, want) in [
            ("QQ==", Some(&b"A"[..])),
            ("QQ=", None),
            ("QQ", None),
            ("Q", None),
            ("QQ==QQ==", None),
            ("=QQ=", None),
            ("QUJD", Some(b"ABC")),
            ("QU=J", None),
            ("QQ===", None),
            ("", Some(b"")),
            ("QUI=", Some(b"AB")),
            ("QUJD=", None),
            ("QUI==", None),
            ("QR==", Some(b"A")),
            ("QUJ=", Some(b"AB")),
            ("QUJDQQ==", Some(b"ABCA")),
            ("QQ==\n", None),
        ] {
            assert_eq!(b64decode_strict(s).ok().as_deref(), want, "{s}");
        }
    }

    #[test]
    fn strptime_matches_python() {
        assert_eq!(
            strptime("2024-01-02T03:04:05Z"),
            Some([2024, 1, 2, 3, 4, 5])
        );
        assert_eq!(strptime("2024-1-2t3:4:5z"), Some([2024, 1, 2, 3, 4, 5]));
        assert_eq!(strptime("2023-02-29T00:00:00Z"), None);
        assert_eq!(
            strptime("2024-02-29T00:00:00Z"),
            Some([2024, 2, 29, 0, 0, 0])
        );
        assert_eq!(strptime("2024-01-02T03:04:60Z"), None);
        assert_eq!(strptime("24-01-02T03:04:05Z"), None);
        assert_eq!(strptime("2024-01-02T03:04:05Z "), None);
    }

    #[test]
    fn workflow_paths() {
        assert!(workflow_path(".github/workflows/ci.yml"));
        assert!(workflow_path(".github/workflows/ci.yaml"));
        assert!(workflow_path(".github/workflows/_a.b-c.yml"));
        assert!(!workflow_path(".github/workflows/.yml"));
        assert!(!workflow_path(".github/workflows/-a.yml"));
        assert!(!workflow_path(".github/workflows/a/b.yml"));
        assert!(workflow_path(".github/workflows/a.yml.yml"));
    }
}
