//! Port of `engine/execution_study.py`: bounded, owner-approved comparisons. A recommendation never
//! changes live routing. Helper only: `execution.compare` and `execution.sandbox` call it.
//!
//! `economy_learn.replay_score` is not in Rust yet (`pending`). Because `rank` needs it only after
//! the trial has run providers, `compare` checks for it before the trial's first durable effect.
//! Python reads `time.monotonic()` and `secrets.randbelow(2)` directly; so does this port (the
//! execution module's monotonic clock and the OS random source), so comparisons avoid them.

use super::execution;
use crate::py;
use crate::pylib::tarfile;
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store, now, require};
use serde_json::{Map, Value, json};
use std::io::Read;

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// `core.safe(value)` for any JSON value.
fn safe(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => {
            mw_store::safe(s)?;
            Ok(s.clone())
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

/// `type(v) is int`.
fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

/// `confirmed(result, check)`: a clean, uncached pass of every declared case.
pub fn confirmed(result: &Value, check: &Value) -> Result<bool, Error> {
    let none = Value::Null;
    let cases = py::get(check, "cases", &none)?;
    if !py::truthy(cases) {
        return Ok(false);
    }
    let members = match cases {
        Value::Array(_) | Value::Object(_) | Value::String(_) => py::iterate(cases)?,
        _ => return Err(Error::raised("TypeError")),
    };
    let mut distinct: Vec<&Value> = Vec::new();
    for m in &members {
        py::hashable(m)?;
        if !distinct.iter().any(|d| py::eq(d, m)) {
            distinct.push(m);
        }
    }
    if members.len() != distinct.len() {
        return Ok(false);
    }
    if !py::eq(py::get(result, "state", &none)?, &json!("passed"))
        || !py::eq(py::get(result, "rc", &none)?, &json!(0))
        || py::truthy(py::get(result, "missing", &none)?)
    {
        return Ok(false);
    }
    // `dict.fromkeys(cases, "passed")`: a key that is not a string never equals a JSON key.
    let expected = if members.iter().all(Value::is_string) {
        let mut m = Map::new();
        for k in &members {
            m.insert(k.as_str().unwrap_or_default().to_string(), json!("passed"));
        }
        Some(Value::Object(m))
    } else {
        None
    };
    let got = py::get(result, "case_results", &none)?;
    let same = expected.is_some_and(|e| py::eq(got, &e));
    if !same || !py::eq(py::get(result, "rule", &none)?, py::item(check, "id")?) {
        return Ok(false);
    }
    let empty = json!({});
    let clean = py::get(py::get(result, "execution", &empty)?, "clean", &none)?;
    if clean != &json!(true) {
        return Ok(false);
    }
    Ok(!py::truthy(py::get(result, "cached", &none)?))
}

/// `{m.name: [m.mode, digest(data)]}` for the regular files of a stored archive, without its
/// release metadata. An archive Rust cannot read exactly as `tarfile` does goes to Python.
fn source_files(data: &[u8]) -> Result<Value, Error> {
    let unsure = |_| Error::new(FALLBACK, "archive outside the Rust tarfile reader");
    let mut archive = tarfile::Archive::open(data).map_err(unsure)?;
    let mut source = Map::new();
    while let Some(m) = archive.next_member().map_err(unsure)? {
        if m.name == b"MILLWRIGHT-RELEASE.json" || !m.isfile() {
            continue;
        }
        if m.issparse() {
            return Err(Error::new(FALLBACK, "sparse archive member"));
        }
        let name = String::from_utf8(m.name.clone())
            .map_err(|_| Error::new(FALLBACK, "archive name that is not UTF-8"))?;
        let mode = i64::try_from(m.mode).map_err(|_| Error::new(FALLBACK, "archive mode"))?;
        let body = archive.read_data(&m).map_err(unsure)?;
        source.insert(name, json!([mode, mw_core::sha256_hex(&body)]));
    }
    Ok(Value::Object(source))
}

/// What `inspect` returns: `(scope, choice, project, cmd, prior)`.
pub struct Inspected {
    pub scope: Value,
    pub choice: Value,
    pub project: Value,
    pub cmd: Value,
    pub prior: Value,
}

/// `inspect(c, a)`.
pub fn inspect(c: &mut Store, a: &Value) -> Result<Inspected, Error> {
    let none = Value::Null;
    let keys_ok = match a {
        Value::Object(m) => m.keys().all(|k| {
            matches!(
                k.as_str(),
                "verification" | "check" | "challenger" | "seconds" | "approve"
            )
        }),
        _ => false,
    };
    let seconds_ok = keys_ok
        && is_int(py::get(a, "seconds", &none)?)
        && a["seconds"]
            .as_i64()
            .is_some_and(|s| (4..=300).contains(&s));
    require(seconds_ok, "invalid_trial", "")?;
    let run = c.need("verification", &safe(py::get(a, "verification", &none)?)?)?;
    let check = safe(py::get(a, "check", &none)?)?;
    let spec = py::item(&run, "plan")?.clone();
    let choice = py::get(&spec, "execution", &none)?.clone();
    let ok = py::truthy(&choice)
        && py::eq(py::item(&run, "verifier")?, &json!(c.instance))
        && py::item(&run, "passed")? == &json!(true)
        && py::eq(py::item(&run, "state")?, &json!("passed"))
        && !py::truthy(py::get(&run, "reason", &none)?);
    require(ok, "unconfirmed_baseline", "")?;
    let (project, ticket) = execution::current(c, &choice)?;
    let mut observed = Vec::new();
    for r in py::iterate(py::item(&run, "tests")?)? {
        if py::eq(py::item(&r, "rule")?, &json!(check)) {
            observed.push(r);
        }
    }
    let mut commands = Vec::new();
    for s in py::iterate(py::item(&spec, "commands")?)? {
        if py::eq(py::item(&s, "id")?, &json!(check)) {
            commands.push(s);
        }
    }
    let ok = observed.len() == 1 && commands.len() == 1 && confirmed(&observed[0], &commands[0])?;
    require(ok, "unconfirmed_baseline", "")?;
    let (cmd, prior) = (commands.swap_remove(0), observed.swap_remove(0));
    let receipt = py::item(&prior, "execution")?.clone();
    let baseline = py::item(&choice, "selected")?.clone();
    let challenger = py::get(a, "challenger", &none)?.clone();
    let ok =
        !py::eq(&challenger, &baseline) && py::within(py::item(&choice, "eligible")?, &challenger)?;
    require(ok, "incomparable", "")?;
    let artifact = py::item(&receipt, "artifact")?.clone();
    let ok = py::within(py::item(&run, "evidence")?, &artifact)?
        && {
            let fallback = py::item(py::item(&run, "manifest")?, "artifact")?;
            py::eq(&artifact, py::get(&prior, "artifact", fallback)?)
        }
        && py::eq(py::item(&receipt, "provider")?, &baseline)
        && py::eq(py::item(&receipt, "decision")?, &json!(hash(&choice)?))
        && py::eq(py::item(&run, "project")?, py::item(&project, "id")?)
        && {
            let t = ticket.as_ref().ok_or_else(|| Error::raised("TypeError"))?;
            py::eq(py::item(t, "id")?, py::item(&run, "ticket")?)
                && !py::truthy(py::get(t, "hold", &none)?)
                && !py::within(&json!(["cancelled", "rejected"]), py::item(t, "state")?)?
        };
    require(ok, "incomparable", "")?;
    // One source tree gets one vote. Independent tickets or changed release metadata
    // on the same tree cannot inflate the sample size.
    let Value::String(artifact_id) = &artifact else {
        return Err(Error::raised("TypeError"));
    };
    let source = source_files(&c.read_artifact(artifact_id)?)?;
    let case = hash(&source)?;
    let arms = json!([baseline, challenger]);
    let quarter = json!(py::floordiv(a["seconds"].as_i64().unwrap_or_default(), 4));
    let limit = py::item(&choice, "seconds")?;
    // `min(choice["seconds"], quarter)`: the first unless the second is smaller.
    let seconds = if py::lt(&quarter, limit)? {
        quarter
    } else {
        limit.clone()
    };
    let group = hash(&json!([
        c.instance,
        py::item(&project, "id")?,
        py::item(&project, "rev")?,
        py::item(&choice, "policy")?,
        py::item(&choice, "requires")?,
        py::item(&choice, "worker")?,
        py::item(&choice, "registration")?,
        arms,
        cmd,
        seconds,
        py::item(&spec, "inputs")?,
        execution::implementation(c)?,
    ]))?;
    let scope = json!({
        "project": py::item(&project, "id")?, "verification": py::item(&run, "id")?, "check": check,
        "group": group, "case": case, "artifact": artifact, "decision": hash(&choice)?,
        "providers": arms, "seconds": a["seconds"], "per_command": seconds, "pairs": 2,
        "shadow": true,
    });
    Ok(Inspected {
        scope,
        choice,
        project,
        cmd,
        prior,
    })
}

/// `idle(c)`: no pause and no active attempt or running proof.
pub fn idle(c: &Store) -> Result<(), Error> {
    let paused = py::truthy(py::item(&c.need("system", "instance")?, "paused")?);
    require(!paused && !execution::busy(c)?, "busy", "")
}

/// `economy_learn.replay_score` is not in Rust yet; while it is not, `compare` sends an approved
/// trial to Python before it starts (see the module header).
const REPLAY_SCORE_PORTED: bool = false;

/// `economy_learn.replay_score(c, rows)`.
fn replay_score(_c: &mut Store, _rows: &[Value]) -> Result<Value, Error> {
    Err(crate::pending("economy_learn.replay_score"))
}

/// `secrets.randbelow(2)`, from the OS random source as Python's `secrets` reads it.
fn random_bit() -> Result<u8, Error> {
    let mut byte = [0u8; 1];
    std::fs::File::open("/dev/urandom")
        .and_then(|mut f| f.read_exact(&mut byte))
        .map_err(|e| py::os_error(&e))?;
    Ok(byte[0] & 1)
}

/// The exceptions `compare` turns into a stopped trial: `core.Error`, `OSError` and `ValueError`.
fn stops(e: &Error) -> bool {
    py::is_error(e) || py::raised(e, "OSError") || py::raised(e, "ValueError")
}

/// `compare(c, a)`: preview, or run one approved paired case.
pub fn compare(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let found = inspect(c, a)?;
    let scope = found.scope.clone();
    let key = hash(&json!([scope["group"], scope["case"]]))?;
    if a.get("approve").is_none() {
        return Ok(json!({
            "scope": scope, "approve": hash(&scope)?,
            "existing": c.get("execution_trial", &key)?, "executed": false,
        }));
    }
    require(
        py::eq(&a["approve"], &json!(hash(&scope)?)),
        "approval_changed",
        "",
    )?;
    idle(c)?;
    require(
        c.get("execution_trial", &key)?.is_none(),
        "duplicate_case",
        "",
    )?;
    let mut entries = Vec::new();
    for r in c.all("execution_trial")? {
        if py::eq(py::item(&r, "group")?, &scope["group"]) {
            entries.push(r);
        }
    }
    let mut complete = true;
    for r in &entries {
        if !py::eq(py::item(r, "state")?, &json!("complete")) {
            complete = false;
            break;
        }
    }
    require(entries.len() < 64 && complete, "study_closed", "")?;
    if !REPLAY_SCORE_PORTED {
        return Err(crate::pending("economy_learn.replay_score"));
    }
    let start = execution::monotonic();
    let budget = scope["seconds"].as_f64().unwrap_or_default();
    let deadline = start + budget;
    let mut record = py::merge(
        &scope,
        json!({"state": "running", "started": now(), "observations": []}),
    );
    let saved = c.put(
        "execution_trial",
        &key,
        record.as_object().unwrap(),
        Some(0),
    )?;
    // Complete or interrupted, the request consumes this case. Never replay an uncertain dispatch.
    c.checkpoint()?;
    let first = random_bit()?;
    let outcome = trial(c, a, &found, first, deadline, &mut record);
    match outcome {
        Ok(rows) => {
            record["state"] = json!("complete");
            record["rows"] = Value::Array(rows);
        }
        Err(e) if stops(&e) => {
            record["state"] = json!("stopped");
            record["reason"] = json!(if py::is_error(&e) {
                e.code.clone()
            } else {
                "unconfirmed".to_string()
            });
        }
        Err(e) => return Err(e),
    }
    record["elapsed"] = json!(execution::monotonic() - start);
    let rev = saved["rev"].as_i64();
    let result = c.put("execution_trial", &key, record.as_object().unwrap(), rev)?;
    let group = scope["group"].as_str().unwrap_or_default().to_string();
    let ranked = rank(c, &group)?;
    let shadow = c.put("execution_study", &group, ranked.as_object().unwrap(), None)?;
    Ok(json!({"trial": result, "shadow": shadow}))
}

/// The `try` block of `compare`: two repeats of both arms in a random order.
fn trial(
    c: &mut Store,
    a: &Value,
    found: &Inspected,
    first: u8,
    deadline: f64,
    record: &mut Value,
) -> Result<Vec<Value>, Error> {
    let scope = &found.scope;
    let (cmd, prior) = (&found.cmd, &found.prior);
    let mut rows = Vec::new();
    let mut boots: Vec<Value> = Vec::new();
    for repeat in 0u8..2 {
        let mut row = json!({"case": scope["case"], "repeat": repeat,
                             "instrument": "offline_execution", "held_out": false});
        for side in [first ^ repeat, 1 ^ first ^ repeat] {
            idle(c)?;
            execution::current(c, &found.choice)?;
            let provider = py::str(&scope["providers"][usize::from(side)]);
            let limit = scope["per_command"].clone();
            require(execution::monotonic() < deadline, "budget_exhausted", "")?;
            let artifact = scope["artifact"].as_str().unwrap_or_default();
            let path = c.home.join("artifacts").join(artifact);
            c.unlock()?;
            let test = (|| {
                let spec = json!({"execution": found.choice});
                let policy = py::item(&found.project, "policy")?;
                let budget = limit.as_f64().ok_or_else(|| Error::raised("TypeError"))?;
                let study = execution::Study {
                    provider,
                    deadline: deadline.min(execution::monotonic() + budget),
                };
                execution::run(c, &spec, &path, policy, cmd, Some(&study))
            })();
            c.lock()?;
            let test = test?;
            let seen = py::item(&test, "execution")?.clone();
            let observation = py::merge(
                &seen,
                json!({"state": py::item(&test, "state")?, "repeat": repeat}),
            );
            record["observations"]
                .as_array_mut()
                .ok_or_else(|| Error::raised("AttributeError"))?
                .push(observation);
            let ok = confirmed(&test, cmd)?
                && py::eq(py::item(&seen, "artifact")?, &scope["artifact"])
                && py::eq(py::item(prior, "adapter")?, py::item(&test, "adapter")?)
                && py::eq(
                    py::item(prior, "test_digest")?,
                    py::item(&test, "test_digest")?,
                )
                && py::eq(py::item(&test, "controls")?, py::item(prior, "controls")?);
            require(ok, "regression", "")?;
            if py::within(&seen, &json!("guest"))? {
                for field in ["boot", "daemon"] {
                    let ident = py::item(py::item(&seen, "guest")?, field)?.clone();
                    py::hashable(&ident)?;
                    require(
                        !boots.iter().any(|b| py::eq(b, &ident)),
                        "unclean_guest",
                        "",
                    )?;
                    boots.push(ident);
                }
            }
            let elapsed = py::item(&seen, "elapsed")?.clone();
            row[["old", "new"][usize::from(side)]] = json!({
                "accepted": true, "regression": false, "guardrails": true, "inputs": scope["case"],
                "budget": limit, "attempts": [elapsed],
            });
        }
        rows.push(row);
    }
    idle(c)?;
    let again = inspect(c, a)?;
    require(
        py::eq(&again.scope, scope) && execution::monotonic() <= deadline,
        "superseded",
        "",
    )?;
    Ok(rows)
}

/// `rank(c, group)`: the shadow verdict for one study group.
pub fn rank(c: &mut Store, group: &str) -> Result<Value, Error> {
    let mut cases = Vec::new();
    for r in c.all("execution_trial")? {
        if py::eq(py::item(&r, "group")?, &json!(group)) {
            cases.push(r);
        }
    }
    require(!cases.is_empty(), "missing", "")?;
    let mut verdict = json!({"group": group, "live": false, "held_out": false, "preferred": null,
                             "metric": "worker_seconds_per_accepted_check"});
    for r in &cases {
        if !py::eq(py::item(r, "state")?, &json!("complete")) {
            return Ok(py::merge(&verdict, json!({"verdict": "blocked"})));
        }
    }
    let mut rows = Vec::new();
    for case in &cases {
        rows.extend(py::iterate(py::item(case, "rows")?)?);
    }
    let score = replay_score(c, &rows)?;
    if py::eq(py::item(&score, "verdict")?, &json!("accepted")) {
        let providers = py::item(&cases[0], "providers")?;
        verdict["preferred"] = match providers {
            Value::Array(items) => items
                .get(1)
                .cloned()
                .ok_or_else(|| Error::raised("IndexError"))?,
            _ => return Err(Error::new(FALLBACK, "providers that are not a list")),
        };
    }
    Ok(py::merge(&verdict, score))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// `confirmed` against Python 3.14 (`tests/vectors/execution_study.py`).
    #[test]
    fn confirmed_matches_python() {
        let vectors = include_str!("../../tests/vectors/execution_study.json");
        let cases: Vec<Value> = serde_json::from_str(vectors).unwrap();
        assert!(cases.len() >= 200);
        for case in cases {
            let shown = match confirmed(&case["result"], &case["check"]) {
                Ok(v) => json!({"ok": v}),
                Err(e) => match e.exception {
                    Some(name) => json!({"exception": name}),
                    None => json!({"error": e.code}),
                },
            };
            assert_eq!(shown, case["expect"], "{case}");
        }
    }
}
