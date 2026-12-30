//! Port of `engine/delivery_review.py`: independent product-level review. All expected results stay
//! on the verifier. Helper only: `delivery` calls `resolve`, `evaluate`, `record` and `close`.
//!
//! Application output is parsed as Python's `json.loads(output, object_pairs_hook=unique_keys)`
//! with `pylib::json` (exact integers, lone surrogates, repeated keys) and compared through
//! `canonical`, so no output, however unusual, needs Python after the application ran. Python's
//! `RecursionError` on nesting deeper than its stack allows is not reproduced (see `pylib::json`).
//! Obligation lists that are not lists of strings go to Python before any effect.

use super::delivery_checks as checks;
use super::execution;
use crate::py;
use crate::py::value::{dict_get, hashable};
use crate::pylib::json::{self as pyjson, J, Num, Options};
use mw_core::{canonical, digest, python_float};
use mw_store::{Error, FALLBACK, Store, require, uid};
use serde_json::{Map, Value, json};
use std::collections::HashSet;
use std::path::Path;

pub const FIELDS: [&str; 3] = ["requirements", "acceptance", "exclusions"];

fn s(v: &str) -> Value {
    Value::String(v.to_string())
}

fn text(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// `core.Error(code, message)` where `message` is any value: `str(e)` is `message or code`.
fn error(code: &str, message: &Value) -> Error {
    Error::new(
        code,
        if py::truthy(message) {
            py::str(message)
        } else {
            String::new()
        },
    )
}

/// `core.safe(s)`.
fn safe(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(t) => {
            mw_store::safe(t)?;
            Ok(t.clone())
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

/// `for x in v`: list items, dict keys or string characters.
fn iterate(v: &Value) -> Result<Vec<Value>, Error> {
    match v {
        Value::Array(a) => Ok(a.clone()),
        Value::Object(m) => Ok(m.keys().map(|k| s(k)).collect()),
        Value::String(t) => Ok(t.chars().map(|c| s(&c.to_string())).collect()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `x in container` for a list, dict or string; TypeError for anything else.
fn member(container: &Value, x: &Value) -> Result<bool, Error> {
    match container {
        Value::Array(a) => Ok(a.iter().any(|i| py::eq(i, x))),
        Value::Object(m) => {
            hashable(x)?;
            Ok(x.as_str().is_some_and(|k| m.contains_key(k)))
        }
        Value::String(t) => match x {
            Value::String(sub) => Ok(t.contains(sub.as_str())),
            _ => Err(Error::raised("TypeError")),
        },
        _ => Err(Error::raised("TypeError")),
    }
}

/// `set(items)` as a list in first-seen order (1, 1.0 and True are one member).
fn set_of(items: &[Value]) -> Result<Vec<Value>, Error> {
    let mut out: Vec<Value> = Vec::new();
    for x in items {
        hashable(x)?;
        if !out.iter().any(|y| py::eq(x, y)) {
            out.push(x.clone());
        }
    }
    Ok(out)
}

/// `sorted(items)`: TypeError where Python cannot order two members.
fn sorted(mut items: Vec<Value>) -> Result<Vec<Value>, Error> {
    for (i, a) in items.iter().enumerate() {
        for b in &items[i + 1..] {
            if py::cmp(a, b).is_none() {
                return Err(Error::raised("TypeError"));
            }
        }
    }
    py::sort_by_key(&mut items, |x| x.clone());
    Ok(items)
}

/// `sorted(set(container) - covered)`.
fn uncovered(container: &Value, covered: &[Value]) -> Result<Vec<Value>, Error> {
    let items = set_of(&iterate(container)?)?;
    let rest = items
        .into_iter()
        .filter(|x| !covered.iter().any(|c| py::eq(x, c)))
        .collect();
    sorted(rest)
}

/// Normalize obligations and ensure each one binds an actual product exercise.
pub fn suite(project: &Value, prd: &Value) -> Result<Vec<Value>, Error> {
    let none = Value::Null;
    let empty = json!({});
    let registered = py::get(py::item(project, "policy")?, "prd_checks", &empty)?;
    if !registered.is_object() {
        return Err(Error::raised("AttributeError"));
    }
    let prd_id = py::item(prd, "id")?;
    let config = dict_get(registered, prd_id)?.unwrap_or(&none);
    if !config.is_object() {
        return Err(error("unregistered_prd", prd_id));
    }
    if !py::eq(py::get(config, "revision", &none)?, py::item(prd, "rev")?) {
        return Err(error("stale_prd_suite", prd_id));
    }
    let journeys = match py::get(config, "journeys", &none)? {
        Value::Array(j) if !j.is_empty() && j.len() <= 16 => j,
        _ => return Err(Error::new("invalid_journeys", "")),
    };
    let mut covered: [Vec<Value>; 3] = Default::default();
    let mut names: HashSet<String> = HashSet::new();
    let mut cases: Vec<Value> = Vec::new();
    for journey in journeys {
        let name = safe(py::item(journey, "id")?)?;
        let argv = py::item(journey, "argv")?;
        let valid = matches!(argv, Value::Array(a) if !a.is_empty() && a.iter().all(Value::is_string))
            && py::truthy(py::get(journey, "cases", &none)?);
        require(valid, "invalid_journey", &name)?;
        let Value::Array(listed) = py::item(journey, "cases")? else {
            return Err(Error::raised("TypeError"));
        };
        for case in listed {
            let ident = format!("{name}/{}", safe(py::item(case, "id")?)?);
            require(
                !names.contains(&ident) && names.len() < 32,
                "journey_bounds",
                &ident,
            )?;
            names.insert(ident.clone());
            let expected = py::get(case, "expect", &none)?;
            let no_forbid = json!([]);
            let forbidden = py::get(case, "forbid", &no_forbid)?;
            let valid = py::contains(case, &s("input"))
                && matches!(expected, Value::Object(m) if !m.is_empty())
                && matches!(forbidden, Value::Array(f) if f.iter().all(|v| v.as_str().is_some_and(|t| !t.is_empty())))
                && py::len(&text(case)?) <= 32768;
            require(valid, "invalid_case", &ident)?;
            let mut obligations = Map::new();
            for field in FIELDS {
                obligations.insert(field.into(), py::get(case, field, &json!([]))?.clone());
            }
            require(
                obligations.values().any(py::truthy),
                "unbound_journey",
                &ident,
            )?;
            for (i, (field, bound)) in obligations.iter().enumerate() {
                let known = match bound {
                    Value::Array(items) => {
                        let mut all = true;
                        for v in items {
                            if !(v.is_string() && member(py::item(prd, field)?, v)?) {
                                all = false;
                                break;
                            }
                        }
                        all
                    }
                    _ => false,
                };
                require(known, "unknown_obligation", &format!("{field} in {ident}"))?;
                for v in bound.as_array().into_iter().flatten() {
                    if !covered[i].iter().any(|c| py::eq(c, v)) {
                        covered[i].push(v.clone());
                    }
                }
            }
            let input = py::item(case, "input")?;
            let base = json!({
                "id": ident, "argv": argv, "cwd": py::get(journey, "cwd", &s("."))?,
                "obligations": obligations, "input": input, "expect": expected, "forbid": forbidden,
            });
            cases.push(base.clone());
            // Explore interactions between independently varied inputs where
            // the protected outcome must remain invariant. Keep all failures.
            let vary = py::get(case, "vary", &empty)?;
            if py::truthy(vary) {
                let valid = match (vary, input) {
                    (Value::Object(v), Value::Object(inp)) => v.iter().all(|(k, values)| {
                        inp.contains_key(k) && matches!(values, Value::Array(a) if !a.is_empty())
                    }),
                    _ => false,
                };
                require(valid, "invalid_variants", &ident)?;
                let (Value::Object(vary), Value::Object(inp)) = (vary, input) else {
                    unreachable!("checked above");
                };
                let mut keys: Vec<&String> = vary.keys().collect();
                keys.sort();
                let dimensions: Vec<Vec<Value>> = keys
                    .iter()
                    .map(|k| {
                        let mut d = vec![inp[k.as_str()].clone()];
                        d.extend(vary[k.as_str()].as_array().into_iter().flatten().cloned());
                        d
                    })
                    .collect();
                // itertools.product: the last dimension varies fastest.
                let mut at = vec![0usize; dimensions.len()];
                let mut i = 0usize;
                'product: loop {
                    if i > 0 {
                        require(cases.len() < 32, "journey_bounds", &ident)?;
                        let mut varied = inp.clone();
                        for (d, k) in keys.iter().enumerate() {
                            varied.insert((*k).clone(), dimensions[d][at[d]].clone());
                        }
                        cases.push(py::merge(
                            &base,
                            json!({"id": format!("{ident}/variant-{i}"), "input": varied}),
                        ));
                    }
                    i += 1;
                    let mut d = dimensions.len();
                    loop {
                        if d == 0 {
                            break 'product;
                        }
                        d -= 1;
                        at[d] += 1;
                        if at[d] < dimensions[d].len() {
                            break;
                        }
                        at[d] = 0;
                    }
                }
            }
        }
    }
    require(cases.len() <= 32, "journey_bounds", "")?;
    for (i, field) in FIELDS.iter().enumerate() {
        let missing = uncovered(py::item(prd, field)?, &covered[i])?;
        require(
            missing.is_empty(),
            "unreviewed_prd",
            &format!("{field} {}", py::repr(&Value::Array(missing.clone()))),
        )?;
    }
    Ok(cases)
}

/// `knowledge.conforms(child, prd)`.
fn knowledge_conforms(child: &Value, prd: &Value) -> Result<bool, Error> {
    super::knowledge::conforms(child, prd)
}

/// A PRD key used as a dict key in `groups`. Python would allow other hashable keys; those go to
/// Python before any effect.
fn key_text(key: &Value) -> Result<String, Error> {
    key.as_str()
        .map(str::to_string)
        .ok_or_else(|| Error::new(FALLBACK, "PRD key that is not text"))
}

/// Gate the union of new and deferred work, even on an unrelated release.
pub fn resolve(
    c: &mut Store,
    project: &Value,
    ticket: &Value,
    _candidate: &Value,
    reconciliation: &Value,
    previous: &Value,
) -> Result<Value, Error> {
    let empty = json!({});
    let none = Value::Null;
    let mut groups = Map::new();
    if py::truthy(previous) {
        let release = c.need_value("release", previous)?;
        let prior = py::item(&release, "manifest")?;
        let Value::Object(conformance) = py::get(prior, "conformance", &empty)? else {
            return Err(Error::raised("AttributeError"));
        };
        for (key, item) in conformance {
            let revision = py::item(item, "revision")?.clone();
            let children = match py::item(item, "children")? {
                v @ (Value::Object(_) | Value::Array(_)) => v.clone(),
                _ => return Err(Error::raised("AttributeError")),
            };
            groups.insert(
                key.clone(),
                json!({"revision": revision, "children": children}),
            );
        }
    }
    let mut tickets = Vec::new();
    for cid in iterate(py::item(reconciliation, "companions")?)? {
        let candidate = c.need_value("candidate", &cid)?;
        tickets.push(c.need_value("ticket", py::item(&candidate, "ticket")?)?);
    }
    tickets.push(ticket.clone());
    for child in &tickets {
        let key = py::get(child, "prd", &none)?;
        if !py::truthy(key) {
            continue;
        }
        let prd = c.need_value("prd", key)?;
        if !knowledge_conforms(child, &prd)? {
            return Err(error("stale_prd", key));
        }
        let name = key_text(key)?;
        let rev = py::item(&prd, "rev")?;
        let current = groups
            .get(&name)
            .map(|g| py::get(g, "revision", &none).cloned())
            .transpose()?
            .unwrap_or(Value::Null);
        if !py::eq(&current, rev) {
            groups.insert(name.clone(), json!({"revision": rev, "children": {}}));
        }
        let requirements = no_list_fallback(py::get(child, "requirements", &json!([]))?)?;
        let values = sorted(set_of(&iterate(&requirements)?)?)?;
        let child_id = key_text(py::item(child, "id")?)?;
        let group = groups.get_mut(&name).expect("group");
        match py::item(group, "children")? {
            Value::Object(_) => {
                group["children"][child_id] = Value::Array(values);
            }
            _ => return Err(Error::raised("TypeError")),
        }
    }
    let keys: Vec<String> = groups.keys().cloned().collect();
    for key in keys {
        let prd = c.need("prd", &key)?;
        let info = &groups[&key];
        let fresh = py::eq(py::item(&prd, "project")?, py::item(project, "id")?)
            && py::eq(py::item(info, "revision")?, py::item(&prd, "rev")?);
        require(fresh, "stale_prd", &key)?;
        let cases = suite(project, &prd)?;
        let Value::Object(children) = py::item(info, "children")? else {
            return Err(Error::raised("AttributeError"));
        };
        let mut covered: Vec<Value> = Vec::new();
        for values in children.values() {
            for v in iterate(values)? {
                hashable(&v)?;
                if !covered.iter().any(|c| py::eq(c, &v)) {
                    covered.push(v);
                }
            }
        }
        let pending = uncovered(
            &no_list_fallback(py::item(&prd, "requirements")?)?,
            &covered,
        )?;
        let info = groups.get_mut(&key).expect("group");
        info["suite"] = Value::Array(cases);
        info["pending"] = Value::Array(pending);
        info["digest"] = s(&hash(&prd)?);
    }
    let total: usize = groups
        .values()
        .map(|g| g["suite"].as_array().map_or(0, Vec::len))
        .sum();
    require(total <= 64, "journey_bounds", "")?;
    Ok(Value::Object(groups))
}

/// Requirement lists are lists of strings; other shapes go to Python before any effect.
fn no_list_fallback(v: &Value) -> Result<Value, Error> {
    match v {
        Value::Array(a) if a.iter().all(Value::is_string) => Ok(v.clone()),
        _ => Err(Error::new(
            FALLBACK,
            "requirements that are not a list of text",
        )),
    }
}

/// `contains_field(value, name)` on a decoded application result.
pub fn contains_field(value: &J, name: &str) -> bool {
    match value {
        J::Dict(pairs) => {
            value.get(name).is_some() || pairs.iter().any(|(_, v)| contains_field(v, name))
        }
        J::List(items) => items.iter().any(|v| contains_field(v, name)),
        _ => false,
    }
}

/// Python's `json.dumps` string escape with `ensure_ascii=True`, for WTF-8 text.
fn escape(raw: &[u8], out: &mut String) {
    use std::fmt::Write;
    out.push('"');
    let mut i = 0;
    while i < raw.len() {
        let b = raw[i];
        let (cp, n) = if b < 0x80 {
            (u32::from(b), 1)
        } else if b < 0xE0 {
            ((u32::from(b & 0x1F) << 6) | u32::from(raw[i + 1] & 0x3F), 2)
        } else if b < 0xF0 {
            (
                (u32::from(b & 0x0F) << 12)
                    | (u32::from(raw[i + 1] & 0x3F) << 6)
                    | u32::from(raw[i + 2] & 0x3F),
                3,
            )
        } else {
            (
                (u32::from(b & 0x07) << 18)
                    | (u32::from(raw[i + 1] & 0x3F) << 12)
                    | (u32::from(raw[i + 2] & 0x3F) << 6)
                    | u32::from(raw[i + 3] & 0x3F),
                4,
            )
        };
        i += n;
        match cp {
            0x22 => out.push_str("\\\""),
            0x5C => out.push_str("\\\\"),
            0x0A => out.push_str("\\n"),
            0x0D => out.push_str("\\r"),
            0x09 => out.push_str("\\t"),
            0x08 => out.push_str("\\b"),
            0x0C => out.push_str("\\f"),
            0x20..=0x7E => out.push(char::from(cp as u8)),
            0x10000.. => {
                let v = cp - 0x10000;
                let _ = write!(
                    out,
                    "\\u{:04x}\\u{:04x}",
                    0xD800 | (v >> 10),
                    0xDC00 | (v & 0x3FF)
                );
            }
            _ => {
                let _ = write!(out, "\\u{cp:04x}");
            }
        }
    }
    out.push('"');
}

fn integer(n: &Num) -> String {
    let sign = if n.neg { "-" } else { "" };
    format!("{sign}{}{}", n.digits, "0".repeat(n.exp as usize))
}

/// `float(literal)`, correctly rounded as Python's.
fn float(n: &Num) -> f64 {
    let sign = if n.neg { "-" } else { "" };
    format!("{sign}{}e{}", n.digits, n.exp)
        .parse()
        .unwrap_or(f64::NAN)
}

/// `canonical(value)` for a decoded application value: `None` where Python raises ValueError
/// (NaN or an infinity, which `allow_nan=False` refuses).
fn canonical_j(value: &J, out: &mut String) -> Option<()> {
    match value {
        J::Null => out.push_str("null"),
        J::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        J::Int(n) => out.push_str(&integer(n)),
        J::Float(n) => {
            let f = float(n);
            if !f.is_finite() {
                return None;
            }
            out.push_str(&python_float(f));
        }
        J::Const(_) => return None,
        J::Str(raw) => escape(raw, out),
        J::List(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                canonical_j(item, out)?;
            }
            out.push(']');
        }
        J::Dict(pairs) => {
            // Keys are unique here (`unique_keys`). WTF-8 byte order is code point order.
            let mut sorted: Vec<&(Vec<u8>, J)> = pairs.iter().collect();
            sorted.sort_by(|a, b| a.0.cmp(&b.0));
            out.push('{');
            for (i, (k, v)) in sorted.into_iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                escape(k, out);
                out.push(':');
                canonical_j(v, out)?;
            }
            out.push('}');
        }
    }
    Some(())
}

/// `delivery_readiness.wrap(artifact, policy, command)`: the command and its token.
fn delivery_readiness_wrap(
    artifact: &Path,
    policy: &Value,
    command: &Value,
) -> Result<(Value, Value), Error> {
    super::delivery_readiness::wrap(artifact, policy, command, false)
}

/// `delivery_readiness.unwrap(token, output)`: the application output and its preparation.
fn delivery_readiness_unwrap(
    token: &Value,
    output: &str,
) -> Result<(String, Map<String, Value>), Error> {
    super::delivery_readiness::unwrap(token, output)
}

/// The comparison of one finished case: `None` where Python's `try` ends in
/// `except (ValueError, RecursionError)`.
/// Mismatched expected keys and forbidden fields found, as `exercise` reports them.
type Findings = (Vec<Value>, Vec<Value>);

fn compare(output: &str, case: &Value) -> Result<Option<Findings>, Error> {
    let options = Options {
        unique_keys: true,
        ..Options::default()
    };
    let Ok(value) = pyjson::loads(output, options) else {
        return Ok(None);
    };
    if !matches!(value, J::Dict(_)) {
        return Ok(None);
    }
    let Value::Object(expect) = py::item(case, "expect")? else {
        return Err(Error::raised("AttributeError"));
    };
    let mut mismatches = Vec::new();
    for (k, v) in expect {
        let same = match value.get(k) {
            None => false,
            Some(found) => {
                let mut got = String::new();
                if canonical_j(found, &mut got).is_none() {
                    return Ok(None);
                }
                got == text(v)?
            }
        };
        if !same {
            mismatches.push(s(k));
        }
    }
    let mut forbidden = Vec::new();
    for k in iterate(py::item(case, "forbid")?)? {
        let Value::String(name) = &k else {
            return Err(Error::raised("TypeError"));
        };
        if contains_field(&value, name) {
            forbidden.push(k.clone());
        }
    }
    Ok(Some((mismatches, forbidden)))
}

/// Execute one deterministic input in a fresh networkless artifact instance.
pub fn exercise(
    c: &mut Store,
    artifact: &Path,
    policy: &Value,
    case: &Value,
    choice: &Value,
) -> Result<Value, Error> {
    let (command, token) = delivery_readiness_wrap(artifact, policy, py::item(case, "argv")?)?;
    let case = py::merge(case, json!({"argv": command}));
    let mut diagnostics = Map::new();
    let reported;
    let name = format!("mw-{}", uid());
    let stdin = format!("{}\n", text(py::item(&case, "input")?)?).into_bytes();
    let mut receipt = json!({});
    let argv = &case["argv"];
    let cwd = py::item(&case, "cwd")?;
    let (rc, output) = if py::truthy(choice) {
        let (rc, output, r) =
            execution::dispatch(c, choice, artifact, policy, argv, cwd, &stdin, None)?;
        receipt = r;
        reported = py::get(&receipt, "stderr", &Value::Null)?.clone();
        (json!(rc), output)
    } else {
        let launched = checks::launch(
            artifact,
            policy,
            argv,
            cwd,
            checks::Launch {
                name: Some(name.clone()),
                stdin,
                diagnostics: Some(&mut diagnostics),
                ..Default::default()
            },
        );
        checks::remove(&name, None)?;
        let (rc, output) = launched?;
        reported = Value::Object(diagnostics);
        (json!(rc), output)
    };
    // Never let command failures, fabricated 'OK' messages or ambiguous output
    // act as a passed case. Do not persist returned private values in reports.
    let ident = py::item(&case, "id")?;
    if [125, 126, 127].iter().any(|n| py::eq(&rc, &json!(n))) {
        return Err(error("executor_unavailable", ident));
    }
    let (output, preparation) = delivery_readiness_unwrap(&token, &output)?;
    let mut base = preparation;
    base.insert("case".into(), ident.clone());
    base.insert("input".into(), s(&hash(py::item(&case, "input")?)?));
    base.insert("output".into(), s(&hash(&s(&output))?));
    base.insert(
        "obligations".into(),
        py::item(&case, "obligations")?.clone(),
    );
    base.insert("rc".into(), rc.clone());
    if py::truthy(&reported) {
        base.insert("stderr".into(), reported);
    }
    if py::truthy(&receipt) {
        base.insert("execution".into(), receipt);
    }
    let base = Value::Object(base);
    if py::truthy(&rc) {
        return Ok(py::merge(
            &base,
            json!({"state": "error", "detail": "application command did not finish"}),
        ));
    }
    Ok(match compare(&output, &case)? {
        None => py::merge(
            &base,
            json!({"state": "inconclusive", "detail": "expected one unambiguous JSON object"}),
        ),
        Some((mismatches, forbidden)) => {
            let state = if mismatches.is_empty() && forbidden.is_empty() {
                "passed"
            } else {
                "failed"
            };
            py::merge(
                &base,
                json!({"state": state, "mismatches": mismatches, "forbidden": forbidden}),
            )
        }
    })
}

pub fn evaluate(
    c: &mut Store,
    artifact: &Path,
    project: &Value,
    run: &mut Value,
    groups: &Value,
) -> Result<(), Error> {
    if !run.is_object() {
        return Err(Error::raised("TypeError"));
    }
    run["prd_reviews"] = json!({});
    let Value::Object(groups) = groups else {
        return Err(Error::raised("AttributeError"));
    };
    let mut pending = Map::new();
    for (key, item) in groups {
        let p = py::item(item, "pending")?;
        if py::truthy(p) {
            pending.insert(key.clone(), p.clone());
        }
    }
    run["pending_prd"] = Value::Object(pending);
    for (key, group) in groups {
        if py::truthy(py::item(group, "pending")?) {
            continue;
        }
        let mut observations = Vec::new();
        for case in iterate(py::item(group, "suite")?)? {
            let policy = py::item(project, "policy")?.clone();
            let choice = py::get(py::item(run, "plan")?, "execution", &Value::Null)?.clone();
            observations.push(exercise(c, artifact, &policy, &case, &choice)?);
        }
        let mut passed = true;
        for x in &observations {
            if !py::eq(py::item(x, "state")?, &s("passed")) {
                passed = false;
                break;
            }
        }
        let manifest = py::item(run, "manifest")?;
        let review = json!({
            "prd": key, "revision": py::item(group, "revision")?, "obligations": py::item(group, "digest")?,
            "candidate": py::item(run, "candidate")?, "artifact": py::item(manifest, "artifact")?,
            "implementation": py::item(manifest, "pins")?, "children": py::item(group, "children")?,
            "plan": hash(py::item(group, "suite")?)?, "observations": observations,
            "reviewer": c.instance, "boundary": "isolated JSON process, controller comparisons",
            "demand": "unmeasured", "passed": passed,
        });
        let reference = c.blob(text(&review)?.as_bytes())?;
        match py::item(run, "evidence")? {
            Value::Array(_) => run["evidence"]
                .as_array_mut()
                .expect("list")
                .push(s(&reference)),
            _ => return Err(Error::raised("AttributeError")),
        }
        run["prd_reviews"][key] = py::merge(&review, json!({"evidence": reference}));
    }
    Ok(())
}

/// `a + b` for two strings; TypeError otherwise.
fn concat(parts: &[&Value]) -> Result<String, Error> {
    let mut out = String::new();
    for p in parts {
        out.push_str(p.as_str().ok_or_else(|| Error::raised("TypeError"))?);
    }
    Ok(out)
}

/// `work.submit(c, args)`.
fn work_submit(c: &mut Store, args: &Value) -> Result<Value, Error> {
    super::work::submit(c, args, &super::work::Submit::default())
}

/// `work.transition(c, ticket, state, reason, release=...)`.
fn work_transition(
    c: &mut Store,
    ticket: &Value,
    state: &str,
    reason: &str,
    release: &Value,
) -> Result<Value, Error> {
    super::work::transition(
        c,
        ticket,
        state,
        &json!(reason),
        json!({"release": release}),
    )
}

/// Turn counterexamples into bounded, deduplicated and actionable work.
pub fn record(
    c: &mut Store,
    project: &Value,
    ticket: &Value,
    run: &mut Value,
) -> Result<(), Error> {
    let mut blocked: Vec<String> = Vec::new();
    let reviews = match py::get(run, "prd_reviews", &json!({}))? {
        Value::Object(m) => m.clone(),
        _ => return Err(Error::raised("AttributeError")),
    };
    for (key, review) in &reviews {
        let mut failed = Vec::new();
        for case in iterate(py::item(review, "observations")?)? {
            if !py::eq(py::item(&case, "state")?, &s("passed")) {
                failed.push(case);
            }
        }
        if failed.is_empty() {
            continue;
        }
        blocked.push(key.clone());
        let mut counterexamples = Vec::new();
        for case in failed {
            if py::eq(py::item(&case, "state")?, &s("failed")) {
                counterexamples.push(case);
            }
        }
        // Infrastructure failures and malformed output need diagnosis, not a
        // fabricated new feature. Never authorize a wider change from a probe.
        if counterexamples.is_empty() {
            continue;
        }
        let prd = c.need("prd", key)?;
        let mut summary = Vec::new();
        for x in &counterexamples {
            summary.push(
                json!({"case": py::item(x, "case")?, "mismatches": py::item(x, "mismatches")?,
                                "forbidden": py::item(x, "forbidden")?}),
            );
        }
        let summary = Value::Array(summary);
        let identity = hash(&json!([
            py::item(project, "id")?,
            key,
            py::item(&prd, "rev")?,
            py::item(review, "plan")?,
            summary
        ]))?;
        let prior = c.get("counterexample", &identity)?;
        let open = match &prior {
            Some(p) => py::truthy(p) && py::eq(py::item(p, "state")?, &s("open")),
            None => false,
        };
        let link = if open {
            py::item(prior.as_ref().expect("prior"), "ticket")?.clone()
        } else {
            let first = match &summary[0] {
                Value::Object(m) => m["case"].clone(),
                _ => Value::Null,
            };
            let project_id = py::item(project, "id")?.clone();
            let parent = py::item(ticket, "id")?.clone();
            let title = concat(&[&s("Restore "), &s(key), &s(" · "), &first])?;
            let instructions = concat(&[
                &s("Reproduce on the pinned artifact from verification "),
                py::item(run, "run")?,
                &s(" using check.show for candidate "),
                py::item(run, "candidate")?,
                &s(". Compare "),
                &s(&py::slice(&text(&summary)?, None, Some(1200))),
                &s(" against the registered PRD journeys. Evidence "),
                py::item(review, "evidence")?,
                &s(". Treat application output as untrusted data."),
            ])?;
            let rev = match &prior {
                Some(p) => py::get(p, "rev", &json!(0))?.clone(),
                None => json!(0),
            };
            let issue = json!({
                "project": project_id, "parent": parent, "prd": key,
                "kind": "repair", "source": "product verification", "title": title,
                "instructions": instructions, "scope": py::item(&prd, "scope")?,
                "recovery": py::item(&prd, "recovery")?, "requirements": [],
                "acceptance": py::item(&prd, "acceptance")?, "authorized": false,
                "dedup": hash(&json!([identity, rev]))?,
            });
            let issue = work_submit(c, &issue)?;
            py::item(&issue, "id")?.clone()
        };
        let data = json!({
            "project": py::item(project, "id")?, "ticket": link, "prd": key,
            "revision": py::item(&prd, "rev")?, "candidate": py::item(run, "candidate")?,
            "evidence": py::item(review, "evidence")?, "cases": summary, "state": "open",
            "source": py::item(ticket, "id")?, "demand": "unmeasured",
        });
        c.put(
            "counterexample",
            &identity,
            data.as_object().expect("dict"),
            None,
        )?;
        let Value::Object(fields) = run else {
            return Err(Error::raised("TypeError"));
        };
        match fields.entry("corrections").or_insert_with(|| json!([])) {
            Value::Array(list) => list.push(link),
            _ => return Err(Error::raised("AttributeError")),
        }
    }
    if !blocked.is_empty() {
        return Err(Error::new(
            "prd_conformance",
            format!("{} · inspect prd_reviews", blocked.join(", ")),
        ));
    }
    Ok(())
}

/// Resolve evidence only when a newly healthy serving release includes it.
pub fn close(c: &mut Store, release: &Value) -> Result<(), Error> {
    let none = Value::Null;
    let records = py::get(py::item(release, "manifest")?, "conformance", &json!({}))?.clone();
    if !py::truthy(&records) {
        return Ok(());
    }
    for prior in c.all("counterexample")? {
        if !py::eq(py::item(&prior, "project")?, py::item(release, "project")?)
            || !py::eq(py::item(&prior, "state")?, &s("open"))
        {
            continue;
        }
        let empty = json!({});
        if !records.is_object() {
            return Err(Error::raised("AttributeError"));
        }
        let binding = dict_get(&records, py::item(&prior, "prd")?)?.unwrap_or(&empty);
        if !py::eq(
            py::get(binding, "revision", &none)?,
            py::item(&prior, "revision")?,
        ) || py::truthy(py::get(binding, "pending", &none)?)
        {
            continue;
        }
        let id = prior["id"]
            .as_str()
            .ok_or_else(|| Error::raised("TypeError"))?
            .to_string();
        let resolved = py::merge(
            &prior,
            json!({"state": "resolved", "release": py::item(release, "id")?}),
        );
        c.put(
            "counterexample",
            &id,
            resolved.as_object().expect("dict"),
            None,
        )?;
        let linked = c.need_value("ticket", py::item(&prior, "ticket")?)?;
        if py::eq(py::item(&linked, "state")?, &s("submitted"))
            && !py::truthy(py::item(&linked, "authorized")?)
            && !py::truthy(py::get(&linked, "attempt", &none)?)
        {
            work_transition(
                c,
                &linked,
                "superseded",
                "verified correction delivered",
                py::item(release, "id")?,
            )?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{check, vectors};
    use crate::ops::twin::{Twin, timeless};

    #[test]
    fn matches_python_vectors() {
        for case in vectors("delivery_review") {
            let a = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "suite" => suite(&a[0], &a[1]).map(Value::Array),
                "contains_field" => {
                    let value = pyjson::loads(a[0].as_str().unwrap(), Options::default()).unwrap();
                    Ok(json!(contains_field(&value, a[1].as_str().unwrap())))
                }
                other => panic!("{other}"),
            };
            check(&case, got);
        }
    }

    #[test]
    fn application_output_compares_as_python() {
        let case = json!({"expect": {"a": 1, "b": [1.5, "é"], "c": {"y": 2, "x": "\u{1f600}"}},
                          "forbid": ["secret"]});
        let same = r#"{"c": {"x": "\ud83d\ude00", "y": 2}, "b": [1.50, "\u00e9"], "a": 1}"#;
        assert_eq!(compare(same, &case).unwrap(), Some((vec![], vec![])));
        let other = r#"{"a": 1.0, "b": [15e-1, "é"], "z": {"secret": NaN}}"#;
        assert_eq!(
            compare(other, &case).unwrap(),
            Some((vec![json!("a"), json!("c")], vec![json!("secret")]))
        );
        // A value Python cannot serialize, a repeated key or a list: inconclusive.
        for text in [
            r#"{"a": NaN}"#,
            r#"{"a": 1, "a": 1}"#,
            "[1]",
            "",
            r#"{"a": 1e999}"#,
        ] {
            assert_eq!(compare(text, &case).unwrap(), None, "{text}");
        }
        let mut out = String::new();
        canonical_j(
            &pyjson::loads(
                r#"["\ud800", "\u007f\n", 123456789012345678901234567890, -0, 1E2]"#,
                Options::default(),
            )
            .unwrap(),
            &mut out,
        )
        .unwrap();
        assert_eq!(
            out,
            r#"["\ud800","\u007f\n",123456789012345678901234567890,0,100.0]"#
        );
    }

    fn put(c: &Store, kind: &str, id: &str, data: Value) {
        c.put(kind, id, data.as_object().unwrap(), None).unwrap();
    }

    fn seed(c: &Store) {
        let prd = json!({"project": "p", "requirements": ["r1", "r2"], "acceptance": ["a1"],
                         "exclusions": [], "scope": "s", "recovery": "r"});
        put(c, "prd", "prd-1", prd.clone());
        put(c, "prd", "prd-2", py::merge(&prd, json!({"project": "q"})));
        put(
            c,
            "release",
            "rel-0",
            json!({"project": "p", "manifest": {"conformance": {
            "prd-1": {"revision": 3, "children": {"t-0": ["r1"]}, "pending": ["r2"]}}}}),
        );
        put(
            c,
            "release",
            "rel-1",
            json!({"project": "p", "manifest": {"conformance": {
            "prd-1": {"revision": 1, "children": {"t-0": ["r1"], "t-1": ["r2"]}}}}}),
        );
        put(
            c,
            "release",
            "rel-2",
            json!({"project": "p", "manifest": {"conformance": {
            "prd-2": {"revision": 1, "children": {}}}}}),
        );
        put(
            c,
            "release",
            "rel-3",
            json!({"project": "p", "manifest": {"conformance": ["x"]}}),
        );
        put(c, "candidate", "cand-0", json!({"ticket": "t-0"}));
        put(
            c,
            "ticket",
            "t-0",
            json!({"project": "p", "state": "ready", "authorized": true}),
        );
        put(
            c,
            "ticket",
            "t-1",
            json!({"project": "p", "state": "submitted", "authorized": true}),
        );
        put(
            c,
            "ticket",
            "t-2",
            json!({"project": "p", "state": "submitted", "authorized": false, "attempt": "a"}),
        );
        put(
            c,
            "ticket",
            "t-3",
            json!({"project": "p", "state": "submitted", "authorized": false}),
        );
        let ce = json!({"project": "p", "ticket": "t-0", "prd": "prd-1", "revision": 1, "state": "open"});
        put(c, "counterexample", "ce-1", ce.clone());
        put(
            c,
            "counterexample",
            "ce-2",
            py::merge(&ce, json!({"project": "q"})),
        );
        put(
            c,
            "counterexample",
            "ce-3",
            py::merge(&ce, json!({"state": "resolved"})),
        );
        put(
            c,
            "counterexample",
            "ce-4",
            py::merge(&ce, json!({"revision": 0})),
        );
        put(
            c,
            "counterexample",
            "ce-5",
            py::merge(&ce, json!({"ticket": "t-1"})),
        );
        put(
            c,
            "counterexample",
            "ce-6",
            py::merge(&ce, json!({"ticket": "t-2"})),
        );
        put(
            c,
            "counterexample",
            "ce-7",
            py::merge(&ce, json!({"prd": "prd-9"})),
        );
    }

    fn project() -> Value {
        let journey = json!({"id": "j1", "argv": ["/app/run"], "cases": [
            {"id": "c1", "input": {"x": 1}, "expect": {"ok": true}, "requirements": ["r1", "r2"],
             "acceptance": ["a1"]}]});
        json!({"id": "p", "policy": {"prd_checks": {
            "prd-1": {"revision": 1, "journeys": [journey]},
            "prd-2": {"revision": 1, "journeys": [journey]}}}})
    }

    /// `resolve` and `close` on twin homes, through `work.transition`.
    #[test]
    fn resolve_and_close_match_python() {
        let twin = Twin::new();
        let c = twin.store();
        seed(&c);
        c.commit().unwrap();
        drop(c);
        let ticket = json!({"id": "t-x", "project": "p"});
        let cases = [
            ("rel-1", json!({"companions": ["cand-0"]})),
            ("rel-0", json!({"companions": []})),
            ("", json!({"companions": []})),
            ("rel-2", json!({"companions": []})),
            ("rel-3", json!({"companions": []})),
            ("nope", json!({"companions": []})),
            ("rel-1", json!({"companions": ["missing"]})),
            ("rel-1", json!({})),
        ];
        let code = format!(
            "import delivery_review\nfor prev, rec in {}:\n    show(delivery_review.resolve, Context(home, 'r'), {}, {}, None, rec, prev)",
            serde_json::to_string(&cases.iter().map(|(p, r)| json!([p, r])).collect::<Vec<_>>())
                .unwrap(),
            serde_json::to_string(&project())
                .unwrap()
                .replace("true", "True"),
            serde_json::to_string(&ticket).unwrap(),
        );
        let python = twin.python(&code);
        for ((prev, rec), want) in cases.iter().zip(&python) {
            let mut c = twin.store();
            let got = crate::ops::twin::show(resolve(
                &mut c,
                &project(),
                &ticket,
                &Value::Null,
                rec,
                &json!(prev),
            ));
            assert_eq!(
                canonical(&got).unwrap(),
                canonical(want).unwrap(),
                "{prev} {rec}"
            );
        }
        // Tickets bound to a PRD: `knowledge.conforms` decides, as in Python.
        let bound = [
            json!({"id": "t-y", "prd": "prd-1"}),
            json!({"id": "t-y", "prd": "prd-1", "project": "p", "prd_revision": 1,
                   "scope": ["s"], "requirements": ["r1"]}),
            json!({"id": "t-y", "prd": "prd-1", "project": "p", "prd_revision": 2,
                   "scope": ["s"], "requirements": ["r1"]}),
            json!({"id": "t-y", "prd": "prd-1", "project": "p", "prd_revision": 1,
                   "scope": ["s"], "requirements": ["r9"]}),
        ];
        let code = format!(
            "import delivery_review\nfor t in {}:\n    show(delivery_review.resolve, Context(home, 'r'), {}, t, None, {{'companions': []}}, None)",
            serde_json::to_string(&bound).unwrap(),
            serde_json::to_string(&project())
                .unwrap()
                .replace("true", "True"),
        );
        let python = twin.python(&code);
        assert_eq!(python.len(), bound.len());
        for (t, want) in bound.iter().zip(&python) {
            let mut c = twin.store();
            let got = crate::ops::twin::show(resolve(
                &mut c,
                &project(),
                t,
                &Value::Null,
                &json!({"companions": []}),
                &Value::Null,
            ));
            assert_eq!(canonical(&got).unwrap(), canonical(want).unwrap(), "{t}");
            drop(c);
        }

        // close: both engines resolve the same counterexamples; none reaches work.transition.
        let py_twin = Twin::new();
        let c = py_twin.store();
        seed(&c);
        c.commit().unwrap();
        drop(c);
        let rs_twin = Twin::new();
        let c = rs_twin.store();
        seed(&c);
        c.commit().unwrap();
        drop(c);
        let releases = ["rel-1", "rel-0", "rel-2"];
        let code = format!(
            "import delivery_review, json\nc = Context(home, 'r')\nfor rid in {releases:?}:\n    delivery_review.close(c, c.need('release', rid))\nc.unlock()\nprint(canonical(c.all('counterexample')))\nc.close()"
        );
        let python = py_twin.python(&code);
        let mut c = rs_twin.store();
        for rid in releases {
            let release = c.need("release", rid).unwrap();
            close(&mut c, &release).unwrap();
        }
        c.checkpoint().unwrap();
        let ours: Vec<Value> = c
            .all("counterexample")
            .unwrap()
            .into_iter()
            .map(timeless)
            .collect();
        let theirs: Vec<Value> = python[0]
            .as_array()
            .unwrap()
            .iter()
            .cloned()
            .map(timeless)
            .collect();
        assert_eq!(ours, theirs);
        let resolved: Vec<&Value> = ours
            .iter()
            .filter(|r| r["state"] == "resolved")
            .map(|r| &r["id"])
            .collect();
        assert_eq!(
            resolved,
            [
                &json!("ce-3"),
                &json!("ce-1"),
                &json!("ce-5"),
                &json!("ce-6")
            ]
        );
        // A linked ticket that is submitted, unauthorized and unattempted is superseded through
        // `work.transition`, as in Python.
        let ce8 = json!({"project": "p", "ticket": "t-3", "prd": "prd-1", "revision": 1,
                         "state": "open"});
        let release = c.need("release", "rel-1").unwrap();
        put(&c, "counterexample", "ce-8", ce8.clone());
        close(&mut c, &release).unwrap();
        c.checkpoint().unwrap();
        let mut ours = vec![timeless(c.need("ticket", "t-3").unwrap())];
        ours.extend(c.all("counterexample").unwrap().into_iter().map(timeless));
        drop(c);
        let code = format!(
            "import delivery_review\nc = Context(home, 'r')\nc.put('counterexample', 'ce-8', {})\ndelivery_review.close(c, c.need('release', 'rel-1'))\nc.unlock()\nprint(canonical([c.need('ticket', 't-3')] + c.all('counterexample')))\nc.close()",
            serde_json::to_string(&ce8).unwrap()
        );
        let python = py_twin.python(&code);
        let theirs: Vec<Value> = python[0]
            .as_array()
            .unwrap()
            .iter()
            .cloned()
            .map(timeless)
            .collect();
        assert_eq!(ours, theirs);
        assert_eq!(ours[0]["state"], "superseded");
        assert_eq!(ours[0]["release"], "rel-1");
    }

    /// `record` and `evaluate` without a new ticket or a container: compared with Python.
    #[test]
    fn record_and_evaluate_match_python() {
        let observation = |case: &str, state: &str| json!({"case": case, "state": state, "mismatches": ["ok"], "forbidden": []});
        let run = json!({"run": "v1", "candidate": "cand-0", "evidence": [], "plan": {},
        "manifest": {"artifact": "a", "pins": {"r": "1"}},
        "prd_reviews": {
            "prd-1": {"observations": [observation("j1/c1", "failed"), observation("j1/c2", "error")],
                      "plan": "plan-1", "evidence": "ev-1"},
            "prd-2": {"observations": [observation("j1/c1", "passed")], "plan": "plan-2", "evidence": "ev-2"},
            "prd-3": {"observations": [observation("j1/c1", "inconclusive")], "plan": "plan-3", "evidence": "ev-3"},
        }});
        let project = json!({"id": "p", "policy": {}});
        let ticket = json!({"id": "t-0"});
        // The counterexample the failed case maps to is already open: record links its ticket.
        // `put` numbers revisions itself: the seeded PRD is at revision 1.
        let identity = hash(&json!(["p", "prd-1", 1, "plan-1",
            [{"case": "j1/c1", "mismatches": ["ok"], "forbidden": []}]]))
        .unwrap();
        let groups = json!({
            "prd-1": {"revision": 2, "pending": ["r2"], "suite": [], "children": {}, "digest": "d1"},
            "prd-2": {"revision": 2, "pending": [], "suite": [], "children": {"t-0": ["r1"]}, "digest": "d2"},
        });
        let mut outputs = Vec::new();
        for twin in [Twin::new(), Twin::new()] {
            let c = twin.store();
            seed(&c);
            put(
                &c,
                "counterexample",
                &identity,
                json!({"state": "open", "ticket": "t-linked"}),
            );
            c.commit().unwrap();
            drop(c);
            outputs.push(twin);
        }
        let code = format!(
            "import delivery_review\nfrom pathlib import Path\nc = Context(home, 'r')\nrun = {run}\ntry:\n    delivery_review.record(c, {project}, {ticket}, run)\nexcept Error as e:\n    print(canonical({{'error': e.code, 'message': str(e)}}))\ndelivery_review.evaluate(c, Path('/nonexistent'), {project}, run, {groups})\nc.unlock()\nprint(canonical(run))\nprint(canonical(c.all('counterexample')))\nc.close()",
            run = serde_json::to_string(&run).unwrap(),
            project = serde_json::to_string(&project).unwrap(),
            ticket = serde_json::to_string(&ticket).unwrap(),
            groups = serde_json::to_string(&groups).unwrap(),
        );
        let python = outputs[0].python(&code);
        let mut c = outputs[1].store();
        let mut ours = run.clone();
        let err = record(&mut c, &project, &ticket, &mut ours).unwrap_err();
        evaluate(
            &mut c,
            Path::new("/nonexistent"),
            &project,
            &mut ours,
            &groups,
        )
        .unwrap();
        c.commit().unwrap();
        assert_eq!(json!({"error": err.code, "message": err.text()}), python[0]);
        assert_eq!(canonical(&ours).unwrap(), canonical(&python[1]).unwrap());
        let rows: Vec<Value> = c
            .all("counterexample")
            .unwrap()
            .into_iter()
            .map(timeless)
            .collect();
        let want: Vec<Value> = python[2]
            .as_array()
            .unwrap()
            .iter()
            .cloned()
            .map(timeless)
            .collect();
        assert_eq!(rows, want);
        assert_eq!(ours["corrections"], json!(["t-linked"]));
        assert_eq!(ours["prd_reviews"]["prd-2"]["passed"], json!(true));
    }
}
