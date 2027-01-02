//! `engine/ticket_refinement.py`: resolve what would disprove a ticket's claims. Never execute
//! ticket-supplied commands. Helper-only: `work`, `delivery`, `knowledge` and `delivery_rollout`
//! call it.
//!
//! Every function it calls in another module is in Rust. `plan` rechecks an enrolled guidance refresh through
//! `readiness_inventory.refresh_problem`. A file map (`files`, `before`, `authored`) is the pinned
//! `(path, mode, bytes)` list that `delivery_inputs.source` returns.

use super::{delivery_cases, delivery_inputs, knowledge, scopes, ticket_investigation};
use crate::py;
use crate::pylib::printable::isprintable;
use mw_core::{canonical, digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, require};
use serde_json::{Map, Value, json};
use std::collections::HashSet;

pub const RELEASE: &str = "Verify the pinned sources and read back the signed release";

/// Pinned file bytes by path, as `delivery_inputs.source` returns them.
pub type Files = [(String, i64, Vec<u8>)];

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn is(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

fn one_of(v: &Value, options: &[&str]) -> bool {
    options.iter().any(|o| is(v, o))
}

fn text_set(items: &[Value]) -> Result<Vec<Value>, Error> {
    let mut out: Vec<Value> = Vec::new();
    for v in items {
        py::hashable(v)?;
        if !out.iter().any(|x| py::eq(x, v)) {
            out.push(v.clone());
        }
    }
    Ok(out)
}

fn member(set: &[Value], v: &Value) -> Result<bool, Error> {
    py::hashable(v)?;
    Ok(set.iter().any(|x| py::eq(x, v)))
}

fn sorted(mut items: Vec<Value>) -> Result<Vec<Value>, Error> {
    let mut failed = false;
    items.sort_by(|a, b| {
        py::cmp(a, b).unwrap_or_else(|| {
            failed = true;
            std::cmp::Ordering::Equal
        })
    });
    if failed {
        return Err(Error::raised("TypeError"));
    }
    Ok(items)
}

fn nonblank(v: &Value) -> bool {
    matches!(v, Value::String(s) if !py::strip(s).is_empty())
}

/// `validate(t)`: reject ambiguous shapes. Leave missing project evidence open for refinement.
pub fn validate(t: &Value) -> Result<(), Error> {
    let empty = json!({});
    let bindings = py::get(t, "verification", &empty)?;
    let ok = match bindings {
        Value::Object(m) => {
            let acceptance = text_set(&py::iterate(py::at(t, "acceptance")?)?)?;
            m.keys().all(|k| acceptance.iter().any(|a| is(a, k)))
                && py::len(&canonical(bindings).map_err(|_| Error::raised("ValueError"))?) <= 65536
        }
        _ => false,
    };
    require(ok, "invalid_verification", "")?;
    let Value::Object(bindings) = bindings else {
        return Ok(());
    };
    for binding in bindings.values() {
        if let Value::Array(list) = binding {
            let ok = !list.is_empty()
                && list.iter().all(nonblank)
                && text_set(list)?.len() == list.len();
            require(ok, "invalid_verification", "")?;
            continue;
        }
        let mut binding = binding.clone();
        if let Value::Object(m) = &binding
            && m.contains_key("must_change")
        {
            let mut ok = m["must_change"] == json!(true);
            if ok {
                for key in ["release_request", "instrument", "consultation"] {
                    if py::truthy(py::get(t, key, &Value::Null)?) {
                        ok = false;
                        break;
                    }
                }
            }
            require(ok, "invalid_verification", "")?;
            let rest: Map<String, Value> = m
                .iter()
                .filter(|(k, _)| k.as_str() != "must_change")
                .map(|(k, v)| (k.clone(), v.clone()))
                .collect();
            binding = Value::Object(rest);
        }
        if let Value::Object(m) = &binding
            && m.len() == 2
            && m.contains_key("check")
            && m.contains_key("cases")
        {
            let names = &m["cases"];
            let ok = nonblank(&m["check"])
                && match names {
                    Value::Array(list) => {
                        !list.is_empty()
                            && list.iter().all(nonblank)
                            && text_set(list)?.len() == list.len()
                    }
                    _ => false,
                };
            require(ok, "invalid_verification", "")?;
            continue;
        }
        let Value::Object(m) = &binding else {
            return Err(Error::new("invalid_verification", ""));
        };
        let Some(Value::String(path)) = m.get("path").filter(|_| m.len() == 2) else {
            return Err(Error::new("invalid_verification", ""));
        };
        require(
            path.contains('/')
                && !path.split('/').any(|part| matches!(part, "" | "." | ".."))
                && !path.contains('\\')
                && isprintable(path),
            "invalid_verification_path",
            "",
        )?;
        let op = m
            .keys()
            .find(|k| k.as_str() != "path")
            .ok_or_else(|| Error::raised("StopIteration"))?;
        let v = &m[op];
        let ok = (op == "exists" && v == &json!(true))
            || match v {
                Value::String(s) => {
                    op == "equals"
                        || ((op == "contains" || op == "lacks") && !py::strip(s).is_empty())
                        || (op == "sha256"
                            && s.len() == 64
                            && s.bytes()
                                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)))
                }
                _ => false,
            };
        require(ok, "invalid_verification", "")?;
    }
    Ok(())
}

/// `checks(p, t, inventory)`: the set of check names that can verify a claim.
pub fn checks(p: &Value, t: &Value, inventory: &Value) -> Result<Vec<Value>, Error> {
    let policy = py::at(p, "policy")?;
    let mut ids = py::iterate(inventory)?;
    for row in py::iterate(py::get(policy, "remote_checks", &json!([]))?)? {
        ids.push(py::at(&row, "id")?.clone());
    }
    if py::truthy(py::get(policy, "product", &Value::Null)?) {
        ids.extend([json!("product"), json!("browser")]);
        let basic = json!("basic");
        let scenario = py::get(t, "scenario", &basic)?;
        if one_of(scenario, &["basic", "waitlist", "checkout"]) {
            ids.push(scenario.clone());
        }
    }
    text_set(&ids)
}

/// `plan(c, p, t, inventory=None)`: one resolution for admission, agent context, proof cache and
/// final verification.
pub fn plan(c: &Store, p: &Value, t: &Value, inventory: Option<&Value>) -> Result<Value, Error> {
    let empty = json!({});
    let none = json!([]);
    let policy_all = py::at(p, "policy")?;
    let review = py::get(policy_all, "review", &empty)?;
    let required = py::get(review, "bindings", &empty)?;
    let own;
    let inventory = match inventory {
        Some(i) => i,
        None => {
            own = delivery_cases::inventory(p, t)?;
            &own
        }
    };
    let ids = checks(p, t, inventory)?;
    let mut names: Vec<(Value, Vec<(Value, i64)>)> = Vec::new();
    let mut unresolved: Vec<Value> = Vec::new();
    let mut rows: Vec<Value> = Vec::new();
    if py::within(t, &json!("embedded_refresh"))?
        && let Some(reason) = super::readiness_inventory::refresh_problem(c, p, t)?
    {
        unresolved.push(json!({"field": "embedded_refresh", "reason": reason}));
    }
    if py::truthy(py::get(policy_all, "product", &Value::Null)?)
        && !one_of(
            py::get(t, "scenario", &json!("basic"))?,
            &["basic", "checkout", "waitlist"],
        )
    {
        unresolved.push(json!({"field": "scenario", "reason": "unknown_scenario"}));
    }
    let require_bindings = py::truthy(py::get(review, "require_bindings", &Value::Null)?);
    let mut obligations: Vec<Value> = Vec::new();
    for field in ["requirements", "exclusions"] {
        for (index, claim) in py::iterate(py::get(t, field, &none)?)?.iter().enumerate() {
            let policy = if claim.is_string() {
                lookup(required, claim)?
            } else {
                None
            };
            if policy.is_none() && !require_bindings {
                continue;
            }
            match policy {
                Some(Value::Array(list)) if !list.is_empty() => {
                    let mut available = true;
                    for rule in list {
                        if !rule.is_string() || !member(&ids, rule)? {
                            available = false;
                            break;
                        }
                    }
                    if available {
                        obligations.extend(list.iter().cloned());
                    } else {
                        unresolved.push(
                            json!({"field": field, "index": index, "reason": "check_unavailable"}),
                        );
                    }
                }
                _ => unresolved.push(
                    json!({"field": field, "index": index, "reason": "policy_binding_required"}),
                ),
            }
        }
    }
    let verification = py::get(t, "verification", &empty)?;
    for (index, claim) in py::iterate(py::at(t, "acceptance")?)?.iter().enumerate() {
        let mut row = json!({"index": index, "checks": []});
        let explicit = lookup(verification, claim)?.cloned();
        let policy = lookup(required, claim)?.cloned();
        let mut checks_list: Vec<Value> = Vec::new();
        if let Some(Value::Object(e)) = &explicit
            && py::truthy(e.get("must_change").unwrap_or(&Value::Null))
        {
            row["must_change"] = json!(true);
        }
        if let Some(Value::Array(list)) = &policy {
            checks_list.extend(list.iter().cloned());
        }
        match &explicit {
            Some(Value::Array(list)) => checks_list.extend(list.iter().cloned()),
            Some(Value::Object(e)) if e.contains_key("cases") => {
                let check = py::at(explicit.as_ref().unwrap_or(&Value::Null), "check")?.clone();
                checks_list.push(check.clone());
                row["link"] = explicit.clone().unwrap_or_default();
                py::hashable(&check)?;
                if !names.iter().any(|(k, _)| py::eq(k, &check)) {
                    let found = match inventory {
                        Value::Object(m) => match check.as_str().and_then(|k| m.get(k)) {
                            Some(v) => v.clone(),
                            None => json!([]),
                        },
                        _ => return Err(Error::raised("AttributeError")),
                    };
                    let mut counter: Vec<(Value, i64)> = Vec::new();
                    for name in py::iterate(&found)? {
                        py::hashable(&name)?;
                        match counter.iter_mut().find(|(k, _)| py::eq(k, &name)) {
                            Some((_, n)) => *n += 1,
                            None => counter.push((name, 1)),
                        }
                    }
                    names.push((check, counter));
                }
            }
            Some(e @ Value::Object(m)) => {
                row["path"] = py::at(e, "path")?.clone();
                row["assertion"] = json!(hash(e)?);
                let operator = m
                    .keys()
                    .find(|k| !matches!(k.as_str(), "path" | "must_change"))
                    .ok_or_else(|| Error::raised("StopIteration"))?;
                row["operator"] = json!(operator);
            }
            _ => {}
        }
        if policy.is_none() && explicit.is_none() {
            if member(&ids, claim)? {
                checks_list.push(claim.clone());
            } else if py::truthy(py::get(t, "release_request", &Value::Null)?) && is(claim, RELEASE)
            {
                row["instrument"] = json!("pinned_release");
            } else if py::truthy(py::get(t, "consultation", &Value::Null)?)
                && is(py::at(t, "role")?, "foreman")
            {
                row["instrument"] = json!("scoped_advice");
            } else if py::truthy(py::get(t, "instrument", &Value::Null)?) {
                row["instrument"] = py::at(t, "instrument")?.clone();
            } else if py::truthy(py::get(t, "prd", &Value::Null)?) {
                let prd_id = py::at(t, "prd")?;
                let prd = c.need_value("prd", prd_id)?;
                let suites = py::get(policy_all, "prd_checks", &empty)?;
                let suite = lookup(suites, prd_id)?
                    .cloned()
                    .unwrap_or_else(|| json!({}));
                let covered = py::within(py::at(&prd, "acceptance")?, claim)?
                    && py::eq(
                        py::get(&suite, "revision", &Value::Null)?,
                        py::at(&prd, "rev")?,
                    )
                    && {
                        let mut found = false;
                        'journeys: for journey in py::iterate(py::get(&suite, "journeys", &none)?)?
                        {
                            for case in py::iterate(py::get(&journey, "cases", &none)?)? {
                                if py::within(py::get(&case, "acceptance", &none)?, claim)? {
                                    found = true;
                                    break 'journeys;
                                }
                            }
                        }
                        found
                    };
                if covered {
                    row["prd"] = prd_id.clone();
                }
            }
        }
        row["checks"] = Value::Array(checks_list.clone());
        let full_path = match row.get("path") {
            Some(Value::String(s)) => s.clone(),
            Some(_) => return Err(Error::raised("AttributeError")),
            None => String::new(),
        };
        let (repo, path) = match full_path.split_once('/') {
            Some((r, p)) => (r.to_string(), p.to_string()),
            None => (full_path.clone(), String::new()),
        };
        if !checks_list.is_empty() {
            row["coverage"] = json!(if row.get("link").is_some() {
                "case"
            } else {
                "check"
            });
        }
        let Value::String(claim_text) = claim else {
            return Err(Error::raised("AttributeError"));
        };
        let unavailable = || -> Result<bool, Error> {
            for rule in &checks_list {
                if !rule.is_string() || !member(&ids, rule)? {
                    return Ok(true);
                }
            }
            Ok(false)
        };
        let wrong_cases = || -> Result<bool, Error> {
            let link = explicit.as_ref().unwrap_or(&Value::Null);
            let check = py::at(link, "check")?;
            let counter = &names
                .iter()
                .find(|(k, _)| py::eq(k, check))
                .ok_or_else(|| Error::raised("KeyError"))?
                .1;
            for name in py::iterate(py::at(link, "cases")?)? {
                py::hashable(&name)?;
                let n = counter
                    .iter()
                    .find(|(k, _)| py::eq(k, &name))
                    .map_or(0, |(_, n)| *n);
                if n != 1 {
                    return Ok(true);
                }
            }
            Ok(false)
        };
        let problem = if py::strip(claim_text).is_empty() {
            Some("empty_criterion")
        } else if require_bindings && !policy.as_ref().is_some_and(py::truthy) {
            Some("policy_binding_required")
        } else if policy
            .as_ref()
            .is_some_and(|v| !matches!(v, Value::Array(l) if !l.is_empty()))
        {
            Some("invalid_policy_binding")
        } else if unavailable()? {
            Some("check_unavailable")
        } else if row.get("link").is_some() && wrong_cases()? {
            Some("case_unavailable")
        } else if row.get("link").is_some()
            && py::truthy(row.get("must_change").unwrap_or(&Value::Null))
            && {
                let link = explicit.as_ref().unwrap_or(&Value::Null);
                let mut comparable = false;
                for check in py::iterate(py::get(policy_all, "checks", &none)?)? {
                    if py::eq(py::at(&check, "id")?, py::at(link, "check")?)
                        && py::truthy(py::get(&check, "compare_paths", &Value::Null)?)
                    {
                        comparable = true;
                        break;
                    }
                }
                !comparable
            }
        {
            Some("comparison_required")
        } else if row.get("path").is_some()
            && py::within(
                py::get(policy_all, "omit_private", &empty)?,
                &json!(full_path),
            )?
        {
            Some("private_input")
        } else if row.get("path").is_some() && {
            let assets = py::get(p, "preserved_assets", &empty)?;
            let mine = lookup(assets, &json!(repo))?
                .cloned()
                .unwrap_or_else(|| json!({}));
            py::within(&mine, &json!(path))?
        } {
            Some("preserved_asset")
        } else if row.get("path").is_some()
            && (!py::within(py::at(p, "mirrors")?, &json!(repo))?
                || !scopes::matches(&full_path, py::at(t, "scope")?)?)
        {
            Some("assertion_outside_scope")
        } else if is(row.get("operator").unwrap_or(&Value::Null), "exists")
            && checks_list.is_empty()
        {
            Some("presence_only")
        } else if checks_list.is_empty()
            && !["path", "instrument", "prd"]
                .iter()
                .any(|k| row.get(*k).is_some())
        {
            Some("no_verifier")
        } else {
            None
        };
        if let Some(problem) = problem {
            unresolved.push(json!({"index": index, "reason": problem}));
        }
        rows.push(row);
    }
    Ok(json!({
        "criteria": rows, "unresolved": unresolved,
        "policy_checks": sorted(text_set(&obligations)?)?,
    }))
}

/// `d.get(key)` for a dict and any key.
fn lookup<'a>(d: &'a Value, key: &Value) -> Result<Option<&'a Value>, Error> {
    let Value::Object(m) = d else {
        return Err(Error::raised("AttributeError"));
    };
    py::hashable(key)?;
    Ok(key.as_str().and_then(|k| m.get(k)))
}

/// `fingerprint(t)`.
pub fn fingerprint(t: &Value) -> Result<Value, Error> {
    let mut fields = Map::new();
    for k in [
        "title",
        "tracker_body_hash",
        "scope",
        "acceptance",
        "verification",
        "requirements",
        "prd_revision",
        "rules",
        "instrument",
        "embedded_refresh",
    ] {
        if k == "embedded_refresh" && !py::within(t, &json!(k))? {
            continue;
        }
        fields.insert(k.into(), py::get(t, k, &Value::Null)?.clone());
    }
    Ok(json!(hash(&Value::Object(fields))?))
}

/// `matches(files, spec)`.
pub fn matches(files: &Files, spec: &Value) -> Result<bool, Error> {
    let path = py::at(spec, "path")?;
    py::hashable(path)?;
    let Some((_, _, data)) = path
        .as_str()
        .and_then(|p| files.iter().find(|(name, _, _)| name == p))
    else {
        return Ok(false);
    };
    let text = |k: &str| -> Result<Vec<u8>, Error> {
        match py::at(spec, k)? {
            Value::String(s) => Ok(s.clone().into_bytes()),
            _ => Err(Error::raised("AttributeError")),
        }
    };
    Ok(py::get(spec, "exists", &Value::Null)? == &json!(true)
        || (spec.get("equals").is_some() && *data == text("equals")?)
        || (spec.get("contains").is_some() && {
            let needle = text("contains")?;
            needle.is_empty() || data.windows(needle.len()).any(|w| w == needle.as_slice())
        })
        || (spec.get("lacks").is_some() && {
            let needle = text("lacks")?;
            !(needle.is_empty() || data.windows(needle.len()).any(|w| w == needle.as_slice()))
        })
        || (spec.get("sha256").is_some()
            && py::eq(&json!(sha256_hex(data)), py::at(spec, "sha256")?)))
}

/// `nothing_new(c, project, ticket)`: whether no work could ever count as a change: every text
/// that should show it is true of today's source, or one that must.
pub fn nothing_new(c: &Store, project: &Value, ticket: &Value) -> Result<bool, Error> {
    let plan = plan(c, project, ticket, None)?;
    let rows = py::iterate(py::at(&plan, "criteria")?)?;
    let mut told = Vec::new();
    for r in &rows {
        if py::within(r, &json!("path"))? {
            let acceptance = py::at(ticket, "acceptance")?;
            let claim = match (acceptance, py::at(r, "index")?.as_u64()) {
                (Value::Array(list), Some(i)) => list
                    .get(i as usize)
                    .ok_or_else(|| Error::raised("IndexError"))?,
                _ => return Err(Error::new(FALLBACK, "criterion index")),
            };
            let spec = lookup(py::at(ticket, "verification")?, claim)?
                .ok_or_else(|| Error::raised("KeyError"))?;
            told.push((r, spec.clone()));
        }
    }
    if told.is_empty() {
        return Ok(false);
    }
    // validate() lets only text paths through.
    let mut include = HashSet::new();
    for (_, spec) in &told {
        match py::at(spec, "path")? {
            Value::String(p) => {
                include.insert(p.clone());
            }
            _ => return Err(Error::new(FALLBACK, "a path that is not text")),
        }
    }
    let files = (|| -> Result<Vec<(String, i64, Vec<u8>)>, Error> {
        let pins = delivery_heads(project)?;
        let mut git = super::delivery::git_fn;
        delivery_inputs::source(project, &pins, &mut git, Some(&include))
    })();
    let files = match files {
        Ok(files) => files,
        // It is looked at again when the change is checked.
        Err(e)
            if py::is_error(&e)
                || ["OSError", "TimeoutExpired", "ValueError"]
                    .iter()
                    .any(|cls| py::raised(&e, cls)) =>
        {
            return Ok(false);
        }
        Err(e) => return Err(e),
    };
    let mut true_ = Vec::new();
    for (r, spec) in &told {
        if matches(&files, spec)? {
            true_.push(*r);
        }
    }
    // A linked example can fail before and pass afterwards. That does not help a text that has
    // to show a change of its own.
    for r in &true_ {
        if py::truthy(py::get(r, "must_change", &Value::Null)?) {
            return Ok(true);
        }
    }
    if true_.len() != told.len() {
        return Ok(false);
    }
    for r in &rows {
        if py::within(r, &json!("link"))? {
            return Ok(false);
        }
    }
    Ok(true)
}

fn delivery_heads(p: &Value) -> Result<Value, Error> {
    super::delivery::heads(p)
}

/// `change_blocker(c, project, ticket, rows)`: check the pinned base only after the ticket passes
/// authorization and scope.
pub fn change_blocker(
    c: &mut Store,
    project: &Value,
    ticket: &Value,
    rows: &[Value],
) -> Result<Option<&'static str>, Error> {
    let mut required = Vec::new();
    for row in rows {
        if py::truthy(py::get(row, "must_change", &Value::Null)?) {
            required.push(row);
        }
    }
    if required.is_empty() {
        return Ok(None);
    }
    let mut links = Vec::new();
    for r in &required {
        if let Some(link) = r.get("link") {
            links.push(link.clone());
        }
    }
    let mut specs = Vec::new();
    for r in &required {
        if r.get("path").is_some() {
            let acceptance = py::at(ticket, "acceptance")?;
            let claim = match (acceptance, py::at(r, "index")?.as_u64()) {
                (Value::Array(list), Some(i)) => list
                    .get(i as usize)
                    .ok_or_else(|| Error::raised("IndexError"))?,
                _ => return Err(Error::new(FALLBACK, "criterion index")),
            };
            let spec = lookup(py::at(ticket, "verification")?, claim)?
                .ok_or_else(|| Error::raised("KeyError"))?;
            specs.push(spec.clone());
        }
    }
    let attempt = (|| -> Result<Option<&'static str>, Error> {
        let pins = delivery_heads(project)?;
        if !links.is_empty()
            && let Some(problem) = delivery_cases::change_blocker(c, project, &pins, &links)?
        {
            return Ok(Some(problem));
        }
        if !specs.is_empty() {
            let mut include = HashSet::new();
            for s in &specs {
                match py::at(s, "path")? {
                    Value::String(p) => {
                        include.insert(p.clone());
                    }
                    _ => return Err(Error::raised("TypeError")),
                }
            }
            let mut git = super::delivery::git_fn;
            let files = delivery_inputs::source(project, &pins, &mut git, Some(&include))?;
            for spec in &specs {
                if matches(&files, spec)? {
                    return Ok(Some("change_already_matched"));
                }
            }
        }
        Ok(None)
    })();
    match attempt {
        Err(e)
            if py::is_error(&e)
                || ["OSError", "TimeoutExpired", "ValueError"]
                    .iter()
                    .any(|cls| py::raised(&e, cls)) =>
        {
            Ok(Some("change_source_unavailable"))
        }
        other => other,
    }
}

/// `receipts(run, files, ticket, binding, observed)`: check the pinned candidate. Store receipts
/// without duplicating file contents.
pub fn receipts(
    run: &Value,
    files: &Files,
    ticket: &Value,
    binding: &Value,
    observed: &[Value],
) -> Result<Vec<Value>, Error> {
    require(
        !py::truthy(py::at(binding, "unresolved")?),
        "unverified_acceptance",
        "",
    )?;
    let seen = text_set(observed)?;
    let empty = json!({});
    let mut evidence = Vec::new();
    for row in py::iterate(py::at(binding, "criteria")?)? {
        let idx = py::at(&row, "index")?.clone();
        let mut item = json!({"index": idx, "checks": py::at(&row, "checks")?});
        let wanted = text_set(&py::iterate(&item["checks"])?)?;
        let mut missing: Vec<Value> = Vec::new();
        for x in &wanted {
            if !seen.iter().any(|y| py::eq(x, y)) {
                missing.push(x.clone());
            }
        }
        if !missing.is_empty() {
            item["missing"] = Value::Array(sorted(missing)?);
        }
        if let Some(coverage) = row.get("coverage") {
            item["coverage"] = coverage.clone();
        }
        if let Some(link) = row.get("link") {
            let cases = delivery_cases::observe(run, link)?;
            let mut failed = false;
            for observation in &cases {
                if !is(py::at(observation, "state")?, "passed") {
                    failed = true;
                    break;
                }
            }
            item["cases"] = Value::Array(cases);
            if failed {
                let mut all = py::iterate(py::get(&item, "missing", &json!([]))?)?;
                all.push(py::at(link, "check")?.clone());
                item["missing"] = Value::Array(sorted(text_set(&all)?)?);
            }
        }
        if row.get("path").is_some() {
            let acceptance = py::at(ticket, "acceptance")?;
            let claim = match (acceptance, idx.as_u64()) {
                (Value::Array(list), Some(i)) => list
                    .get(i as usize)
                    .ok_or_else(|| Error::raised("IndexError"))?,
                _ => return Err(Error::new(FALLBACK, "criterion index")),
            };
            let spec = lookup(py::at(ticket, "verification")?, claim)?
                .ok_or_else(|| Error::raised("KeyError"))?;
            require(
                py::eq(&json!(hash(spec)?), py::at(&row, "assertion")?),
                "stale_acceptance",
                "",
            )?;
            item["path"] = py::at(&row, "path")?.clone();
            item["operator"] = py::at(&row, "operator")?.clone();
            item["assertion"] = py::at(&row, "assertion")?.clone();
            item["matched"] = json!(matches(files, spec)?);
        }
        if let Some(prd) = row.get("prd") {
            let reviews = py::get(run, "prd_reviews", &empty)?;
            let group = lookup(reviews, prd)?;
            match group {
                Some(group) if py::truthy(group) && py::truthy(py::at(group, "passed")?) => {
                    item["journey"] = py::at(group, "evidence")?.clone();
                }
                _ => {
                    if py::within(py::get(run, "pending_prd", &empty)?, prd)? {
                        item["pending_prd"] = prd.clone();
                    } else {
                        item["missing"] = json!(["prd_conformance"]);
                    }
                }
            }
        }
        if let Some(instrument) = row.get("instrument") {
            item["instrument"] = instrument.clone();
        }
        evidence.push(item);
    }
    Ok(evidence)
}

fn criterion<'a>(ticket: &'a Value, index: &Value) -> Result<&'a Value, Error> {
    match (py::at(ticket, "acceptance")?, index.as_u64()) {
        (Value::Array(list), Some(i)) => list
            .get(i as usize)
            .ok_or_else(|| Error::raised("IndexError")),
        _ => Err(Error::new(FALLBACK, "criterion index")),
    }
}

/// `review(c, run, files, ticket, observed, before, authored)`: fills `run["review"]` in place.
#[allow(clippy::too_many_arguments)]
pub fn review(
    c: &Store,
    run: &mut Value,
    files: &Files,
    ticket: &Value,
    observed: &[Value],
    before: Option<&Files>,
    authored: &Files,
) -> Result<(), Error> {
    let spec = py::at(run, "plan")?.clone();
    if !py::at(run, "review")?.is_object() {
        return Err(Error::raised("TypeError"));
    }
    let acceptance = py::at(&spec, "acceptance")?;
    let criteria = receipts(run, files, ticket, acceptance, observed)?;
    let count = criteria.len();
    run["review"]["criteria"] = Value::Array(criteria);
    let planned = py::iterate(py::at(acceptance, "criteria")?)?;
    for i in 0..count {
        let item = &mut run["review"]["criteria"][i];
        let index = py::at(item, "index")?.clone();
        let row = match index.as_u64() {
            Some(i) => planned
                .get(i as usize)
                .ok_or_else(|| Error::raised("IndexError"))?,
            None => return Err(Error::new(FALLBACK, "criterion index")),
        };
        if py::truthy(py::get(row, "must_change", &Value::Null)?) {
            item["must_change"] = json!(true);
        }
        if item.get("path").is_some() {
            let claim = criterion(ticket, &index)?;
            let assertion = lookup(py::at(ticket, "verification")?, claim)?
                .ok_or_else(|| Error::raised("KeyError"))?;
            // Generated release metadata must never satisfy an unmet source contract.
            let matched = py::at(item, "matched")?.clone();
            item["matched"] = if py::truthy(&matched) {
                json!(matches(authored, assertion)?)
            } else {
                matched
            };
            if let Some(before) = before {
                item["matched_before"] = json!(matches(before, assertion)?);
            }
            if py::truthy(py::get(item, "must_change", &Value::Null)?)
                && py::get(item, "matched_before", &Value::Null)? != &json!(false)
            {
                item["change_problem"] = json!(if before.is_some() {
                    "already_matched"
                } else {
                    "missing_base"
                });
            }
        }
    }
    run["review"]["companions"] = json!({});
    let Value::Object(companions) = py::at(&spec, "companions")? else {
        return Err(Error::raised("AttributeError"));
    };
    for (tid, binding) in companions {
        let other = c.need("ticket", tid)?;
        let found = receipts(run, files, &other, binding, observed)?;
        run["review"]["companions"][tid] = Value::Array(found);
        let mut unverified = py::iterate(py::at(&run["review"], "unverified")?)?;
        let seen = text_set(observed)?;
        for check in text_set(&py::iterate(py::at(binding, "policy_checks")?)?)? {
            if !seen.iter().any(|y| py::eq(&check, y)) {
                unverified.push(check);
            }
        }
        run["review"]["unverified"] = Value::Array(sorted(text_set(&unverified)?)?);
    }
    let mut passed = true;
    for r in py::iterate(py::at(run, "tests")?)? {
        if !is(py::at(&r, "state")?, "passed") {
            passed = false;
            break;
        }
    }
    if !passed {
        return Ok(());
    }
    require(
        !py::truthy(py::at(&run["review"], "unverified")?),
        "incomplete_coverage",
        "",
    )?;
    let mut groups = vec![run["review"]["criteria"].clone()];
    if let Value::Object(m) = &run["review"]["companions"] {
        groups.extend(m.values().cloned());
    }
    for evidence in &groups {
        let items = py::iterate(evidence)?;
        let mut missing = false;
        for item in &items {
            if py::truthy(py::get(item, "missing", &Value::Null)?) {
                missing = true;
                break;
            }
        }
        require(!missing, "incomplete_coverage", "")?;
        let mut mismatch = false;
        for item in &items {
            if py::get(item, "matched", &Value::Null)? == &json!(false) {
                mismatch = true;
                break;
            }
        }
        require(!mismatch, "acceptance_mismatch", "")?;
    }
    // A surviving companion is a preservation check. Only the primary assignment must
    // demonstrate a new result on this candidate.
    let mut rows = py::iterate(&run["review"]["criteria"])?;
    let mut needs_change = before.is_some();
    if needs_change {
        for row in &rows {
            if py::get(row, "matched_before", &Value::Null)? == &json!(false) {
                needs_change = false;
                break;
            }
        }
    }
    let mut claimed = false;
    for row in &rows {
        if py::truthy(py::get(row, "must_change", &Value::Null)?) && row.get("cases").is_some() {
            claimed = true;
            break;
        }
    }
    if needs_change || claimed {
        let changed = delivery_cases::repaired(c, run, &mut rows)?;
        run["review"]["criteria"] = Value::Array(rows.clone());
        require(changed || !needs_change, "acceptance_unchanged", "")?;
    }
    let mut problem = false;
    for row in &rows {
        if py::truthy(py::get(row, "change_problem", &Value::Null)?) {
            problem = true;
            break;
        }
    }
    require(!problem, "acceptance_unchanged", "")
}

/// `feedback(c, t)`: brief the retry with the last failed observation, never the protected
/// values. `None` reads as `Value::Null`.
pub fn feedback(c: &Store, t: &Value) -> Result<Value, Error> {
    if !py::truthy(py::get(t, "candidate", &Value::Null)?) {
        return Ok(Value::Null);
    }
    let candidate = py::at(t, "candidate")?;
    let proof = c.get_value("proof", candidate)?;
    let proof = match proof {
        Some(p)
            if py::truthy(&p)
                && !py::truthy(py::at(&p, "passed")?)
                && !is(py::at(&p, "state")?, "running") =>
        {
            p
        }
        _ => return Ok(Value::Null),
    };
    if is(py::at(&proof, "state")?, "interrupted") {
        // Older controllers retained just the interruption on the candidate.
        return Ok(json!({
            "candidate": candidate, "run": py::at(&proof, "run")?,
            "reason": py::get(&proof, "reason", &json!("interrupted"))?, "failures": [],
        }));
    }
    let run = c.need_value("verification", py::at(&proof, "run")?)?;
    let empty = json!({});
    let none = json!([]);
    let review = py::get(&run, "review", &empty)?;
    let criteria = py::get(review, "criteria", &none)?;
    let mut specific = false;
    for row in py::iterate(criteria)? {
        if py::truthy(py::get(&row, "change_problem", &Value::Null)?) {
            specific = true;
            break;
        }
    }
    let mut groups = vec![(py::at(t, "id")?.clone(), criteria.clone())];
    let companions = py::get(review, "companions", &empty)?;
    let Value::Object(companions) = companions else {
        return Err(Error::raised("AttributeError"));
    };
    for (tid, rows) in companions {
        groups.push((json!(tid), rows.clone()));
    }
    let unchanged = is(
        py::get(&proof, "reason", &Value::Null)?,
        "acceptance_unchanged",
    );
    let mut failures = Vec::new();
    'groups: for (tid, rows) in groups {
        for row in py::iterate(&rows)? {
            let failed = py::get(&row, "matched", &Value::Null)? == &json!(false)
                || py::truthy(py::get(&row, "missing", &Value::Null)?)
                || (unchanged
                    && py::truthy(py::get(
                        &row,
                        if specific {
                            "change_problem"
                        } else {
                            "matched_before"
                        },
                        &Value::Null,
                    )?));
            if failed {
                let mut entry = Map::new();
                entry.insert("ticket".into(), tid.clone());
                for k in [
                    "index",
                    "path",
                    "operator",
                    "matched",
                    "matched_before",
                    "missing",
                    "change_problem",
                ] {
                    if let Some(v) = py::get_opt(&row, k)? {
                        entry.insert(k.into(), v.clone());
                    }
                }
                failures.push(Value::Object(entry));
                if failures.len() == 8 {
                    break 'groups;
                }
            }
        }
    }
    Ok(json!({
        "candidate": candidate, "run": py::at(&proof, "run")?,
        "reason": py::get(&proof, "reason", &Value::Null)?, "failures": failures,
    }))
}

/// `work.explain(c, t, preview=True)`.
fn work_explain(c: &mut Store, t: &Value) -> Result<Value, Error> {
    super::work::explain(c, t, true, None)
}

/// `inspect(c, a)`: spend the lookup work only when an agent requests refinement.
pub fn inspect(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let Value::Object(args) = a else {
        return Err(Error::raised("TypeError"));
    };
    require(
        args.keys()
            .all(|k| ["ticket", "project", "changes", "baseline"].contains(&k.as_str())),
        "invalid_refinement",
        "",
    )?;
    let mut t = c.need_value("ticket", py::at(a, "ticket")?)?;
    let owner = py::at(&t, "project")?.clone();
    require(
        py::eq(args.get("project").unwrap_or(&owner), &owner),
        "scope",
        "",
    )?;
    let p = c.need_value("project", &owner)?;
    let empty = json!({});
    let changes = args.get("changes").unwrap_or(&empty).clone();
    let allowed = [
        "value",
        "scope",
        "rules",
        "acceptance",
        "verification",
        "dependencies",
        "risk",
        "recovery",
        "instructions",
        "embedded_refresh",
    ];
    let ok = match &changes {
        Value::Object(m) => m.keys().all(|k| allowed.contains(&k.as_str())),
        _ => false,
    };
    require(ok, "invalid_refinement", "")?;
    let changed = py::truthy(&changes);
    if changed {
        amend(c, &mut t, &changes)?;
    }
    let inventory = delivery_cases::inventory(&p, &t)?;
    let result = plan(c, &p, &t, Some(&inventory))?;
    let pins = knowledge::pins(c, &t, None)?;
    let admission = work_explain(c, &t)?;
    let reasons = py::at(&admission, "reasons")?.clone();
    let investigation = ticket_investigation::current(c, &p, &t)?;
    let query = ticket_investigation::query(&t, &investigation)?;
    let sources = knowledge::search(
        c,
        &json!({"project": py::at(&p, "id")?, "query": query, "limit": 5}),
        None,
        None,
    )?;
    let mut history = Vec::new();
    for r in c.all("counterexample")? {
        if py::eq(py::at(&r, "project")?, py::at(&p, "id")?)
            && (!py::truthy(py::get(&t, "prd", &Value::Null)?)
                || py::eq(py::at(&r, "prd")?, py::at(&t, "prd")?))
        {
            history.push(json!({
                "id": py::at(&r, "id")?, "revision": py::at(&r, "rev")?,
                "prd": py::at(&r, "prd")?, "state": py::at(&r, "state")?,
            }));
        }
    }
    let history: Vec<Value> = history.split_off(history.len().saturating_sub(5));
    let reason_list = py::iterate(&reasons)?;
    let missing_inputs = if py::within(&reasons, &json!("missing_outcome_input"))? {
        json!(ticket_investigation::missing_inputs(c, &t)?)
    } else {
        json!([])
    };
    let mut out = Map::new();
    let put = |out: &mut Map<String, Value>, k: &str, v: Value| {
        out.insert(k.into(), v);
    };
    put(&mut out, "project", py::at(&p, "id")?.clone());
    put(&mut out, "ticket", py::at(&t, "id")?.clone());
    put(&mut out, "revision", py::at(&t, "rev")?.clone());
    put(&mut out, "source", py::at(&t, "source")?.clone());
    put(
        &mut out,
        "external",
        py::get(&t, "external", &Value::Null)?.clone(),
    );
    put(
        &mut out,
        "tracker_revision",
        py::get(&t, "tracker_revision", &Value::Null)?.clone(),
    );
    put(&mut out, "investigation", investigation.clone());
    put(
        &mut out,
        "implementation",
        json!({
            "ready": py::at(&admission, "eligible")?, "blockers": reasons,
            "missing_inputs": missing_inputs, "preview": changed, "worker": "local",
        }),
    );
    for k in [
        "value",
        "dependencies",
        "rules",
        "risk",
        "budget",
        "recovery",
    ] {
        put(&mut out, k, py::at(&t, k)?.clone());
    }
    put(
        &mut out,
        "instructions",
        py::get(&t, "instructions", &Value::Null)?.clone(),
    );
    for k in ["title", "acceptance", "scope"] {
        put(&mut out, k, py::at(&t, k)?.clone());
    }
    let Value::Object(fields) = &result else {
        return Err(Error::raised("TypeError"));
    };
    for (k, v) in fields {
        put(&mut out, k, v.clone());
    }
    put(&mut out, "blockers", reasons.clone());
    put(&mut out, "prior_failure", feedback(c, &t)?);
    put(
        &mut out,
        "requirements",
        py::get(&t, "requirements", &json!([]))?.clone(),
    );
    put(
        &mut out,
        "exclusions",
        py::get(&t, "exclusions", &json!([]))?.clone(),
    );
    put(
        &mut out,
        "applicable_checks",
        Value::Array(sorted(checks(&p, &t, &inventory)?)?),
    );
    put(&mut out, "decision_revisions", pins.clone());
    put(&mut out, "available_cases", inventory.clone());
    let evidence = if changed {
        Value::Null
    } else {
        delivery_cases::evidence(
            c,
            &p,
            &t,
            args.get("baseline").unwrap_or(&Value::Null),
            &fingerprint(&t)?,
            &pins,
        )?
    };
    put(&mut out, "evidence", evidence);
    let mut references = Vec::new();
    let mut found = py::iterate(py::at(&sources, "documents")?)?;
    found.extend(py::iterate(py::at(&sources, "sources")?)?);
    for s in found {
        let mut r = Map::new();
        for k in ["repo", "path", "line", "revision"] {
            r.insert(k.into(), py::get(&s, k, &Value::Null)?.clone());
        }
        references.push(Value::Object(r));
    }
    put(&mut out, "references", Value::Array(references));
    put(&mut out, "counterexamples", Value::Array(history));
    put(&mut out, "grants_execution", json!(false));
    let refine = py::truthy(py::at(&result, "unresolved")?) || {
        let mut found = false;
        for b in &reason_list {
            let Value::String(b) = b else {
                return Err(Error::raised("AttributeError"));
            };
            if b.starts_with("missing_") || b == "source_changed" {
                found = true;
                break;
            }
        }
        found
    };
    let next = if changed {
        "ticket.revise"
    } else if refine {
        "refine"
    } else {
        "explain"
    };
    put(&mut out, "next", json!(next));
    Ok(Value::Object(out))
}

fn review_target(c: &mut Store, t: &Value, target: &Value) -> Result<Value, Error> {
    super::publication::review_target(c, t, target)
}

/// `amend(c, t, changes)`: apply proposed changes to `t` in place and validate the result.
pub fn amend(c: &mut Store, t: &mut Value, changes: &Value) -> Result<(), Error> {
    let Value::Object(changes_map) = changes else {
        return Err(Error::raised("TypeError"));
    };
    let has = |k: &str| changes_map.contains_key(k);
    require(
        !py::truthy(py::at(t, "attempt")?)
            && !one_of(py::at(t, "state")?, &["completed", "cancelled", "rejected"]),
        "active_or_complete",
        "",
    )?;
    if py::truthy(py::get(t, "instrument", &Value::Null)?)
        || py::truthy(py::get(t, "consultation", &Value::Null)?)
    {
        require(
            changes_map
                .keys()
                .all(|k| ["authorized", "priority", "budget"].contains(&k.as_str())),
            "protected",
            "",
        )?;
    }
    if one_of(py::at(t, "state")?, &["integrated", "observing"]) {
        let legacy = is(py::at(t, "state")?, "integrated") && {
            let proof = c.need_value("proof", py::at(t, "candidate")?)?;
            !py::within(py::at(&proof, "manifest")?, &json!("acceptance"))?
        };
        require(
            legacy && changes_map.len() == 1 && has("verification"),
            "protected",
            "",
        )?;
    }
    if py::truthy(py::get(t, "release_request", &Value::Null)?) {
        require(!has("scope"), "protected", "")?;
    }
    for key in ["scope", "dependencies", "rules", "acceptance", "profiles"] {
        if let Some(v) = changes_map.get(key) {
            let ok = matches!(v, Value::Array(list)
                if list.iter().all(|x| matches!(x, Value::String(s) if !s.is_empty())));
            require(ok, &format!("invalid_{key}"), "")?;
        }
    }
    if py::truthy(py::get(t, "prd", &Value::Null)?) && has("scope") {
        let prd = c.need_value("prd", py::at(t, "prd")?)?;
        require(
            scopes::within(&changes_map["scope"], py::at(&prd, "scope")?)?,
            "scope_creep",
            "",
        )?;
    }
    if has("embedded_refresh") {
        // Only a previously proposed refresh may be rebound. Its old authorization
        // cannot travel to a different checkout or a changed renderer.
        let target = &changes_map["embedded_refresh"];
        let ok = py::within(t, &json!("embedded_refresh"))?
            && match target {
                Value::Object(m) => {
                    m.len() == 2
                        && m.contains_key("repository")
                        && m.contains_key("binding")
                        && py::eq(
                            &m["repository"],
                            py::at(py::at(t, "embedded_refresh")?, "repository")?,
                        )
                        && m["binding"].as_str().is_some_and(|b| {
                            b.len() == 64
                                && b.bytes().all(|c| matches!(c, b'a'..=b'f' | b'0'..=b'9'))
                        })
                }
                _ => false,
            };
        require(ok, "invalid_embedded_refresh", "")?;
        if !py::eq(target, py::at(t, "embedded_refresh")?) {
            require(
                !py::truthy(changes_map.get("authorized").unwrap_or(&Value::Null)),
                "review_required",
                "",
            )?;
            t["authorized"] = json!(false);
        }
    }
    if has("acceptance") {
        if let Some(Value::Object(current)) = t.get("verification").cloned() {
            let stale = py::truthy(py::get(t, "source_changed", &Value::Null)?);
            let mut kept = Map::new();
            for (name, v) in current {
                if py::within(&changes_map["acceptance"], &json!(name))? && !stale {
                    kept.insert(name, v);
                }
            }
            t["verification"] = Value::Object(kept);
        } else if t.get("verification").is_some() {
            return Err(Error::raised("AttributeError"));
        }
        if let Value::Object(m) = t {
            m.shift_remove("source_changed");
        }
    }
    require(
        !py::truthy(py::get(t, "review_submission", &Value::Null)?),
        "protected",
        "",
    )?;
    if has("review_target")
        || (py::truthy(py::get(t, "review_target", &Value::Null)?) && has("scope"))
    {
        let proposed = py::merge(t, changes.clone());
        review_target(c, &proposed, py::at(&proposed, "review_target")?)?;
        if py::truthy(py::at(t, "tries")?) {
            require(
                py::eq(
                    py::at(py::at(&proposed, "review_target")?, "remote")?,
                    py::at(py::at(t, "review_target")?, "remote")?,
                ),
                "protected",
                "",
            )?;
        }
    }
    if let Value::Object(m) = t {
        for (k, v) in changes_map {
            m.insert(k.clone(), v.clone());
        }
    }
    validate(t)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{case_store, check, store, unhex, vectors};

    fn files(v: &Value) -> Vec<(String, i64, Vec<u8>)> {
        v.as_object()
            .unwrap()
            .iter()
            .map(|(k, e)| {
                (
                    k.clone(),
                    e[0].as_i64().unwrap(),
                    unhex(e[1].as_str().unwrap()),
                )
            })
            .collect()
    }

    /// `validate`, `fingerprint`, `matches`, `checks`, `plan` and `feedback` against
    /// `vectors/port_y.json` (recorded by `vectors/gen_port_y.py`).
    #[test]
    fn matches_python() {
        let (_home, empty) = store(&json!([]), &json!([]), &json!([]), 4);
        let mut seen = 0;
        for case in vectors("port_y") {
            let a = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "ticket_refinement.validate" => validate(&a[0]).map(|()| Value::Null),
                "ticket_refinement.fingerprint" => fingerprint(&a[0]),
                "ticket_refinement.matches" => matches(&files(&a[0]), &a[1]).map(Value::Bool),
                "ticket_refinement.checks" => checks(&a[0], &a[1], &a[2]).map(|ids| {
                    let mut ids: Vec<String> = ids
                        .iter()
                        .map(|v| v.as_str().unwrap().to_string())
                        .collect();
                    ids.sort();
                    json!(ids)
                }),
                "ticket_refinement.plan" => plan(&empty, &a[0], &a[1], Some(&a[2])),
                "ticket_refinement.plan_store" => {
                    let (_h, c) = case_store(&case);
                    plan(&c, &a[0], &a[1], Some(&a[2]))
                }
                "ticket_refinement.feedback" => {
                    let (_h, c) = case_store(&case);
                    feedback(&c, &a[0])
                }
                _ => continue,
            };
            check(&case, got);
            seen += 1;
        }
        assert!(seen > 140, "{seen}");
    }
}
