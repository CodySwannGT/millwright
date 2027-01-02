//! `engine/guardrails.py`: project guardrails. Read recorded answers, indexed sources and
//! independently recorded checks. Owns `quality.guardrails`, `guardrail.assess` and
//! `guardrail.choose`; `readiness` calls `coverage` and `mission`.

use super::guardrail_answers::{self as answers, Context};
use super::guardrail_corrections as corrections;
use super::guardrail_history::breakages;
use super::guardrail_inventory as inventory;
use super::readiness_operations::result;
use super::{Owner, assurance, delivery_cases, intent, quality, quality_packs};
use crate::py;
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store, require};
use serde_json::{Map, Value, json};
use std::collections::{BTreeMap, BTreeSet};

pub const OWNER: Owner = Owner {
    module: "guardrails",
    ops: &[
        "quality.guardrails",
        "guardrail.assess",
        "guardrail.correct",
        "guardrail.choose",
    ],
    calls: &[],
    handle,
};

/// `_RULES`: a rule proves only its own property on inputs that checker handles.
const RULES: &[(&str, &[&str])] = &[
    ("syntax", &["py.syntax", "rb.syntax", "ui.syntax"]),
    ("accessibility", &["ui.icon-label"]),
    ("style", &["ui.raw-color"]),
    (
        "structure",
        &[
            "py.mutable-default",
            "py.silent-exception",
            "ui.view-hook",
            "ui.nested-component",
            "ui.native-boundary",
            "ui.fixture-import",
            "rb.direct-write",
        ],
    ),
    (
        "static_analysis",
        &[
            "py.dynamic-shell",
            "py.sql-value",
            "rb.dynamic-send",
            "rb.sql-value",
            "rb.unfiltered-params",
            "rb.unscoped-skip",
        ],
    ),
    (
        "traceability",
        &["ui.suppression", "py.suppression", "rb.suppression"],
    ),
];
/// `_EXTERNAL`: a repository index cannot exclude independent operational or external checks.
const EXTERNAL: &[&str] = &["external_review", "monitoring", "recovery"];
/// `_RISK`.
const RISK: &[(&str, &[&str])] = &[
    (
        "money",
        &[
            "tests",
            "effectiveness",
            "journeys",
            "recovery",
            "monitoring",
            "types",
        ],
    ),
    (
        "identity",
        &[
            "tests",
            "effectiveness",
            "credentials",
            "static_analysis",
            "journeys",
        ],
    ),
    (
        "personal_data",
        &["credentials", "static_analysis", "tests", "recovery"],
    ),
    (
        "public",
        &[
            "journeys",
            "accessibility",
            "performance",
            "monitoring",
            "dependencies",
        ],
    ),
    (
        "storage",
        &["recovery", "tests", "effectiveness", "monitoring"],
    ),
];

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn is(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

/// `core.safe(s)` for a value of any type.
fn safe(v: &Value) -> Result<&str, Error> {
    match v {
        Value::String(s) => {
            mw_store::safe(s)?;
            Ok(s)
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

fn caught(e: &Error, classes: &[&str]) -> bool {
    py::is_error(e) || classes.iter().any(|c| py::raised(e, c))
}

/// `delivery.heads(p)`.
fn delivery_heads(p: &Value) -> Result<Value, Error> {
    super::delivery::heads(p)
}

/// `delivery_baseline.checked(c, p, pins, ref)`.
fn delivery_baseline_checked(
    c: &mut Store,
    p: &Value,
    pins: &Value,
    reference: &Value,
) -> Result<(), Error> {
    super::delivery_baseline::checked(c, p, pins, reference)?;
    Ok(())
}

/// `json.loads(c.read(h))`.
fn read_json(c: &Store, h: &Value) -> Result<Value, Error> {
    let Value::String(h) = h else {
        return Err(Error::raised("TypeError"));
    };
    match py::json::loads(&c.read_artifact(h)?) {
        Ok(v) => Ok(v),
        Err(py::json::Loads::Invalid(name)) => Err(Error::raised(name)),
        Err(py::json::Loads::Unrepresentable) => Err(Error::new(
            FALLBACK,
            "stored JSON outside Rust's exact range",
        )),
    }
}

/// The index state, its guardrail records and the last source transition.
type Scope = (String, Value, Value);

/// `_scope(c, p)`.
fn scope(c: &Store, p: &Value) -> Result<Scope, Error> {
    let id = py::at(p, "id")?;
    let idx = c.get_value("index", id)?.unwrap_or_else(|| json!({}));
    let intake = c
        .get_value("quality_intake", id)?
        .unwrap_or_else(|| json!({}));
    let pins = py::get(&idx, "sources", &Value::Null)?;
    if !py::truthy(pins) || !py::truthy(py::get(&idx, "readiness", &Value::Null)?) {
        return Ok(("unknown".into(), json!({}), Value::Null));
    }
    let checked = (|| -> Result<Option<(Value, Value)>, Error> {
        if !py::eq(pins, py::get(&intake, "pins", &Value::Null)?)
            || !py::eq(pins, &delivery_heads(p)?)
        {
            return Ok(None);
        }
        let data = read_json(c, py::at(&idx, "readiness")?)?;
        let records = py::get(&data, "guardrails", &Value::Null)?.clone();
        let Value::Object(by_repo) = &records else {
            return Ok(Some((json!("unknown"), data)));
        };
        if by_repo.is_empty() {
            return Ok(Some((json!("unknown"), data)));
        }
        let parser = json!(inventory::parser(&c.root)?);
        for r in by_repo.values() {
            if !py::eq(py::at(r, "schema")?, &json!(inventory::SCHEMA))
                || !py::eq(py::at(r, "parser")?, &parser)
            {
                return Ok(None);
            }
        }
        let mut revisions = Map::new();
        for (n, r) in by_repo {
            revisions.insert(n.clone(), py::at(r, "revision")?.clone());
        }
        if !py::eq(&Value::Object(revisions), pins) {
            return Ok(None);
        }
        Ok(Some((records, data)))
    })();
    match checked {
        Ok(None) => Ok(("stale".into(), json!({}), Value::Null)),
        Ok(Some((records, _))) if is(&records, "unknown") => {
            Ok(("unknown".into(), json!({}), Value::Null))
        }
        Ok(Some((records, data))) => {
            let state = if !super::project_extend::unread(p)?.is_empty() {
                "partial"
            } else {
                "current"
            };
            let changes = py::get(&data, "guardrail_changes", &Value::Null)?.clone();
            Ok((state.into(), records, changes))
        }
        Err(e)
            if caught(
                &e,
                &[
                    "KeyError",
                    "TypeError",
                    "OSError",
                    "ValueError",
                    "TimeoutExpired",
                ],
            ) =>
        {
            Ok(("unknown".into(), json!({}), Value::Null))
        }
        Err(e) => Err(e),
    }
}

/// `_controls(c, p, pins, plan)`: hold the same baseline, evaluator, policy, report and project
/// scope as a quality scan.
fn controls(c: &Store, p: &Value, pins: &Value, plan: &Value) -> Result<Map<String, Value>, Error> {
    let attempt = (|| -> Result<Map<String, Value>, Error> {
        let id = py::at(p, "id")?;
        let baseline = c.need_value("quality_baseline", id)?;
        let scan = c.need_value("quality_scan", py::at(&baseline, "scan")?)?;
        if !py::eq(py::at(&scan, "pins")?, pins)
            || !py::eq(py::at(&scan, "project")?, id)
            || !py::eq(py::at(&baseline, "project")?, id)
            || !py::truthy(py::at(plan, "evaluator")?)
            || !py::eq(py::at(&scan, "id")?, py::at(&baseline, "scan")?)
        {
            return Ok(Map::new());
        }
        for k in ["policy", "evaluator"] {
            let s = py::at(&scan, k)?;
            let b = py::at(&baseline, k)?;
            if !(py::eq(s, b) && py::eq(b, py::at(plan, k)?)) {
                return Ok(Map::new());
            }
        }
        let report = py::at(&scan, "report")?;
        let data = read_json(c, report)?;
        if !py::eq(py::at(&data, "controls")?, plan) {
            return Ok(Map::new());
        }
        let proofs = py::at(&data, "proofs")?;
        let names = py::iterate(proofs)?;
        let packs = py::iterate(py::at(plan, "packs")?)?;
        for v in names.iter().chain(&packs) {
            py::hashable(v)?;
        }
        let same = names.iter().all(|n| packs.iter().any(|x| py::eq(x, n)))
            && packs.iter().all(|x| names.iter().any(|n| py::eq(x, n)));
        if !same {
            return Ok(Map::new());
        }
        let Value::Object(proofs) = proofs else {
            return Err(Error::raised("AttributeError"));
        };
        let mut out = Map::new();
        for (name, proof) in proofs {
            if py::get(proof, "passed", &Value::Null)? == &json!(true) {
                let seconds = py::get(py::at(&scan, "seconds")?, name, &Value::Null)?.clone();
                out.insert(
                    name.clone(),
                    json!({"report": report, "cases": py::at(proof, "cases")?, "seconds": seconds}),
                );
            }
        }
        Ok(out)
    })();
    match attempt {
        Err(e) if caught(&e, &["OSError", "KeyError", "TypeError", "ValueError"]) => Ok(Map::new()),
        other => other,
    }
}

type Verified = Vec<(String, Value)>;

/// `_quality(c, p, pins, records)`: the factory's own quality rules, by the property each proves.
fn quality_rows(c: &Store, p: &Value, pins: &Value, records: &Value) -> Result<Verified, Error> {
    let none = json!({});
    let q = py::get(py::at(p, "policy")?, "quality", &none)?;
    let plan = quality::plan(&c.root, p, true)?;
    let mut out = Vec::new();
    if !py::truthy(py::at(&plan, "packs")?) {
        return Ok(out);
    }
    let proofs = controls(c, p, pins, &plan)?;
    let portfolio = quality::portfolio(c, p)?;
    let mut same = true;
    for k in ["policy", "evaluator"] {
        if !py::eq(py::at(&portfolio, k)?, py::at(&plan, k)?) {
            same = false;
            break;
        }
    }
    let mut metrics: Map<String, Value> = Map::new();
    if same {
        for r in py::iterate(py::at(&portfolio, "rules")?)? {
            let rule = py::at(&r, "rule")?
                .as_str()
                .ok_or_else(|| Error::new(FALLBACK, "rule is not text"))?
                .to_string();
            metrics.insert(rule, r);
        }
    }
    let Value::Object(by_repo) = records else {
        return Err(Error::raised("AttributeError"));
    };
    let mut owners: Vec<(String, Value)> = quality::owners(q)?.into_iter().collect();
    owners.sort_by(|a, b| a.0.cmp(&b.0));
    for (rule, pack) in owners {
        let prop = RULES
            .iter()
            .find(|(_, rules)| rules.contains(&rule.as_str()))
            .map_or("custom", |(k, _)| *k);
        let pack = pack
            .as_str()
            .ok_or_else(|| Error::raised("AttributeError"))?
            .to_string();
        let native = pack.starts_with("native:");
        let field = if native { "native" } else { "languages" };
        let adapter = if native {
            Some(py::value::getitem(
                py::at(q, "native")?,
                &py::slice(&pack, Some(7), None),
            )?)
        } else {
            None
        };
        let key = match adapter {
            Some(spec) => json!(hash(spec)?),
            None => json!(pack),
        };
        let mut applicable: Vec<String> = Vec::new();
        for (repo, item) in by_repo {
            if py::within(py::at(item, field)?, &key)? {
                applicable.push(repo.clone());
            }
        }
        applicable.sort();
        let proof = proofs.get(&pack).cloned().unwrap_or_else(|| json!({}));
        let mut cases = Vec::new();
        for case in py::iterate(py::get(&proof, "cases", &json!([]))?)? {
            if py::eq(py::at(&case, "rule")?, &json!(rule)) {
                cases.push(case);
            }
        }
        let passed = cases.len() == 1 && {
            let case = &cases[0];
            py::get(case, "clean", &Value::Null)? == &json!(true)
                && py::get(case, "detected", &Value::Null)? == &json!(true)
                && !py::eq(py::at(case, "good")?, py::at(case, "bad")?)
        };
        let protected = quality::protected(&json!(rule), &plan)?;
        let level = match adapter {
            Some(spec) => {
                let cases = py::at(spec, "cases")?;
                py::at(py::value::getitem(cases, &rule)?, "severity")?.clone()
            }
            None => {
                let found = quality_packs::RULES
                    .iter()
                    .find(|r| r.0 == rule)
                    .ok_or_else(|| Error::raised("KeyError"))?;
                json!(found.1)
            }
        };
        let blocking = protected
            || is(&level, "error") && {
                let mut skipped = py::iterate(py::at(&plan, "advisory")?)?;
                skipped.extend(py::iterate(py::at(&plan, "shadow")?)?);
                !skipped.iter().any(|x| py::eq(x, &json!(rule)))
            };
        let empty = json!({});
        let row = metrics.get(&rule).unwrap_or(&empty);
        let mut usage = Map::new();
        for k in [
            "observation",
            "cases",
            "findings",
            "ungraded",
            "defects",
            "review_seconds",
            "saved_seconds",
            "holdout_firings",
            "verdict",
        ] {
            usage.insert(k.into(), py::get(row, k, &Value::Null)?.clone());
        }
        // No graded firing is not evidence of a zero error rate.
        let zero = json!(0);
        let findings = py::or(py::get(row, "findings", &Value::Null)?, &zero).clone();
        let ungraded = py::or(py::get(row, "ungraded", &Value::Null)?, &zero).clone();
        let graded = py::sub(&findings, &ungraded)?;
        usage.insert(
            "false_positives".into(),
            if py::truthy(&graded) {
                py::get(row, "false_positives", &Value::Null)?.clone()
            } else {
                Value::Null
            },
        );
        out.push((
            prop.to_string(),
            json!({
                "stage": "verification",
                "rule": if native { json!(hash(&json!(rule))?) } else { json!(rule) },
                "tool": if native { "native" } else { pack.as_str() },
                "control": if passed { "paired" } else { "unknown" },
                "report": py::get(&proof, "report", &Value::Null)?, "repositories": applicable,
                "pack_seconds": py::get(&proof, "seconds", &Value::Null)?, "history": usage,
                "authority": if blocking { "blocking" } else { "advisory" },
                "scope": if native { "registered_inputs" } else if protected { "all_findings" } else { "new_findings" },
            }),
        ));
    }
    Ok(out)
}

/// `_tests(c, p, pins)`: prefer the latest matching independent baseline, including inconclusive
/// controls.
fn tests(c: &mut Store, p: &Value, pins: &Value) -> Result<Verified, Error> {
    let mut out = Vec::new();
    let checks = assurance::local_checks(py::at(p, "policy")?)?;
    if checks.is_empty() {
        return Ok(out);
    }
    let settings = assurance::settings_of(c, p)?;
    let mut baseline = json!({});
    let mut measured = false;
    let attempt = (|| -> Result<(), Error> {
        let reference = delivery_cases::latest_base(c, p, pins)?;
        if py::truthy(&reference) {
            baseline = c.need_value("check_baseline", &reference)?;
            delivery_baseline_checked(c, p, pins, &reference)?;
            measured = true;
        }
        Ok(())
    })();
    match attempt {
        Err(e) if !caught(&e, &["KeyError", "OSError", "ValueError", "TimeoutExpired"]) => {
            return Err(e);
        }
        _ => {}
    }
    let mut names: Vec<&String> = checks.keys().collect();
    names.sort();
    for name in names {
        let spec = &checks[name];
        let empty = json!({});
        let blocking = json!("blocking");
        let configured = settings.as_ref().filter(|s| py::truthy(s));
        let deferred = || -> Result<bool, Error> {
            let placement = py::get(configured.unwrap_or(&empty), "placement", &empty)?;
            Ok(!py::eq(
                py::get(py::get(placement, name, &empty)?, "mode", &blocking)?,
                &blocking,
            ))
        };
        let authority =
            if assurance::stored(c, p)?.is_some_and(|s| py::truthy(&s)) && configured.is_none() {
                "unconfirmed"
            } else if deferred()? {
                "deferred"
            } else if !intent::check_rules(spec)?.is_empty()
                && py::truthy(py::get(spec, "applies_to", &Value::Null)?)
                && !py::within(
                    py::get(py::at(p, "policy")?, "required", &json!([]))?,
                    &json!(name),
                )?
            {
                "conditional"
            } else {
                "blocking"
            };
        let cases = py::get(spec, "cases", &json!([]))?.clone();
        let matched = delivery_cases::single(&baseline, &json!(name))?;
        let mut observed: Vec<Value> = Vec::new();
        if py::truthy(&cases)
            && py::truthy(&matched)
            && !py::truthy(py::get(&matched, "cached", &Value::Null)?)
        {
            let seen = (|| -> Result<Vec<Value>, Error> {
                let log = py::at(&matched, "log_ref")?;
                let Value::String(log) = log else {
                    return Err(Error::raised("TypeError"));
                };
                c.read_artifact(log)?;
                delivery_cases::observe(&baseline, &json!({"check": name, "cases": cases}))
            })();
            match seen {
                Ok(v) => observed = v,
                Err(e) if caught(&e, &["KeyError", "OSError", "ValueError"]) => {}
                Err(e) => return Err(e),
            }
        }
        let mut outcomes: Vec<(Value, i64)> = Vec::new();
        for row in &observed {
            let m = py::at(row, "mutation")?.clone();
            py::hashable(&m)?;
            match outcomes.iter_mut().find(|(k, _)| py::eq(k, &m)) {
                Some((_, n)) => *n += 1,
                None => outcomes.push((m, 1)),
            }
        }
        let count = |name: &str| {
            outcomes
                .iter()
                .find(|(k, _)| is(k, name))
                .map_or(0, |(_, n)| *n)
        };
        let case_list = py::iterate(&cases)?;
        let ok = measured
            && !observed.is_empty()
            && observed.len() == {
                let mut distinct: Vec<&Value> = Vec::new();
                for x in &case_list {
                    py::hashable(x)?;
                    if !distinct.iter().any(|y| py::eq(x, y)) {
                        distinct.push(x);
                    }
                }
                distinct.len()
            }
            && count("detected") as usize == case_list.len()
            && {
                let mut all = true;
                for row in &observed {
                    if !is(py::at(row, "state")?, "passed") {
                        all = false;
                        break;
                    }
                }
                all
            };
        let control = if ok {
            "paired"
        } else if count("survived") > 0 {
            "missed"
        } else {
            "unknown"
        };
        let mut seen_counts = Map::new();
        for (k, n) in &outcomes {
            let k = k
                .as_str()
                .ok_or_else(|| Error::new(FALLBACK, "mutation is not text"))?;
            seen_counts.insert(k.to_string(), json!(n));
        }
        let source = json!({
            "stage": "verification", "tool": "registered_check", "rule": hash(&json!(name))?,
            "report": py::get(&baseline, "id", &Value::Null)?, "authority": authority,
            "control": control, "required": case_list.len(), "observed": seen_counts,
            "seconds": if observed.is_empty() { Value::Null } else { py::get(&matched, "elapsed", &Value::Null)?.clone() },
        });
        let named = py::truthy(&cases);
        out.push((
            if named { "tests" } else { "custom" }.to_string(),
            source.clone(),
        ));
        if named {
            out.push(("effectiveness".to_string(), source));
        }
    }
    Ok(out)
}

/// `_proposal(project, prop, reason, signals, history)`: suggest work for measured evidence only.
/// A tool nobody recognized is a question, not a gap.
fn proposal(
    project: &Value,
    prop: &str,
    reason: &Value,
    signals: &[String],
    history: bool,
) -> Result<Option<Value>, Error> {
    if !history && !py::truthy(reason) {
        return Ok(None);
    }
    let priority = if history { 3 } else { 2 };
    let label = prop.replace('_', " ");
    let mut value = if history {
        "Reproduce a recorded escape and check the previous passing release.".to_string()
    } else if is(reason, "missed_control") {
        "Detect a wrong result that survived a planted fault.".to_string()
    } else if is(reason, "zero_floor") {
        "Show whether a drop in coverage would actually block this change.".to_string()
    } else {
        format!("Check whether {label} still stops a bad change after the source changed.")
    };
    if !signals.is_empty() {
        let shown: Vec<String> = signals.iter().map(|s| s.replace('_', " ")).collect();
        value.push_str(&format!(" Review the {} evidence first.", shown.join(", ")));
    }
    let verify = "Reject the bad change and accept its fix. Check unrelated clean revisions. Measure execution and review time separately before choosing placement.";
    let key = hash(&json!(["guardrail", project, prop]))?;
    let ticket = json!({
        "project": project, "dedup": key, "title": format!("Evaluate {label} on project changes"),
        "value": value, "acceptance": [verify], "authorized": false,
    });
    Ok(Some(json!({
        "id": key, "property": prop, "priority": priority, "signals": signals, "ticket": ticket,
        "reason": py::or(reason, &json!("recorded_escape")),
        "cost": {"implementation_seconds": null, "recurring_seconds": null, "cash": null},
        "approval": "required",
    })))
}

fn add_counts(total: &mut BTreeMap<String, Value>, counts: &Value) -> Result<(), Error> {
    let Value::Object(m) = counts else {
        return Err(Error::raised("TypeError"));
    };
    for (k, v) in m {
        let current = total.get(k).cloned().unwrap_or(json!(0));
        total.insert(k.clone(), py::add(&current, v)?);
    }
    Ok(())
}

/// `summarize(project, state, records, verified, mission_hints, history, changes)`.
pub fn summarize(
    project: &Value,
    state: &str,
    records: &Value,
    verified: &[(String, Value)],
    mission_hints: &BTreeSet<String>,
    history: &[&str],
    changes: &Value,
) -> Result<Value, Error> {
    let current = state == "current";
    let Value::Object(by_repo) = records else {
        return Err(Error::raised("AttributeError"));
    };
    let mut partial = !current;
    if !partial {
        for item in by_repo.values() {
            if py::truthy(py::at(item, "unresolved")?) {
                partial = true;
                break;
            }
        }
    }
    let mut sources: BTreeMap<String, Vec<Value>> = BTreeMap::new();
    let (mut counts, mut weak, mut zero) = (BTreeMap::new(), BTreeMap::new(), BTreeMap::new());
    let mut hints: BTreeSet<String> = mission_hints.clone();
    let mut repos: Vec<&String> = by_repo.keys().collect();
    repos.sort();
    for repo in repos {
        let row = &by_repo[repo];
        add_counts(&mut counts, py::at(row, "counts")?)?;
        add_counts(&mut weak, py::at(row, "weak")?)?;
        add_counts(&mut zero, py::at(row, "zero_floors")?)?;
        for h in py::iterate(py::at(row, "hints")?)? {
            hints.insert(
                h.as_str()
                    .ok_or_else(|| Error::new(FALLBACK, "hint is not text"))?
                    .to_string(),
            );
        }
        let Value::Object(by_prop) = py::at(row, "sources")? else {
            return Err(Error::raised("AttributeError"));
        };
        for (prop, items) in by_prop {
            let list = sources.entry(prop.clone()).or_default();
            let room = inventory::LIMIT.saturating_sub(list.len());
            for i in py::iterate(items)?.into_iter().take(room) {
                list.push(py::merge(&i, json!({"repository": repo})));
            }
        }
    }
    let mut attested: BTreeMap<String, Vec<Value>> = BTreeMap::new();
    for (prop, item) in verified {
        attested.entry(prop.clone()).or_default().push(item.clone());
    }
    let mut changed: BTreeMap<String, Value> = BTreeMap::new();
    let empty = json!({});
    let changes_or = if py::truthy(changes) { changes } else { &empty };
    for r in py::iterate(py::get(changes_or, "observations", &json!([]))?)? {
        let prop = py::at(&r, "property")?
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "property is not text"))?
            .to_string();
        changed.insert(prop, py::at(&r, "change")?.clone());
    }
    let mut props: BTreeSet<&str> = inventory::TOOLS.iter().map(|(p, _)| *p).collect();
    props.extend(RULES.iter().map(|(p, _)| *p));
    let mut proposals = Vec::new();
    let mut properties = Map::new();
    let zero_value = json!(0);
    for prop in props {
        let mut proof = attested.get(prop).cloned().unwrap_or_default();
        // `sorted(key=control != "missed")`: misses first, stable.
        proof.sort_by_key(|r| !is(&r["control"], "missed"));
        let mut confirmed = 0usize;
        let mut missed = false;
        for entry in &proof {
            if is(py::at(entry, "authority")?, "blocking")
                && is(py::at(entry, "control")?, "paired")
                && py::truthy(py::get(entry, "repositories", &json!(true))?)
            {
                confirmed += 1;
            }
        }
        for entry in &proof {
            if is(py::at(entry, "control")?, "missed") {
                missed = true;
                break;
            }
        }
        let zeros = zero.get(prop).unwrap_or(&zero_value).clone();
        let declared = counts.get(prop).unwrap_or(&zero_value).clone();
        let reason = if missed {
            Some("missed_control")
        } else if py::truthy(&zeros) {
            Some("zero_floor")
        } else {
            None
        };
        let status = if confirmed > 0 && current && reason.is_none() {
            "present"
        } else if py::truthy(&declared) || !proof.is_empty() {
            "weak"
        } else if partial || EXTERNAL.contains(&prop) {
            "unknown"
        } else {
            "absent"
        };
        properties.insert(
            prop.to_string(),
            json!({
                "state": status, "sources": sources.get(prop).cloned().unwrap_or_default(),
                "declarations": declared, "controls": proof.iter().take(inventory::LIMIT).collect::<Vec<_>>(),
                "control_count": proof.len(), "verified": if current { confirmed } else { 0 },
                "exceptions": weak.get(prop).unwrap_or(&zero_value), "zero_floors": zeros,
            }),
        );
        let mut signals: Vec<String> = Vec::new();
        for k in &hints {
            let props = RISK
                .iter()
                .find(|(r, _)| r == k)
                .map(|(_, p)| *p)
                .ok_or_else(|| Error::raised("KeyError"))?;
            if props.contains(&prop) {
                signals.push(k.clone());
            }
        }
        let recorded = history.contains(&prop);
        if current && (status != "present" || recorded) {
            let why = match reason {
                Some(r) => json!(r),
                None => changed.get(prop).cloned().unwrap_or(Value::Null),
            };
            if let Some(suggestion) = proposal(project, prop, &why, &signals, recorded)? {
                proposals.push(suggestion);
            }
        }
    }
    proposals.sort_by(|a, b| {
        let pa = a["priority"].as_i64().unwrap_or(0);
        let pb = b["priority"].as_i64().unwrap_or(0);
        pb.cmp(&pa).then_with(|| {
            a["property"]
                .as_str()
                .unwrap_or_default()
                .cmp(b["property"].as_str().unwrap_or_default())
        })
    });
    Ok(json!({
        "properties": properties, "proposals": proposals, "risks": hints, "incomplete": partial,
    }))
}

/// `_context(c, p)`: the index scope and the hints of the project's active missions.
fn context(c: &Store, p: &Value) -> Result<(String, Value, Value, BTreeSet<String>), Error> {
    let (state, records, changes) = scope(c, p)?;
    let mut hints = BTreeSet::new();
    for mission in c.all("mission")? {
        if py::eq(py::at(&mission, "project")?, py::at(p, "id")?)
            && py::truthy(py::at(&mission, "active")?)
        {
            let title = py::at(&mission, "title")?
                .as_str()
                .ok_or_else(|| Error::new(FALLBACK, "mission title is not text"))?;
            hints.extend(inventory::hints(title));
        }
    }
    Ok((state, records, changes, hints))
}

/// `_risks(records, hints)`.
fn risks(records: &Value, hints: &BTreeSet<String>) -> Result<BTreeSet<String>, Error> {
    let mut out = hints.clone();
    let Value::Object(by_repo) = records else {
        return Err(Error::raised("AttributeError"));
    };
    for row in by_repo.values() {
        for h in py::iterate(py::at(row, "hints")?)? {
            out.insert(
                h.as_str()
                    .ok_or_else(|| Error::new(FALLBACK, "hint is not text"))?
                    .to_string(),
            );
        }
    }
    Ok(out)
}

/// `_verified(c, p, state, records)`.
fn verified(c: &mut Store, p: &Value, state: &str, records: &Value) -> Result<Verified, Error> {
    if state != "current" {
        return Ok(Vec::new());
    }
    let mut pins = Map::new();
    let Value::Object(by_repo) = records else {
        return Err(Error::raised("AttributeError"));
    };
    for (n, row) in by_repo {
        pins.insert(n.clone(), py::at(row, "revision")?.clone());
    }
    let pins = Value::Object(pins);
    let mut out = quality_rows(c, p, &pins, records)?;
    out.extend(tests(c, p, &pins)?);
    Ok(out)
}

/// `coverage(c, p)`: answers and next steps. Read them once for all the areas a readiness report
/// needs.
pub fn coverage(c: &mut Store, p: &Value) -> Result<(Value, Vec<Value>), Error> {
    let (state, records, _, hints) = context(c, p)?;
    let found = verified(c, p, &state, &records)?;
    let risks = risks(&records, &hints)?;
    answers::view(c, p, &state, &records, &found, &risks)
}

/// `mission(view, area)`: let a project that chooses to depend on an area see it in readiness.
/// People and agents each get their own row, so neither one's work hides the other's.
pub fn mission(view: &(Value, Vec<Value>), area: &Value) -> Result<Vec<Value>, Error> {
    let (areas, steps) = view;
    let row = py::value::getitem_value(areas, area)?;
    let answer = py::at(row, "state")?;
    let verdict = match answer.as_str() {
        Some("covered" | "not_needed") => "ready",
        Some("partial") => "partial",
        Some("missing") => "blocked",
        Some("unknown") => "unknown",
        _ => return Err(Error::raised("KeyError")),
    };
    let mut seen = json!(0);
    for q in py::iterate(py::at(row, "questions")?)? {
        seen = py::add(&seen, py::at(&q, "seen_working")?)?;
    }
    let mut evidence = Map::new();
    evidence.insert("answer".into(), answer.clone());
    evidence.insert("counts".into(), py::at(row, "counts")?.clone());
    evidence.insert("seen_working".into(), seen);
    let todo = |owner: &str| -> Result<Vec<String>, Error> {
        let mut out: Vec<String> = Vec::new();
        for step in steps {
            if py::eq(py::at(step, "area")?, area) && is(py::at(step, "owner")?, owner) {
                let d = py::at(step, "do")?.as_str().unwrap_or_default().to_string();
                if !out.contains(&d) {
                    out.push(d);
                }
            }
        }
        Ok(out)
    };
    let (human, agent) = (todo("human")?, todo("agent")?);
    let mut rows = Vec::new();
    if !human.is_empty() {
        let mut asks = Vec::new();
        if human.iter().any(|d| d == "approve") {
            asks.push("Approve or cancel the ticket opened for the chosen option.");
        }
        if human.iter().any(|d| d != "approve") {
            asks.push("Answer the open question or pick an option shown in quality.guardrails.");
        }
        rows.push(result(
            verdict,
            &json!("guardrail_decision"),
            "human",
            &asks.join(" "),
            evidence.clone(),
        ));
    }
    if !agent.is_empty() {
        rows.push(result(
            verdict,
            &json!("guardrail_evidence"),
            "agent",
            "Follow the next steps for this area in quality.guardrails and record what you find.",
            evidence.clone(),
        ));
    }
    if rows.is_empty() {
        rows.push(result(
            verdict,
            &json!(format!("guardrail_{}", answer.as_str().unwrap_or_default())),
            "none",
            "Look again when the evidence or the project changes.",
            evidence,
        ));
    }
    Ok(rows)
}

/// `report(c, p)`.
pub fn report(c: &mut Store, p: &Value) -> Result<Value, Error> {
    let (state, records, changes, hints) = context(c, p)?;
    let Value::Object(by_repo) = &records else {
        return Err(Error::raised("AttributeError"));
    };
    let mut pins = Map::new();
    for (n, row) in by_repo {
        pins.insert(n.clone(), py::at(row, "revision")?.clone());
    }
    let found = verified(c, p, &state, &records)?;
    let risk_set = risks(&records, &hints)?;
    let (areas, steps) = answers::view(c, p, &state, &records, &found, &risk_set)?;
    let project = py::at(p, "id")?;
    let history = breakages(
        c,
        project
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "project id is not text"))?,
    )?;
    let mut active = Vec::new();
    for row in py::iterate(py::at(&history, "escapes")?)? {
        if is(py::at(&row, "state")?, "open") && py::truthy(py::at(&row, "boundary")?) {
            active.push(row);
        }
    }
    let recorded: &[&str] = if active.is_empty() { &[] } else { &["tests"] };
    let mut result = summarize(
        project, &state, &records, &found, &hints, recorded, &changes,
    )?;
    let examination = super::guardrail_look::status(c, p, &areas, &json!(steps))?;
    if let Some(Value::Array(proposals)) = result.get_mut("proposals") {
        for proposal in proposals {
            if is(&proposal["property"], "tests") && !active.is_empty() {
                let incidents: Vec<Value> = active.iter().map(|r| r["incident"].clone()).collect();
                proposal["incidents"] = json!(incidents);
            }
        }
    }
    let mut out = json!({
        "schema": 1, "project": project, "index": state, "pins": pins, "advisory": true,
        "areas": areas, "next": steps, "people": corrections::people(&areas)?,
        "examination": examination, "history": history, "changes": changes,
        "check_history": super::check_history::status(c, p)?,
        "recommended_level": super::recommended_level::ready(c, p, &areas, &risk_set)?,
    });
    if let (Value::Object(out), Value::Object(rest)) = (&mut out, result) {
        for (k, v) in rest {
            out.insert(k, v);
        }
    }
    Ok(out)
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    require(c.role == "owner", "denied", "")?;
    if op == "quality.guardrails" {
        let Value::Object(args) = a else {
            return Err(Error::raised("TypeError"));
        };
        require(
            args.len() == 1 && args.contains_key("project"),
            "invalid_scope",
            "",
        )?;
        let p = c.need("project", safe(&args["project"])?)?;
        let mut out = report(c, &p)?;
        if let Value::Object(m) = &mut out {
            m.extend(super::machine_room::pointer(c)?);
        }
        return Ok(out);
    }
    let none = Value::Null;
    let project = py::get(a, "project", &none)?;
    let p = c.need("project", safe(project)?)?;
    let (state, records, _, hints) = context(c, &p)?;
    let risks = risks(&records, &hints)?;
    if op == "guardrail.choose" {
        let areas = coverage(c, &p)?.0;
        return answers::choose(c, &p, a, &risks, &areas);
    }
    if op == "guardrail.correct" {
        let current = matches!(state.as_str(), "current" | "partial");
        return corrections::correct(c, &p, a, current.then_some(&risks));
    }
    answers::assess(
        c,
        &p,
        a,
        Context {
            index: &state,
            records: &records,
            risks: &risks,
        },
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{check, vectors};

    /// `summarize` against `vectors/port_y.json` (recorded by `vectors/gen_port_y.py`).
    #[test]
    fn summarize_matches_python() {
        let mut seen = 0;
        for case in vectors("port_y") {
            if case["fn"] != "guardrails.summarize" {
                continue;
            }
            let a = &case["args"];
            let verified: Vec<(String, Value)> = a[3]
                .as_array()
                .unwrap()
                .iter()
                .map(|p| (p[0].as_str().unwrap().to_string(), p[1].clone()))
                .collect();
            let hints: BTreeSet<String> = a[4]
                .as_array()
                .unwrap()
                .iter()
                .map(|h| h.as_str().unwrap().to_string())
                .collect();
            let history: Vec<&str> = a[5]
                .as_array()
                .unwrap()
                .iter()
                .map(|h| h.as_str().unwrap())
                .collect();
            let got = summarize(
                &a[0],
                a[1].as_str().unwrap(),
                &a[2],
                &verified,
                &hints,
                &history,
                &a[6],
            );
            check(&case, got);
            seen += 1;
        }
        assert!(seen > 20, "{seen}");
    }
}
