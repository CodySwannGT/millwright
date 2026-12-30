//! Port of `engine/delivery_cases.py`: link acceptance to named observations. Comparisons consume
//! receipts, never run code. Helper-only: `delivery`, `delivery_scope`, `delivery_baseline` and
//! `ticket_refinement` call it.
//!
//! `pin` binds each comparison to `sys.version` of the interpreter serving the engine; Rust asks
//! the same `python3` that `quality` asks (`quality::sys_version`), or hands the request to Python.

use super::{delivery_checks, execution, intent, quality};
use crate::py;
use mw_core::{digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, safe};
use rusqlite::OptionalExtension;
use serde_json::{Map, Value, json};

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn at(d: &Value, key: &str) -> Result<Value, Error> {
    py::at(d, key).cloned()
}

fn get(d: &Value, key: &str) -> Result<Value, Error> {
    Ok(py::get_opt(d, key)?.cloned().unwrap_or(Value::Null))
}

fn get_or(d: &Value, key: &str, default: Value) -> Result<Value, Error> {
    Ok(py::get_opt(d, key)?.cloned().unwrap_or(default))
}

/// `d.get(key)` with any hashable key: only string keys can be present in JSON.
fn get_value(d: &Value, key: &Value) -> Result<Value, Error> {
    let Value::Object(m) = d else {
        return Err(Error::raised("AttributeError"));
    };
    py::hashable(key)?;
    Ok(key
        .as_str()
        .and_then(|k| m.get(k))
        .cloned()
        .unwrap_or(Value::Null))
}

/// `len(x)`.
fn length(v: &Value) -> Result<usize, Error> {
    match v {
        Value::Array(a) => Ok(a.len()),
        Value::Object(m) => Ok(m.len()),
        Value::String(s) => Ok(py::len(s)),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `collections.Counter` over hashable values, compared with Python equality.
#[derive(Default)]
struct Counter(Vec<(Value, i64)>);

impl Counter {
    fn of(items: &Value) -> Result<Counter, Error> {
        let mut c = Counter::default();
        for x in py::iterate(items)? {
            c.add(x)?;
        }
        Ok(c)
    }

    fn add(&mut self, x: Value) -> Result<(), Error> {
        py::hashable(&x)?;
        match self.0.iter_mut().find(|(k, _)| py::eq(k, &x)) {
            Some((_, n)) => *n += 1,
            None => self.0.push((x, 1)),
        }
        Ok(())
    }

    fn get(&self, x: &Value) -> i64 {
        self.0
            .iter()
            .find(|(k, _)| py::eq(k, x))
            .map_or(0, |(_, n)| *n)
    }
}

/// `inventory(p, t)`: only names in the applicable protected configuration, never commands or
/// private logs.
pub fn inventory(p: &Value, t: &Value) -> Result<Value, Error> {
    let policy = at(p, "policy")?;
    let mut available = Map::new();
    for check in py::iterate(&get_or(&policy, "checks", json!([]))?)? {
        if intent::applicable(&policy, t, &check)? {
            let mut names = get(&check, "cases")?;
            let id = at(&check, "id")?;
            py::hashable(&id)?;
            let Value::String(id) = id else {
                return Err(Error::new(FALLBACK, "non-text check id"));
            };
            let valid = match &names {
                Value::Array(list) => list
                    .iter()
                    .all(|n| n.as_str().is_some_and(|s| !py::strip(s).is_empty())),
                _ => false,
            };
            if available.contains_key(&id) || !valid {
                names = json!([]);
            }
            available.insert(id, names);
        }
    }
    if py::truthy(&get(&policy, "product")?) {
        available.insert("product".into(), json!(["test_slot", "test_order"]));
    }
    Ok(Value::Object(available))
}

/// `pin(test, check, plan, policy, files)`: for opted-in checks only, bind every input other than
/// the declared implementation files. `files` holds `(name, mode, bytes)` as `{name: (mode, data)}`.
pub fn pin(
    test: &mut Value,
    check: &Value,
    plan: &Value,
    policy: &Value,
    files: &delivery_checks::Artifact,
) -> Result<(), Error> {
    let paths = get(check, "compare_paths")?;
    if check.get("compare_paths").is_none() {
        return Ok(());
    }
    let ok = match &paths {
        Value::Array(list) if !list.is_empty() => {
            let mut ok = true;
            for path in list {
                let Value::String(path) = path else {
                    ok = false;
                    break;
                };
                if !path.contains('/') {
                    ok = false;
                    break;
                }
                let head = path.split('/').next().unwrap_or_default();
                if !py::within(&at(plan, "pins")?, &json!(head))? {
                    ok = false;
                    break;
                }
                if path.split('/').any(|part| matches!(part, "" | "." | "..")) {
                    ok = false;
                    break;
                }
            }
            ok
        }
        _ => false,
    };
    mw_store::require(ok, "invalid_comparison_paths", "")?;
    let subject: Vec<&str> = paths
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .collect();
    let (mut selected, mut fixed) = (Map::new(), Map::new());
    for (name, mode, content) in files {
        let targets = if subject.contains(&name.as_str()) {
            &mut selected
        } else {
            &mut fixed
        };
        targets.insert(name.clone(), json!([mode, sha256_hex(content)]));
    }
    let execution = get_or(plan, "execution", json!({}))?;
    let Value::Object(execution) = execution else {
        return Err(Error::raised("AttributeError"));
    };
    let mut runtime = Map::new();
    for (k, v) in execution {
        if !matches!(k.as_str(), "ticket" | "ticket_version") {
            runtime.insert(k, v);
        }
    }
    let context = json!([
        fixed,
        check,
        policy,
        at(plan, "image")?,
        at(plan, "inputs")?,
        at(plan, "controls")?,
        quality::sys_version()?,
        runtime
    ]);
    let comparison = json!({
        "subject": dig(&Value::Object(selected))?,
        "context": dig(&context)?,
    });
    match test {
        Value::Object(m) => {
            m.insert("comparison".into(), comparison);
            Ok(())
        }
        _ => Err(Error::raised("TypeError")),
    }
}

/// `single(run, name)`: the one test of a check, or `{}`.
pub fn single(run: &Value, name: &Value) -> Result<Value, Error> {
    let mut matches = Vec::new();
    for test in py::iterate(&get_or(run, "tests", json!([]))?)? {
        if py::eq(&at(&test, "rule")?, name) {
            matches.push(test);
        }
    }
    Ok(if matches.len() == 1 {
        matches.remove(0)
    } else {
        json!({})
    })
}

/// `selectors(test)`: keep only unambiguous, registered selectors within this check. Values are
/// the full case identity, or `None` where two identities share the selector.
pub fn selectors(test: &Value) -> Result<Map<String, Value>, Error> {
    let expected = Counter::of(&get_or(test, "expected", json!([]))?)?;
    let unittest = py::eq(&get(test, "adapter")?, &json!("unittest"));
    let mut matches = Map::new();
    for identity in py::iterate(&get_or(test, "case_results", json!({}))?)? {
        let Value::String(identity) = identity else {
            return Err(Error::raised("AttributeError"));
        };
        let mut key = identity.clone();
        while !key.is_empty() {
            if expected.get(&json!(key)) == 1 {
                let value = if matches.contains_key(&key) {
                    Value::Null
                } else {
                    json!(identity)
                };
                matches.insert(key.clone(), value);
            }
            if !unittest {
                break;
            }
            key = match key.split_once('.') {
                Some((_, rest)) => rest.to_string(),
                None => String::new(),
            };
        }
    }
    Ok(matches)
}

/// `observe(run, link)`: retain only explicitly linked observations. Never return discovered names
/// or logs.
pub fn observe(run: &Value, link: &Value) -> Result<Vec<Value>, Error> {
    let rule = at(link, "check")?;
    let test = single(run, &rule)?;
    let results = get_or(&test, "case_results", json!({}))?;
    let passed = Counter::of(&get_or(&test, "passed_cases", json!([]))?)?;
    let matches = Value::Object(selectors(&test)?);
    let cases = py::iterate(&at(link, "cases")?)?;
    let mut counts = Counter::default();
    for name in &cases {
        counts.add(get_value(&matches, name)?)?;
    }
    let mut controls: Vec<(Value, Vec<Value>)> = Vec::new();
    for control in py::iterate(&get_or(&test, "controls", json!([]))?)? {
        let case = at(&control, "case")?;
        py::hashable(&case)?;
        match controls.iter_mut().find(|(k, _)| py::eq(k, &case)) {
            Some((_, list)) => list.push(control),
            None => controls.push((case, vec![control])),
        }
    }
    let mut items = Vec::new();
    for name in &cases {
        let mut case = get_value(&matches, name)?;
        if counts.get(&case) > 1 {
            case = Value::Null;
        }
        let mut state = match (&results, &case) {
            (Value::Object(m), Value::String(k)) if m.contains_key(k) => m[k].clone(),
            (Value::Object(_), _) => {
                py::hashable(&case)?;
                json!("unknown")
            }
            _ => return Err(Error::raised("AttributeError")),
        };
        if py::eq(&state, &json!("passed"))
            && py::eq(&get(&test, "state")?, &json!("passed"))
            && passed.get(&case) != 1
        {
            state = json!("unknown");
        }
        let mine: &[Value] = controls
            .iter()
            .find(|(k, _)| py::eq(k, &case))
            .map_or(&[], |(_, list)| list.as_slice());
        let control = if mine.len() == 1 {
            mine[0].clone()
        } else {
            json!({})
        };
        let mut outcome = get(&control, "outcome")?;
        let known = ["detected", "not_exercised", "survived", "runtime_error"]
            .iter()
            .any(|o| py::eq(&outcome, &json!(o)));
        let weak = py::eq(&outcome, &json!("detected")) && {
            let hits = get(&control, "hits")?;
            match &hits {
                Value::Number(n) if n.is_i64() || n.is_u64() => n.as_i64().is_some_and(|h| h < 1),
                _ => true,
            }
        };
        if !known || weak {
            outcome = json!("unknown");
        }
        let mut item = json!({
            "check": rule, "case": name, "state": state, "mutation": outcome,
            "regression": "unknown",
        });
        if py::truthy(&get(&test, "cached")?) {
            item["cached"] = json!(true);
            item["reused_from"] = at(&test, "reused_from")?;
        }
        items.push(item);
    }
    Ok(items)
}

/// `set(d.values())` deduplicated with Python equality.
fn value_set(d: &Value) -> Result<Vec<Value>, Error> {
    let Value::Object(m) = d else {
        return Err(Error::raised("AttributeError"));
    };
    let mut out: Vec<Value> = Vec::new();
    for v in m.values() {
        py::hashable(v)?;
        if !out.iter().any(|x| py::eq(x, v)) {
            out.push(v.clone());
        }
    }
    Ok(out)
}

/// `set(values) <= {"passed", "failed"}`.
fn passed_or_failed(values: &[Value]) -> bool {
    values
        .iter()
        .all(|v| py::eq(v, &json!("passed")) || py::eq(v, &json!("failed")))
}

/// `comparable(old, new)`: why two observations cannot be compared, or `None`.
pub fn comparable(old: &Value, new: &Value) -> Result<Option<&'static str>, Error> {
    if py::truthy(&get(old, "cached")?) || py::truthy(&get(new, "cached")?) {
        return Ok(Some("cached_observation"));
    }
    if !py::truthy(&get(old, "comparison")?) || !py::truthy(&get(new, "comparison")?) {
        return Ok(Some("inputs_unrecorded"));
    }
    let (a, b) = (at(old, "comparison")?, at(new, "comparison")?);
    if !py::eq(&at(&a, "context")?, &at(&b, "context")?)
        || !py::eq(&get(old, "adapter")?, &get(new, "adapter")?)
    {
        return Ok(Some("inputs_changed"));
    }
    if py::eq(&at(&a, "subject")?, &at(&b, "subject")?) {
        return Ok(Some("same_implementation"));
    }
    if py::eq(&get(new, "adapter")?, &json!("unittest"))
        && (!py::truthy(&get(new, "test_digest")?)
            || !py::eq(&get(old, "test_digest")?, &at(new, "test_digest")?))
    {
        return Ok(Some("tests_changed"));
    }
    let before = get_or(old, "case_results", json!({}))?;
    let after = get_or(new, "case_results", json!({}))?;
    let same_keys = match (&before, &after) {
        (Value::Object(x), Value::Object(y)) => {
            x.len() == y.len() && x.keys().all(|k| y.contains_key(k))
        }
        _ => return Err(Error::raised("AttributeError")),
    };
    if !py::truthy(&before) || !same_keys {
        return Ok(Some("cases_changed"));
    }
    let inconclusive = !py::eq(&at(new, "state")?, &json!("passed"))
        || !py::eq(&at(new, "rc")?, &json!(0))
        || {
            let values = value_set(&after)?;
            !(values.len() == 1 && py::eq(&values[0], &json!("passed")))
        }
        || !passed_or_failed(&value_set(&before)?)
        || {
            let failed = before
                .as_object()
                .is_some_and(|m| m.values().any(|v| py::eq(v, &json!("failed"))));
            let (state, rc) = if failed { ("failed", 1) } else { ("passed", 0) };
            !(py::eq(&at(old, "state")?, &json!(state)) && py::eq(&at(old, "rc")?, &json!(rc)))
        };
    if inconclusive {
        return Ok(Some("inconclusive"));
    }
    Ok(None)
}

/// `latest_base(c, project, pins)`: pin the latest local measurement. Do not search older runs for
/// a convenient failure.
pub fn latest_base(c: &mut Store, project: &Value, pins: &Value) -> Result<Value, Error> {
    let pid = py::sql_param(&at(project, "id")?)?;
    let row: Option<String> = c
        .db()
        .query_row(
            "select id from records where kind='check_baseline' and json_extract(data, '$.project')=? \
             order by rowid desc limit 1",
            rusqlite::params![pid],
            |r| r.get(0),
        )
        .optional()
        .map_err(py::sql_error)?;
    if let Some(id) = row {
        let base = c.need("check_baseline", &id)?;
        let mut ok = py::eq(&get(&base, "verifier")?, &json!(c.instance))
            && py::eq(&get(&base, "pins")?, pins);
        if ok {
            let resolved = execution::resolve(c, project, None)?.unwrap_or(Value::Null);
            ok = py::eq(&get(&base, "execution")?, &resolved)
                && py::eq(
                    &get(&base, "policy")?,
                    &json!(dig(&at(project, "policy")?)?),
                )
                && py::eq(&get(&base, "revision")?, &at(project, "rev")?);
        }
        if ok {
            return Ok(json!(id));
        }
    }
    Ok(Value::Null)
}

/// `change_blocker(c, project, pins, links)`: avoid assigning a claimed repair before its named
/// failure has been measured.
pub fn change_blocker(
    c: &mut Store,
    project: &Value,
    pins: &Value,
    links: &[Value],
) -> Result<Option<&'static str>, Error> {
    let reference = latest_base(c, project, pins)?;
    if !py::truthy(&reference) {
        return Ok(Some("change_baseline_required"));
    }
    let base = c.need_value("check_baseline", &reference)?;
    for link in links {
        let old = single(&base, &at(link, "check")?)?;
        if !py::truthy(&get(&old, "comparison")?) || py::truthy(&get(&old, "cached")?) {
            return Ok(Some("change_baseline_required"));
        }
        let mut unreproduced = !py::eq(&at(&old, "state")?, &json!("failed"))
            || !py::eq(&at(&old, "rc")?, &json!(1))
            || !passed_or_failed(&value_set(&get_or(&old, "case_results", json!({}))?)?);
        if !unreproduced {
            for item in observe(&base, link)? {
                if !py::eq(&at(&item, "state")?, &json!("failed")) {
                    unreproduced = true;
                    break;
                }
            }
        }
        if unreproduced {
            return Ok(Some("change_not_reproduced"));
        }
    }
    Ok(None)
}

/// `repaired(c, run, rows)`: compare named observations. An explicit claim requires every listed
/// case to improve. Marks each row in place.
pub fn repaired(c: &Store, run: &Value, rows: &mut [Value]) -> Result<bool, Error> {
    let reference = get(&at(run, "plan")?, "change_baseline")?;
    let mut base = if py::truthy(&reference) {
        Some(c.need_value("check_baseline", &reference)?)
    } else {
        None
    };
    if let Some(b) = &base
        && py::truthy(b)
        && py::lt(&at(run, "start")?, &at(b, "updated")?)?
    {
        base = None;
    }
    let base = base.filter(py::truthy);
    let mut changed = false;
    for row in rows.iter_mut() {
        let required = get(row, "must_change")?;
        let cases = get(row, "cases")?;
        if !py::truthy(&cases) || (changed && !py::truthy(&required)) {
            continue;
        }
        let first = match &cases {
            Value::Array(list) => list[0].clone(),
            _ => return Err(Error::new(FALLBACK, "cases of another shape")),
        };
        let name = at(&first, "check")?;
        let old = match &base {
            Some(b) => single(b, &name)?,
            None => json!({}),
        };
        let new = single(run, &name)?;
        let problem = match &base {
            Some(_) => comparable(&old, &new)?,
            None => Some("change_baseline_required"),
        };
        if let Some(problem) = problem {
            if py::truthy(&required) {
                row["change_problem"] = json!(problem);
            }
            continue;
        }
        let (before, after) = (
            Value::Object(selectors(&old)?),
            Value::Object(selectors(&new)?),
        );
        let mut fixed = Vec::new();
        for case in py::iterate(&cases)? {
            let key = at(&case, "case")?;
            let identity = get_value(&before, &key)?;
            if py::truthy(&identity)
                && py::eq(&identity, &get_value(&after, &key)?)
                && py::eq(&at(&case, "state")?, &json!("passed"))
                && py::eq(
                    py::at(
                        &at(&old, "case_results")?,
                        identity.as_str().unwrap_or_default(),
                    )?,
                    &json!("failed"),
                )
            {
                fixed.push(key);
            }
        }
        if py::truthy(&required) {
            if fixed.len() != length(&cases)? {
                row["change_problem"] = json!("change_not_reproduced");
                continue;
            }
            row["change"] = json!({"baseline": reference, "check": name, "cases": fixed});
        } else if !fixed.is_empty() {
            row["change"] = json!({"baseline": reference, "check": name, "case": fixed[0]});
        }
        changed = changed || !fixed.is_empty();
    }
    Ok(changed)
}

/// `reference(c, ref, p, cand, run)`: accept only the actual base or an earlier attempt on this
/// same ticket and base.
pub fn reference(
    c: &Store,
    reference: &Value,
    p: &Value,
    cand: &Value,
    run: &Value,
) -> Result<Value, Error> {
    let Value::String(id) = reference else {
        return Err(Error::new("invalid_id", ""));
    };
    safe(id)?;
    let mut before = c.get("check_baseline", id)?.unwrap_or(Value::Null);
    if !py::truthy(&before) {
        before = c.get("verification", id)?.unwrap_or(Value::Null);
    }
    mw_store::require(
        py::truthy(&before) && py::eq(&at(&before, "project")?, &at(p, "id")?),
        "unknown_reference",
        "",
    )?;
    if !py::eq(&get(&before, "verifier")?, &json!(c.instance))
        || py::lt(&at(run, "start")?, &get_or(&before, "updated", json!(0))?)?
    {
        return Ok(Value::Null);
    }
    // Completion order breaks ties on controllers with second-resolution clocks.
    let has_candidate = before.get("candidate").is_some();
    let kind = if has_candidate {
        "verification"
    } else {
        "check_baseline"
    };
    let found: Option<i64> = c
        .db()
        .query_row(
            "select 1 from records b, records a where b.kind=? and b.id=? \
             and a.kind='verification' and a.id=? and b.rowid<a.rowid",
            rusqlite::params![kind, id, py::sql_param(&at(run, "run")?)?],
            |r| r.get(0),
        )
        .optional()
        .map_err(py::sql_error)?;
    if found.is_none() {
        return Ok(Value::Null);
    }
    if has_candidate {
        let prior = c.need_value("candidate", &at(&before, "candidate")?)?;
        let manifest = get_or(&before, "manifest", json!({}))?;
        let run_manifest = at(run, "manifest")?;
        let differs = !py::eq(&at(&before, "ticket")?, &at(cand, "ticket")?)
            || !py::eq(&at(&prior, "bases")?, &at(cand, "bases")?)
            || !py::eq(&get(&manifest, "intent")?, &at(&run_manifest, "intent")?)
            || !py::eq(
                &get(&manifest, "acceptance")?,
                &at(&run_manifest, "acceptance")?,
            );
        if differs {
            return Ok(Value::Null);
        }
    } else if !py::eq(&at(&before, "pins")?, &at(cand, "bases")?) {
        return Ok(Value::Null);
    }
    Ok(before)
}

/// `evidence(c, p, t, ref, fingerprint, pins)`: scope evidence to the last candidate for the
/// current request, never a revision preview. `None` reads as `Value::Null`.
pub fn evidence(
    c: &Store,
    p: &Value,
    t: &Value,
    reference_id: &Value,
    fingerprint: &Value,
    pins: &Value,
) -> Result<Value, Error> {
    let attempt = get(t, "attempt")?;
    let attempt_key = if py::truthy(&attempt) {
        attempt.clone()
    } else {
        json!("")
    };
    let workspace = py::context_get(c, "workspace", &attempt_key)?.unwrap_or_else(|| json!({}));
    let mut cid = get(&workspace, "candidate")?;
    if !py::truthy(&cid) {
        cid = get(t, "candidate")?;
    }
    if !py::truthy(&cid) {
        return Ok(Value::Null);
    }
    let run = py::context_get(c, "proof", &cid)?.unwrap_or_else(|| json!({}));
    let cand = py::context_get(c, "candidate", &cid)?.unwrap_or_else(|| json!({}));
    let manifest = get_or(&run, "manifest", json!({}))?;
    let stale = !py::eq(&get(&run, "verifier")?, &json!(c.instance))
        || !py::eq(&get(&run, "project")?, &at(p, "id")?)
        || !py::eq(&get(&cand, "ticket")?, &at(t, "id")?)
        || !py::eq(&get(&run, "ticket")?, &at(t, "id")?)
        || !py::eq(&get(&run, "candidate")?, &cid)
        || !py::eq(&get(&manifest, "pins")?, &get(&cand, "pins")?)
        || !py::eq(&get(&manifest, "acceptance")?, fingerprint)
        || !py::eq(&get(&manifest, "policy")?, &json!(dig(&at(p, "policy")?)?))
        || !py::eq(&get(&manifest, "intent")?, pins)
        || !py::eq(
            &get(&run, "ticket_version")?,
            &get_or(t, "version", json!(0))?,
        )
        || (py::truthy(&attempt) && !py::eq(&at(&cand, "attempt")?, &at(t, "attempt")?))
        || !py::within(&get_or(&run, "review", json!({}))?, &json!("criteria"))?;
    if stale {
        return Ok(Value::Null);
    }
    let mut rows = at(&at(&run, "review")?, "criteria")?;
    let mut named = false;
    for item in py::iterate(&rows)? {
        if py::truthy(&get(&item, "cases")?) {
            named = true;
            break;
        }
    }
    let mut result = json!({
        "candidate": cid, "run": at(&run, "run")?, "state": at(&run, "state")?, "criteria": null,
    });
    if named {
        result["scope"] = json!("named_cases_only");
        result["limits"] = json!(
            "Results cover the named examples only. Other inputs remain unverified by these cases."
        );
    }
    if reference_id.is_null() {
        result["criteria"] = rows;
        return Ok(result);
    }
    let before = reference(c, reference_id, p, &cand, &run)?;
    result["baseline"] = reference_id.clone();
    let mut reasons: Vec<(Value, Option<&'static str>)> = Vec::new();
    let mut prior_cases: Vec<(Value, Map<String, Value>)> = Vec::new();
    let Value::Array(list) = &mut rows else {
        return Err(Error::new(FALLBACK, "criteria of another shape"));
    };
    for row in list.iter_mut() {
        let cases = get_or(row, "cases", json!([]))?;
        let Value::Array(_) = cases else {
            return Err(Error::new(FALLBACK, "cases of another shape"));
        };
        let Some(Value::Array(items)) = row.get_mut("cases") else {
            continue;
        };
        for item in items.iter_mut() {
            let name = at(item, "check")?;
            py::hashable(&name)?;
            if !reasons.iter().any(|(k, _)| py::eq(k, &name)) {
                let previous = if py::truthy(&before) {
                    single(&before, &name)?
                } else {
                    json!({})
                };
                let mut reason = if py::truthy(&before) {
                    comparable(&previous, &single(&run, &name)?)?
                } else {
                    Some("wrong_revision")
                };
                let mut prior = Map::new();
                for (key, full) in selectors(&previous)? {
                    let results = at(&previous, "case_results")?;
                    prior.insert(key, get_value(&results, &full)?);
                }
                if reason.is_none() && !py::truthy(&get(&run, "passed")?) {
                    reason = Some("inconclusive");
                }
                reasons.push((name.clone(), reason));
                prior_cases.push((name.clone(), prior));
            }
            let reason = reasons
                .iter()
                .find(|(k, _)| py::eq(k, &name))
                .and_then(|(_, r)| *r);
            if reason.is_some() || !py::eq(&at(item, "state")?, &json!("passed")) {
                item["reason"] = json!(reason.unwrap_or("inconclusive"));
                continue;
            }
            let prior = prior_cases
                .iter()
                .find(|(k, _)| py::eq(k, &name))
                .map(|(_, m)| Value::Object(m.clone()))
                .unwrap_or_else(|| json!({}));
            let prior = get_value(&prior, &at(item, "case")?)?;
            py::hashable(&prior)?;
            item["regression"] = json!(match prior.as_str() {
                Some("failed") => "fail_to_pass",
                Some("passed") => "pass_to_pass",
                _ => "unknown",
            });
        }
    }
    result["criteria"] = rows;
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{case_store, check, vectors};

    /// `vectors/delivery_cases.json` from `vectors/gen_intent_cases.py`.
    #[test]
    fn helpers_match_python() {
        for case in vectors("delivery_cases") {
            let a = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "inventory" => inventory(&a[0], &a[1]),
                "single" => single(&a[0], &a[1]),
                "selectors" => selectors(&a[0]).map(Value::Object),
                "observe" => observe(&a[0], &a[1]).map(Value::Array),
                "comparable" => comparable(&a[0], &a[1]).map(|r| json!(r)),
                "latest_base" => {
                    let (_home, mut c) = case_store(&case);
                    latest_base(&mut c, &a[0], &a[1])
                }
                "change_blocker" => {
                    let (_home, mut c) = case_store(&case);
                    let links = a[2].as_array().unwrap().clone();
                    change_blocker(&mut c, &a[0], &a[1], &links).map(|r| json!(r))
                }
                "repaired" => {
                    let (_home, c) = case_store(&case);
                    let mut rows = a[1].as_array().unwrap().clone();
                    repaired(&c, &a[0], &mut rows).map(|changed| json!([changed, rows]))
                }
                "reference" => {
                    let (_home, c) = case_store(&case);
                    reference(&c, &a[0], &a[1], &a[2], &a[3])
                }
                "evidence" => {
                    let (_home, c) = case_store(&case);
                    evidence(&c, &a[0], &a[1], &a[2], &a[3], &a[4])
                }
                "pin" => {
                    // The context digest binds `sys.version`: compare only on the interpreter
                    // that recorded the vectors.
                    if quality::sys_version().ok().as_deref() != case["python"].as_str() {
                        eprintln!("pin vectors were recorded by another python3; skipped");
                        continue;
                    }
                    let files: Vec<(String, i64, Vec<u8>)> = a[4]
                        .as_array()
                        .unwrap()
                        .iter()
                        .map(|f| {
                            let hex = f[2].as_str().unwrap();
                            let bytes = (0..hex.len())
                                .step_by(2)
                                .map(|i| u8::from_str_radix(&hex[i..i + 2], 16).unwrap())
                                .collect();
                            (
                                f[0].as_str().unwrap().to_string(),
                                f[1].as_i64().unwrap(),
                                bytes,
                            )
                        })
                        .collect();
                    let mut test = a[0].clone();
                    pin(&mut test, &a[1], &a[2], &a[3], &files).map(|()| test)
                }
                other => panic!("{other}"),
            };
            check(&case, got);
        }
    }
}
