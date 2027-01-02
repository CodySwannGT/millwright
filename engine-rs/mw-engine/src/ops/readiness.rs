//! `engine/readiness.py`: mission readiness is a current evidence query. Only reconciliation
//! creates work. Owns `product.discover` and the `mission.*` operations.
//!
//! Every function it calls in another module is in Rust.
//!
//! Python's report hands out the same check and action dicts to the mission list, the action
//! lists and the references `reconcile` later stamps with a ticket. `Report` keeps them in one
//! place and builds the response when it is read, so the stamps show wherever Python shows them.

use super::feedback_readiness;
use super::guardrail_questions;
use super::readiness_outcomes::{self as outcomes, Measurements};
use super::{
    Owner, capabilities, guardrails, intent, knowledge, metric_events, metrics, prospective,
    readiness_inventory, readiness_operations, standing,
};
use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Store, now, require, uid};
use serde_json::{Map, Value, json};

pub const OWNER: Owner = Owner {
    module: "readiness",
    ops: &[
        "product.discover",
        "mission.set",
        "mission.retire",
        "mission.status",
        "mission.portfolio",
        "mission.scan",
    ],
    calls: &[],
    handle,
};

const OPERATIONS: [&str; 5] = ["intake", "delivery", "automation", "worker", "integration"];
const OUTCOMES: [&str; 3] = ["objective", "experiment", "factory"];
const NAMED: [&str; 14] = [
    "instrumentation",
    "effort",
    "feedback",
    "path",
    "proxy",
    "capability",
    "worker",
    "integration",
    "objective",
    "experiment",
    "decision",
    "check",
    "measurement",
    "guardrail",
];

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn canon(v: &Value) -> Result<String, Error> {
    canonical(v).map_err(|_| Error::raised("ValueError"))
}

fn is(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

fn one_of(v: &Value, options: &[&str]) -> bool {
    options.iter().any(|o| is(v, o))
}

fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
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

fn keys(a: &Value) -> Result<&Map<String, Value>, Error> {
    match a {
        Value::Object(m) => Ok(m),
        _ => Err(Error::raised("TypeError")),
    }
}

fn delivery_readiness_assess(c: &mut Store, p: &Value) -> Result<Value, Error> {
    super::delivery_readiness::assess(c, p)
}

fn feedback_coverage(c: &Store, project: &Value, sample: &Value) -> Result<Value, Error> {
    super::feedback::coverage(c, project, sample)
}

fn delivery_heads(p: &Value) -> Result<Value, Error> {
    super::delivery::heads(p)
}

/// `work.submit(c, a, embedded_refresh=refresh)`: `None` adds no refresh.
fn work_submit(c: &mut Store, a: &Value, embedded_refresh: Option<Value>) -> Result<Value, Error> {
    let o = super::work::Submit {
        embedded_refresh: embedded_refresh.filter(|v| !v.is_null()),
        ..Default::default()
    };
    super::work::submit(c, a, &o)
}

/// `work.transition(c, t, state, why)`, with `authorized=...` when given.
fn work_transition(
    c: &mut Store,
    t: &Value,
    state: &str,
    reason: &str,
    authorized: Option<bool>,
) -> Result<Value, Error> {
    let fields = match authorized {
        Some(a) => json!({"authorized": a}),
        None => json!({}),
    };
    super::work::transition(c, t, state, &json!(reason), fields)
}

fn announcement_readbacks(c: &Store, project: &Value) -> Result<Value, Error> {
    Ok(Value::Array(
        super::delivery_transport::announcement_readbacks(c, project)?,
    ))
}

fn protect_exposure(c: &mut Store, project: &Value) -> Result<(), Error> {
    super::economy_learn::protect_exposure(c, project)
}

/// `validate(a)`: a mission declaration.
pub fn validate(a: &Value) -> Result<(), Error> {
    let args = keys(a)?;
    require(
        args.keys()
            .all(|k| ["project", "id", "title", "needs", "expected"].contains(&k.as_str())),
        "invalid_mission",
        "",
    )?;
    let key = safe(args.get("id").unwrap_or(&Value::Null))?;
    let title_ok = match args.get("title") {
        Some(Value::String(t)) => !py::strip(t).is_empty() && py::len(t) <= 300,
        _ => false,
    };
    require(!key.starts_with("auto-") && title_ok, "invalid_mission", "")?;
    let needs = match args.get("needs") {
        Some(Value::Array(n)) if (1..=32).contains(&n.len()) => n,
        _ => return Err(Error::new("invalid_needs", "")),
    };
    for item in needs {
        let Value::Object(m) = item else {
            return Err(Error::new("invalid_need", ""));
        };
        let Some(Value::String(kind)) = m.get("kind") else {
            return Err(Error::new("invalid_need", ""));
        };
        let kind = kind.as_str();
        require(
            OPERATIONS.contains(&kind)
                || OUTCOMES.contains(&kind)
                || NAMED.contains(&kind)
                || matches!(kind, "embedded" | "environment"),
            "invalid_need",
            "",
        )?;
        let none = Value::Null;
        let field = |k: &str| m.get(k).unwrap_or(&none);
        let mut allowed: Vec<&str> = vec!["kind"];
        if NAMED.contains(&kind) {
            safe(field("id"))?;
            allowed.push("id");
        }
        if kind == "instrumentation" {
            safe(field("route"))?;
            safe(field("metric"))?;
            allowed.extend(["route", "metric"]);
        }
        if kind == "effort" || kind == "feedback" {
            let ids: &[&str] = if kind == "effort" {
                &["measured", "scored"]
            } else {
                &[
                    "predicted",
                    "measured",
                    "priced",
                    "handoff",
                    "external",
                    "confirmed",
                ]
            };
            let id = py::at(item, "id")?;
            let sample = field("sample");
            require(
                one_of(id, ids)
                    && is_int(sample)
                    && py::le(&json!(1), sample)?
                    && py::le(sample, &json!(500))?,
                "invalid_need",
                "",
            )?;
            allowed.push("sample");
        }
        if kind == "proxy" {
            let outcome = safe(field("outcome"))?;
            require(!is(py::at(item, "id")?, outcome), "invalid_need", "")?;
            allowed.push("outcome");
        }
        if kind == "capability" || kind == "path" {
            safe(field("environment"))?;
            allowed.push("environment");
            if kind == "capability" && m.contains_key("expect") {
                require(
                    one_of(&m["expect"], &["required", "restricted"]),
                    "invalid_need",
                    "",
                )?;
                allowed.push("expect");
            }
        }
        if kind == "guardrail" {
            let id = py::at(item, "id")?;
            require(
                id.as_str().is_some_and(guardrail_questions::is_area),
                "invalid_need",
                "",
            )?;
        }
        if kind == "measurement" {
            let id = py::at(item, "id")?;
            let name = id.as_str().unwrap_or_default();
            let local = json!("local");
            let scope = py::get(item, "scope", &local)?;
            require(
                metrics::catalog().contains_key(name)
                    && !metric_events::installation(name)
                    && one_of(scope, &["local", "client"]),
                "invalid_measure",
                "",
            )?;
            let one = json!(1);
            for f in ["freshness", "min_sample"] {
                let v = py::get(item, f, &one)?;
                require(is_int(v) && py::lt(&json!(0), v)?, "invalid_measure", "")?;
            }
            if let Some(producers) = m.get("producers") {
                let ok = is(py::get(item, "scope", &Value::Null)?, "client")
                    && match producers {
                        Value::Array(list) if (1..=32).contains(&list.len()) => {
                            let mut all = true;
                            for value in list {
                                if safe(value)?.is_empty() {
                                    all = false;
                                    break;
                                }
                            }
                            all && {
                                let mut seen: Vec<&Value> = Vec::new();
                                for v in list {
                                    if !seen.iter().any(|x| py::eq(x, v)) {
                                        seen.push(v);
                                    }
                                }
                                seen.len() == list.len()
                            }
                        }
                        _ => false,
                    };
                require(ok, "invalid_measure", "")?;
            }
            if let Some(unit) = m.get("unit") {
                let units = metrics::catalog();
                let expected = units
                    .get(name)
                    .and_then(|row| row.get(0))
                    .ok_or_else(|| Error::raised("KeyError"))?;
                require(py::eq(unit, expected), "invalid_measure", "")?;
            }
            if let Some(filters) = m.get("filters") {
                let ok = match filters {
                    Value::Object(f) if f.len() <= 10 => {
                        let mut all = true;
                        for (k, v) in f {
                            safe(&json!(k))?;
                            safe(v)?;
                            if k.is_empty() {
                                all = false;
                                break;
                            }
                        }
                        all
                    }
                    _ => false,
                };
                require(ok, "invalid_measure", "")?;
            }
            for k in [
                "scope",
                "freshness",
                "min_sample",
                "unit",
                "producers",
                "filters",
            ] {
                if m.contains_key(k) {
                    allowed.push(k);
                }
            }
        }
        if kind == "integration" && m.contains_key("action") {
            safe(&m["action"])?;
            allowed.push("action");
        }
        require(
            m.len()
                == allowed
                    .iter()
                    .collect::<std::collections::BTreeSet<_>>()
                    .len()
                && m.keys().all(|k| allowed.contains(&k.as_str())),
            "invalid_need",
            "",
        )?;
    }
    let mut seen = std::collections::HashSet::new();
    for n in needs {
        seen.insert(canon(n)?);
    }
    require(seen.len() == needs.len(), "duplicate_need", "")?;
    let expected = args.get("expected").unwrap_or(&json!(0)).clone();
    require(
        is_int(&expected) && py::le(&json!(0), &expected)?,
        "stale_revision",
        "",
    )
}

/// `definitions(c, p)`.
pub fn definitions(c: &Store, p: &Value) -> Result<Vec<Value>, Error> {
    let project = py::at(p, "id")?;
    let mut declared = Vec::new();
    for m in c.all("mission")? {
        if py::eq(py::at(&m, "project")?, project) && py::truthy(py::at(&m, "active")?) {
            declared.push(m);
        }
    }
    let mut result = Vec::new();
    for m in &declared {
        result.push(py::merge(m, json!({"id": py::at(m, "name")?})));
    }
    let mut measured: Vec<Value> = Vec::new();
    let mut direct: Vec<Value> = Vec::new();
    let mut decisions: Vec<Value> = Vec::new();
    for m in &declared {
        for n in py::iterate(py::at(m, "needs")?)? {
            if one_of(py::at(&n, "kind")?, &["objective", "experiment"]) {
                add(&mut measured, py::at(&n, "id")?)?;
            }
        }
    }
    for m in &declared {
        for n in py::iterate(py::at(m, "needs")?)? {
            if is(py::at(&n, "kind")?, "objective") {
                add(&mut direct, py::at(&n, "id")?)?;
            }
        }
    }
    for obj in c.all("objective")? {
        if !py::eq(py::at(&obj, "project")?, project) {
            continue;
        }
        let set = if py::truthy(py::get(&obj, "standing", &Value::Null)?) {
            &direct
        } else {
            &measured
        };
        let id = py::at(&obj, "id")?;
        py::hashable(id)?;
        if set.iter().any(|x| py::eq(x, id)) {
            continue;
        }
        let name = id.as_str().ok_or_else(|| Error::raised("TypeError"))?;
        result.push(json!({
            "id": format!("auto-{}", &hash(id)?[..20]), "rev": py::at(&obj, "rev")?,
            "title": format!("Measure {name}"), "needs": [{"kind": "objective", "id": id}],
        }));
    }
    for m in &declared {
        for n in py::iterate(py::at(m, "needs")?)? {
            if is(py::at(&n, "kind")?, "decision") {
                add(&mut decisions, py::at(&n, "id")?)?;
            }
        }
    }
    for q in c.all("question")? {
        if py::eq(py::at(&q, "project")?, project) && is(py::at(&q, "state")?, "pending") {
            let rule = py::at(&q, "rule")?;
            py::hashable(rule)?;
            if decisions.iter().any(|x| py::eq(x, rule)) {
                continue;
            }
            decisions.push(rule.clone());
            let name = rule.as_str().ok_or_else(|| Error::raised("TypeError"))?;
            result.push(json!({
                "id": format!("auto-{}", &hash(&json!(["decision", rule]))?[..20]),
                "rev": py::at(&q, "rev")?, "title": format!("Resolve {name}"),
                "needs": [{"kind": "decision", "id": rule}],
            }));
        }
    }
    if declared.is_empty() {
        result.insert(
            0,
            json!({
                "id": "auto-project", "rev": py::at(p, "rev")?,
                "title": "Receive work and deliver changes",
                "needs": [{"kind": "intake"}, {"kind": "delivery"}],
            }),
        );
    }
    let mut outcome = false;
    'missions: for m in &result {
        for n in py::iterate(py::at(m, "needs")?)? {
            if one_of(py::at(&n, "kind")?, &OUTCOMES) {
                outcome = true;
                break 'missions;
            }
        }
    }
    if !outcome {
        result.push(json!({
            "id": "auto-outcome", "rev": 0, "title": "Establish how to measure improvement",
            "needs": [{"kind": "discovery"}],
        }));
    }
    Ok(result)
}

fn add(set: &mut Vec<Value>, v: &Value) -> Result<(), Error> {
    py::hashable(v)?;
    if !set.iter().any(|x| py::eq(x, v)) {
        set.push(v.clone());
    }
    Ok(())
}

/// `row(state, reason, owner, action, **evidence)`.
pub fn row(
    state: &str,
    reason: &str,
    owner: &str,
    action: &str,
    evidence: Map<String, Value>,
) -> Value {
    json!({"state": state, "reason": reason, "owner": owner, "next": action, "evidence": evidence})
}

fn bare(state: &str, reason: &str, owner: &str, action: &str) -> Value {
    row(state, reason, owner, action, Map::new())
}

fn evidence_of(pairs: &[(&str, Value)]) -> Map<String, Value> {
    pairs
        .iter()
        .map(|(k, v)| ((*k).to_string(), v.clone()))
        .collect()
}

fn as_evidence(v: &Value) -> Result<Map<String, Value>, Error> {
    match v {
        Value::Object(m) => Ok(m.clone()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `assess(c, p, n, observations)`.
pub fn assess(
    c: &mut Store,
    p: &Value,
    n: &Value,
    observations: &mut Measurements,
) -> Result<Vec<Value>, Error> {
    let kind_value = py::at(n, "kind")?.clone();
    let kind = kind_value.as_str().unwrap_or_default();
    if !kind_value.is_string() {
        // No branch matches. `kind in OPERATIONS` needs a hashable kind.
        py::hashable(&kind_value)?;
        return protected_check(c, p, n);
    }
    if kind == "effort" {
        let summary = prospective::report(c, py::at(p, "id")?, None)?;
        let mut evidence = Map::new();
        for k in ["started", "measured", "scored", "states"] {
            evidence.insert(k.into(), py::at(&summary, k)?.clone());
        }
        let id = py::at(n, "id")?;
        let have = py::value::getitem_value(&summary, id)?;
        if py::lt(have, py::at(n, "sample")?)? {
            return Ok(vec![row(
                "partial",
                "effort_gap",
                "agent",
                "Inspect effort.report for gaps. Enroll future work before coding and verify delivery.",
                evidence,
            )]);
        }
        return Ok(vec![row(
            "ready",
            "effort_sample",
            "none",
            "Check for missing and abandoned work.",
            evidence,
        )]);
    }
    if kind == "feedback" {
        let record = feedback_coverage(c, py::at(p, "id")?, py::at(n, "sample")?)?;
        let evidence = as_evidence(&record)?;
        if py::lt(py::at(&record, "sample")?, py::at(n, "sample")?)? {
            return Ok(vec![row(
                "unknown",
                "feedback_sample",
                "none",
                "Wait for more completed work before inferring coverage.",
                evidence,
            )]);
        }
        if !py::eq(
            py::value::getitem_value(&record, py::at(n, "id")?)?,
            py::at(&record, "sample")?,
        ) {
            return Ok(vec![row(
                "partial",
                "feedback_missing",
                "agent",
                "Inspect feedback.report and the original receipts. Repair future collection without guessing.",
                evidence,
            )]);
        }
        return Ok(vec![row(
            "ready",
            "feedback_present",
            "none",
            "Audit quality on independent cases.",
            evidence,
        )]);
    }
    if matches!(kind, "path" | "proxy" | "instrumentation") {
        if kind == "instrumentation" {
            return Ok(vec![feedback_readiness::instrumentation(
                c,
                p,
                n,
                observations,
            )?]);
        }
        if kind == "path" {
            return Ok(vec![feedback_readiness::pathway(c, p, n)?]);
        }
        return Ok(vec![feedback_readiness::proxy(c, p, n, observations)?]);
    }
    if kind == "measurement" {
        return Ok(vec![metrics::check(c, p, n)?]);
    }
    if kind == "environment" {
        return Ok(vec![delivery_readiness_assess(c, p)?]);
    }
    if kind == "embedded" {
        return py::iterate(&readiness_inventory::embedded(c, p)?);
    }
    if kind == "capability" {
        return Ok(vec![capabilities::assess(c, p, n)?]);
    }
    if OPERATIONS.contains(&kind) {
        return readiness_operations::assess(c, p, n);
    }
    if OUTCOMES.contains(&kind) {
        return outcomes::assess(c, p, n, observations);
    }
    if kind == "discovery" {
        let inventory = c
            .get_value("index", py::at(p, "id")?)?
            .unwrap_or_else(|| json!({}));
        let mirrors = py::at(p, "mirrors")?;
        let count = match mirrors {
            Value::Object(m) => m.len(),
            Value::Array(a) => a.len(),
            Value::String(s) => py::len(s),
            _ => return Err(Error::raised("TypeError")),
        };
        return Ok(vec![row(
            "unknown",
            "outcomes_undefined",
            "agent",
            "Inventory existing signals, propose a meaningful outcome and verify its source and baseline.",
            evidence_of(&[
                ("managed", py::at(p, "managed")?.clone()),
                ("repositories", json!(count)),
                ("index", py::get(&inventory, "rev", &Value::Null)?.clone()),
            ]),
        )]);
    }
    if kind == "decision" {
        let rule = py::at(n, "id")?;
        let current = knowledge::governing(c, rule, py::at(p, "id")?, None)?;
        let empty = json!({});
        let intents = py::get(py::at(p, "policy")?, "intent", &empty)?;
        let spec = match intents {
            Value::Object(m) => {
                py::hashable(rule)?;
                rule.as_str().and_then(|r| m.get(r)).cloned()
            }
            _ => return Err(Error::raised("AttributeError")),
        };
        let pending = intent::pending(c, py::at(p, "id")?, rule)?;
        if let Some(first) = pending.first() {
            return Ok(vec![row(
                "blocked",
                "decision_pending",
                "human",
                "Answer the pending decision through its authorized channel.",
                evidence_of(&[("question", py::at(first, "id")?.clone())]),
            )]);
        }
        if let Some(current) = current.filter(py::truthy) {
            let settled = match spec.as_ref().filter(|s| py::truthy(s)) {
                None => true,
                Some(spec) => {
                    let known = intent::known(spec, &current)?;
                    py_len(&known)? == py_len(py::at(spec, "fields")?)?
                }
            };
            if settled {
                return Ok(vec![row(
                    "ready",
                    "decision_current",
                    "none",
                    "",
                    evidence_of(&[("revision", py::at(&current, "rev")?.clone())]),
                )]);
            }
        }
        return Ok(vec![bare(
            "unknown",
            "decision_unresolved",
            "agent",
            "Inspect governing sources and ask only for the missing material decision.",
        )]);
    }
    protected_check(c, p, n)
}

fn py_len(v: &Value) -> Result<usize, Error> {
    match v {
        Value::Object(m) => Ok(m.len()),
        Value::Array(a) => Ok(a.len()),
        Value::String(s) => Ok(py::len(s)),
        _ => Err(Error::raised("TypeError")),
    }
}

/// The last branch of `assess`: a project-specific capability can be established by an ordinary
/// protected check. `capabilities.assess` reaches it for a binding of kind `check`.
pub fn protected_check(c: &Store, p: &Value, n: &Value) -> Result<Vec<Value>, Error> {
    let empty = json!({});
    let binding = c
        .get_value("verified", py::at(p, "id")?)?
        .unwrap_or_else(|| empty.clone());
    let proof = c
        .get_value(
            "verification",
            py::get(&binding, "verification", &Value::Null)?,
        )?
        .unwrap_or_else(|| empty.clone());
    let manifest = py::get(&proof, "manifest", &empty)?.clone();
    let current = if !py::truthy(&binding) {
        false
    } else {
        match delivery_heads(p) {
            Ok(heads) => py::eq(&heads, py::at(&binding, "pins")?),
            Err(e) if py::is_error(&e) || py::raised(&e, "OSError") => false,
            Err(e) => return Err(e),
        }
    };
    let verified = current
        && py::eq(py::get(&proof, "project", &Value::Null)?, py::at(p, "id")?)
        && py::truthy(py::get(&proof, "passed", &Value::Null)?)
        && is(py::at(&proof, "verifier")?, &c.instance)
        && py::eq(
            py::get(&manifest, "policy", &Value::Null)?,
            &json!(hash(py::at(p, "policy")?)?),
        )
        && py::eq(py::at(&manifest, "pins")?, py::at(&binding, "pins")?)
        && {
            let ticket = c.need_value("ticket", py::at(&proof, "ticket")?)?;
            py::eq(
                py::at(&manifest, "intent")?,
                &knowledge::pins(c, &ticket, None)?,
            )
        }
        && py::within(
            py::at(py::at(&proof, "review")?, "accepted")?,
            py::at(n, "id")?,
        )?;
    if verified {
        return Ok(vec![row(
            "ready",
            "verified_check",
            "none",
            "",
            evidence_of(&[
                ("run", py::at(&proof, "run")?.clone()),
                ("pins", py::at(&manifest, "pins")?.clone()),
            ]),
        )]);
    }
    Ok(vec![bare(
        "unknown",
        "check_unverified",
        "agent",
        "Register or run the protected check on the current project revision and verify the result.",
    )])
}

/// `state(rows)`.
pub fn state(rows: &[Value]) -> Result<&'static str, Error> {
    let mut states: Vec<Value> = Vec::new();
    for x in rows {
        add(&mut states, py::at(x, "state")?)?;
    }
    if states.len() == 1 && is(&states[0], "restricted") {
        return Ok("restricted");
    }
    states.retain(|s| !is(s, "restricted"));
    if states.iter().any(|s| is(s, "blocked")) {
        return Ok("blocked");
    }
    if states.len() == 1 && is(&states[0], "ready") {
        return Ok("ready");
    }
    Ok(
        if states.is_empty() || (states.len() == 1 && is(&states[0], "unknown")) {
            "unknown"
        } else {
            "partial"
        },
    )
}

/// One mission of a report: its checks are indices into `Report::checks`.
struct Mission {
    id: Value,
    title: Value,
    rev: Value,
    state: &'static str,
    checks: Vec<usize>,
}

/// What `report` returns: `(result, actions, references)` with the dicts they share.
pub struct Report {
    project: Value,
    missions: Vec<Mission>,
    checks: Vec<Value>,
    actions: Vec<(String, Value)>,
    references: Vec<(String, Vec<usize>)>,
    environment: Option<Value>,
    never_pass: Vec<Value>,
}

impl Report {
    fn action(&mut self, key: &str) -> Option<&mut Value> {
        self.actions
            .iter_mut()
            .find(|(k, _)| k == key)
            .map(|(_, v)| v)
    }

    fn references(&self, key: &str) -> &[usize] {
        self.references
            .iter()
            .find(|(k, _)| k == key)
            .map_or(&[], |(_, v)| v.as_slice())
    }

    /// The `result` dict, as it reads now.
    pub fn result(&self) -> Result<Value, Error> {
        let mut missions = Vec::new();
        let mut states = Vec::new();
        for m in &self.missions {
            let checks: Vec<Value> = m.checks.iter().map(|i| self.checks[*i].clone()).collect();
            let row = json!({
                "id": m.id, "title": m.title, "rev": m.rev, "state": m.state, "checks": checks,
            });
            states.push(json!({"state": m.state}));
            missions.push(row);
        }
        let by = |owner: &str| -> Vec<Value> {
            self.actions
                .iter()
                .filter(|(_, x)| is(&x["owner"], owner))
                .map(|(_, x)| x.clone())
                .collect()
        };
        let mut out = json!({
            "project": self.project, "state": state(&states)?, "missions": missions,
            "human": by("human"), "agent": by("agent"),
        });
        if let Some(env) = &self.environment {
            out["environment"] = env.clone();
        }
        if !self.never_pass.is_empty() {
            out["never_pass"] = json!(self.never_pass);
        }
        Ok(out)
    }

    /// `result[owner]`.
    pub fn owned(&self, owner: &str) -> Vec<Value> {
        self.actions
            .iter()
            .filter(|(_, x)| is(&x["owner"], owner))
            .map(|(_, x)| x.clone())
            .collect()
    }
}

/// `report(c, p, selected=None, observations=None, only=None)`.
pub fn report(
    c: &mut Store,
    p: &Value,
    selected: Option<&str>,
    observations: Option<&mut Measurements>,
    only: Option<&[Value]>,
) -> Result<Report, Error> {
    let mut own = Measurements::new(None);
    let observations = match observations {
        Some(o) => o,
        None => &mut own,
    };
    let mut cache: Vec<(String, Vec<Value>)> = Vec::new();
    let mut covered: Option<(Value, Vec<Value>)> = None;
    let declared = definitions(c, p)?;
    let env = json!({"kind": "environment"});
    let env_key = canon(&env)?;
    if only.is_none() {
        cache.push((env_key.clone(), vec![delivery_readiness_assess(c, p)?]));
    }
    let mut restricted: Vec<(Value, Value)> = Vec::new();
    for m in &declared {
        for n in py::iterate(py::at(m, "needs")?)? {
            if is(py::at(&n, "kind")?, "capability")
                && is(py::get(&n, "expect", &Value::Null)?, "restricted")
            {
                let pair = (
                    py::at(&n, "id")?.clone(),
                    py::at(&n, "environment")?.clone(),
                );
                py::hashable(&pair.0)?;
                py::hashable(&pair.1)?;
                restricted.push(pair);
            }
        }
    }
    let mut out = Report {
        project: py::at(p, "id")?.clone(),
        missions: Vec::new(),
        checks: Vec::new(),
        actions: Vec::new(),
        references: Vec::new(),
        environment: None,
        never_pass: Vec::new(),
    };
    let delivery = json!({"kind": "delivery"});
    for m in &declared {
        if let Some(selected) = selected.filter(|s| !s.is_empty())
            && !is(py::at(m, "id")?, selected)
        {
            continue;
        }
        let mut checks: Vec<usize> = Vec::new();
        let mut needs = py::iterate(py::at(m, "needs")?)?;
        if only.is_none()
            && !needs.iter().any(|n| py::eq(n, &env))
            && needs.iter().any(|n| py::eq(n, &delivery))
        {
            let first = &cached(&cache, &env_key)?[0];
            if !is(py::at(first, "reason")?, "environment_not_requested") {
                needs.push(env.clone());
            }
        }
        for need in &needs {
            if let Some(only) = only {
                let kind = py::at(need, "kind")?;
                if !is(kind, "objective") {
                    continue;
                }
                let id = py::at(need, "id")?;
                py::hashable(id)?;
                if !only.iter().any(|x| py::eq(x, id)) {
                    continue;
                }
            }
            let key = canon(need)?;
            if !cache.iter().any(|(k, _)| *k == key) {
                let kind = py::at(need, "kind")?;
                let conflicting = one_of(kind, &["capability", "path"])
                    && !is(py::get(need, "expect", &Value::Null)?, "restricted")
                    && {
                        let pair = (py::at(need, "id")?, py::at(need, "environment")?);
                        py::hashable(pair.0)?;
                        py::hashable(pair.1)?;
                        restricted
                            .iter()
                            .any(|(a, b)| py::eq(a, pair.0) && py::eq(b, pair.1))
                    };
                let rows = if conflicting {
                    vec![bare(
                        "blocked",
                        "conflicting_expectations",
                        "human",
                        "Resolve conflicting mission requirements. Keep the restriction in force.",
                    )]
                } else if is(kind, "guardrail") {
                    if covered.is_none() {
                        covered = Some(guardrails::coverage(c, p)?);
                    }
                    let view = covered.as_ref().ok_or_else(|| Error::raised("TypeError"))?;
                    guardrails::mission(view, py::at(need, "id")?)?
                } else if is(kind, "discovery") && super::guardrail_outcome::asked(c, p)? {
                    if covered.is_none() {
                        covered = Some(guardrails::coverage(c, p)?);
                    }
                    let view = covered.as_ref().ok_or_else(|| Error::raised("TypeError"))?;
                    match super::guardrail_outcome::mission(&view.0)? {
                        Some(found) => vec![found],
                        None => assess(c, p, need, observations)?,
                    }
                } else {
                    assess(c, p, need, observations)?
                };
                cache.push((key.clone(), rows));
            }
            for observation in cached(&cache, &key)?.to_vec() {
                let mut check = py::merge(need, observation.clone());
                let owner = py::at(&check, "owner")?.clone();
                let index = out.checks.len();
                out.checks.push(check.clone());
                checks.push(index);
                if !one_of(&owner, &["human", "agent"]) {
                    continue;
                }
                let mut kind = py::at(need, "kind")?.clone();
                let mut name = py::get(need, "id", &Value::Null)?.clone();
                let tracker = py::get(p, "tracker", &Value::Null)?;
                if is(&kind, "intake") && py::truthy(tracker) {
                    kind = json!("integration");
                    // `check["evidence"].get("route", p["tracker"])`: the list that check read.
                    let evidence = py::at(&check, "evidence")?;
                    name = py::get(evidence, "route", tracker)?.clone();
                }
                let reason = py::at(&check, "reason")?.clone();
                if is(&kind, "automation") {
                    let text = reason
                        .as_str()
                        .ok_or_else(|| Error::raised("AttributeError"))?;
                    if text.starts_with("worker_") {
                        kind = json!("worker");
                        name = json!("local");
                    }
                }
                let evidence = py::at(&check, "evidence")?.clone();
                let empty = json!({});
                let monitored = py::get(
                    py::get(&evidence, "measurement", &empty)?,
                    "standing",
                    &Value::Null,
                )?
                .clone();
                if is(&kind, "experiment")
                    && !py::within(&evidence, &json!("treatment"))?
                    && (!py::truthy(&monitored)
                        || py::truthy(py::get(&evidence, "baseline_gap", &Value::Null)?))
                {
                    // Missing experiment authority is a separate human decision.
                    kind = json!("objective");
                }
                let mut scope = py::get(need, "environment", &Value::Null)?.clone();
                for k in ["outcome", "sample"] {
                    if !py::truthy(&scope) {
                        scope = py::get(need, k, &Value::Null)?.clone();
                    }
                }
                if !py::truthy(&scope) {
                    scope = py::get(&check, "action", &Value::Null)?.clone();
                }
                if is(&kind, "embedded") && py::within(&evidence, &json!("proposal"))? {
                    // Retain a single episode per repository and reason, including
                    // across unrelated commits, holds and declined proposals.
                    scope = py::at(py::at(&evidence, "proposal")?, "repository")?.clone();
                }
                if is(&kind, "instrumentation") {
                    scope = json!([py::at(need, "route")?, py::at(need, "metric")?]);
                }
                let mut identity = hash(&json!([py::at(p, "id")?, kind, name, scope, reason]))?;
                if is(&kind, "objective") && py::truthy(&monitored) {
                    // Keep one investigation while the signal goes stale, until verified
                    // recovery.
                    identity = hash(&json!([
                        py::at(p, "id")?,
                        "standing",
                        name,
                        py::at(&evidence, "revision")?
                    ]))?;
                }
                if out.action(&identity).is_none() {
                    let Value::Object(fields) = &check else {
                        return Err(Error::raised("TypeError"));
                    };
                    let mut public: Map<String, Value> = fields
                        .iter()
                        .filter(|(k, _)| k.as_str() != "evidence")
                        .map(|(k, v)| (k.clone(), v.clone()))
                        .collect();
                    if py::truthy(&monitored) {
                        public.insert("kind".into(), kind.clone());
                    }
                    if is(&reason, "decision_pending") {
                        public.insert("question".into(), py::at(&evidence, "question")?.clone());
                    }
                    public.insert("missions".into(), json!([]));
                    out.actions.push((identity.clone(), Value::Object(public)));
                    out.references.push((identity.clone(), Vec::new()));
                }
                if let Some((_, refs)) = out.references.iter_mut().find(|(k, _)| *k == identity) {
                    refs.push(index);
                }
                let mission_id = py::at(m, "id")?.clone();
                if let Some(action) = out.action(&identity)
                    && let Some(Value::Array(list)) = action.get_mut("missions")
                    && !list.iter().any(|x| py::eq(x, &mission_id))
                {
                    list.push(mission_id);
                }
                let prior = c.get("mission_gap", &identity)?;
                if let Some(prior) = prior.filter(py::truthy)
                    && py::truthy(py::get(&prior, "active", &Value::Null)?)
                    && py::truthy(py::get(&prior, "ticket", &Value::Null)?)
                {
                    let ticket = py::at(&prior, "ticket")?.clone();
                    if let Some(action) = out.action(&identity) {
                        action["ticket"] = ticket.clone();
                    }
                    check["ticket"] = ticket;
                    out.checks[index] = check;
                }
            }
        }
        if only.is_some() && checks.is_empty() {
            continue;
        }
        let rows: Vec<Value> = checks.iter().map(|i| out.checks[*i].clone()).collect();
        out.missions.push(Mission {
            id: py::at(m, "id")?.clone(),
            title: py::at(m, "title")?.clone(),
            rev: py::at(m, "rev")?.clone(),
            state: state(&rows)?,
            checks,
        });
    }
    require(
        !out.missions.is_empty() || only.is_some(),
        "missing_mission",
        "",
    )?;
    if only.is_none() {
        out.environment = Some(cached(&cache, &env_key)?[0].clone());
        out.never_pass = super::blind_checks::of(py::at(p, "policy")?)?;
    }
    Ok(out)
}

fn cached<'a>(cache: &'a [(String, Vec<Value>)], key: &str) -> Result<&'a [Value], Error> {
    cache
        .iter()
        .find(|(k, _)| k == key)
        .map(|(_, v)| v.as_slice())
        .ok_or_else(|| Error::raised("KeyError"))
}

/// `reconcile(c, p, create=True, only=None, ingest=False, observations=None)`: track one open
/// episode per cause, even when several missions share it.
pub fn reconcile(
    c: &mut Store,
    p: &Value,
    create: bool,
    only: Option<&[Value]>,
    ingest: bool,
    observations: Option<&mut Measurements>,
) -> Result<Option<Value>, Error> {
    let project = py::at(p, "id")?.clone();
    let mut active: Vec<(String, Value)> = Vec::new();
    for g in c.all("mission_gap")? {
        if py::eq(py::at(&g, "project")?, &project) && py::truthy(py::at(&g, "active")?) {
            let id = py::at(&g, "id")?
                .as_str()
                .ok_or_else(|| Error::new(FALLBACK, "gap id is not text"))?
                .to_string();
            match active.iter_mut().find(|(k, _)| *k == id) {
                Some(slot) => slot.1 = g,
                None => active.push((id, g)),
            }
        }
    }
    if let Some(only) = only {
        let mut kept = Vec::new();
        for (k, g) in active {
            let action = py::at(&g, "action")?;
            if is(py::at(action, "kind")?, "objective") {
                let id = py::get(action, "id", &Value::Null)?;
                py::hashable(id)?;
                if only.iter().any(|x| py::eq(x, id)) {
                    kept.push((k, g));
                }
            }
        }
        active = kept;
    }
    if !create && active.is_empty() {
        return Ok(None);
    }
    let mut report = report(c, p, None, observations, only)?;
    // A stale or incomplete mirror is neither recovery nor a new proposal.
    // Preserve prior tickets (including holds and dismissals) until a complete
    // comparison or an explicit mission change resolves the episode.
    let mut uncertain = false;
    for (key, action) in &report.actions {
        if is(py::at(action, "kind")?, "embedded") {
            let first = *report
                .references(key)
                .first()
                .ok_or_else(|| Error::raised("IndexError"))?;
            let evidence = py::at(&report.checks[first], "evidence")?;
            if !py::within(evidence, &json!("proposal"))? {
                uncertain = true;
                break;
            }
        }
    }
    for (key, gap) in &active {
        if report.action(key).is_some()
            || (uncertain && is(py::at(py::at(gap, "action")?, "kind")?, "embedded"))
        {
            continue;
        }
        let ticket = c.get_value("ticket", py::get(gap, "ticket", &Value::Null)?)?;
        if let Some(ticket) = ticket.filter(py::truthy)
            && py::eq(py::at(&ticket, "rev")?, &json!(1))
            && !py::truthy(py::at(&ticket, "authorized")?)
            && is(py::at(&ticket, "state")?, "submitted")
        {
            work_transition(
                c,
                &ticket,
                "cancelled",
                "readiness gap no longer present",
                None,
            )?;
        }
        if py::truthy(py::get(gap, "advice", &Value::Null)?) {
            let task = c.need_value("ticket", py::at(gap, "advice")?)?;
            if is(py::at(&task, "state")?, "submitted") && py::eq(py::at(&task, "rev")?, &json!(1))
            {
                work_transition(
                    c,
                    &task,
                    "cancelled",
                    "standing outcome recovered or replaced",
                    Some(false),
                )?;
            }
        }
        let data = py::merge(gap, json!({"active": false}));
        let rev = py::at(gap, "rev")?
            .as_i64()
            .ok_or_else(|| Error::new(FALLBACK, "revision beyond 64 bits"))?;
        c.put("mission_gap", key, &as_evidence(&data)?, Some(rev))?;
    }
    let keys: Vec<String> = report.actions.iter().map(|(k, _)| k.clone()).collect();
    for key in keys {
        let action = report.action(&key).cloned().unwrap_or_default();
        if uncertain && is(py::at(&action, "kind")?, "embedded") {
            continue;
        }
        let Value::Object(fields) = &action else {
            return Err(Error::raised("TypeError"));
        };
        let info: Map<String, Value> = fields
            .iter()
            .filter(|(k, _)| k.as_str() != "ticket")
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect();
        let prior = active
            .iter()
            .find(|(k, _)| *k == key)
            .map(|(_, g)| g.clone());
        let refs = report.references(&key).to_vec();
        let mut chosen = None;
        for i in &refs {
            if is(py::at(&report.checks[*i], "kind")?, "objective") {
                chosen = Some(*i);
                break;
            }
        }
        let mut check = match chosen {
            Some(i) => i,
            None => *refs.first().ok_or_else(|| Error::raised("IndexError"))?,
        };
        let empty = json!({});
        let watched_value = if is(py::at(&action, "kind")?, "objective") {
            let evidence = py::at(&report.checks[check], "evidence")?;
            py::get(
                py::get(evidence, "measurement", &empty)?,
                "standing",
                &Value::Null,
            )?
            .clone()
        } else {
            json!(false)
        };
        let watched = py::truthy(&watched_value);
        let reason = py::at(&action, "reason")?;
        if watched
            && prior.is_none()
            && (is(reason, "sample_incomplete") || (ingest && is(reason, "measurements_missing")))
        {
            continue;
        }
        if !create && prior.is_none() {
            continue;
        }
        let mut ticket = match &prior {
            Some(g) => py::get(g, "ticket", &Value::Null)?.clone(),
            None => Value::Null,
        };
        if prior.is_none() && is(py::at(&action, "owner")?, "agent") {
            let kind = py::at(&action, "kind")?;
            let mut subject = match kind {
                Value::String(s) => s.clone(),
                _ => return Err(Error::raised("TypeError")),
            };
            if let Some(id) = action.get("id") {
                let Value::String(id) = id else {
                    return Err(Error::raised("TypeError"));
                };
                subject.push(' ');
                subject.push_str(id);
            }
            if one_of(kind, &["capability", "path"]) {
                let Value::String(env) = py::at(&action, "environment")? else {
                    return Err(Error::raised("TypeError"));
                };
                subject.push_str(" in ");
                subject.push_str(env);
            }
            // No claim rights, write scope, tracker link or execution profile are delegated by
            // a gap.
            let title = if watched {
                format!("Investigate standing {subject}")
            } else {
                let Value::String(reason) = reason else {
                    return Err(Error::raised("TypeError"));
                };
                format!("Restore {subject} · {reason}")
            };
            let mut missions = Vec::new();
            for m in py::iterate(py::at(&action, "missions")?)? {
                match m {
                    Value::String(s) => missions.push(s),
                    _ => return Err(Error::raised("TypeError")),
                }
            }
            let mut request = json!({
                "project": project, "kind": "readiness", "source": "mission.scan",
                "dedup": uid(), "title": title,
                "value": format!("Unblock {}", missions.join(", ")),
                "instructions": py::at(&action, "next")?, "scope": [], "authorized": false,
                "acceptance": [
                    format!("Verify {subject} through mission.status"),
                    "Confirm the original evidence gap is closed",
                ],
            });
            if is(py::at(&action, "kind")?, "embedded")
                && py::within(
                    py::at(&report.checks[check], "evidence")?,
                    &json!("proposal"),
                )?
            {
                let fields = super::readiness_inventory::upgrade_request(&report.checks[check])?;
                for (k, v) in fields {
                    request[k] = v;
                }
            }
            let refresh = request
                .as_object_mut()
                .and_then(|m| m.shift_remove("embedded_refresh"));
            let task = work_submit(c, &request, refresh)?;
            ticket = py::at(&task, "id")?.clone();
            if let Some(action) = report.action(&key) {
                action["ticket"] = ticket.clone();
            }
            for i in &refs {
                report.checks[*i]["ticket"] = ticket.clone();
                check = *i;
            }
        }
        let mut advice = match &prior {
            Some(g) => py::get(g, "advice", &Value::Null)?.clone(),
            None => Value::Null,
        };
        if create && watched && py::truthy(&ticket) && !py::truthy(&advice) {
            let gap = json!({"id": key, "ticket": ticket});
            advice = standing::queue_advice(c, &gap, &report.checks[check])?.unwrap_or(Value::Null);
        }
        if let Some(prior) = &prior
            && py::eq(py::at(prior, "action")?, &Value::Object(info.clone()))
            && py::eq(py::get(prior, "advice", &Value::Null)?, &advice)
        {
            continue;
        }
        let mut gap = json!({"project": project, "active": true, "action": info, "ticket": ticket});
        if py::truthy(&advice) {
            gap["advice"] = advice;
        }
        c.put("mission_gap", &key, &as_evidence(&gap)?, None)?;
    }
    Ok(Some(report.result()?))
}

/// `schedule(c)`: reconcile at most one enrolled project per tick, without holding up dispatch on
/// a failed probe.
pub fn schedule(c: &mut Store) -> Result<(), Error> {
    let watches = c.all("mission_watch")?;
    if watches.is_empty() {
        return Ok(());
    }
    let mut dues = Vec::new();
    for w in &watches {
        dues.push(py::at(w, "due")?.clone());
    }
    let earliest = py::extreme(&dues, false)?;
    let position = dues
        .iter()
        .position(|d| std::ptr::eq(d, earliest))
        .unwrap_or(0);
    let watch = &watches[position];
    let due = py::at(watch, "due")?.clone();
    c.wake_by(
        due.as_i64()
            .ok_or_else(|| Error::new(FALLBACK, "watch due time is not an integer"))?,
    );
    if py::lt(&json!(now()), &due)? {
        return Ok(());
    }
    let project = py::at(watch, "id")?.clone();
    let project_id = project
        .as_str()
        .ok_or_else(|| Error::new(FALLBACK, "watch id is not text"))?
        .to_string();
    let mut due_next = Map::new();
    due_next.insert("due".into(), json!(now() + 300));
    c.put("mission_watch", &project_id, &due_next, None)?;
    c.db()
        .execute_batch("SAVEPOINT mission_watch")
        .map_err(py::sql_error)?;
    let attempt = (|| -> Result<(), Error> {
        let mut declared = false;
        for m in c.all("mission")? {
            if py::eq(py::at(&m, "project")?, &project) && py::truthy(py::at(&m, "active")?) {
                declared = true;
                break;
            }
        }
        let only = if declared {
            None
        } else {
            let mut ids: Vec<Value> = Vec::new();
            for o in c.all("objective")? {
                if py::eq(py::at(&o, "project")?, &project)
                    && py::truthy(py::get(&o, "standing", &Value::Null)?)
                {
                    add(&mut ids, py::at(&o, "id")?)?;
                }
            }
            Some(ids)
        };
        let p = c.need("project", &project_id)?;
        reconcile(c, &p, true, only.as_deref(), false, None)?;
        Ok(())
    })();
    let outcome = match attempt {
        Err(e)
            if py::is_error(&e)
                || ["OSError", "ValueError", "TypeError", "KeyError"]
                    .iter()
                    .any(|cls| py::raised(&e, cls)) =>
        {
            c.db()
                .execute_batch("ROLLBACK TO mission_watch")
                .map_err(py::sql_error)
                .and_then(|()| {
                    let reason = match &e.exception {
                        Some(name) => name.clone(),
                        None => e.code.clone(),
                    };
                    c.event("mission.deferred", &project_id, &json!({"reason": reason}))
                })
        }
        other => other,
    };
    let released = c
        .db()
        .execute_batch("RELEASE mission_watch")
        .map_err(py::sql_error);
    outcome?;
    released?;
    // A cohort can mature without new input even on ticks that dispatch work. Rollback may
    // commit, so it must run outside the mission savepoint.
    let deployment = c
        .get("deployment", &project_id)?
        .unwrap_or_else(|| json!({}));
    let pending = py::get(&deployment, "pending", &Value::Null)?.clone();
    if py::truthy(&pending) {
        match protect_exposure(c, &project) {
            Err(e) if py::is_error(&e) => {
                c.rollback();
                c.lock()?;
                let id = pending
                    .as_str()
                    .ok_or_else(|| Error::new(FALLBACK, "pending release is not text"))?;
                c.event("recovery.error", id, &json!({"reason": e.code}))?;
            }
            other => other?,
        }
    }
    Ok(())
}

/// `qualification_project(c, p)`: tie the disposable decision to the exact claim. Ticket causes
/// change during recovery and can also be supplied by an operator.
pub fn qualification_project(c: &Store, p: &Value) -> Result<bool, Error> {
    let none = Value::Null;
    let g = |d: &Value, k: &str| -> Result<Value, Error> { Ok(py::get(d, k, &none)?.clone()) };
    if !py::truthy(&g(p, "managed")?) || py::truthy(&g(p, "tracker")?) {
        return Ok(false);
    }
    let id = py::at(p, "id")?;
    let d = c.get_value("decision", id)?.unwrap_or_else(|| json!({}));
    if !is(&g(&d, "scope")?, "disposable")
        || !py::eq(&g(&d, "project")?, id)
        || !g(&d, "source")?.is_string()
    {
        return Ok(false);
    }
    let q = c
        .get_value("question", py::at(&d, "source")?)?
        .unwrap_or_else(|| json!({}));
    let ids = g(&q, "tickets")?;
    let first = match &ids {
        Value::Array(list) if list.len() == 1 && list[0].is_string() => list[0].clone(),
        _ => return Ok(false),
    };
    if !py::eq(&g(&q, "evidence")?, &json!(["commission"])) {
        return Ok(false);
    }
    let t = c.get_value("ticket", &first)?.unwrap_or_else(|| json!({}));
    if !py::eq(&g(&t, "project")?, id)
        || !one_of(&g(&t, "state")?, &["completed", "suspended"])
        || py::truthy(&g(&t, "attempt")?)
        || !py::eq(&g(&t, "tries")?, &json!(1))
        || !g(&t, "last_attempt")?.is_string()
    {
        return Ok(false);
    }
    let a = c
        .get_value("attempt", py::at(&t, "last_attempt")?)?
        .unwrap_or_else(|| json!({}));
    // Restore can change a project's revision when relocating its mirrors.
    if !py::eq(&g(&a, "ticket")?, &first)
        || !py::eq(&g(&a, "state")?, py::at(&t, "state")?)
        || !py::eq(&g(&a, "version")?, py::get(&t, "version", &json!(0))?)
    {
        return Ok(false);
    }
    if let Some(commission) = a.get("commission") {
        return Ok(commission == &json!(true));
    }
    // Older workers recorded their proof bundle only on qualification finish.
    let proofs = g(&t, "proofs")?;
    let cause = g(&t, "cause")?;
    let reason = g(&a, "reason")?;
    if !(py::eq(&cause, &reason) && is(&reason, "qualification")) {
        return Ok(false);
    }
    let Value::Array(list) = &proofs else {
        return Ok(false);
    };
    if list.is_empty() {
        return Ok(false);
    }
    for r in list {
        let ok = match r {
            Value::Object(m) => match m.get("candidate") {
                Some(candidate @ Value::String(_)) => {
                    let found = c
                        .get_value("candidate", candidate)?
                        .unwrap_or_else(|| json!({}));
                    py::eq(&g(&found, "attempt")?, py::at(&a, "id")?)
                }
                _ => false,
            },
            _ => false,
        };
        if !ok {
            return Ok(false);
        }
    }
    Ok(true)
}

/// `workloads(c)`.
pub fn workloads(c: &Store) -> Result<Vec<Value>, Error> {
    let projects = c.all("project")?;
    let mut probes: Vec<Value> = Vec::new();
    for p in &projects {
        if qualification_project(c, p)? {
            add(&mut probes, py::at(p, "id")?)?;
        }
    }
    if probes.is_empty() {
        return Ok(projects);
    }
    // A project that acquired real work must stay in the inventory.
    let mut counts: Vec<(Value, i64)> = Vec::new();
    for t in c.all("ticket")? {
        let project = py::at(&t, "project")?.clone();
        py::hashable(&project)?;
        match counts.iter_mut().find(|(k, _)| py::eq(k, &project)) {
            Some((_, n)) => *n += 1,
            None => counts.push((project, 1)),
        }
    }
    // An objective or a pending decision is itself a mission even without a declaration.
    for kind in ["mission", "objective"] {
        for m in c.all(kind)? {
            let project = py::at(&m, "project")?;
            py::hashable(project)?;
            probes.retain(|x| !py::eq(x, project));
        }
    }
    for q in c.all("question")? {
        if is(py::at(&q, "state")?, "pending") {
            let project = py::at(&q, "project")?;
            py::hashable(project)?;
            probes.retain(|x| !py::eq(x, project));
        }
    }
    let mut out = Vec::new();
    for p in projects {
        let id = py::at(&p, "id")?;
        let count = counts
            .iter()
            .find(|(k, _)| py::eq(k, id))
            .map_or(0, |(_, n)| *n);
        if !probes.iter().any(|x| py::eq(x, id)) || count != 1 {
            out.push(p);
        }
    }
    Ok(out)
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    require(c.role == "owner", "denied", "")?;
    let args = keys(a)?;
    if op == "product.discover" {
        require(
            args.len() == 1 && args.contains_key("project"),
            "invalid_scope",
            "",
        )?;
        let project = c.need("project", safe(&args["project"])?)?;
        let mut observe = Measurements::new(Some(now()));
        return feedback_readiness::discover(c, &project, &mut observe);
    }
    if op == "mission.portfolio" {
        let owner = args.get("owner").cloned().unwrap_or(json!("human"));
        require(
            args.keys().all(|k| k == "owner") && one_of(&owner, &["human", "agent"]),
            "invalid_owner",
            "",
        )?;
        let owner = owner.as_str().unwrap_or("human").to_string();
        let mut observations = Measurements::new(None);
        let mut out = Vec::new();
        for p in workloads(c)? {
            let found = report(c, &p, None, Some(&mut observations), None)?;
            for item in found.owned(&owner) {
                let Value::Object(fields) = item else {
                    return Err(Error::raised("TypeError"));
                };
                if fields.contains_key("project") {
                    return Err(Error::raised("TypeError"));
                }
                let mut row = Map::new();
                row.insert("project".into(), py::at(&p, "id")?.clone());
                row.extend(fields);
                out.push(Value::Object(row));
            }
        }
        return Ok(Value::Array(out));
    }
    let p = c.need(
        "project",
        safe(args.get("project").unwrap_or(&Value::Null))?,
    )?;
    let project = py::at(&p, "id")?.clone();
    if op == "mission.status" {
        require(
            args.keys()
                .all(|k| ["project", "id", "guardrails"].contains(&k.as_str()))
                && args.get("guardrails").is_none_or(Value::is_boolean),
            "invalid_mission",
            "",
        )?;
        let selected = match args.get("id") {
            Some(id) => Some(safe(id)?.to_string()),
            None => None,
        };
        let mut result = report(c, &p, selected.as_deref(), None, None)?.result()?;
        if !args.contains_key("id") {
            result["announcement_readbacks"] = announcement_readbacks(c, &project)?;
            if let Value::Object(m) = &mut result {
                m.extend(super::machine_room::pointer(c)?);
            }
        }
        if py::truthy(args.get("guardrails").unwrap_or(&Value::Null)) {
            result["guardrails"] = guardrails::report(c, &p)?;
        }
        return Ok(result);
    }
    if op == "mission.scan" {
        require(
            args.len() == 1 && args.contains_key("project"),
            "invalid_mission",
            "",
        )?;
        return Ok(reconcile(c, &p, true, None, false, None)?.unwrap_or(Value::Null));
    }
    let name = safe(args.get("id").unwrap_or(&Value::Null))?.to_string();
    let key = hash(&json!([project, name]))?;
    let m = if op == "mission.set" {
        validate(a)?;
        let title = py::at(a, "title")?
            .as_str()
            .map(|t| py::strip(t).to_string())
            .ok_or_else(|| Error::raised("AttributeError"))?;
        let mut data = Map::new();
        data.insert("name".into(), json!(name));
        data.insert("project".into(), project.clone());
        data.insert("title".into(), json!(title));
        data.insert("active".into(), json!(true));
        data.insert("needs".into(), py::at(a, "needs")?.clone());
        let expected = match args.get("expected") {
            None => 0,
            Some(v) => v
                .as_i64()
                .ok_or_else(|| Error::new(FALLBACK, "expected revision beyond 64 bits"))?,
        };
        c.put("mission", &key, &data, Some(expected))?
    } else {
        require(
            args.len() == 3
                && ["project", "id", "expected"]
                    .iter()
                    .all(|k| args.contains_key(*k))
                && is_int(&args["expected"]),
            "invalid_mission",
            "",
        )?;
        let prior = c.need("mission", &key)?;
        let data = py::merge(&prior, json!({"active": false}));
        let expected = args["expected"]
            .as_i64()
            .ok_or_else(|| Error::new(FALLBACK, "expected revision beyond 64 bits"))?;
        c.put("mission", &key, &as_evidence(&data)?, Some(expected))?
    };
    standing::watch(c, &project)?;
    reconcile(c, &p, false, None, false, None)?;
    Ok(py::merge(&m, json!({"id": name})))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{check, vectors};

    /// `validate` and `state` against `vectors/port_y.json` (recorded by `vectors/gen_port_y.py`).
    #[test]
    fn matches_python() {
        let mut seen = 0;
        for case in vectors("port_y") {
            let args = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "readiness.validate" => validate(&args[0]).map(|()| Value::Null),
                "readiness.state" => state(args[0].as_array().unwrap()).map(|s| json!(s)),
                _ => continue,
            };
            check(&case, got);
            seen += 1;
        }
        assert!(seen > 100, "{seen}");
    }
}
