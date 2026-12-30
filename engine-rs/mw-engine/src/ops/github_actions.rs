//! Port of `engine/github_actions.py`: GitHub actions on an approved installation. Keep issue text
//! and reviewer comments off the ledger.
//!
//! Every GitHub request goes through `github_app::api`, whose credential exchange and HTTPS
//! transport are still pending there: a request that reaches GitHub goes back to Python before any
//! effect. Everything decided before the first request, and every replay of a confirmed effect, is
//! served here. Calls into modules that are not in Rust yet are `pending`: `delivery`
//! (`preflight`, `report`), `code_review.gate`, `delivery_baseline.for_merge`,
//! `ticket_refinement.fingerprint` and `work` (`finish`, `transition`).
//!
//! `github_attempt` and `github_reports` are this owner's helpers for `github.attempt`,
//! `github.report` and `github.reports`.

use super::Owner;
use super::github_app;
use super::{delivery_checks, github_attempt, github_reports, knowledge, metric_ci, metrics};
use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, Store, now, require};
use serde_json::{Map, Value, json};

pub const OWNER: Owner = Owner {
    module: "github_actions",
    ops: &[
        "github.attempt",
        "github.reports",
        "github.report",
        "github.comment",
        "github.issue",
        "github.checks",
        "github.observe",
        "github.delivery",
        "github.merge",
    ],
    calls: &["metrics.record", "github.attempt"],
    handle,
};

// ---- Python value helpers, shared with github_attempt and github_reports ----------------------

pub fn at<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::at(d, key)
}

/// `d.get(key)`: AttributeError when `d` is not a dict.
pub fn get<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    Ok(py::get_opt(d, key)?.unwrap_or(&Value::Null))
}

pub fn get_or<'a>(d: &'a Value, key: &str, default: &'a Value) -> Result<&'a Value, Error> {
    py::get_default(d, key, default)
}

pub fn eq(a: &Value, b: &Value) -> bool {
    py::eq(a, b)
}

pub fn truthy(v: &Value) -> bool {
    py::truthy(v)
}

pub fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

pub fn text(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

/// `type(v) is int`.
pub fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

/// `type(v) is int and v > 0`.
pub fn positive(v: &Value) -> bool {
    is_int(v) && v.as_f64().is_some_and(|f| f > 0.0)
}

/// `dict(base, **changes)`.
pub fn with(base: &Value, changes: Value) -> Result<Map<String, Value>, Error> {
    let mut m = match base {
        Value::Object(m) => m.clone(),
        _ => return Err(Error::raised("TypeError")),
    };
    if let Value::Object(c) = changes {
        for (k, v) in c {
            m.insert(k, v);
        }
    }
    Ok(m)
}

pub fn items(d: &Value) -> Result<&Map<String, Value>, Error> {
    d.as_object().ok_or_else(|| Error::raised("AttributeError"))
}

/// The identity Python's `hash` and `==` give a set member or dict key: 1, 1.0 and True are one
/// key; lists and dicts are unhashable.
pub fn key(v: &Value) -> Result<String, Error> {
    Ok(match v {
        Value::Null => "n".into(),
        Value::Bool(b) => format!("i{}", u8::from(*b)),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                format!("i{i}")
            } else if let Some(u) = n.as_u64() {
                format!("i{u}")
            } else {
                let f = n.as_f64().unwrap_or(f64::NAN);
                if f.fract() == 0.0 && f.abs() < 9.2e18 {
                    format!("i{}", f as i64)
                } else {
                    format!("f{}", f.to_bits())
                }
            }
        }
        Value::String(s) => format!("s{s}"),
        _ => return Err(Error::raised("TypeError")),
    })
}

/// A tuple's identity.
pub fn pair_key(a: &Value, b: &Value) -> Result<String, Error> {
    Ok(format!("{:?}", (key(a)?, key(b)?)))
}

/// A Python set in insertion order (iteration order only matters where Python's would not).
#[derive(Default, Clone)]
pub struct Set {
    keys: Vec<String>,
    pub values: Vec<Value>,
}

impl Set {
    pub fn add(&mut self, k: String, v: Value) {
        if !self.keys.contains(&k) {
            self.keys.push(k);
            self.values.push(v);
        }
    }

    pub fn has(&self, k: &str) -> bool {
        self.keys.iter().any(|x| x == k)
    }

    pub fn len(&self) -> usize {
        self.keys.len()
    }

    pub fn is_empty(&self) -> bool {
        self.keys.is_empty()
    }

    pub fn iter(&self) -> impl Iterator<Item = (&String, &Value)> {
        self.keys.iter().zip(&self.values)
    }
}

/// `sorted(values)`: stable, TypeError where Python cannot order two values.
pub fn sorted(values: Vec<Value>) -> Result<Vec<Value>, Error> {
    let mut failed = false;
    let mut out: Vec<Value> = Vec::with_capacity(values.len());
    for v in values {
        // Binary insertion after equal elements keeps the sort stable.
        let (mut lo, mut hi) = (0, out.len());
        while lo < hi {
            let mid = (lo + hi) / 2;
            match py::cmp(&v, &out[mid]) {
                Some(std::cmp::Ordering::Less) => hi = mid,
                Some(_) => lo = mid + 1,
                None => {
                    failed = true;
                    lo = mid + 1;
                }
            }
        }
        out.insert(lo, v);
    }
    if failed {
        return Err(Error::raised("TypeError"));
    }
    Ok(out)
}

/// `(x.get("app") or {}).get("id")`.
pub fn app_id(x: &Value) -> Result<Value, Error> {
    let app = get(x, "app")?;
    if !truthy(app) {
        return Ok(Value::Null);
    }
    Ok(get(app, "id")?.clone())
}

/// `x in (a, b, ...)` by equality.
fn one_of(x: &Value, options: &[&str]) -> bool {
    x.as_str().is_some_and(|s| options.contains(&s))
}

/// `s` matches `[0-9a-f]{n}` exactly.
pub fn hex(v: &Value, n: usize) -> bool {
    v.as_str().is_some_and(|s| {
        s.len() == n
            && s.bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    })
}

// ---- GitHub requests ------------------------------------------------------------------------

/// Canned replies for unit tests, in place of `github_app.api`, as `vectors/gen_github_actions.py`
/// gives them to Python: a missing reply is `github_unreachable`.
#[cfg(test)]
pub mod fake {
    use serde_json::Value;
    use std::cell::RefCell;
    use std::collections::HashMap;

    thread_local! {
        pub static REPLIES: RefCell<HashMap<String, Vec<Value>>> = RefCell::new(HashMap::new());
        pub static CALLS: RefCell<Vec<Value>> = const { RefCell::new(Vec::new()) };
    }

    pub fn reply(
        method: &str,
        path: &str,
        permissions: &Value,
        body: Option<&Value>,
    ) -> Option<Value> {
        CALLS.with(|c| {
            c.borrow_mut().push(serde_json::json!([
                method,
                path,
                permissions,
                body.cloned().unwrap_or(Value::Null)
            ]))
        });
        REPLIES.with(|r| {
            let mut r = r.borrow_mut();
            let Some(queue) = r.get_mut(&format!("{method} {path}")) else {
                return Some(serde_json::json!({"error": "github_unreachable"}));
            };
            if queue.len() > 1 {
                Some(queue.remove(0))
            } else {
                queue.first().cloned()
            }
        })
    }
}

/// `github_app.api(c, app, method, path, permissions, body)`.
pub fn api(
    c: &mut Store,
    app: &Value,
    method: &str,
    path: &str,
    permissions: &Value,
    body: Option<&Value>,
) -> Result<Value, Error> {
    #[cfg(test)]
    if let Some(r) = fake::reply(method, path, permissions, body) {
        return match r.get("error") {
            Some(code) => Err(Error::new(code.as_str().unwrap_or_default(), "")),
            None => Ok(r["ok"].clone()),
        };
    }
    github_app::api(c, app, method, path, permissions, body)
}

pub fn get_api(c: &mut Store, app: &Value, path: &str, permission: &str) -> Result<Value, Error> {
    let mut wanted = Map::new();
    wanted.insert(permission.into(), json!("read"));
    api(c, app, "GET", path, &Value::Object(wanted), None)
}

/// Never base a decision on an incomplete or overlapping set of check results.
pub fn pages(
    c: &mut Store,
    app: &Value,
    path: &str,
    permission: &str,
    field: Option<&str>,
    limit: usize,
    timeline: bool,
) -> Result<Vec<Value>, Error> {
    let mut result: Vec<Value> = Vec::new();
    let mut total: Option<Value> = None;
    let sep = if path.contains('?') { "&" } else { "?" };
    for page in 1..=limit {
        let data = get_api(
            c,
            app,
            &format!("{path}{sep}per_page=100&page={page}"),
            permission,
        )?;
        if let Some(field) = field {
            if total.is_none() {
                total = Some(at(&data, "total_count")?.clone());
            }
            let t = total.as_ref().unwrap_or(&Value::Null);
            require(
                is_int(t) && eq(t, at(&data, "total_count")?),
                "github_incomplete",
                "",
            )?;
            if field == "statuses" {
                let want = format!("/commits/{}/status", py::str(at(&data, "sha")?));
                require(path == want, "github_check_head", "")?;
            }
        }
        let items = match field {
            Some(f) => at(&data, f)?.clone(),
            None => data.clone(),
        };
        let list = match &items {
            Value::Array(a) if a.len() <= 100 => a.clone(),
            _ => return Err(Error::new("github_page", "")),
        };
        let n = list.len();
        result.extend(list);
        if n < 100 {
            if field.is_some() {
                require(
                    eq(at(&data, "total_count")?, &json!(result.len())),
                    "github_incomplete",
                    "",
                )?;
            }
            if field.is_some() || (permission == "pull_requests" && !timeline) {
                let mut ids = Set::default();
                for x in &result {
                    let id = at(x, "id")?;
                    ids.add(key(id)?, id.clone());
                }
                require(ids.len() == result.len(), "github_incomplete", "")?;
            }
            return Ok(result);
        }
    }
    Err(Error::new("page_budget", ""))
}

pub fn commit(sha: &Value) -> Result<String, Error> {
    require(hex(sha, 40), "github_sha", "")?;
    Ok(text(sha)?.to_string())
}

pub fn pull(c: &mut Store, app: &Value, number: &Value) -> Result<Value, Error> {
    let pr = get_api(
        c,
        app,
        &format!("/pulls/{}", py::str(number)),
        "pull_requests",
    )?;
    let ok = eq(at(&pr, "number")?, number)
        && eq(
            at(at(at(&pr, "base")?, "repo")?, "id")?,
            at(app, "repository_id")?,
        );
    require(ok, "github_target", "")?;
    Ok(pr)
}

pub fn reported_name(name: &Value) -> Result<String, Error> {
    match super::signals::clean(name, 500) {
        Ok(s) => Ok(s),
        Err(e) if py::is_error(&e) => Ok(format!("[redacted check {}]", &hash(name)?[..12])),
        Err(e) => Err(e),
    }
}

/// Separate a result GitHub accepts from a successful run of the intended check.
pub fn check_evidence(
    app: &Value,
    required: &Set,
    runs: &[Value],
    statuses: &[Value],
) -> Result<Map<String, Value>, Error> {
    let mut by_source: Vec<(String, Vec<bool>)> = Vec::new();
    let mut green = Set::default();
    for x in statuses {
        if at(x, "state")? == "success" {
            let context = at(x, "context")?;
            green.add(key(context)?, context.clone());
        }
    }
    let mut successful = Set::default();
    for job in runs {
        let source = app_id(job)?;
        require(
            source.is_null() || positive(&source),
            "github_check_source",
            "",
        )?;
        let name = at(job, "name")?;
        let ok = at(job, "status")? == "completed" && at(job, "conclusion")? == "success";
        let k = pair_key(name, &source)?;
        match by_source.iter_mut().find(|(x, _)| *x == k) {
            Some((_, list)) => list.push(ok),
            None => by_source.push((k.clone(), vec![ok])),
        }
        if ok {
            successful.add(k, json!([name, source]));
            green.add(key(name)?, name.clone());
        }
    }
    // If GitHub requires specific checks, an unrelated successful job is not evidence for them.
    // Classic protection duplicates some app-bound names as unqualified contexts.
    let mut pinned = Set::default();
    let mut pinned_names = Set::default();
    let mut names = Set::default();
    for (k, pair) in required.iter() {
        let (name, source) = (&pair[0], &pair[1]);
        names.add(key(name)?, name.clone());
        if !(source.is_null() || eq(source, &json!(-1))) {
            pinned.add(k.clone(), pair.clone());
            pinned_names.add(key(name)?, name.clone());
        }
    }
    let positive_evidence = if required.is_empty() {
        !green.is_empty()
    } else {
        successful.iter().any(|(k, _)| pinned.has(k))
            || green
                .iter()
                .any(|(k, _)| names.has(k) && !pinned_names.has(k))
    };
    // A pinned result must be unambiguous. Same-name statuses and other apps cannot fill it.
    let empty = json!({});
    let policy = github_app::required_success(get_or(app, "required_success", &empty)?)?;
    let mut unproven = Vec::new();
    for (name, source) in items(&policy)? {
        let k = pair_key(&json!(name), source)?;
        let proven = by_source
            .iter()
            .find(|(x, _)| *x == k)
            .is_some_and(|(_, list)| list == &[true]);
        if !proven {
            unproven.push(json!(name));
        }
    }
    let reported = |outcome: &str| -> Result<Vec<Value>, Error> {
        let mut seen = Set::default();
        for x in runs {
            if at(x, "conclusion")? == outcome {
                let shown = reported_name(at(x, "name")?)?;
                seen.add(format!("s{shown}"), json!(shown));
            }
        }
        sorted(seen.values)
    };
    let mut out = Map::new();
    out.insert("positive".into(), json!(positive_evidence));
    out.insert("required_success".into(), policy.clone());
    out.insert("unproven".into(), json!(sorted(unproven)?));
    out.insert("skipped".into(), json!(reported("skipped")?));
    out.insert("neutral".into(), json!(reported("neutral")?));
    Ok(out)
}

/// `[1-9][0-9]{0,18}`.
fn number_text(s: &str) -> bool {
    let b = s.as_bytes();
    (1..=19).contains(&b.len())
        && (b'1'..=b'9').contains(&b[0])
        && b[1..].iter().all(u8::is_ascii_digit)
}

/// Resolve only a GitHub job in this binding. Never request a provider-supplied URL.
pub fn job_proof(
    c: &mut Store,
    app: &Value,
    head: &str,
    run: &Value,
    steps: &Value,
) -> Result<Option<Value>, Error> {
    let repo = text(at(app, "repository")?)?.to_string();
    let url = get(run, "details_url")?.clone();
    let matched = url.as_str().and_then(|u| {
        let rest = u.strip_prefix(&format!("https://github.com/{repo}/actions/runs/"))?;
        let (workflow, ident) = rest.split_once("/job/")?;
        (number_text(workflow) && number_text(ident))
            .then(|| (workflow.to_string(), ident.to_string()))
    });
    let Some((workflow, ident)) = matched else {
        return Ok(None);
    };
    let fine = get(at(run, "app")?, "slug")? == "github-actions"
        && is_int(at(run, "id")?)
        && py::lt(&json!(0), at(run, "id")?)?
        && at(run, "head_sha")? == head;
    if !fine {
        return Ok(None);
    }
    let workflow: u64 = workflow.parse().map_err(|_| Error::raised("ValueError"))?;
    let ident: u64 = ident.parse().map_err(|_| Error::raised("ValueError"))?;
    let job = get_api(c, app, &format!("/actions/jobs/{ident}"), "actions")?;
    let run_id = py::str(at(run, "id")?);
    let ok = job.is_object() && {
        let int_eq = |k: &str, want: u64| {
            let v = &job[k];
            is_int(v) && v.as_u64() == Some(want)
        };
        int_eq("id", ident)
            && int_eq("run_id", workflow)
            && is_int(&job["run_attempt"])
            && job["run_attempt"].as_f64().is_some_and(|f| f > 0.0)
            && eq(get(&job, "name")?, at(run, "name")?)
            && get(&job, "html_url")? == &url
            && get(&job, "check_run_url")?
                == &json!(format!(
                    "https://api.github.com/repos/{repo}/check-runs/{run_id}"
                ))
            && get(&job, "head_sha")? == head
            && get(&job, "status")? == "completed"
            && get(&job, "conclusion")? == "success"
            && get(&job, "steps")?.is_array()
    };
    if !ok {
        return Ok(None);
    }
    // Ignore unrelated steps and all free-form output. A duplicated number or
    // required name makes the result ambiguous, even when both entries are green.
    let mut found = Map::new();
    let mut numbers = Set::default();
    for item in job["steps"].as_array().into_iter().flatten() {
        let number = item.get("number");
        let ok = item.is_object()
            && number.is_some_and(|n| is_int(n) && n.as_f64().is_some_and(|f| f > 0.0))
            && !numbers.has(&key(number.unwrap_or(&Value::Null))?);
        if !ok {
            return Ok(None);
        }
        let number = number.unwrap_or(&Value::Null).clone();
        numbers.add(key(&number)?, number.clone());
        let name = get(item, "name")?;
        if py::within(steps, name)? {
            let shown = text(name)?.to_string();
            if found.contains_key(&shown)
                || get(item, "status")? != "completed"
                || get(item, "conclusion")? != "success"
            {
                return Ok(None);
            }
            found.insert(shown, number);
        }
    }
    let wanted = py::iterate(steps)?.len();
    if found.len() != wanted {
        return Ok(None);
    }
    Ok(Some(json!({
        "check": at(run, "id")?, "job": ident, "run": workflow, "attempt": job["run_attempt"],
        "numbers": found,
    })))
}

pub fn check_steps(
    c: &mut Store,
    app: &Value,
    head: &str,
    runs: &[Value],
    facts: &mut Map<String, Value>,
) -> Result<(), Error> {
    let empty = json!({});
    let protection = facts
        .get("required_success")
        .cloned()
        .unwrap_or(Value::Null);
    let policy = github_app::required_steps(get_or(app, "required_steps", &empty)?, &protection)?;
    if !truthy(&policy) {
        return Ok(());
    }
    let mut unproven = facts.get("unproven").cloned().unwrap_or(json!([]));
    let mut proofs = Map::new();
    for (name, steps) in items(&policy)? {
        let shown = json!(name);
        if py::within(&unproven, &shown)? {
            continue;
        }
        let source = at(&protection, name)?;
        let mut matches = Vec::new();
        for r in runs {
            if at(r, "name")? == name.as_str() && eq(&app_id(r)?, source) {
                matches.push(r);
                if matches.len() > 1 {
                    break;
                }
            }
        }
        if matches.len() != 1 {
            return Err(Error::raised("ValueError"));
        }
        match job_proof(c, app, head, matches[0], steps)? {
            None => {
                if let Value::Array(a) = &mut unproven {
                    a.push(shown);
                }
            }
            Some(proof) => {
                proofs.insert(name.clone(), proof);
            }
        }
    }
    let unproven = sorted(py::iterate(&unproven)?)?;
    facts.insert("required_steps".into(), policy);
    facts.insert("step_proofs".into(), Value::Object(proofs));
    facts.insert("unproven".into(), json!(unproven));
    Ok(())
}

pub fn checks(c: &mut Store, app: &Value, pr: &Value) -> Result<Value, Error> {
    let head = commit(at(at(pr, "head")?, "sha")?)?;
    let base = commit(at(at(pr, "base")?, "sha")?)?;
    let base_ref = at(at(pr, "base")?, "ref")?;
    let branch = github_app::quote(text(base_ref)?);
    let target = get_api(c, app, &format!("/branches/{branch}"), "contents")?;
    require(
        eq(at(&target, "name")?, base_ref) && at(at(&target, "commit")?, "sha")? == base.as_str(),
        "stale_base",
        "",
    )?;
    let runs = pages(
        c,
        app,
        &format!("/commits/{head}/check-runs?filter=latest"),
        "checks",
        Some("check_runs"),
        100,
        false,
    )?;
    let statuses = pages(
        c,
        app,
        &format!("/commits/{head}/status"),
        "statuses",
        Some("statuses"),
        100,
        false,
    )?;
    let reviews = pages(
        c,
        app,
        &format!("/pulls/{}/reviews", py::str(at(pr, "number")?)),
        "pull_requests",
        None,
        100,
        false,
    )?;
    let rules = pages(
        c,
        app,
        &format!("/rules/branches/{branch}"),
        "contents",
        None,
        100,
        false,
    )?;
    let empty = json!({});
    let protection = get(&target, "protection")?;
    let protection = if truthy(protection) {
        protection
    } else {
        &empty
    };
    let classic = get(protection, "required_status_checks")?;
    let classic = if truthy(classic) { classic } else { &empty };
    let mut required = Set::default();
    let none = json!([]);
    let contexts = get(classic, "contexts")?;
    for name in py::iterate(if truthy(contexts) { contexts } else { &none })? {
        required.add(pair_key(&name, &Value::Null)?, json!([name, null]));
    }
    let listed = get(classic, "checks")?;
    for x in py::iterate(if truthy(listed) { listed } else { &none })? {
        let (name, source) = (at(&x, "context")?, get(&x, "app_id")?);
        required.add(pair_key(name, source)?, json!([name, source]));
    }
    let mut minimum = json!(0);
    for rule in &rules {
        if at(rule, "type")? == "required_status_checks" {
            for x in py::iterate(at(at(rule, "parameters")?, "required_status_checks")?)? {
                let (name, source) = (at(&x, "context")?, get(&x, "integration_id")?);
                required.add(pair_key(name, source)?, json!([name, source]));
            }
        }
        if at(rule, "type")? == "pull_request" {
            let zero = json!(0);
            let count = get_or(
                at(rule, "parameters")?,
                "required_approving_review_count",
                &zero,
            )?;
            if py::lt(&minimum, count)? {
                minimum = count.clone();
            }
        }
    }
    let mut decisions: Vec<(String, Value)> = Vec::new();
    for review in &reviews {
        let state = at(review, "state")?;
        if one_of(state, &["APPROVED", "CHANGES_REQUESTED", "DISMISSED"]) {
            let k = key(at(at(review, "user")?, "id")?)?;
            match decisions.iter_mut().find(|(x, _)| *x == k) {
                Some((_, v)) => *v = state.clone(),
                None => decisions.push((k, state.clone())),
            }
        }
    }
    for x in &runs {
        require(at(x, "head_sha")? == head.as_str(), "github_check_head", "")?;
    }
    let mut names = Set::default();
    for x in &runs {
        let n = at(x, "name")?;
        names.add(key(n)?, n.clone());
    }
    for x in &statuses {
        let n = at(x, "context")?;
        names.add(key(n)?, n.clone());
    }
    let mut sources = Set::default();
    for x in &runs {
        sources.add(pair_key(at(x, "name")?, &app_id(x)?)?, Value::Null);
    }
    // A named check from another App cannot stand in for an explicitly required integration.
    let mut missing = Set::default();
    for (k, pair) in required.iter() {
        let (name, source) = (&pair[0], &pair[1]);
        let absent = !names.has(&key(name)?)
            || (!(source.is_null() || eq(source, &json!(-1))) && !sources.has(k));
        if absent {
            missing.add(key(name)?, name.clone());
        }
    }
    let missing = sorted(missing.values)?;
    let mut blocked = Vec::new();
    for x in &runs {
        if at(x, "status")? != "completed"
            || !one_of(at(x, "conclusion")?, &["success", "neutral", "skipped"])
        {
            blocked.push(at(x, "name")?.clone());
        }
    }
    for x in &statuses {
        if at(x, "state")? != "success" {
            blocked.push(at(x, "context")?.clone());
        }
    }
    let mut facts = check_evidence(app, &required, &runs, &statuses)?;
    check_steps(c, app, &head, &runs, &mut facts)?;
    let approvals = decisions.iter().filter(|(_, v)| v == "APPROVED").count();
    let changes_requested = decisions.iter().any(|(_, v)| v == "CHANGES_REQUESTED");
    let ready = at(pr, "state")? == "open"
        && at(pr, "draft")? == &json!(false)
        && at(pr, "merged")? == &json!(false)
        && at(pr, "mergeable")? == &json!(true)
        && at(pr, "mergeable_state")? == "clean"
        && at(&target, "protected")? == &json!(true)
        && truthy(&facts["positive"])
        && !truthy(&facts["unproven"])
        && blocked.is_empty()
        && missing.is_empty()
        && py::le(&minimum, &json!(approvals))?
        && !changes_requested;
    // Bind the review to run identities too. A replaced green result requires fresh approval.
    let mut run_rows = Vec::new();
    for x in &runs {
        run_rows.push(json!([
            at(x, "id")?,
            at(x, "name")?,
            at(x, "status")?,
            at(x, "conclusion")?,
            app_id(x)?
        ]));
    }
    let mut status_rows = Vec::new();
    for x in &statuses {
        status_rows.push(json!([at(x, "id")?, at(x, "context")?, at(x, "state")?]));
    }
    let mut review_rows = Vec::new();
    for x in &reviews {
        review_rows.push(json!([at(x, "id")?, at(x, "state")?]));
    }
    let mut evidence = hash(&json!([
        sorted(run_rows)?,
        sorted(status_rows)?,
        review_rows,
        rules,
        get(&target, "protection")?,
        facts["required_success"],
    ]))?;
    if facts.contains_key("step_proofs") {
        evidence = hash(&json!([
            evidence,
            facts["required_steps"],
            facts["step_proofs"]
        ]))?;
    }
    let mut shown_missing = Vec::new();
    for n in &missing {
        shown_missing.push(json!(reported_name(n)?));
    }
    let mut shown_blocked = Vec::new();
    for n in &blocked {
        shown_blocked.push(json!(reported_name(n)?));
    }
    let mut out = Map::new();
    for (k, v) in [
        ("number", at(pr, "number")?.clone()),
        ("repository", at(app, "repository")?.clone()),
        ("head", json!(head)),
        ("base", json!(base)),
        ("branch", base_ref.clone()),
        ("protected", at(&target, "protected")?.clone()),
        ("mergeable_state", at(pr, "mergeable_state")?.clone()),
        ("checks", json!(runs.len())),
        ("statuses", json!(statuses.len())),
        ("approvals", json!(approvals)),
        ("required_approvals", minimum),
        ("changes_requested", json!(changes_requested)),
        ("checks_sha256", json!(evidence)),
        ("ready", json!(ready)),
        ("missing", json!(shown_missing)),
        ("blocked", json!(shown_blocked)),
    ] {
        out.insert(k.into(), v);
    }
    for (k, v) in facts {
        // `dict(..., **facts)` raises for a repeated keyword.
        require(!out.contains_key(&k), "", "").map_err(|_| Error::raised("TypeError"))?;
        out.insert(k, v);
    }
    Ok(Value::Object(out))
}

/// An explicit observation cannot alter the PR, its reviews or its merge gate.
pub fn observe(c: &mut Store, app: &Value, number: &Value, record: &Value) -> Result<Value, Error> {
    require(record.is_boolean(), "github_arguments", "")?;
    let pr = pull(c, app, number)?;
    let sha = commit(at(at(&pr, "head")?, "sha")?)?;
    // Timeline entries include commits without event IDs. Validate the timing
    // transitions in the reducer instead of treating commit SHAs as review IDs.
    let n = py::str(number);
    let timeline = pages(
        c,
        app,
        &format!("/issues/{n}/timeline"),
        "pull_requests",
        None,
        5,
        true,
    )?;
    let reviews = pages(
        c,
        app,
        &format!("/pulls/{n}/reviews"),
        "pull_requests",
        None,
        5,
        false,
    )?;
    let jobs = pages(
        c,
        app,
        &format!("/commits/{sha}/check-runs?filter=latest"),
        "checks",
        Some("check_runs"),
        5,
        false,
    )?;
    let again = pull(c, app, number)?;
    require(
        at(at(&again, "head")?, "sha")? == sha.as_str()
            && eq(at(&again, "id")?, at(&pr, "id")?)
            && eq(at(&again, "updated_at")?, at(&pr, "updated_at")?),
        "github_changed",
        "",
    )?;
    let (events, info) = metric_ci::review(
        at(app, "project")?,
        at(app, "repository_id")?,
        &pr,
        &timeline,
        &reviews,
        &jobs,
    )?;
    let mut complete = !truthy(at(&info, "incomplete")?);
    if complete {
        for e in &events {
            if at(e, "amount")?.is_null() {
                complete = false;
                break;
            }
        }
    }
    let mut result = with(
        &info,
        json!({"recorded": false, "complete": complete, "events": events.len()}),
    )?;
    if record == &json!(true) {
        let project = text(at(app, "project")?)?.to_string();
        let events =
            metrics::review_snapshot(c, &project, at(app, "repository_id")?, number, &events)?;
        let mut batches: Vec<Vec<Value>> = events.chunks(500).map(<[Value]>::to_vec).collect();
        if batches.is_empty() {
            batches.push(Vec::new());
        }
        let count = batches.len();
        let mut receipts = Vec::new();
        for (i, batch) in batches.into_iter().enumerate() {
            let feed = format!(
                "pr-{}-{}",
                py::str(at(app, "repository_id")?),
                py::str(number)
            );
            receipts.push(crate::call(
                c,
                "metrics.record",
                &json!({"project": at(app, "project")?, "source": "github-review", "feed": feed,
                        "events": batch, "complete": complete && i == count - 1}),
            )?);
        }
        result.insert("recorded".into(), json!(true));
        result.insert("receipts".into(), json!(receipts));
    }
    Ok(Value::Object(result))
}

/// `delivery.preflight(c, cand, review=...)`: ticket, project, _, manifest, _, key.
fn delivery_preflight(
    _c: &mut Store,
    _candidate: &Value,
    _review: bool,
) -> Result<[Value; 6], Error> {
    Err(crate::pending("delivery.preflight"))
}

/// `delivery.report(c, candidate, key)`.
fn delivery_report(_c: &mut Store, _candidate: &Value, _key: &Value) -> Result<Value, Error> {
    Err(crate::pending("delivery.report"))
}

/// `code_review.gate(c, project, cand)`.
fn code_review_gate(_c: &mut Store, _project: &Value, _candidate: &Value) -> Result<Value, Error> {
    Err(crate::pending("code_review.gate"))
}

/// `delivery_baseline.for_merge(c, project, candidate, manifest, remote, baseline)`.
fn delivery_baseline_for_merge(
    _c: &mut Store,
    _project: &Value,
    _candidate: &Value,
    _manifest: &Value,
    _remote: &Value,
    _baseline: &Value,
) -> Result<Value, Error> {
    Err(crate::pending("delivery_baseline.for_merge"))
}

/// `ticket_refinement.fingerprint(t)`.
fn ticket_fingerprint(_t: &Value) -> Result<Value, Error> {
    Err(crate::pending("ticket_refinement.fingerprint"))
}

/// `work.finish(c, slot, state, why, **fields)`.
fn work_finish(
    _c: &mut Store,
    _slot: &Value,
    _state: &str,
    _why: &str,
    _fields: Value,
) -> Result<Value, Error> {
    Err(crate::pending("work.finish"))
}

/// `work.transition(c, t, state, why, **fields)`.
fn work_transition(
    _c: &mut Store,
    _t: &Value,
    _state: &str,
    _why: &str,
    _fields: Value,
) -> Result<Value, Error> {
    Err(crate::pending("work.transition"))
}

/// Bind both branches to the same installation and recheck the exact verified candidate.
pub fn published(c: &mut Store, app: &Value, pr: &Value, baseline: &Value) -> Result<Value, Error> {
    let head_repo = at(at(pr, "head")?, "repo")?;
    let ok = truthy(head_repo)
        && eq(at(head_repo, "id")?, at(app, "repository_id")?)
        && eq(at(at(pr, "base")?, "ref")?, at(app, "branch")?);
    require(ok, "github_target", "")?;
    let remote = c.need_value("git_remote", at(app, "id")?)?;
    let ok = eq(get(&remote, "github_app")?, at(app, "id")?)
        && truthy(get(&remote, "enabled")?)
        && eq(at(&remote, "project")?, at(app, "project")?)
        && eq(at(&remote, "repo")?, at(app, "repo")?)
        && at(&remote, "url")?
            == &json!(format!(
                "https://github.com/{}.git",
                text(at(app, "repository")?)?
            ))
        && py::within(at(&remote, "actions")?, &json!("publish"))?;
    require(ok, "github_remote", "")?;
    let head = at(at(pr, "head")?, "sha")?.clone();
    let reference = format!("refs/heads/{}", text(at(at(pr, "head")?, "ref")?)?);
    let eid = hash(&json!([
        c.instance,
        at(&remote, "id")?,
        at(&remote, "rev")?,
        reference,
        head
    ]))?;
    let effect = c.need("git_effect", &eid)?;
    let candidate = c.need_value("candidate", at(&effect, "candidate")?)?;
    let repo = text(at(app, "repo")?)?;
    let ok = eq(get(&effect, "remote")?, at(&remote, "id")?)
        && at(&effect, "state")? == "confirmed"
        && at(&effect, "ref")? == reference.as_str()
        && at(&effect, "ref")?
            == &json!(format!(
                "refs/heads/agent/{}",
                knowledge::safe(at(&effect, "ticket")?)?
            ))
        && eq(at(&effect, "ticket")?, at(&candidate, "ticket")?)
        && eq(at(&candidate, "project")?, at(app, "project")?)
        && eq(&head, at(&effect, "sha")?)
        && eq(at(&effect, "sha")?, at(&effect, "receipt")?)
        && eq(at(&effect, "receipt")?, at(at(&candidate, "pins")?, repo)?)
        && eq(
            at(at(&candidate, "bases")?, repo)?,
            at(at(pr, "base")?, "sha")?,
        );
    require(ok, "github_publication", "")?;
    let [ticket, project, _, manifest, _, key] =
        delivery_preflight(c, &candidate, !baseline.is_null())?;
    require(
        !truthy(get(&ticket, "review_target")?),
        "git_review_only",
        "",
    )?;
    let proof = delivery_report(c, at(&candidate, "id")?, &key)?;
    require(
        eq(at(&proof, "run")?, at(&effect, "proof")?) && !truthy(get(&proof, "pending_prd")?),
        "proof_required",
        "",
    )?;
    let gate = code_review_gate(c, &project, &candidate)?;
    let mut verified = Map::new();
    verified.insert("ticket".into(), at(&effect, "ticket")?.clone());
    verified.insert("proof".into(), at(&effect, "proof")?.clone());
    verified.insert("publication".into(), json!(eid));
    for (k, v) in items(&gate)? {
        require(!verified.contains_key(k), "", "").map_err(|_| Error::raised("TypeError"))?;
        verified.insert(k.clone(), v.clone());
    }
    if at(&ticket, "state")? == "integrating"
        && eq(get(&ticket, "candidate")?, at(&candidate, "id")?)
    {
        verified.insert(
            "handoff".into(),
            json!({"attempt": at(&candidate, "attempt")?, "candidate": at(&candidate, "id")?,
                   "acceptance": at(&manifest, "acceptance")?, "ticket": at(&ticket, "id")?}),
        );
    }
    if !baseline.is_null() {
        let upstream =
            delivery_baseline_for_merge(c, &project, &candidate, &manifest, &remote, baseline)?;
        verified.insert("upstream".into(), upstream);
    }
    Ok(Value::Object(verified))
}

pub fn issue(c: &mut Store, app: &Value, number: &Value) -> Result<Value, Error> {
    let item = get_api(c, app, &format!("/issues/{}", py::str(number)), "issues")?;
    let ok = item.is_object()
        && is_int(get(&item, "number")?)
        && eq(at(&item, "number")?, number)
        && !item
            .as_object()
            .is_some_and(|m| m.contains_key("pull_request"))
        && get(&item, "repository_url")?
            == &json!(format!(
                "https://api.github.com/repos/{}",
                text(at(app, "repository")?)?
            ));
    require(ok, "github_target", "")?;
    if truthy(get(app, "label")?) {
        let labels = get(&item, "labels")?;
        let ok = match labels {
            Value::Array(list) => {
                list.iter()
                    .all(|x| x.is_object() && get(x, "name").is_ok_and(Value::is_string))
                    && {
                        let wanted = crate::pylib::casefold::casefold(text(at(app, "label")?)?);
                        list.iter().any(|x| {
                            x["name"]
                                .as_str()
                                .is_some_and(|n| crate::pylib::casefold::casefold(n) == wanted)
                        })
                    }
            }
            _ => false,
        };
        require(ok, "github_label", "")?;
    }
    Ok(item)
}

/// `re.search(r"github_pat_|gh[osru]_", value)`.
fn token_like(value: &str) -> bool {
    value.contains("github_pat_")
        || ["gho_", "ghs_", "ghr_", "ghu_"]
            .iter()
            .any(|p| value.contains(p))
}

pub fn public_text(value: &Value) -> Result<(), Error> {
    super::signals::clean(value, 5000)?;
    let s = text(value)?;
    require(
        !delivery_checks::SECRET.is_match(s.as_bytes()) && !token_like(s),
        "sensitive",
        "",
    )
}

pub fn edit(item: &Value, changes: &Value) -> Result<Value, Error> {
    let open = json!("open");
    let ok = match changes {
        Value::Object(m) => {
            !m.is_empty()
                && m.keys()
                    .all(|k| matches!(k.as_str(), "title" | "body" | "state"))
                && one_of(get_or(changes, "state", &open)?, &["open", "closed"])
        }
        _ => false,
    };
    require(ok, "github_changes", "")?;
    let m = items(changes)?;
    for field in ["title", "body"] {
        if let Some(value) = m.get(field) {
            public_text(value)?;
            if field == "title" {
                let s = text(value)?;
                let ok =
                    !py::strip(s).is_empty() && py::len(s) <= 500 && py::splitlines(s).len() == 1;
                require(ok, "github_title", "")?;
            }
        }
    }
    let mut differs = false;
    for (k, v) in m {
        if !eq(at(item, k)?, v) {
            differs = true;
            break;
        }
    }
    require(differs, "unchanged", "")?;
    let mut fields: Vec<Value> = m.keys().map(|k| json!(k)).collect();
    fields = sorted(fields)?;
    Ok(json!({
        "revision": at(item, "updated_at")?,
        "before": hash(&json!([at(item, "title")?, at(item, "body")?, at(item, "state")?]))?,
        "state": get_or(changes, "state", at(item, "state")?)?,
        "fields": fields,
        "changes_sha256": hash(changes)?,
    }))
}

pub fn comment_view(
    c: &mut Store,
    app: &Value,
    number: &Value,
    marker: &str,
) -> Result<(Value, Vec<Value>), Error> {
    let item = issue(c, app, number)?;
    let ok = is_int(get(&item, "id")?)
        && py::lt(&json!(0), at(&item, "id")?)?
        && is_int(at(&item, "number")?);
    require(ok, "github_target", "")?;
    let rows = pages(
        c,
        app,
        &format!("/issues/{}/comments", py::str(number)),
        "issues",
        None,
        100,
        false,
    )?;
    let mut ok = is_int(get(&item, "comments")?) && eq(at(&item, "comments")?, &json!(rows.len()));
    if ok {
        for r in &rows {
            let fine = r.is_object()
                && is_int(get(r, "id")?)
                && py::lt(&json!(0), &r["id"])?
                && get(r, "body")?.is_string();
            if !fine {
                ok = false;
                break;
            }
        }
    }
    if ok {
        let mut ids = Set::default();
        for r in &rows {
            ids.add(key(at(r, "id")?)?, Value::Null);
        }
        ok = ids.len() == rows.len();
    }
    require(ok, "github_incomplete", "")?;
    let mut matches = Vec::new();
    for r in rows {
        if text(at(&r, "body")?)?.contains(marker) {
            matches.push(r);
        }
    }
    Ok((item, matches))
}

/// One append per repository event. A missing response permits only readback.
pub fn comment(c: &mut Store, app: &Value, args: &Value, scope: &Value) -> Result<Value, Error> {
    let given = items(args)?;
    let ok = given.len() - usize::from(given.contains_key("approve")) == 4
        && ["id", "number", "key", "body"]
            .iter()
            .all(|k| given.contains_key(*k));
    require(ok, "github_arguments", "")?;
    let body = at(args, "body")?;
    let number = at(scope, "number")?.clone();
    public_text(body)?;
    let body_text = text(body)?.to_string();
    require(
        !py::strip(&body_text).is_empty()
            && !body_text.contains('\r')
            && !body_text.contains("mw-comment-"),
        "github_arguments",
        "",
    )?;
    let key = hash(&json!([
        "github.comment",
        at(app, "repository_id")?,
        knowledge::safe(at(args, "key")?)?
    ]))?;
    let marker = format!("mw-comment-{key}");
    let payload = json!({"body": format!("{body_text}\n\n{marker}")});
    let intent = hash(&json!([scope, payload]))?;
    let prior = c.get("github_effect", &key)?;
    let approval = get(args, "approve")?.clone();
    let prior = match prior.filter(truthy) {
        Some(prior) => {
            require(
                eq(at(&prior, "intent")?, &json!(intent)),
                "effect_conflict",
                "",
            )?;
            require(
                approval.is_null() || eq(&approval, at(&prior, "approval")?),
                "github_approval",
                "",
            )?;
            if at(&prior, "state")? == "confirmed" || approval.is_null() {
                return Ok(prior);
            }
            prior
        }
        None => {
            let plan = |c: &mut Store| -> Result<Value, Error> {
                let (item, matches) = comment_view(c, app, &number, &marker)?;
                require(matches.is_empty(), "github_existing_comment", "")?;
                require(
                    at(&item, "state")? == "open" && at(&item, "locked")? == &json!(false),
                    "github_closed",
                    "",
                )?;
                Ok(json!({
                    "scope": scope, "item": at(&item, "id")?, "key": key,
                    "body_sha256": hash(&json!(body_text))?,
                    "before": hash(&json!([at(&item, "title")?, at(&item, "body")?,
                                           at(&item, "updated_at")?, at(&item, "comments")?]))?,
                }))
            };
            let preview = plan(c)?;
            if approval.is_null() {
                let sha = hash(&preview)?;
                return Ok(Value::Object(with(&preview, json!({"plan_sha256": sha}))?));
            }
            require(
                eq(&approval, &json!(hash(&preview)?)),
                "github_approval",
                "",
            )?;
            let prior = c.put(
                "github_effect",
                &key,
                &with(
                    scope,
                    json!({"item": at(&preview, "item")?, "intent": intent, "approval": approval,
                           "state": "uncertain"}),
                )?,
                Some(0),
            )?;
            let checkpoint = |c: &mut Store, effect: &Value| -> Result<(), Error> {
                c.checkpoint()?;
                let ok = eq(&c.need_value("github_app", at(app, "id")?)?, app)
                    && eq(&c.need("github_effect", &key)?, effect);
                require(ok, "github_changed", "")
            };
            checkpoint(c, &prior)?;
            require(eq(&plan(c)?, &preview), "github_changed", "")?;
            let wanted = json!({"issues": "write"});
            let reply = api(
                c,
                app,
                "POST",
                &format!("/issues/{}/comments", py::str(&number)),
                &wanted,
                Some(&payload),
            )?;
            // A transport error leaves no acknowledgement. A returned but malformed
            // receipt is conflicting evidence, never equivalent to a lost reply.
            let received = match &reply {
                Value::Object(m) => m.get("id").cloned().unwrap_or(Value::Null),
                _ => Value::Null,
            };
            let acknowledged = if positive(&received) {
                received
            } else {
                Value::Null
            };
            let rev = at(&prior, "rev")?.as_i64();
            let prior = c.put(
                "github_effect",
                &key,
                &with(&prior, json!({"acknowledged": acknowledged}))?,
                rev,
            )?;
            checkpoint(c, &prior)?;
            prior
        }
    };
    confirm_comment(c, app, &prior, &payload)
}

pub fn confirm_comment(
    c: &mut Store,
    app: &Value,
    prior: &Value,
    payload: &Value,
) -> Result<Value, Error> {
    let key = text(at(prior, "id")?)?.to_string();
    let number = at(prior, "number")?.clone();
    let (item, matches) = comment_view(c, app, &number, &format!("mw-comment-{key}"))?;
    require(
        eq(at(&item, "id")?, at(prior, "item")?) && matches.len() == 1,
        "github_uncertain",
        "",
    )?;
    let row = &matches[0];
    let actor = get(row, "performed_via_github_app")?;
    let user = get(row, "user")?;
    let acknowledged = match prior.get("acknowledged") {
        None => true,
        Some(a) => eq(at(row, "id")?, a),
    };
    let ok = eq(at(row, "body")?, at(payload, "body")?)
        && acknowledged
        && get(row, "issue_url")?
            == &json!(format!(
                "{}/issues/{}",
                text(at(&item, "repository_url")?)?,
                py::str(&number)
            ))
        && actor.is_object()
        && is_int(get(actor, "id")?)
        && py::lt(&json!(0), &actor["id"])?
        && eq(&actor["id"], at(at(app, "github")?, "app_id")?)
        && user.is_object()
        && get(user, "type")? == "Bot";
    require(ok, "github_uncertain", "")?;
    let rev = at(prior, "rev")?.as_i64();
    c.put(
        "github_effect",
        &key,
        &with(
            prior,
            json!({"state": "confirmed", "receipt": {"comment": row["id"]}}),
        )?,
        rev,
    )
}

pub fn reconcile(
    c: &mut Store,
    app: &Value,
    effect: &Value,
    changes: &Value,
) -> Result<Value, Error> {
    let number = at(effect, "number")?.clone();
    let receipt = if at(effect, "operation")? == "github.issue" {
        let item = issue(c, app, &number)?;
        let mut ok = eq(at(&item, "id")?, at(effect, "item")?);
        if ok {
            for (k, v) in items(changes)? {
                if !eq(at(&item, k)?, v) {
                    ok = false;
                    break;
                }
            }
        }
        require(ok, "github_uncertain", "")?;
        json!({"revision": at(&item, "updated_at")?, "issue_state": at(&item, "state")?})
    } else {
        let item = pull(c, app, &number)?;
        let ok = eq(at(&item, "id")?, at(effect, "item")?)
            && at(&item, "merged")? == &json!(true)
            && at(&item, "state")? == "closed"
            && eq(at(at(&item, "head")?, "sha")?, at(effect, "head")?)
            && eq(at(at(&item, "base")?, "ref")?, at(app, "branch")?);
        require(ok, "github_uncertain", "")?;
        let receipt = json!({"commit": commit(at(&item, "merge_commit_sha")?)?});
        let handoff = get(effect, "handoff")?.clone();
        if truthy(&handoff) {
            // A late provider reply cannot settle a replacement attempt.
            let ticket = c.need_value("ticket", at(&handoff, "ticket")?)?;
            if eq(get(&ticket, "attempt")?, at(&handoff, "attempt")?)
                && eq(get(&ticket, "candidate")?, at(&handoff, "candidate")?)
                && at(&ticket, "state")? == "integrating"
            {
                let slot = c.need_value("attempt", at(&handoff, "attempt")?)?;
                work_finish(
                    c,
                    &slot,
                    "observing",
                    "external merge confirmed",
                    json!({"external_merge": at(effect, "id")?}),
                )?;
            }
        }
        receipt
    };
    c.put(
        "github_effect",
        text(at(effect, "id")?)?,
        &with(effect, json!({"state": "confirmed", "receipt": receipt}))?,
        None,
    )
}

/// Tie owner-observed production evidence to the exact GitHub merge. Never issue a release.
pub fn delivered(c: &mut Store, app: &Value, args: &Value) -> Result<Value, Error> {
    let given = items(args)?;
    let ok = given.len() == 5
        && ["id", "number", "merge", "service", "proof"]
            .iter()
            .all(|k| given.contains_key(*k))
        && hex(&args["merge"], 64)
        && hex(&args["proof"], 64);
    require(ok, "github_arguments", "")?;
    let effect = c.need("github_effect", text(&args["merge"])?)?;
    let ok = at(&effect, "operation")? == "github.merge"
        && at(&effect, "state")? == "confirmed"
        && eq(at(&effect, "app")?, at(app, "id")?)
        && eq(at(&effect, "repository_id")?, at(app, "repository_id")?)
        && eq(at(&effect, "number")?, &args["number"])
        && truthy(get(&effect, "handoff")?);
    require(ok, "github_publication", "")?;
    let handoff = at(&effect, "handoff")?.clone();
    let ticket = c.need_value("ticket", at(&handoff, "ticket")?)?;
    let sha = at(at(&effect, "receipt")?, "commit")?.clone();
    let service = knowledge::safe(&args["service"])?;
    let receipt = json!({"merge": at(&effect, "id")?, "commit": sha, "service": service,
                         "proof": args["proof"]});
    if eq(get(&ticket, "external_delivery")?, &receipt) && at(&ticket, "state")? == "completed" {
        return Ok(receipt);
    }
    let ok = eq(at(&ticket, "project")?, at(app, "project")?)
        && eq(get(&ticket, "external_merge")?, at(&effect, "id")?)
        && at(&ticket, "state")? == "observing"
        && !truthy(at(&ticket, "attempt")?)
        && !truthy(get(&ticket, "hold")?)
        && !truthy(get(&ticket, "dispute")?)
        && eq(at(&ticket, "candidate")?, at(&handoff, "candidate")?)
        && eq(&ticket_fingerprint(&ticket)?, at(&handoff, "acceptance")?);
    require(ok, "github_publication", "")?;
    let row_id = hash(&json!([at(app, "project")?, service, sha]))?;
    let row = c.get("metric_rollout", &row_id)?.unwrap_or(json!({}));
    let empty = json!({});
    let witness = get_or(&row, "input", &empty)?.clone();
    let ok = eq(get(&row, "proof")?, &args["proof"])
        && eq(&args["proof"], get(&witness, "proof")?)
        && get(&witness, "failed")? == &json!(false)
        && get(&witness, "environment")? == "production"
        && eq(get(&witness, "deployment")?, &sha)
        && py::le(at(&effect, "submitted")?, at(&witness, "deployed")?)?;
    require(ok, "delivery_evidence", "")?;
    work_transition(
        c,
        &ticket,
        "completed",
        "external production observed",
        json!({"external_delivery": receipt}),
    )?;
    Ok(receipt)
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    require(
        c.role == c.actor && c.actor == "owner" && OWNER.ops.contains(&op),
        "denied",
        "",
    )?;
    let action = match op {
        "github.report" | "github.reports" => "reports",
        "github.issue" | "github.comment" => "issues",
        "github.checks" | "github.observe" => "checks",
        "github.attempt" => "attempts",
        _ => "merge",
    };
    let app = c.need("github_app", &knowledge::safe(at(a, "id")?)?)?;
    require(
        truthy(at(&app, "enabled")?) && py::within(at(&app, "actions")?, &json!(action))?,
        "denied",
        "",
    )?;
    if action == "attempts" {
        return github_attempt::observe(c, &app, a);
    }
    if action == "reports" {
        return if op == "github.report" {
            github_reports::report(c, &app, a)
        } else {
            github_reports::pending(c, &app, a)
        };
    }
    if op == "github.delivery" {
        let number = get(a, "number")?;
        require(
            is_int(number) && py::lt(&json!(0), number)?,
            "github_arguments",
            "",
        )?;
        return delivered(c, &app, a);
    }
    let extra: &[&str] = match op {
        "github.comment" => &["key", "body", "approve"],
        "github.observe" => &["record"],
        _ => match action {
            "issues" => &["changes", "approve"],
            "checks" => &[],
            _ => &["method", "approve", "baseline"],
        },
    };
    let number = get(a, "number")?.clone();
    let ok = items(a)?
        .keys()
        .all(|k| k == "id" || k == "number" || extra.contains(&k.as_str()))
        && is_int(&number)
        && py::lt(&json!(0), &number)?;
    require(ok, "github_arguments", "")?;
    if op == "github.observe" {
        let no = json!(false);
        return observe(c, &app, &number, get_or(a, "record", &no)?);
    }
    if action == "checks" {
        let pr = pull(c, &app, &number)?;
        return checks(c, &app, &pr);
    }
    let changes = get(a, "changes")?.clone();
    let merge = json!("merge");
    let method = get_or(a, "method", &merge)?.clone();
    let mut scope = json!({
        "instance": c.instance, "app": at(&app, "id")?, "revision": at(&app, "rev")?,
        "repository": at(&app, "repository")?, "repository_id": at(&app, "repository_id")?,
        "operation": op, "number": number,
    });
    if op == "github.comment" {
        return comment(c, &app, a, &scope);
    }
    let baseline = get(a, "baseline")?.clone();
    if py::within(a, &json!("baseline"))? {
        let ok = baseline.as_str().is_some_and(|s| {
            s.len() == 32
                && s.bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        });
        require(ok, "upstream_baseline", "")?;
        scope["baseline"] = baseline.clone();
    }
    let intent = hash(&json!([scope, changes, method]))?;
    let approval = get(a, "approve")?.clone();
    if !approval.is_null() {
        require(hex(&approval, 64), "github_approval", "")?;
        if let Some(prior) = c.get("github_effect", text(&approval)?)?.filter(truthy) {
            require(
                eq(at(&prior, "intent")?, &json!(intent)),
                "effect_conflict",
                "",
            )?;
            return if at(&prior, "state")? == "confirmed" {
                Ok(prior)
            } else {
                reconcile(c, &app, &prior, &changes)
            };
        }
    }
    let (item, preview) = if action == "issues" {
        let item = issue(c, &app, &number)?;
        let preview = edit(&item, &changes)?;
        (item, preview)
    } else {
        require(
            one_of(&method, &["merge", "squash", "rebase"]),
            "github_method",
            "",
        )?;
        let item = pull(c, &app, &number)?;
        let preview = checks(c, &app, &item)?;
        require(truthy(at(&preview, "ready")?), "github_not_ready", "")?;
        let description = hash(&json!([at(&item, "title")?, get(&item, "body")?]))?;
        let verified = published(c, &app, &item, &baseline)?;
        let mut preview = with(
            &preview,
            json!({"method": method, "description_sha256": description}),
        )?;
        for (k, v) in items(&verified)? {
            // `preview.update(method=..., description_sha256=..., **verified)` refuses a repeated keyword.
            if k == "method" || k == "description_sha256" {
                return Err(Error::raised("TypeError"));
            }
            preview.insert(k.clone(), v.clone());
        }
        (item, Value::Object(preview))
    };
    let plan = json!({"scope": scope, "item": at(&item, "id")?, "action": preview});
    let plan_key = hash(&plan)?;
    if approval.is_null() {
        return Ok(Value::Object(with(
            &plan,
            json!({"plan_sha256": plan_key}),
        )?));
    }
    require(eq(&approval, &json!(plan_key)), "github_approval", "")?;
    // Commit intent before the first possible write. New requests after a lost
    // acknowledgement read back the target and never repeat the mutation.
    let mut pending = with(
        &scope,
        json!({"item": at(&item, "id")?, "intent": intent, "head": get(&preview, "head")?,
               "state": "uncertain"}),
    )?;
    if !baseline.is_null() {
        pending.insert("upstream".into(), at(&preview, "upstream")?.clone());
    }
    if let Some(handoff) = preview.get("handoff") {
        pending.insert("handoff".into(), handoff.clone());
        pending.insert("submitted".into(), json!(now()));
    }
    let effect = c.put("github_effect", &plan_key, &pending, Some(0))?;
    c.checkpoint()?;
    require(
        eq(&c.need_value("github_app", at(&app, "id")?)?, &app),
        "github_changed",
        "",
    )?;
    let n = py::str(&number);
    if action == "issues" {
        let fresh = issue(c, &app, &number)?;
        let ok = eq(at(&fresh, "id")?, at(&item, "id")?) && eq(&edit(&fresh, &changes)?, &preview);
        require(ok, "github_changed", "")?;
        api(
            c,
            &app,
            "PATCH",
            &format!("/issues/{n}"),
            &json!({"issues": "write"}),
            Some(&changes),
        )?;
    } else {
        let fresh = pull(c, &app, &number)?;
        let ok = eq(at(&fresh, "id")?, at(&item, "id")?)
            && at(&fresh, "state")? == "open"
            && at(&fresh, "draft")? == &json!(false)
            && at(&preview, "description_sha256")?
                == &json!(hash(&json!([at(&fresh, "title")?, get(&fresh, "body")?]))?)
            && at(&fresh, "mergeable")? == &json!(true)
            && at(&fresh, "mergeable_state")? == "clean"
            && eq(at(at(&fresh, "head")?, "sha")?, at(&preview, "head")?)
            && eq(at(at(&fresh, "base")?, "sha")?, at(&preview, "base")?);
        require(ok, "github_changed", "")?;
        let verified = published(c, &app, &fresh, &baseline)?;
        let mut same = true;
        for (k, v) in items(&verified)? {
            if !eq(at(&preview, k)?, v) {
                same = false;
                break;
            }
        }
        require(same, "github_changed", "")?;
        // A successful check or one of its steps can be replaced without a new commit.
        if !baseline.is_null() || truthy(at(&preview, "required_success")?) {
            let again = checks(c, &app, &fresh)?;
            let mut same = true;
            for (k, v) in items(&again)? {
                if !eq(at(&preview, k)?, v) {
                    same = false;
                    break;
                }
            }
            require(same, "github_changed", "")?;
        }
        api(
            c,
            &app,
            "PUT",
            &format!("/pulls/{n}/merge"),
            &json!({"contents": "write"}),
            Some(&json!({"sha": at(&preview, "head")?, "merge_method": method})),
        )?;
    }
    reconcile(c, &app, &effect, &changes)
}

/// `canonical(x)`, for messages and sizes.
pub fn canonical_text(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit;

    /// Every recorded case of `vectors/gen_github_actions.py`, against the same canned GitHub
    /// replies, including the exact sequence of requests made.
    #[test]
    fn matches_python_on_canned_replies() {
        let (_home, mut store) = testkit::store(&json!([]), &json!([]), &json!([]), 4);
        let c: &mut Store = &mut store;
        for case in testkit::vectors("github_actions") {
            fake::REPLIES.with(|r| {
                let mut r = r.borrow_mut();
                r.clear();
                for (k, v) in case["replies"].as_object().unwrap() {
                    r.insert(k.clone(), v.as_array().unwrap().clone());
                }
            });
            fake::CALLS.with(|x| x.borrow_mut().clear());
            let a = case["args"].as_array().unwrap();
            let got = match case["kind"].as_str().unwrap() {
                "checks" => checks(c, &a[0], &a[1]),
                "observe" => observe(c, &a[0], &a[1], &a[2]).map(|mut v| {
                    // The observation time is the clock's; Python's run was earlier.
                    if let Some(m) = v.as_object_mut()
                        && case["expect"]["ok"]["observed"].is_i64()
                    {
                        assert!(m["observed"].is_i64());
                        m.insert("observed".into(), case["expect"]["ok"]["observed"].clone());
                    }
                    v
                }),
                "pull" => pull(c, &a[0], &a[1]),
                "issue" => match a.get(1) {
                    Some(n) => issue(c, &a[0], n),
                    None => Err(Error::raised("TypeError")),
                },
                "comment_view" => comment_view(c, &a[0], &a[1], a[2].as_str().unwrap())
                    .map(|(item, rows)| json!([item, rows])),
                "edit" => edit(&a[0], &a[1]),
                "public_text" => public_text(&a[0]).map(|()| Value::Null),
                "reported_name" => reported_name(&a[0]).map(Value::from),
                "attempt" => github_attempt::observe(c, &a[0], &a[1]),
                "labels" => github_reports::labels(&a[0], &a[1]).map(Value::from),
                "issues" => {
                    github_reports::issues(c, &a[0], a[1].as_str().unwrap()).map(Value::from)
                }
                "acknowledgment" => github_reports::acknowledgment(&a[0], &a[1]),
                "confirm_comment" | "reconcile" => {
                    let (_home, mut stored) = testkit::store(&case["rows"], &json!([]), &json!([]), 4);
                    let got = if case["kind"] == "reconcile" {
                        reconcile(&mut stored, &a[0], &a[1], &a[2])
                    } else {
                        confirm_comment(&mut stored, &a[0], &a[1], &a[2])
                    };
                    // `updated` is the clock's; Python's run was earlier.
                    got.map(|mut v| {
                        if let Some(m) = v.as_object_mut()
                            && case["expect"]["ok"]["updated"].is_i64()
                        {
                            assert!(m["updated"].is_i64());
                            m.insert("updated".into(), case["expect"]["ok"]["updated"].clone());
                        }
                        v
                    })
                }
                other => panic!("{other}"),
            };
            let calls = fake::CALLS.with(|x| x.borrow().clone());
            testkit::check(&case, got);
            assert_eq!(json!(calls), case["calls"], "calls of {}", case["args"]);
        }
    }
}
