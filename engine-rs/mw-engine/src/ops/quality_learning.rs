//! `engine/quality_learning.py`: pure, deterministic review of a proposed one-rule ablation.
//! Helpers only (no operations); `quality.rs` calls `observe`, `evaluate` and `monitor`.

use crate::py;
use crate::pylib::{fsum, text};
use mw_store::{Error, FALLBACK};
use serde_json::{Map, Value, json};
use std::collections::BTreeSet;

/// A Python exception raised inside this module: its type name and `str(exc)`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Exc {
    pub kind: &'static str,
    pub message: String,
}

fn value_error(code: &str) -> Exc {
    Exc {
        kind: "ValueError",
        message: code.to_string(),
    }
}

fn require(ok: bool, code: &str) -> Result<(), Exc> {
    if ok { Ok(()) } else { Err(value_error(code)) }
}

/// `_hash`: SHA-256 of `json.dumps(value, sort_keys=True, separators=(",", ":"))`.
pub fn hash(value: &Value) -> String {
    let raw = py::dumps(
        value,
        &py::Dumps {
            sort_keys: true,
            compact: true,
            ..py::Dumps::default()
        },
    );
    mw_core::sha256_hex(raw.as_bytes())
}

fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

/// `_number`: an int or float in `[0, inf)`.
fn number(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.as_f64().is_some_and(|f| f >= 0.0))
}

/// `_identifier`: a string that is not blank.
fn identifier(v: &Value) -> bool {
    v.as_str().is_some_and(|s| !text::strip(s).is_empty())
}

fn get<'a>(d: &'a Value, key: &str) -> &'a Value {
    py::get_or(d, key, &Value::Null)
}

/// `_strings`: distinct identifiers, sorted.
fn strings(values: &Value) -> Result<Vec<String>, Exc> {
    let ok = values
        .as_array()
        .is_some_and(|items| items.iter().all(identifier));
    require(ok, "invalid_ids")?;
    let mut items: Vec<String> = values
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|v| v.as_str().map(str::to_string))
        .collect();
    let distinct: BTreeSet<&String> = items.iter().collect();
    require(distinct.len() == items.len(), "duplicate_ids")?;
    items.sort();
    Ok(items)
}

fn hex(v: &Value, lengths: &[usize]) -> bool {
    v.as_str().is_some_and(|s| {
        lengths.contains(&s.len()) && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
    })
}

/// `_policy`: validate the controller's trial and return its binding hash.
fn policy(spec: &Value) -> Result<String, Exc> {
    require(
        spec.is_object() && identifier(get(spec, "rule")),
        "invalid_rule",
    )?;
    require(get(spec, "protected").is_boolean(), "missing_protection")?;
    let revision = get(spec, "revision");
    require(
        is_int(revision) && revision.as_f64().is_some_and(|r| r >= 0.0),
        "invalid_policy_revision",
    )?;
    for name in ["policy", "evaluator"] {
        require(hex(get(spec, name), &[64]), &format!("invalid_{name}"))?;
    }
    let one = json!(1);
    let n = py::get_or(spec, "min_holdout", &one);
    require(
        is_int(n) && n.as_f64().is_some_and(|n| n >= 1.0),
        "invalid_min_holdout",
    )?;
    let zero = json!(0);
    require(
        number(py::get_or(spec, "min_review_seconds", &zero)),
        "invalid_review_floor",
    )?;
    let maximum = py::get_or(spec, "max_loss_upper", &one);
    require(
        number(maximum) && py::cmp(maximum, &one).is_some_and(|o| o.is_le()),
        "invalid_loss_tolerance",
    )?;
    let empty = json!([]);
    let required = strings(py::get_or(spec, "required_cases", &empty))?;
    Ok(hash(&py::merge(spec, json!({"required_cases": required}))))
}

fn observe_row(spec: &Value, row: &Value) -> Result<Value, Exc> {
    policy(spec)?;
    require(
        row.is_object() && identifier(get(row, "case")),
        "invalid_case",
    )?;
    let phase = get(row, "phase");
    require(
        ["history", "holdout", "live"]
            .iter()
            .any(|p| py::eq(phase, &json!(p))),
        "invalid_phase",
    )?;
    let rule = &spec["rule"];
    require(py::eq(py::get_or(row, "rule", rule), rule), "wrong_rule")?;
    for k in ["policy", "evaluator"] {
        require(py::eq(get(row, k), &spec[k]), &format!("{k}_drift"))?;
    }
    let rev = get(row, "revision");
    require(hex(rev, &[40, 64]), "invalid_source")?;
    let yes = json!(true);
    require(py::get_or(row, "complete", &yes) == &yes, "incomplete_run")?;
    let findings = get(row, "findings");
    require(findings.is_array(), "missing_findings")?;
    let findings = findings.as_array().cloned().unwrap_or_default();
    for f in &findings {
        require(f.is_object() && py::eq(get(f, "rule"), rule), "wrong_rule")?;
        let line = get(f, "line");
        require(
            identifier(get(f, "path")) && is_int(line) && line.as_f64().is_some_and(|l| l >= 0.0),
            "invalid_finding",
        )?;
    }
    let mut sorted = findings.clone();
    py::sort_by_key(&mut sorted, |f| json!(hash(f)));
    let mut result = Map::new();
    result.insert("case".into(), row["case"].clone());
    result.insert("phase".into(), row["phase"].clone());
    result.insert("rule".into(), rule.clone());
    result.insert("revision".into(), rev.clone());
    result.insert("policy".into(), row["policy"].clone());
    result.insert("evaluator".into(), row["evaluator"].clone());
    result.insert("findings".into(), Value::Array(sorted));
    if let Some(reference) = row.get("reference") {
        require(identifier(reference), "invalid_reference")?;
        result.insert("reference".into(), reference.clone());
    }
    for key in [
        "seconds",
        "full_seconds",
        "without_seconds",
        "review_seconds",
    ] {
        let value = get(row, key);
        if matches!(key, "seconds" | "full_seconds") || !value.is_null() {
            require(number(value), &format!("invalid_{key}"))?;
        }
        result.insert(key.into(), value.clone());
    }
    let defects = match get(row, "defects") {
        Value::Null => None,
        d => {
            let d = strings(d)?;
            require(d.len() <= findings.len(), "more_defects_than_findings")?;
            Some(d)
        }
    };
    let empty = json!([]);
    let covered = strings(py::get_or(row, "covered", &empty))?;
    let allowed: BTreeSet<&String> = defects.iter().flatten().collect();
    require(
        covered.iter().all(|c| allowed.contains(c)),
        "unsupported_coverage",
    )?;
    let escapes = strings(py::get_or(row, "escapes", &empty))?;
    result.insert("defects".into(), json!(defects));
    result.insert("covered".into(), json!(covered));
    result.insert("escapes".into(), json!(escapes));
    Ok(Value::Object(result))
}

/// `observe(spec, row)`: validate one independently captured measurement. Its `ValueError`
/// reaches the controller as Python's would.
pub fn observe(spec: &Value, row: &Value) -> Result<Value, Error> {
    observe_row(spec, row).map_err(|e| Error::raised(e.kind))
}

/// `_unique`: retries never increase sample size; one source cannot train and test.
fn unique(rows: Vec<Value>) -> Result<Vec<Value>, Exc> {
    let mut cases: Vec<(String, Value)> = Vec::new();
    let mut sources: Vec<(String, Value)> = Vec::new();
    for r in rows {
        let key = r["case"].as_str().unwrap_or_default().to_string();
        if let Some((_, earlier)) = cases.iter().find(|(k, _)| *k == key) {
            require(hash(earlier) == hash(&r), "conflicting_case")?;
            continue;
        }
        let rev = r["revision"].as_str().unwrap_or_default().to_string();
        if let Some((_, phase)) = sources.iter().find(|(s, _)| *s == rev) {
            require(py::eq(phase, &r["phase"]), "holdout_leakage")?;
            return Err(value_error("repeated_source"));
        }
        sources.push((rev, r["phase"].clone()));
        cases.push((key, r));
    }
    cases.sort_by(|a, b| a.0.cmp(&b.0));
    Ok(cases.into_iter().map(|(_, r)| r).collect())
}

fn names(v: &Value) -> BTreeSet<String> {
    v.as_array()
        .into_iter()
        .flatten()
        .filter_map(|x| x.as_str().map(str::to_string))
        .collect()
}

/// `_lost`: escapes, and defects no other rule covers.
fn lost(row: &Value) -> BTreeSet<String> {
    let mut out = names(&row["escapes"]);
    let covered = names(&row["covered"]);
    out.extend(
        names(&row["defects"])
            .into_iter()
            .filter(|d| !covered.contains(d)),
    );
    out
}

fn len(v: &Value) -> usize {
    v.as_array().map_or(0, Vec::len)
}

fn float(v: &Value) -> f64 {
    v.as_f64().unwrap_or(0.0)
}

fn fsum_of(values: impl IntoIterator<Item = f64>) -> Result<f64, Exc> {
    fsum(values).map_err(|m| Exc {
        kind: if m.starts_with("intermediate") {
            "OverflowError"
        } else {
            "ValueError"
        },
        message: m.to_string(),
    })
}

/// `a - b` for numbers, as Python computes it (exact for integers).
fn difference(a: &Value, b: &Value) -> f64 {
    match (a.as_i64(), b.as_i64()) {
        (Some(x), Some(y)) if is_int(a) && is_int(b) => (i128::from(x) - i128::from(y)) as f64,
        _ => float(a) - float(b),
    }
}

fn metrics(rows: &[&Value]) -> Result<Map<String, Value>, Exc> {
    let known: Vec<&&Value> = rows.iter().filter(|r| !r["defects"].is_null()).collect();
    let paired: Vec<&&Value> = rows
        .iter()
        .filter(|r| !r["without_seconds"].is_null())
        .collect();
    let findings: usize = rows.iter().map(|r| len(&r["findings"])).sum();
    let graded: usize = known.iter().map(|r| len(&r["findings"])).sum();
    let real: usize = known.iter().map(|r| len(&r["defects"])).sum();
    let exposed = rows.iter().filter(|r| !lost(r).is_empty()).count();
    let useful = known.iter().filter(|r| len(&r["findings"]) > 0).count();
    let avoided: Vec<f64> = known
        .iter()
        .filter(|r| !r["review_seconds"].is_null() && len(&r["findings"]) > 0)
        .map(|r| float(&r["review_seconds"]))
        .collect();
    let mut unique: BTreeSet<String> = BTreeSet::new();
    for r in rows {
        unique.extend(lost(r));
    }
    let review = if avoided.is_empty() {
        Value::Null
    } else {
        json!(fsum_of(avoided.iter().copied())?)
    };
    let pack = fsum_of(rows.iter().map(|r| float(&r["seconds"])))?;
    let full = fsum_of(rows.iter().map(|r| float(&r["full_seconds"])))?;
    let saved = if paired.is_empty() {
        Value::Null
    } else {
        json!(fsum_of(paired.iter().map(|r| difference(
            &r["full_seconds"],
            &r["without_seconds"]
        )))?)
    };
    let upper = if useful > 0 && exposed == 0 {
        json!(-((0.05f64).ln() / useful as f64).exp_m1())
    } else {
        Value::Null
    };
    let fraction = if graded > 0 {
        json!((graded - real) as f64 / graded as f64)
    } else {
        Value::Null
    };
    let m = json!({
        "cases": rows.len(),
        "firing_cases": useful,
        "findings": findings,
        "ungraded": findings - graded,
        "defects": real,
        "additionally_covered": rows.iter().map(|r| len(&r["covered"])).sum::<usize>(),
        "unique_defects": unique.len(),
        "exposed_cases": exposed,
        "false_positives": graded - real,
        "false_discovery_fraction": fraction,
        "review_samples": avoided.len(),
        "review_seconds": review,
        "pack_seconds": pack,
        "full_seconds": full,
        "paired_scans": paired.len(),
        "saved_seconds": saved,
        "loss_upper_95": upper,
    });
    Ok(m.as_object().cloned().unwrap_or_default())
}

fn verdict(
    spec: &Value,
    rows: &[Value],
    metrics: &Map<String, Value>,
) -> (&'static str, &'static str) {
    if spec["protected"] == json!(true) {
        return ("keep", "protected_rule");
    }
    if py::truthy(&metrics["exposed_cases"]) {
        return ("keep", "unique_detection");
    }
    if py::truthy(&metrics["ungraded"]) {
        return ("inconclusive", "ungraded_findings");
    }
    let mut observed: BTreeSet<String> = BTreeSet::new();
    for r in rows {
        for k in ["case", "revision"] {
            observed.insert(r[k].as_str().unwrap_or_default().to_string());
        }
    }
    let empty = json!([]);
    if names(py::get_or(spec, "required_cases", &empty))
        .iter()
        .any(|c| !observed.contains(c))
    {
        return ("inconclusive", "missing_required_case");
    }
    if !py::truthy(&metrics["history"]["firing_cases"]) {
        return ("inconclusive", "missing_history");
    }
    let hold = &metrics["holdout"];
    let one = json!(1);
    if py::cmp(&hold["firing_cases"], py::get_or(spec, "min_holdout", &one))
        .is_some_and(|o| o.is_lt())
    {
        return ("inconclusive", "insufficient_holdout");
    }
    if py::cmp(
        &hold["loss_upper_95"],
        py::get_or(spec, "max_loss_upper", &one),
    )
    .is_some_and(|o| o.is_gt())
    {
        return ("inconclusive", "loss_uncertain");
    }
    let zero = json!(0);
    let review = py::or(&hold["review_seconds"], &zero);
    let floor = get(spec, "min_review_seconds");
    if py::truthy(floor) && py::cmp(review, floor).is_some_and(|o| o.is_lt()) {
        return ("inconclusive", "review_floor");
    }
    if py::truthy(&hold["false_positives"]) {
        return ("retire", "avoidable_false_positives");
    }
    if py::cmp(review, &zero).is_some_and(|o| o.is_gt()) {
        return ("retire", "avoidable_review");
    }
    if py::eq(&hold["paired_scans"], &hold["cases"])
        && rows
            .iter()
            .filter(|r| r["phase"] == json!("holdout"))
            .all(|r| py::cmp(&r["without_seconds"], &r["full_seconds"]).is_some_and(|o| o.is_lt()))
    {
        return ("retire", "paired_compute_reduction");
    }
    ("inconclusive", "no_measured_benefit")
}

fn evaluate_inner(spec: &Value, rows: &[Value]) -> Result<Value, Exc> {
    let binding = policy(spec)?;
    let observed = rows
        .iter()
        .map(|row| observe_row(spec, row))
        .collect::<Result<Vec<_>, _>>()?;
    let samples = unique(observed)?;
    let all: Vec<&Value> = samples.iter().collect();
    let mut m = metrics(&all)?;
    for phase in ["history", "holdout", "live"] {
        let some: Vec<&Value> = samples
            .iter()
            .filter(|r| r["phase"] == json!(phase))
            .collect();
        m.insert(phase.into(), Value::Object(metrics(&some)?));
    }
    let (verdict, reason) = verdict(spec, &samples, &m);
    let mut evidence = Map::new();
    for row in &samples {
        let case = row["case"].as_str().unwrap_or_default().to_string();
        evidence.insert(case, json!(hash(row)));
    }
    let (m, evidence) = (Value::Object(m), Value::Object(evidence));
    let proof = hash(&json!([binding, evidence, m, verdict, reason]));
    Ok(json!({
        "rule": spec["rule"], "verdict": verdict, "reason": reason, "metrics": m,
        "evidence": evidence, "binding": binding, "proof": proof,
    }))
}

/// `evaluate(spec, rows)`: recommend only. Activation requires a fresh controller-side comparison.
pub fn evaluate(spec: &Value, rows: &[Value]) -> Value {
    match evaluate_inner(spec, rows) {
        Ok(v) => v,
        Err(e) => {
            json!({"verdict": "inconclusive", "reason": e.message, "metrics": {}, "evidence": {}})
        }
    }
}

fn rollback(reason: &str, extra: Value) -> Value {
    py::merge(&json!({"verdict": "rollback", "reason": reason}), extra)
}

/// `d[key]`, raising Python's KeyError.
fn item<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Exc> {
    d.get(key).ok_or_else(|| Exc {
        kind: "KeyError",
        message: py::repr(&json!(key)),
    })
}

fn type_name(v: &Value) -> &'static str {
    match v {
        Value::Null => "NoneType",
        Value::Bool(_) => "bool",
        Value::Number(n) if n.is_f64() => "float",
        Value::Number(_) => "int",
        Value::String(_) => "str",
        Value::Array(_) => "list",
        Value::Object(_) => "dict",
    }
}

enum Stop {
    Exc(Exc),
    Engine(Error),
}

impl From<Exc> for Stop {
    fn from(e: Exc) -> Stop {
        Stop::Exc(e)
    }
}

fn monitor_inner(
    spec: &Value,
    decision: &Value,
    rows: &[Value],
    mut snapshot: bool,
) -> Result<Value, Stop> {
    if !decision.is_object() {
        return Err(Stop::Exc(Exc {
            kind: "AttributeError",
            message: format!("'{}' object has no attribute 'get'", type_name(decision)),
        }));
    }
    if !py::eq(get(decision, "verdict"), &json!("retire")) || py::truthy(item(spec, "protected")?) {
        return Ok(rollback("retirement_not_permitted", json!({})));
    }
    let binding = item(decision, "binding")?;
    if !py::eq(binding, &json!(policy(spec)?))
        || !py::eq(get(decision, "rule"), item(spec, "rule")?)
    {
        return Ok(rollback("policy_or_evaluator_drift", json!({})));
    }
    let evidence = item(decision, "evidence")?;
    let expected = hash(&json!([
        binding,
        evidence,
        item(decision, "metrics")?,
        "retire",
        item(decision, "reason")?
    ]));
    if !py::eq(item(decision, "proof")?, &json!(expected)) {
        return Ok(rollback("decision_changed", json!({})));
    }
    // A stored decision always carries its evidence as a dict; anything else is Python's to report.
    let Some(evidence) = evidence.as_object() else {
        return Err(Stop::Engine(Error::new(
            FALLBACK,
            "decision evidence is not a dict",
        )));
    };
    let mut seen: BTreeSet<String> = BTreeSet::new();
    let mut pending: BTreeSet<String> = BTreeSet::new();
    for raw in rows {
        let row = observe_row(spec, raw)?;
        let key = row["case"].as_str().unwrap_or_default().to_string();
        seen.insert(key.clone());
        snapshot |= row["phase"] != json!("live");
        let gone = lost(&row);
        if !gone.is_empty() {
            return Ok(rollback(
                "unique_detection",
                json!({"case": key, "defects": gone}),
            ));
        }
        if let Some(recorded) = evidence.get(&key)
            && !py::eq(recorded, &json!(hash(&row)))
        {
            return Ok(rollback("evidence_changed", json!({"case": key})));
        }
        if len(&row["findings"]) > 0 && row["defects"].is_null() {
            pending.insert(key);
        }
    }
    if snapshot && evidence.keys().any(|k| !seen.contains(k)) {
        return Ok(rollback("missing_evidence", json!({})));
    }
    let reason = if pending.is_empty() {
        "no_observed_loss"
    } else {
        "pending_labels"
    };
    Ok(json!({"verdict": "continue", "reason": reason, "pending": pending}))
}

/// `monitor(spec, decision, rows, manual, snapshot)`: check an existing retirement against a
/// fresh snapshot or additional live records.
pub fn monitor(
    spec: &Value,
    decision: &Value,
    rows: &[Value],
    manual: bool,
    snapshot: bool,
) -> Result<Value, Error> {
    if manual {
        return Ok(rollback("manual", json!({})));
    }
    match monitor_inner(spec, decision, rows, snapshot) {
        Ok(v) => Ok(v),
        Err(Stop::Exc(e)) => Ok(rollback("invalid_evidence", json!({"detail": e.message}))),
        Err(Stop::Engine(e)) => Err(e),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Vectors recorded from the Python module by `vectors/generate.py`.
    #[test]
    fn matches_python_vectors() {
        let cases: Value =
            serde_json::from_str(include_str!("../../vectors/quality_learning.json")).unwrap();
        let cases = cases.as_array().unwrap();
        assert!(cases.len() >= 40);
        for (i, case) in cases.iter().enumerate() {
            let args = &case["args"];
            let rows: Vec<Value> = args["rows"].as_array().cloned().unwrap_or_default();
            let got = match case["fn"].as_str().unwrap() {
                "observe" => match observe_row(&args["spec"], &args["row"]) {
                    Ok(v) => json!({"ok": v}),
                    Err(e) => json!({"raised": e.kind, "message": e.message}),
                },
                "evaluate" => json!({"ok": evaluate(&args["spec"], &rows)}),
                "monitor" => json!({"ok": monitor(
                    &args["spec"],
                    &args["decision"],
                    &rows,
                    args["manual"] == json!(true),
                    args["snapshot"] == json!(true),
                )
                .unwrap()}),
                other => panic!("{other}"),
            };
            assert_eq!(
                mw_core::canonical(&got).unwrap(),
                mw_core::canonical(&case["expected"]).unwrap(),
                "case {i}: {}",
                case["name"]
            );
        }
    }
}
