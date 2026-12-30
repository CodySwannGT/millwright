//! Port of `engine/intent.py`: resolve the known parts of a project decision before asking its
//! owner. Helper-only: `knowledge` (the `intent.*` and `decision.*` operations), `work`,
//! `readiness`, `delivery_scope` and `delivery_cases` call it.
//!
//! `intent_sources`, `code_review.policy` and `knowledge.governing` are not in Rust in this branch
//! yet: the local shims below send the request back to Python before any effect.

use super::{execution, scopes};
use crate::py;
use crate::pylib;
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store, now, require, safe};
use serde_json::{Map, Value, json};

/// `engine/intent_sources.py`, not in Rust yet.
mod intent_sources {
    use mw_store::Error;
    use serde_json::Value;

    pub fn valid(_kind: &Value, _value: &Value) -> Result<bool, Error> {
        Err(crate::pending("intent_sources.valid"))
    }

    pub fn validate(_field: &Value) -> Result<(), Error> {
        Err(crate::pending("intent_sources.validate"))
    }

    pub fn observations(_project: &Value, _fields: &Value) -> Result<Vec<Value>, Error> {
        Err(crate::pending("intent_sources.observations"))
    }
}

/// `code_review.policy` and `knowledge.governing`, not in Rust yet.
mod other {
    use mw_store::{Error, Store};
    use serde_json::Value;

    pub fn code_review_policy(_policy: &Value) -> Result<(), Error> {
        Err(crate::pending("code_review.policy"))
    }

    /// `knowledge.governing(c, key, project)`: the decision in force, or `None`.
    pub fn governing(_c: &Store, _key: &str, _project: &Value) -> Result<Value, Error> {
        Err(crate::pending("knowledge.governing"))
    }
}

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

/// A record id from stored data, as text.
fn text_id(v: &Value) -> Result<String, Error> {
    v.as_str()
        .map(String::from)
        .ok_or_else(|| Error::new(FALLBACK, "non-text record id"))
}

/// `len(x)` of a list, dict or string; TypeError otherwise.
fn length(v: &Value) -> Result<usize, Error> {
    match v {
        Value::Array(a) => Ok(a.len()),
        Value::Object(m) => Ok(m.len()),
        Value::String(s) => Ok(py::len(s)),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `d.keys()` of a dict, AttributeError otherwise.
fn keys(d: &Value) -> Result<Vec<String>, Error> {
    match d {
        Value::Object(m) => Ok(m.keys().cloned().collect()),
        _ => Err(Error::raised("AttributeError")),
    }
}

/// `set(x)` of an iterable, deduplicated with Python equality (the first equal item stays).
fn set_of(v: &Value) -> Result<Vec<Value>, Error> {
    let mut out: Vec<Value> = Vec::new();
    for x in py::iterate(v)? {
        py::hashable(&x)?;
        if !out.iter().any(|y| py::eq(y, &x)) {
            out.push(x);
        }
    }
    Ok(out)
}

fn has(items: &[Value], x: &Value) -> bool {
    items.iter().any(|y| py::eq(y, x))
}

/// `sorted(items)`, TypeError where Python cannot order two items.
fn sorted(mut items: Vec<Value>) -> Result<Vec<Value>, Error> {
    let uniform =
        items.iter().all(Value::is_string) || items.iter().all(|v| v.is_number() || v.is_boolean());
    if !uniform {
        for a in &items {
            for b in &items {
                py::ordering(a, b)?;
            }
        }
    }
    py::sort_by_key(&mut items, Value::clone);
    Ok(items)
}

/// `check_rules(command)`: the decisions bound into a check's arguments.
pub fn check_rules(command: &Value) -> Result<Vec<Value>, Error> {
    let argv = get_or(command, "argv", json!([]))?;
    let mut out: Vec<Value> = Vec::new();
    for arg in py::iterate(&argv)? {
        if arg.is_object() {
            let d = at(&arg, "decision")?;
            py::hashable(&d)?;
            if !has(&out, &d) {
                out.push(d);
            }
        }
    }
    Ok(out)
}

/// `applicable(policy, ticket, command)`: a ticket can expand a decision boundary but cannot opt out
/// of a protected input.
pub fn applicable(policy: &Value, ticket: &Value, command: &Value) -> Result<bool, Error> {
    let rules = check_rules(command)?;
    if rules.is_empty() || py::within(&get_or(policy, "required", json!([]))?, &at(command, "id")?)?
    {
        return Ok(true);
    }
    let mut shared = false;
    for r in py::iterate(&at(ticket, "rules")?)? {
        py::hashable(&r)?;
        shared |= has(&rules, &r);
    }
    if shared {
        return Ok(true);
    }
    let scope = at(ticket, "scope")?;
    let intent = get_or(policy, "intent", json!({}))?;
    for rule in &rules {
        let definition = match &intent {
            Value::Object(m) => match rule {
                Value::String(k) => m.get(k).cloned().unwrap_or(Value::Null),
                _ => Value::Null,
            },
            _ => return Err(Error::raised("AttributeError")),
        };
        if !py::truthy(&definition) {
            return Ok(true);
        }
        let fields = at(&definition, "fields")?;
        let Value::Object(fields) = fields else {
            return Err(Error::raised("AttributeError"));
        };
        for field in fields.values() {
            for src in py::iterate(&get_or(field, "sources", json!([]))?)? {
                let (repo, path) = (at(&src, "repo")?, at(&src, "path")?);
                let (Value::String(repo), Value::String(path)) = (repo, path) else {
                    return Err(Error::raised("TypeError"));
                };
                if scopes::matches(&format!("{repo}/{path}"), &scope)? {
                    return Ok(true);
                }
            }
        }
    }
    let paths = get(command, "applies_to")?;
    if py::truthy(&paths) {
        return scopes::overlaps(&scope, &paths);
    }
    // Plain text and other document formats can be runtime inputs.
    Ok(true)
}

/// `document_scope(scope)`.
pub fn document_scope(scope: &Value) -> Result<bool, Error> {
    if !py::truthy(scope) {
        return Ok(false);
    }
    for name in py::iterate(scope)? {
        let Value::String(name) = name else {
            return Err(Error::raised("AttributeError"));
        };
        let lower = pylib::text::lower(&name);
        if ![".svg", ".md", ".txt", ".rst"]
            .iter()
            .any(|s| lower.ends_with(s))
        {
            return Ok(false);
        }
    }
    Ok(true)
}

/// `validate(c, project, policy)`: the decision bindings and intent rules of a project policy.
pub fn validate(c: &Store, project: &Value, policy: &Value) -> Result<(), Error> {
    let Value::Object(pol) = policy else {
        return Err(Error::raised("TypeError"));
    };
    if pol.contains_key("code_review") {
        other::code_review_policy(policy)?;
    }
    if let Some(settings) = pol.get("execution") {
        execution::validate(settings, false)?;
    }
    for command in py::iterate(&get_or(policy, "checks", json!([]))?)? {
        let argv = get_or(&command, "argv", json!([]))?;
        for (index, arg) in py::iterate(&argv)?.into_iter().enumerate() {
            if arg.is_object() {
                let mut ok = false;
                if index != 0 && same_keys(&arg, &["decision", "field"]) {
                    safe_value(&arg["decision"])?;
                    safe_value(&arg["field"])?;
                    ok = true;
                }
                require(ok, "invalid_check_binding", "")?;
            }
        }
        if command.get("applies_to").is_some() {
            let paths = &command["applies_to"];
            let ok = match paths {
                Value::Array(list) => {
                    !list.is_empty()
                        && list
                            .iter()
                            .all(|x| x.as_str().is_some_and(|s| !s.is_empty()))
                        && !check_rules(&command)?.is_empty()
                }
                _ => false,
            };
            require(ok, "invalid_check_scope", "")?;
        }
    }
    let rules = get_or(policy, "intent", json!({}))?;
    require(
        rules.as_object().is_some_and(|m| m.len() <= 64),
        "invalid_intent",
        "",
    )?;
    for (rule, spec) in rules.as_object().into_iter().flatten() {
        safe(rule)?;
        require(
            same_keys(spec, &["scope", "audience", "fields"]),
            "invalid_intent",
            "",
        )?;
        let (scope, audience, fields) = (&spec["scope"], &spec["audience"], &spec["fields"]);
        require(
            scope.as_str().is_some_and(|s| {
                !py::strip(s).is_empty() && pylib::printable::isprintable(s) && py::len(s) <= 256
            }),
            "invalid_intent",
            "",
        )?;
        let ok = match audience {
            Value::Array(list) if !list.is_empty() && list.len() <= 64 => {
                for x in list {
                    safe_value(x)?;
                }
                set_of(audience)?.len() == list.len()
            }
            _ => false,
        };
        require(ok, "invalid_intent", "")?;
        require(
            fields
                .as_object()
                .is_some_and(|m| !m.is_empty() && m.len() <= 64),
            "invalid_intent",
            "",
        )?;
        for (name, field) in fields.as_object().into_iter().flatten() {
            safe(name)?;
            intent_sources::validate(field)?;
        }
        let mut sources = 0usize;
        for f in fields.as_object().into_iter().flatten().map(|(_, f)| f) {
            sources += length(&get_or(f, "sources", json!([]))?)?;
        }
        require(sources <= 128, "invalid_intent", "")?;
        // Decision IDs in this journal are instance-wide.
        for p in c.all("project")? {
            let ok = py::eq(&at(&p, "id")?, project) || {
                let intent = get_or(&at(&p, "policy")?, "intent", json!({}))?;
                !py::within(&intent, &json!(rule))?
            };
            require(ok, "scope", "")?;
        }
        let d = c.get("decision", rule)?;
        let ok = match d.filter(py::truthy) {
            None => true,
            Some(d) => py::eq(&at(&d, "project")?, project) && py::eq(&at(&d, "scope")?, scope),
        };
        require(ok, "scope", "")?;
        for q in c.all("question")? {
            if py::eq(&at(&q, "state")?, &json!("pending"))
                && py::eq(&at(&q, "rule")?, &json!(rule))
            {
                let ok = py::eq(&at(&q, "project")?, project)
                    && (py::truthy(&get(&q, "discovery")?)
                        || (py::eq(&at(&q, "audience")?, audience)
                            && py::eq(&at(&q, "scope")?, scope)
                            && {
                                let wanted = set_of(&at(&q, "fields")?)?;
                                let allowed = set_of(fields)?;
                                wanted.iter().all(|x| has(&allowed, x))
                            }));
                require(ok, "pending_decision", "")?;
            }
        }
    }
    Ok(())
}

fn same_keys(a: &Value, fields: &[&str]) -> bool {
    a.as_object()
        .is_some_and(|m| m.len() == fields.len() && m.keys().all(|k| fields.contains(&k.as_str())))
}

/// `known(spec, decision)`: the answered fields of a decision that still fit the spec.
pub fn known(spec: &Value, decision: &Value) -> Result<Value, Error> {
    if !py::truthy(decision) || !py::eq(&at(decision, "scope")?, &at(spec, "scope")?) {
        return Ok(json!({}));
    }
    let answer = get(decision, "answer")?;
    let values = if py::truthy(&answer) {
        answer
    } else {
        json!({})
    };
    let mut out = Map::new();
    let fields = at(spec, "fields")?;
    let Value::Object(fields) = fields else {
        return Err(Error::raised("AttributeError"));
    };
    for (k, f) in fields {
        let value = get(&values, &k)?;
        if !intent_sources::valid(&at(&f, "type")?, &value)? {
            continue;
        }
        let labels = get_or(decision, "labels", json!({}))?;
        if !labels.is_object() {
            return Err(Error::raised("AttributeError"));
        }
        let label = at(&f, "label")?;
        let given = py::get_opt(&labels, &k)?.cloned().unwrap_or(label.clone());
        if py::eq(&given, &label) {
            out.insert(k.clone(), at(&values, &k)?);
        }
    }
    Ok(Value::Object(out))
}

/// `pending(c, project, rule)`: the pending questions for one rule of a project.
pub fn pending(c: &Store, project: &Value, rule: &Value) -> Result<Vec<Value>, Error> {
    let mut out = Vec::new();
    for q in c.all("question")? {
        if py::eq(&at(&q, "project")?, project)
            && py::eq(&at(&q, "rule")?, rule)
            && py::eq(&at(&q, "state")?, &json!("pending"))
        {
            out.push(q);
        }
    }
    Ok(out)
}

/// `consistent(q, spec, report)`.
pub fn consistent(q: &Value, spec: &Value, report: &Value) -> Result<bool, Error> {
    let discovery = get(q, "discovery")?;
    if py::eq(&discovery, &at(report, "discovery")?) {
        return Ok(true);
    }
    // Pre-content-pin questions can migrate at their original revision.
    let mut legacy = Vec::new();
    for row in py::iterate(&at(report, "observations")?)? {
        let Value::Object(m) = row else {
            return Err(Error::raised("AttributeError"));
        };
        let mut kept = m;
        kept.shift_remove("content");
        legacy.push(Value::Object(kept));
    }
    Ok(py::eq(
        &discovery,
        &json!(dig(&json!([spec, at(report, "base")?, legacy]))?),
    ))
}

/// `inspect(c, project, rule)`: scoped evidence, decisions and unresolved questions.
pub fn inspect(c: &Store, project: &Value, rule: &Value) -> Result<Value, Error> {
    let intent = get_or(&at(project, "policy")?, "intent", json!({}))?;
    if !intent.is_object() {
        return Err(Error::raised("AttributeError"));
    }
    let name = safe_value(rule)?;
    let spec = py::get_opt(&intent, &name)?.cloned().unwrap_or(Value::Null);
    let pid = at(project, "id")?;
    if !py::truthy(&spec) {
        return Ok(json!({"project": pid, "rule": rule, "configured": false}));
    }
    let mut tickets = Vec::new();
    for t in c.all("ticket")? {
        if py::eq(&at(&t, "project")?, &pid)
            && py::within(&at(&t, "rules")?, rule)?
            && !py::within(
                &json!(["cancelled", "rejected", "completed"]),
                &at(&t, "state")?,
            )?
            && !py::truthy(&get(&t, "external_closed")?)
        {
            tickets.push(at(&t, "id")?);
        }
    }
    let tickets = sorted(tickets)?;
    let active = other::governing(c, &name, &pid)?;
    let latest = c.get("decision", &name)?.unwrap_or_else(|| json!({}));
    let fields = at(&spec, "fields")?;
    let evidence = intent_sources::observations(project, &fields)?;
    let base = get_or(&latest, "rev", json!(0))?;
    // Keep the observed commit for audit. Only a successful read can
    // substitute a more precise content pin for the entire commit.
    let mut pins = Vec::new();
    for row in &evidence {
        let Value::Object(m) = row else {
            return Err(Error::raised("AttributeError"));
        };
        let mut kept = m.clone();
        if m.contains_key("content") {
            kept.shift_remove("revision");
        }
        pins.push(Value::Object(kept));
    }
    let fingerprint = dig(&json!([spec, base, pins]))?;
    let q = pending(c, &pid, rule)?.into_iter().next();
    let mut values = known(&spec, &active)?;
    let pins_report = json!({"discovery": fingerprint, "observations": evidence, "base": base});
    if let Some(q) = q.as_ref().filter(|q| py::truthy(q))
        && consistent(q, &spec, &pins_report)?
    {
        let Value::Object(partial) = at(q, "partial")? else {
            return Err(Error::raised("TypeError"));
        };
        if let Value::Object(v) = &mut values {
            for (k, x) in partial {
                v.insert(k, x);
            }
        }
    }
    let Value::Object(field_map) = &fields else {
        return Err(Error::raised("TypeError"));
    };
    let mut options = Map::new();
    for k in field_map.keys() {
        let mut found: Vec<Value> = Vec::new();
        for item in &evidence {
            if py::eq(&at(item, "field")?, &json!(k)) && item.get("value").is_some() {
                let v = at(item, "value")?;
                py::hashable(&v)?;
                if !has(&found, &v) {
                    found.push(v);
                }
            }
        }
        options.insert(k.clone(), json!(sorted(found)?));
    }
    let conflicting: Vec<&String> = options
        .iter()
        .filter(|(_, vs)| vs.as_array().is_some_and(|a| a.len() > 1))
        .map(|(k, _)| k)
        .collect();
    let known_keys = keys(&values)?;
    let mut missing: Vec<String> = field_map
        .keys()
        .filter(|k| !known_keys.contains(k))
        .cloned()
        .collect();
    missing.sort();
    let scheduled = py::lt(&json!(now()), &get_or(&latest, "effective", json!(0))?)?;
    Ok(json!({
        "project": pid, "rule": rule, "configured": true, "scope": at(&spec, "scope")?,
        "tickets": tickets, "decision": active, "scheduled": scheduled, "options": options,
        "discovery": pins_report["discovery"], "observations": pins_report["observations"],
        "base": pins_report["base"], "conflicting": conflicting, "known": values,
        "missing": missing, "question": q,
    }))
}

/// `draft(spec, report, partial)`: the narrowest question for the fields still missing.
pub fn draft(spec: &Value, report: &Value, partial: &Value) -> Result<Value, Error> {
    let fields = at(spec, "fields")?;
    let mut missing = Vec::new();
    for k in py::iterate(&at(report, "missing")?)? {
        if !py::within(partial, &k)? {
            missing.push(k);
        }
    }
    let report_options = at(report, "options")?;
    let mut options = Map::new();
    for k in &missing {
        let key = k
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "non-text field name"))?;
        options.insert(key.into(), at(&report_options, key)?);
    }
    // Keep raw repository text, paths and customer data out of chat.
    let Value::String(scope) = at(report, "scope")? else {
        return Err(Error::raised("TypeError"));
    };
    let mut parts = vec![format!("{scope}.")];
    for k in &missing {
        let key = k.as_str().unwrap_or_default();
        let n = length(&options[key])?;
        if n > 1 {
            parts.push(format!("Sources disagree on {key} ({n} distinct values)."));
        }
        let label = at(&at(&fields, key)?, "label")?;
        let Value::String(label) = label else {
            return Err(Error::raised("TypeError"));
        };
        parts.push(label);
    }
    let mut conflicts = Vec::new();
    for (k, values) in &options {
        if length(values)? > 1 {
            conflicts.push(k.clone());
        }
    }
    let advice = if conflicts.is_empty() {
        "Confirm the remaining choices and reuse them for all linked work.".to_string()
    } else {
        format!(
            "Test each observed alternative for {} against the intended outcome before changing the linked work.",
            conflicts.join(", ")
        )
    };
    Ok(json!({
        "fields": missing, "question": parts.join(" "), "options": options,
        "recommendation": advice, "tickets": at(report, "tickets")?, "partial": partial,
        "discovery": at(report, "discovery")?, "evidence": at(report, "observations")?,
    }))
}

/// `save(c, key, obj)`: store a question and announce it.
pub fn save(c: &Store, key: &str, obj: &Value) -> Result<Value, Error> {
    let expected = get_or(obj, "rev", json!(0))?;
    let data = obj.as_object().cloned().unwrap_or_default();
    let q = match &expected {
        Value::Number(n) if n.is_i64() => c.put("question", key, &data, n.as_i64())?,
        _ => return Err(Error::new(FALLBACK, "non-integer question revision")),
    };
    c.event("decision.required", key, &q)?;
    Ok(q)
}

/// `dict(q, state="superseded")`, stored at the question's revision.
fn supersede(c: &Store, q: &Value) -> Result<(), Error> {
    let id = text_id(&at(q, "id")?)?;
    let rev = at(q, "rev")?;
    let data = py::merge(q, json!({"state": "superseded"}));
    let data = data.as_object().cloned().unwrap_or_default();
    match &rev {
        Value::Number(n) if n.is_i64() => c.put("question", &id, &data, n.as_i64())?,
        _ => return Err(Error::new(FALLBACK, "non-integer question revision")),
    };
    Ok(())
}

/// `reconcile(c, project, rules=None)`: refresh the configured decision requests of a project.
pub fn reconcile(c: &Store, project: &Value, rules: Option<&[Value]>) -> Result<(), Error> {
    let specs = get_or(&at(project, "policy")?, "intent", json!({}))?;
    let pid = at(project, "id")?;
    let names = match rules {
        None => py::iterate(&specs)?,
        Some(list) => set_of(&Value::Array(list.to_vec()))?,
    };
    for rule in sorted(names)? {
        let spec = match (&specs, &rule) {
            (Value::Object(m), Value::String(k)) => m.get(k).cloned().unwrap_or(Value::Null),
            (Value::Object(_), _) => Value::Null,
            _ => return Err(Error::raised("AttributeError")),
        };
        let qs = pending(c, &pid, &rule)?;
        if !py::truthy(&spec) {
            for q in &qs {
                if py::truthy(&get(q, "discovery")?) {
                    supersede(c, q)?;
                }
            }
            continue;
        }
        if qs.is_empty() {
            let mut linked = false;
            for t in c.all("ticket")? {
                if py::eq(&at(&t, "project")?, &pid) && py::within(&at(&t, "rules")?, &rule)? {
                    linked = true;
                    break;
                }
            }
            if !linked {
                continue;
            }
        }
        let report = inspect(c, project, &rule)?;
        let mut q = report["question"].clone();
        if py::truthy(&q) && !py::truthy(&get(&q, "discovery")?) {
            continue; // Explicit reconsideration has its own question and audience.
        }
        if py::truthy(&report["scheduled"])
            || !py::truthy(&report["tickets"])
            || !py::truthy(&report["missing"])
        {
            if py::truthy(&q) {
                supersede(c, &q)?;
            }
            continue;
        }
        let key = dig(&json!(["intent", pid, rule, report["base"]]))?;
        if py::truthy(&q) && !py::eq(&at(&q, "id")?, &json!(key)) {
            supersede(c, &q)?;
            q = Value::Null;
        }
        let partial = if py::truthy(&q) && consistent(&q, &spec, &report)? {
            at(&q, "partial")?
        } else {
            json!({})
        };
        let mut data = draft(&spec, &report, &partial)?;
        if py::truthy(&q) && py::eq(&at(&q, "discovery")?, &report["discovery"]) {
            data["evidence"] = at(&q, "evidence")?;
        }
        if py::truthy(&q) {
            let mut same = true;
            for (k, v) in data.as_object().into_iter().flatten() {
                if !py::eq(&at(&q, k)?, v) {
                    same = false;
                    break;
                }
            }
            if same {
                continue;
            }
        }
        let rev = get_or(
            &c.get("question", &key)?.unwrap_or_else(|| json!({})),
            "rev",
            json!(0),
        )?;
        let mut obj = json!({
            "project": pid, "rule": rule, "scope": at(&spec, "scope")?,
            "audience": at(&spec, "audience")?, "state": "pending", "issuer": c.actor,
            "base": report["base"], "rev": rev,
        });
        for (k, v) in data.as_object().into_iter().flatten() {
            obj[k] = v.clone();
        }
        save(c, &key, &obj)?;
    }
    Ok(())
}

/// `answer(c, project, q, a)`: a complete decision input, or a narrower pending question.
pub fn answer(
    c: &Store,
    project: &Value,
    q: &Value,
    a: &Value,
) -> Result<(Option<Value>, Option<Value>), Error> {
    let key = at(q, "rule")?;
    let intent = get_or(&at(project, "policy")?, "intent", json!({}))?;
    let spec = match (&intent, &key) {
        (Value::Object(m), Value::String(k)) => m.get(k).cloned().unwrap_or(Value::Null),
        (Value::Object(_), _) => {
            py::hashable(&key)?;
            Value::Null
        }
        _ => return Err(Error::raised("AttributeError")),
    };
    let ok = py::truthy(&spec)
        && py::eq(&at(q, "audience")?, &at(&spec, "audience")?)
        && py::eq(&at(q, "scope")?, &at(&spec, "scope")?);
    require(ok, "scope", "")?;
    let values = get(a, "answer")?;
    let fields = at(&spec, "fields")?;
    let ok = match &values {
        Value::Object(m) if !m.is_empty() => {
            let asked = set_of(&at(q, "fields")?)?;
            let mut ok = m.keys().all(|k| has(&asked, &json!(k)));
            if ok {
                for (k, v) in m {
                    let field = match &fields {
                        Value::Object(f) => f.get(k),
                        _ => return Err(Error::raised("TypeError")),
                    };
                    let Some(field) = field else {
                        ok = false;
                        break;
                    };
                    if !intent_sources::valid(&at(field, "type")?, v)? {
                        ok = false;
                        break;
                    }
                }
            }
            ok
        }
        _ => false,
    };
    require(ok, "invalid_answer", "")?;
    let rule = text_id(&key)?;
    let existing = known(&spec, &other::governing(c, &rule, &at(project, "id")?)?)?;
    let mut values = values;
    if py::truthy(&get(q, "discovery")?) {
        let report = inspect(c, project, &key)?;
        require(
            consistent(q, &spec, &report)? && py::eq(&report["tickets"], &at(q, "tickets")?),
            "stale_evidence",
            "",
        )?;
        let partial = py::merge(&at(q, "partial")?, values.clone());
        let answered = keys(&values)?;
        let open = set_of(&at(q, "fields")?)?
            .into_iter()
            .any(|f| !f.as_str().is_some_and(|f| answered.iter().any(|k| k == f)));
        if open {
            require(
                !py::truthy(&get(a, "effective")?) && !py::truthy(&get(a, "withdraw")?),
                "incomplete",
                "",
            )?;
            let id = text_id(&at(q, "id")?)?;
            let updated = save(c, &id, &py::merge(q, draft(&spec, &report, &partial)?))?;
            return Ok((None, Some(updated)));
        }
        values = partial;
    } else {
        let asked = set_of(&at(q, "fields")?)?;
        let answered = keys(&values)?;
        let same = asked.len() == answered.len()
            && asked
                .iter()
                .all(|f| f.as_str().is_some_and(|f| answered.iter().any(|k| k == f)));
        require(same, "incomplete", "")?;
    }
    let result = py::merge(&existing, values);
    let complete = {
        let have = keys(&result)?;
        let want = keys(&fields)?;
        have.len() == want.len() && have.iter().all(|k| want.contains(k))
    };
    require(
        complete && !py::truthy(&get(a, "withdraw")?),
        "incomplete",
        "",
    )?;
    Ok((Some(result), None))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{case_store, check, vectors};

    /// `vectors/intent.json` from `vectors/gen_intent_cases.py`: the helpers that need no module
    /// outside this branch, against the Python reference.
    #[test]
    fn helpers_match_python() {
        let mut skipped = 0;
        for case in vectors("intent") {
            let a = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "check_rules" => check_rules(&a[0]).map(|mut v| {
                    v.sort_by_key(py::repr);
                    Value::Array(v)
                }),
                "applicable" => applicable(&a[0], &a[1], &a[2]).map(Value::from),
                "document_scope" => document_scope(&a[0]).map(Value::from),
                "consistent" => consistent(&a[0], &a[1], &a[2]).map(Value::from),
                "draft" => draft(&a[0], &a[1], &a[2]),
                "pending" => {
                    let (_home, c) = case_store(&case);
                    pending(&c, &a[0], &a[1]).map(Value::Array)
                }
                "validate" => {
                    let (_home, c) = case_store(&case);
                    validate(&c, &a[0], &a[1]).map(|()| Value::Null)
                }
                "known" => known(&a[0], &a[1]),
                "save" => {
                    let (_home, c) = case_store(&case);
                    save(&c, a[0].as_str().unwrap(), &a[1]).map(|q| {
                        let mut q = q;
                        q.as_object_mut().unwrap().shift_remove("updated");
                        let (kind, id, data): (String, String, String) = c
                            .db()
                            .query_row(
                                "select kind,id,data from events order by rowid desc limit 1",
                                [],
                                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
                            )
                            .unwrap();
                        let data: Value = serde_json::from_str(&data).unwrap();
                        let mut keys: Vec<&String> = data.as_object().unwrap().keys().collect();
                        keys.sort();
                        let mut event = data["body"].clone();
                        event.as_object_mut().unwrap().shift_remove("updated");
                        json!([q, [kind, id, keys, event]])
                    })
                }
                other => panic!("{other}"),
            };
            // Cases that reach a module this tree does not have yet go back to Python.
            if case.get("needs").is_some()
                && got.as_ref().is_err_and(|e| e.code == mw_store::FALLBACK)
            {
                skipped += 1;
                continue;
            }
            check(&case, got);
        }
        if skipped > 0 {
            eprintln!("{skipped} intent vectors wait for intent_sources or code_review");
        }
    }
}
