//! `engine/readiness_outcomes.py`: read-only mission projections. A measured objective is not a
//! winning experiment. Helper-only: `readiness` calls `measurements`, `assess` and `stats`.
//!
//! The factory ledger (`stats`) reaches `economy_learn.outcome` only for an experiment with a
//! release.

use super::{outcome_evidence, standing};
use crate::py;
use mw_store::{Error, FALLBACK, Store, now};
use serde_json::{Map, Value, json};

/// `economy_learn.outcome(c, o, experiment, as_of=as_of)`.
fn outcome(c: &Store, o: &Value, experiment: Option<&Value>, as_of: i64) -> Result<Value, Error> {
    super::economy_learn::outcome(c, o, experiment, false, Some(&json!(as_of)))
}

/// `economy_learn.gain(o, estimate, reference)`.
pub fn gain(o: &Value, estimate: &Value, reference: &Value) -> Result<Value, Error> {
    super::economy_learn::gain(o, estimate, reference)
}

/// `measurements(c, as_of=None)`: share an observation cutoff and indexed results across this
/// read. Live permission checks still use their own clock.
pub struct Measurements {
    as_of: i64,
    cache: Vec<([Value; 3], Value)>,
}

impl Measurements {
    pub fn new(as_of: Option<i64>) -> Self {
        Measurements {
            as_of: as_of.unwrap_or_else(now),
            cache: Vec::new(),
        }
    }

    /// `observe(o, experiment=None)`.
    pub fn observe(
        &mut self,
        c: &Store,
        o: &Value,
        experiment: Option<&Value>,
    ) -> Result<Value, Error> {
        let tag = match experiment {
            None => Value::Null,
            Some(e) if !py::truthy(e) => e.clone(),
            Some(e) => py::at(e, "id")?.clone(),
        };
        let key = [py::at(o, "id")?.clone(), py::at(o, "rev")?.clone(), tag];
        for k in &key {
            py::hashable(k)?;
        }
        if let Some((_, v)) = self
            .cache
            .iter()
            .find(|(k, _)| k.iter().zip(&key).all(|(a, b)| py::eq(a, b)))
        {
            return Ok(v.clone());
        }
        let result = outcome(c, o, experiment, self.as_of)?;
        self.cache.push((key, result.clone()));
        Ok(result)
    }
}

/// `_row(state, reason, action, evidence, owner="agent")`.
fn row(state: &str, reason: &str, action: &str, evidence: Value, owner: &str) -> Value {
    json!({"state": state, "reason": reason, "owner": owner, "next": action, "evidence": evidence})
}

const FIELDS: [&str; 15] = [
    "state",
    "events",
    "eligible",
    "exposure",
    "missing_exposure",
    "orphan_exposures",
    "missing_denominator",
    "denominator",
    "numerator",
    "estimate",
    "period",
    "complete_after",
    "fresh",
    "direction",
    "population_digest",
];

/// `_measurement(o, result)`: source, subjects, cohort and guard names are owner data, never
/// mission text.
fn measurement(o: &Value, result: &Value) -> Result<Value, Error> {
    let mut data = Map::new();
    for k in FIELDS {
        data.insert(k.into(), py::at(result, k)?.clone());
    }
    let min_sample = py::at(o, "min_sample")?.clone();
    let guards = py::at(o, "guardrails")?;
    let count = match guards {
        Value::Object(m) => m.len(),
        Value::Array(a) => a.len(),
        Value::String(s) => py::len(s),
        _ => return Err(Error::raised("TypeError")),
    };
    let Value::Object(observed) = py::at(result, "guards")? else {
        return Err(Error::raised("AttributeError"));
    };
    let mut flags = Vec::new();
    for (k, value) in observed {
        let limit = py::value::getitem(guards, k)?;
        flags.push(json!(py::lt(limit, value)?));
    }
    data.insert("min_sample".into(), min_sample);
    data.insert("guardrails".into(), json!(count));
    data.insert("breaches".into(), py::sum(&flags)?);
    if let Some(standing) = result.get("standing") {
        data.insert("standing".into(), standing.clone());
        data.insert(
            "next_close".into(),
            py::get(result, "next_close", &Value::Null)?.clone(),
        );
    }
    if py::eq(py::at(result, "state")?, &json!("measured")) {
        let estimate = py::at(result, "estimate")?;
        data.insert(
            "gain_from_baseline".into(),
            gain(o, estimate, py::at(o, "baseline")?)?,
        );
        if let Some(target) = o.get("target") {
            let delta = gain(o, estimate, target)?;
            data.insert("target_met".into(), json!(py::le(&json!(0), &delta)?));
        }
    }
    Ok(Value::Object(data))
}

/// `_measurement_gap(m, data)`.
fn measurement_gap(m: &Value, data: &Value) -> Result<Option<Value>, Error> {
    let t = |k: &str| -> Result<bool, Error> { Ok(py::truthy(py::at(m, k)?)) };
    let gap = |state: &str, reason: &str, action: &str| {
        Some(row(state, reason, action, data.clone(), "agent"))
    };
    if t("breaches")? {
        return Ok(gap(
            "blocked",
            "guardrail_breach",
            "Stop exposure and investigate the breached guardrail.",
        ));
    }
    if !t("events")? && py::truthy(py::get(m, "next_close", &Value::Null)?) {
        return Ok(gap(
            "partial",
            "sample_incomplete",
            "Wait for the next attribution window to close.",
        ));
    }
    if !t("events")? {
        return Ok(gap(
            "unknown",
            "measurements_missing",
            "Check the event source and ingest authorized observations.",
        ));
    }
    if t("missing_exposure")?
        || t("orphan_exposures")?
        || t("missing_denominator")?
        || !t("denominator")?
    {
        return Ok(gap(
            "partial",
            "instrument_incomplete",
            "Reconcile eligibility, exposure and denominator events for the same cohort.",
        ));
    }
    if !t("fresh")? {
        return Ok(gap(
            "partial",
            "measurements_stale",
            "Check ingestion health and refresh observations.",
        ));
    }
    if !py::eq(py::at(m, "state")?, &json!("measured")) {
        return Ok(gap(
            "partial",
            "sample_incomplete",
            "Collect the required sample and wait for the attribution window to close.",
        ));
    }
    Ok(None)
}

fn is(v: &Value, s: &str) -> bool {
    v.as_str() == Some(s)
}

/// `_experiment(c, o, data, observe)`.
fn experiment(
    c: &Store,
    o: &Value,
    mut data: Value,
    observe: &mut Measurements,
) -> Result<Value, Error> {
    let empty = json!({});
    let grant = match py::get(o, "grant", &Value::Null)? {
        v if py::truthy(v) => v.clone(),
        _ => empty.clone(),
    };
    let actions = ["investigate", "change", "expose", "adopt"];
    let mut flags = Map::new();
    for key in actions {
        flags.insert(
            key.into(),
            json!(py::truthy(py::get(&grant, key, &Value::Null)?)),
        );
    }
    flags.insert(
        "until".into(),
        py::get(&grant, "until", &Value::Null)?.clone(),
    );
    data["grant"] = Value::Object(flags);
    let mut trials = Vec::new();
    for e in c.all("experiment")? {
        if py::eq(py::at(&e, "project")?, py::at(o, "project")?)
            && py::eq(py::at(&e, "objective")?, py::at(o, "id")?)
            && py::eq(py::at(&e, "revision")?, py::at(o, "rev")?)
        {
            trials.push(e);
        }
    }
    data["trials"] = json!(trials.len());
    let left = py::sub(py::get(&grant, "trials", &json!(0))?, &json!(trials.len()))?;
    data["remaining"] = if py::lt(&json!(0), &left)? {
        left
    } else {
        json!(0)
    };
    let mut active = Vec::new();
    for e in &trials {
        if matches!(py::at(e, "state")?.as_str(), Some("canary" | "adopted")) {
            active.push(e);
        }
    }
    let t = now();
    if py::truthy(&grant) && py::le(py::get(&grant, "until", &json!(0))?, &json!(t))? {
        return Ok(row(
            "blocked",
            "grant_expired",
            "Renew the bounded experiment grant or end the experiment.",
            data,
            "human",
        ));
    }
    let mut delegated = true;
    for key in ["investigate", "change", "expose"] {
        if !py::truthy(py::get(&grant, key, &Value::Null)?) {
            delegated = false;
            break;
        }
    }
    if !delegated {
        return Ok(row(
            "blocked",
            "experiment_delegation",
            "Decide whether to authorize investigation, change and limited exposure.",
            data,
            "human",
        ));
    }
    let parameters = py::iterate(py::at(&grant, "parameters")?)?;
    let protected = py::iterate(py::get(&grant, "protected", &json!([]))?)?;
    for v in parameters.iter().chain(&protected) {
        py::hashable(v)?;
    }
    if parameters
        .iter()
        .all(|x| protected.iter().any(|y| py::eq(x, y)))
    {
        return Ok(row(
            "blocked",
            "parameters_protected",
            "Choose a parameter within delegated bounds.",
            data,
            "human",
        ));
    }
    for e in &trials {
        if is(py::at(e, "state")?, "withdrawn")
            && is(py::get(e, "reason", &Value::Null)?, "guardrail")
        {
            return Ok(row(
                "blocked",
                "treatment_guardrail",
                "Investigate the withdrawn treatment before authorizing another experiment.",
                data,
                "agent",
            ));
        }
    }
    if !active.is_empty() {
        for trial in active {
            let release = c
                .get_value("release", py::at(trial, "release")?)?
                .unwrap_or_else(|| json!({}));
            let observed = observe.observe(c, o, Some(trial))?;
            data["treatment"] = measurement(o, &observed)?;
            let unavailable = !py::eq(
                py::get(&release, "project", &Value::Null)?,
                py::at(o, "project")?,
            ) || !is(py::get(&release, "state", &Value::Null)?, "canary")
                || !py::eq(
                    py::get(
                        py::get(&release, "manifest", &empty)?,
                        "ticket",
                        &Value::Null,
                    )?,
                    py::at(trial, "ticket")?,
                )
                || {
                    let flag = match py::get(&release, "flag", &Value::Null)? {
                        v if py::truthy(v) => v,
                        _ => &empty,
                    };
                    py::le(py::get(flag, "expires", &json!(0))?, &json!(now()))?
                }
                || {
                    let deployment = c
                        .get_value("deployment", py::at(o, "project")?)?
                        .unwrap_or_else(|| json!({}));
                    !py::eq(
                        py::get(&deployment, "pending", &Value::Null)?,
                        py::at(trial, "release")?,
                    )
                };
            if unavailable {
                return Ok(row(
                    "blocked",
                    "exposure_unavailable",
                    "Reconcile the inactive or expired deployment before further exposure.",
                    data,
                    "agent",
                ));
            }
            let treatment = data["treatment"].clone();
            if let Some(gap) = measurement_gap(&treatment, &data)? {
                return Ok(gap);
            }
        }
        return Ok(row(
            "ready",
            "experiment_observable",
            "Compare treatment against baseline before any separate adoption decision.",
            data,
            "none",
        ));
    }
    if py::truthy(py::get(
        py::at(&data, "measurement")?,
        "target_met",
        &Value::Null,
    )?) {
        return Ok(row(
            "ready",
            "objective_met",
            "Stop new trials while the target remains satisfied.",
            data,
            "none",
        ));
    }
    for e in &trials {
        if matches!(py::at(e, "state")?.as_str(), Some("proposed" | "accepted")) {
            return Ok(row(
                "ready",
                "experiment_in_progress",
                "Qualify the proposed change on protected cases before limited exposure.",
                data,
                "none",
            ));
        }
    }
    if !py::truthy(&data["remaining"]) {
        return Ok(row(
            "blocked",
            "trial_limit",
            "Respect the trial limit and review the delegation.",
            data,
            "human",
        ));
    }
    if let Some(plateau) = grant.get("plateau") {
        let mut stopped = Vec::new();
        for e in &trials {
            stopped.push(json!(matches!(
                py::at(e, "state")?.as_str(),
                Some("regression" | "inconclusive" | "withdrawn")
            )));
        }
        if py::le(plateau, &py::sum(&stopped)?)? {
            return Ok(row(
                "blocked",
                "experiment_plateau",
                "Review the stop rule before resuming trials.",
                data,
                "human",
            ));
        }
    }
    Ok(row(
        "ready",
        "experiment_ready",
        "Start a bounded trial and register protected cases.",
        data,
        "none",
    ))
}

/// `assess(c, project, need, observe)`.
pub fn assess(
    c: &mut Store,
    project: &Value,
    need: &Value,
    observe: &mut Measurements,
) -> Result<Vec<Value>, Error> {
    if is(py::at(need, "kind")?, "factory") {
        return factory(stats(c, project, observe)?);
    }
    objective_rows(c, project, need, observe)
}

/// `assess(c, project, need, observe)` for a need of kind `objective`, which only reads.
pub fn objective_rows(
    c: &Store,
    project: &Value,
    need: &Value,
    observe: &mut Measurements,
) -> Result<Vec<Value>, Error> {
    let o = c.get_value("objective", py::at(need, "id")?)?;
    let o = match o {
        Some(o) if py::truthy(&o) && py::eq(py::at(&o, "project")?, py::at(project, "id")?) => o,
        _ => {
            return Ok(vec![row(
                "unknown",
                "objective_missing",
                "Define the project metric, cohort, denominator, baseline and guardrails.",
                json!({}),
                "agent",
            )]);
        }
    };
    let observed = observe.observe(c, &o, None)?;
    let m = measurement(&o, &observed)?;
    let mut data = json!({
        "objective": py::at(&o, "id")?, "revision": py::at(&o, "rev")?,
        "baseline": py::at(&o, "baseline")?, "measurement": m,
    });
    if let Some(target) = o.get("target") {
        data["target"] = target.clone();
    }
    let mut gap = measurement_gap(&m, &data)?;
    if gap.is_none()
        && (!py::truthy(py::at(&m, "guardrails")?)
            || !py::truthy(py::get(&o, "privacy", &Value::Null)?)
            || !py::truthy(py::get(&o, "stop", &Value::Null)?))
    {
        gap = Some(row(
            "partial",
            "objective_controls_missing",
            "Define privacy, stop conditions and measurable guardrails.",
            data.clone(),
            "agent",
        ));
    }
    let standing_objective = py::truthy(py::get(&o, "standing", &Value::Null)?);
    if is(py::at(need, "kind")?, "experiment") {
        if standing_objective
            && gap.is_none()
            && standing::blocked(c, &o, |other| observe.observe(c, other, None))?
                .is_some_and(|v| py::truthy(&v))
        {
            return Ok(vec![row(
                "blocked",
                "protected_objective",
                "Verify higher-priority outcomes before exposure.",
                data,
                "none",
            )]);
        }
        let trial = experiment(c, &o, data.clone(), observe)?;
        if let Some(mut gap) = gap {
            if standing_objective {
                gap["evidence"] = py::merge(&data, json!({"baseline_gap": true}));
            }
            let both = is(py::at(&trial, "state")?, "blocked")
                && !py::eq(py::at(&trial, "reason")?, py::at(&gap, "reason")?);
            return Ok(if both { vec![gap, trial] } else { vec![gap] });
        }
        return Ok(vec![trial]);
    }
    if let Some(gap) = gap {
        return Ok(vec![gap]);
    }
    if standing_objective {
        if !py::truthy(py::at(&m, "target_met")?) {
            return Ok(vec![row(
                "blocked",
                "objective_drift",
                "Investigate the recent cohort, compare releases and verify recovery under the guardrails.",
                data,
                "agent",
            )]);
        }
        return Ok(vec![row(
            "ready",
            "objective_holding",
            "Continue monitoring the rolling target.",
            data,
            "none",
        )]);
    }
    Ok(vec![row(
        "ready",
        "objective_measured",
        "Monitor outcomes and delayed corrections.",
        data,
        "none",
    )])
}

/// `_improvements(c, project, experiments, observe)`: include unsuccessful, withdrawn and
/// unresolved attempts in the denominator.
fn improvements(
    c: &Store,
    project: &Value,
    experiments: &[Value],
    observe: &mut Measurements,
) -> Result<Value, Error> {
    let mut attempts = Vec::new();
    for e in experiments {
        if py::truthy(py::get(e, "evaluation", &Value::Null)?)
            || py::truthy(py::get(e, "result", &Value::Null)?)
            || py::truthy(py::get(e, "release", &Value::Null)?)
        {
            attempts.push(e);
        }
    }
    let (mut measured, mut wins) = (0usize, 0usize);
    let empty = json!({});
    for e in &attempts {
        if !py::truthy(py::get(e, "release", &Value::Null)?) {
            continue;
        }
        let o = c
            .get_value("objective", py::at(e, "objective")?)?
            .unwrap_or_else(|| json!({}));
        if !py::eq(py::get(&o, "project", &Value::Null)?, project)
            || !py::eq(py::get(&o, "rev", &Value::Null)?, py::at(e, "revision")?)
        {
            continue;
        }
        let result = observe.observe(c, &o, Some(e))?;
        if !is(py::at(&result, "state")?, "measured") {
            continue;
        }
        measured += 1;
        let r = c
            .get_value("release", py::at(e, "release")?)?
            .unwrap_or_else(|| json!({}));
        let grant = match py::get(&o, "grant", &Value::Null)? {
            v if py::truthy(v) => v.clone(),
            _ => empty.clone(),
        };
        let won = is(py::at(e, "state")?, "adopted")
            && py::lt(&json!(now()), py::at(e, "until")?)?
            && py::truthy(py::get(&grant, "adopt", &Value::Null)?)
            && py::eq(py::get(&r, "project", &Value::Null)?, project)
            && matches!(
                py::get(&r, "state", &Value::Null)?.as_str(),
                Some("active" | "canary")
            )
            && py::eq(
                py::get(py::get(&r, "manifest", &empty)?, "ticket", &Value::Null)?,
                py::at(e, "ticket")?,
            )
            && (is(py::at(&r, "state")?, "active") || {
                let flag = match py::get(&r, "flag", &Value::Null)? {
                    v if py::truthy(v) => v,
                    _ => &empty,
                };
                py::lt(&json!(now()), py::get(flag, "expires", &json!(0))?)?
            })
            && {
                let delta = gain(&o, py::at(&result, "estimate")?, py::at(&o, "baseline")?)?;
                py::le(py::get(&grant, "minimum", &json!(0.05))?, &delta)?
            };
        if won {
            wins += 1;
        }
    }
    let fraction = if attempts.is_empty() {
        Value::Null
    } else {
        py::truediv(&json!(wins), &json!(attempts.len()))?
    };
    Ok(json!({
        "attempted": attempts.len(), "proposals": experiments.len() - attempts.len(),
        "measured": measured, "wins": wins, "unmeasured": attempts.len() - measured,
        "measured_win_fraction": fraction,
    }))
}

fn key_set(values: &mut Vec<Value>, v: &Value) -> Result<(), Error> {
    py::hashable(v)?;
    if !values.iter().any(|x| py::eq(x, v)) {
        values.push(v.clone());
    }
    Ok(())
}

fn member(values: &[Value], v: &Value) -> Result<bool, Error> {
    py::hashable(v)?;
    Ok(values.iter().any(|x| py::eq(x, v)))
}

/// `{k: v for ...}[key]` lookups over records keyed by `id`: later records replace earlier ones.
fn by_id(rows: Vec<Value>) -> Result<Vec<(Value, Value)>, Error> {
    let mut out: Vec<(Value, Value)> = Vec::new();
    for r in rows {
        let id = py::at(&r, "id")?.clone();
        py::hashable(&id)?;
        match out.iter_mut().find(|(k, _)| py::eq(k, &id)) {
            Some(slot) => slot.1 = r,
            None => out.push((id, r)),
        }
    }
    Ok(out)
}

fn lookup<'a>(rows: &'a [(Value, Value)], key: &Value) -> Result<Option<&'a Value>, Error> {
    py::hashable(key)?;
    Ok(rows.iter().find(|(k, _)| py::eq(k, key)).map(|(_, v)| v))
}

/// `stats(c, p, observe)`: project lifetime ledger, including retries. Never infer missing bills
/// or human identity.
pub fn stats(c: &mut Store, p: &Value, observe: &mut Measurements) -> Result<Value, Error> {
    let project = py::at(p, "id")?.clone();
    let records = |c: &Store, kind: &str| -> Result<Vec<Value>, Error> {
        let mut out = Vec::new();
        for r in c.all(kind)? {
            if py::eq(py::get(&r, "project", &Value::Null)?, &project) {
                out.push(r);
            }
        }
        Ok(out)
    };
    let tickets = by_id(records(c, "ticket")?)?;
    let checks = by_id(records(c, "verification")?)?;
    let incidents = records(c, "incident")?;
    let mut escapes: Vec<Value> = Vec::new();
    for x in &incidents {
        if lookup(&tickets, py::get(x, "ticket", &Value::Null)?)?.is_some() {
            key_set(&mut escapes, py::at(x, "ticket")?)?;
        }
    }
    for x in records(c, "correction")? {
        if lookup(&tickets, py::at(&x, "id")?)?.is_some() {
            key_set(&mut escapes, py::at(&x, "id")?)?;
        }
    }
    let mut delivered: Vec<Value> = Vec::new();
    for r in records(c, "release")? {
        let m = py::at(&r, "manifest")?;
        let t = lookup(&tickets, py::at(m, "ticket")?)?;
        let v = lookup(&checks, py::get(m, "run", &Value::Null)?)?;
        let ok = matches!(py::at(&r, "state")?.as_str(), Some("active" | "retired"))
            && py::truthy(py::get(&r, "receipt", &Value::Null)?)
            && match t {
                Some(t) if py::truthy(t) => {
                    is(py::at(t, "state")?, "completed")
                        && py::eq(py::get(t, "release", &Value::Null)?, py::at(&r, "id")?)
                        && match v {
                            Some(v) if py::truthy(v) => {
                                py::truthy(py::at(v, "passed")?)
                                    && py::eq(py::at(v, "ticket")?, py::at(t, "id")?)
                                    && py::eq(py::at(v, "candidate")?, py::at(m, "candidate")?)
                            }
                            _ => false,
                        }
                }
                _ => false,
            };
        if let (true, Some(t)) = (ok, t) {
            key_set(&mut delivered, py::at(t, "id")?)?;
        }
    }
    let mut kept = Vec::new();
    for d in delivered {
        if !member(&escapes, &d)? {
            kept.push(d);
        }
    }
    let delivered = kept;
    let mut leads = Vec::new();
    for key in &delivered {
        let t = lookup(&tickets, key)?.ok_or_else(|| Error::raised("KeyError"))?;
        leads.push(py::sub(py::at(t, "updated")?, py::at(t, "created")?)?);
    }

    let ledger = records(c, "reservation")?;
    let mut settled = Vec::new();
    for r in &ledger {
        if is(py::at(r, "status")?, "settled") {
            settled.push(r);
        }
    }
    let mut unpriced = 0i64;
    for r in &ledger {
        if !is(py::get(r, "coverage", &Value::Null)?, "reported")
            || py::truthy(py::get(r, "unpriced", &Value::Null)?)
        {
            unpriced += 1;
        }
    }
    let mut equivalents = Vec::new();
    for r in &ledger {
        equivalents.push(py::get(r, "equivalent", &json!(0))?.clone());
    }
    let subtotal = py::sum(&equivalents)?;
    let mut compute = Vec::new();
    for r in &settled {
        compute.push(py::at(py::at(r, "debit")?, "compute")?.clone());
    }
    let seconds = py::sum(&compute)?;
    let mut maintenance = Vec::new();
    for r in &settled {
        if matches!(
            py::at(r, "role")?.as_str(),
            Some("evaluation" | "maintenance" | "foreman")
        ) {
            maintenance.push(*r);
        }
    }
    let mut controls = Vec::new();
    for (_, v) in &checks {
        for test in py::iterate(py::get(v, "tests", &json!([]))?)? {
            if py::truthy(py::get(&test, "cached", &Value::Null)?) {
                continue;
            }
            controls.extend(py::iterate(py::get(&test, "controls", &json!([]))?)?);
        }
    }
    let mut caught_flags = Vec::new();
    for case in &controls {
        let flag = is(py::get(case, "outcome", &Value::Null)?, "detected")
            && py::lt(&json!(0), py::get(case, "hits", &json!(0))?)?;
        caught_flags.push(json!(flag));
    }
    let caught = py::sum(&caught_flags)?;
    let questions = records(c, "question")?;
    let mut answered = Vec::new();
    for q in &questions {
        if is(py::at(q, "state")?, "answered") && py::truthy(py::get(q, "by", &Value::Null)?) {
            answered.push(q);
        }
    }
    let (mut humans, mut agents) = (0i64, 0i64);
    for q in &answered {
        if is(py::get(q, "respondent_kind", &Value::Null)?, "human") {
            humans += 1;
        }
    }
    for q in &answered {
        if is(py::get(q, "respondent_kind", &Value::Null)?, "agent") {
            agents += 1;
        }
    }
    let project_text = project
        .as_str()
        .ok_or_else(|| Error::new(FALLBACK, "project id is not text"))?
        .to_string();
    let native: Vec<Value> = tickets.iter().map(|(k, _)| k.clone()).collect();
    let observations = outcome_evidence::summary(c, &project_text, 0, Some(native))?;
    let independent = py::at(&observations, "deliveries")?.clone();
    let truncated = py::at(&observations, "truncated")?;
    let mut extra = json!({
        "truncated": py::within(truncated, &json!("delivery"))?,
        "incomplete_sources": py::at(&observations, "incomplete_sources")?,
    });
    let independent_row = py::merge(&independent, std::mem::take(&mut extra));
    let studies = py::at(&observations, "studies")?.clone();
    let studies_incomplete = py::within(truncated, &json!("decision"))?
        || py::lt(&json!(0), py::at(&observations, "omitted_studies")?)?;
    let verified = py::add(
        &json!(delivered.len()),
        py::at(&independent, "additional_verified")?,
    )?;
    let median = if leads.is_empty() {
        Value::Null
    } else {
        py::median(&leads)?
    };
    let per_usd = if py::truthy(&subtotal) && unpriced == 0 {
        py::truediv(&json!(delivered.len()), &subtotal)?
    } else {
        Value::Null
    };
    let mut cash = Vec::new();
    for r in &ledger {
        cash.push(py::at(py::at(r, "debit")?, "cash")?.clone());
    }
    let cash_committed = py::sum(&cash)?;
    let mut unconfirmed = Vec::new();
    for r in &ledger {
        let metered = py::at(r, "metered")?;
        unconfirmed.push(if py::truthy(metered) {
            json!(py::get(r, "net_cash", &Value::Null)?.is_null())
        } else {
            metered.clone()
        });
    }
    let cash_unconfirmed = py::sum(&unconfirmed)?;
    let mut pending_questions = 0i64;
    for q in &questions {
        if is(py::at(q, "state")?, "pending") {
            pending_questions += 1;
        }
    }
    let empty = json!({});
    let mut inputs = Vec::new();
    for r in &ledger {
        inputs.push(py::get(py::get(r, "usage", &empty)?, "input", &json!(0))?.clone());
    }
    let input_tokens = py::sum(&inputs)?;
    let mut missing_input = 0i64;
    for r in &ledger {
        if !py::within(py::get(r, "usage", &empty)?, &json!("input"))? {
            missing_input += 1;
        }
    }
    let mut receipts = Vec::new();
    for r in records(c, "guidance_receipt")? {
        receipts.push(py::at(&r, "bytes")?.clone());
    }
    let guidance_bytes = py::sum(&receipts)?;
    let mut passed = Vec::new();
    for (_, v) in &checks {
        passed.push(py::at(v, "passed")?.clone());
    }
    let passed = py::sum(&passed)?;
    let mut unavailable = 0i64;
    for (_, v) in &checks {
        if is(py::at(v, "state")?, "unavailable") {
            unavailable += 1;
        }
    }
    let mut run_seconds = Vec::new();
    for (_, v) in &checks {
        run_seconds.push(py::at(v, "seconds")?.clone());
    }
    let run_seconds = py::sum(&run_seconds)?;
    let fraction = if controls.is_empty() {
        Value::Null
    } else {
        py::truediv(&caught, &json!(controls.len()))?
    };
    let mut overhead = Vec::new();
    for r in &maintenance {
        overhead.push(py::at(py::at(r, "debit")?, "compute")?.clone());
    }
    let overhead_seconds = py::sum(&overhead)?;
    let mut tickets_used: Vec<Value> = Vec::new();
    for r in &ledger {
        key_set(&mut tickets_used, py::at(r, "ticket")?)?;
    }
    let experiments = records(c, "experiment")?;
    let improvements = improvements(c, &project, &experiments, observe)?;
    Ok(json!({
        "independent": independent_row,
        "independent_studies": studies,
        "studies_incomplete": studies_incomplete,
        "native_verified_outcomes": delivered.len(),
        "verified_outcomes": verified,
        "attempts": ledger.len(), "lead_seconds_median": median,
        "escapes": escapes.len(), "incidents": incidents.len(),
        "cost": {
            "scope": "native", "api_equivalent_subtotal": subtotal, "unknown_attempts": unpriced,
            "outcomes_per_usd": per_usd, "cash_committed": cash_committed,
            "cash_unconfirmed": cash_unconfirmed,
        },
        "human_interventions": {
            "count": humans, "basis": "self_reported_answers", "answered_questions": answered.len(),
            "agents": agents, "missing_attribution": answered.len() as i64 - humans - agents,
            "pending_questions": pending_questions,
        },
        "compute": {
            "settled_attempts": settled.len(), "slot_seconds": seconds,
            "input_tokens_subtotal": input_tokens, "missing_input": missing_input,
            "guidance_bytes": guidance_bytes,
        },
        "verification": {
            "runs": checks.len(), "passed": passed, "unavailable": unavailable,
            "seconds": run_seconds, "controls": controls.len(), "detected": caught,
            "detection_fraction": fraction,
        },
        "overhead": {
            "advisory_maintenance_evaluation_seconds": overhead_seconds,
            "attempts": maintenance.len(), "retries": ledger.len() - tickets_used.len(),
        },
        "improvements": improvements,
    }))
}

/// `_factory(data)`.
fn factory(data: Value) -> Result<Vec<Value>, Error> {
    let incomplete = if py::truthy(py::at(&data, "attempts")?) {
        "partial"
    } else {
        "unknown"
    };
    let mut rows = Vec::new();
    let mut gap = |reason: &str, action: &str| {
        rows.push(row(incomplete, reason, action, json!({}), "agent"));
    };
    let t =
        |a: &str, b: &str| -> Result<bool, Error> { Ok(py::truthy(py::at(py::at(&data, a)?, b)?)) };
    if !py::truthy(py::at(&data, "verified_outcomes")?) {
        gap(
            "delivery_evidence_missing",
            "Verify approved deliveries and link release receipts to passed checks.",
        );
    }
    if t("cost", "unknown_attempts")? || t("cost", "cash_unconfirmed")? {
        gap(
            "cost_incomplete",
            "Reconcile attempt receipts and frozen prices before computing efficiency.",
        );
    }
    if !t("verification", "controls")? || t("verification", "unavailable")? {
        gap(
            "verification_coverage",
            "Run independent fault controls and restore unavailable checks.",
        );
    }
    if !t("improvements", "attempted")? || t("improvements", "unmeasured")? {
        gap(
            "improvement_coverage",
            "Connect attempted improvements to attributable, measured outcomes.",
        );
    }
    if t("human_interventions", "missing_attribution")? {
        gap(
            "intervention_attribution",
            "Reconcile unattributed decision answers with the operator channel.",
        );
    }
    if t("compute", "missing_input")? {
        gap(
            "context_coverage",
            "Capture measured worker input usage for missing attempts.",
        );
    }
    let state = if rows.is_empty() { "ready" } else { incomplete };
    let mut out = vec![row(state, "factory_observations", "", data, "none")];
    out.extend(rows);
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{check, vectors};

    /// `_factory` against `vectors/port_y.json` (recorded by `vectors/gen_port_y.py`).
    #[test]
    fn factory_matches_python() {
        let mut seen = 0;
        for case in vectors("port_y") {
            if case["fn"] == "readiness_outcomes.factory" {
                check(&case, factory(case["args"][0].clone()).map(Value::Array));
                seen += 1;
            }
        }
        assert!(seen > 5, "{seen}");
    }
}
