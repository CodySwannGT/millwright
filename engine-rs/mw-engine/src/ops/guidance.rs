//! `engine/guidance.py`: read-only rule discovery and measured context costs, separate from
//! enforcement. Helpers only (no operations of its own): `quality.handle` serves `guidance.audit`
//! through `audit`, `quality_git.inspect_snapshot` calls `inspect`, and `economy_learn` reads
//! `shared`.
//!
//! Calls into modules not in Rust yet are `pending`: `knowledge.mandate` and `quality.portfolio`
//! (both in `audit`, after its argument checks).
//!
//! `maintenance` sorts lessons by `due` as Python's `sorted` does; like `economy_trials.due` it
//! raises TypeError when two neighbouring keys cannot be ordered, which is where Python's sort
//! raises for every mix of scalar types.

use super::{economy_trials, embedded, friction, guidance_facts, guidance_patterns, quality_git};
use crate::py;
use crate::pylib::text;
use mw_core::{digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, now, require};
use serde_json::{Map, Value, json};

fn at<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::value::getitem(v, key)
}

/// `d.get(key, default)` (AttributeError unless `d` is a dict).
fn get(v: &Value, key: &str, default: Value) -> Result<Value, Error> {
    Ok(py::get_opt(v, key)?.cloned().unwrap_or(default))
}

fn dig(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// `s.encode()` hashed: AttributeError unless `s` is a str.
fn text_digest(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => Ok(sha256_hex(s.as_bytes())),
        _ => Err(Error::raised("AttributeError")),
    }
}

/// An item `sum()` can add (TypeError otherwise), checked where Python's generator reaches it.
fn summable(v: Value) -> Result<Value, Error> {
    match v {
        Value::Number(_) | Value::Bool(_) => Ok(v),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `counter[key] += 1` on a `Counter` kept as an insertion-ordered dict.
fn bump(counter: &mut Map<String, Value>, key: &str, by: &Value) -> Result<(), Error> {
    let current = counter.get(key).cloned().unwrap_or(json!(0));
    let next = py::add(&current, by)?;
    counter.insert(key.to_string(), next);
    Ok(())
}

/// `Path(path).name.lower()` is not one of the instruction files read first.
fn priority(path: &str) -> bool {
    let name = path
        .split('/')
        .rfind(|p| !p.is_empty() && *p != ".")
        .unwrap_or("");
    !matches!(
        text::lower(name).as_str(),
        "agents.md" | "claude.md" | "skill.md"
    )
}

/// `inspect(files)`: use only decoded, bounded text. Degradation must be visible on a partial tree.
pub fn inspect(files: &[(String, Vec<u8>)]) -> Result<Value, Error> {
    let mut text: Map<String, Value> = Map::new();
    let mut omitted: Map<String, Value> = Map::new();
    let mut remaining: usize = 32 << 20;
    // `sorted(files, key=priority)`: stable, instruction files first, otherwise in dict order.
    let mut order: Vec<&(String, Vec<u8>)> = files.iter().collect();
    order.sort_by_key(|(path, _)| priority(path));
    for (path, data) in order {
        if data.len() > 1 << 20 || data.len() > remaining || text.len() >= 10000 {
            bump(&mut omitted, "size_or_count", &json!(1))?;
            continue;
        }
        match std::str::from_utf8(data) {
            Ok(s) => {
                text.insert(path.clone(), json!(s));
            }
            Err(_) => {
                bump(&mut omitted, "encoding", &json!(1))?;
                continue;
            }
        }
        remaining -= data.len();
    }
    let mut results: Vec<Value> = Vec::new();
    let mut documentation: Map<String, Value> = Map::new();
    let mut counts: Map<String, Value> = Map::new();
    // Neither Rust scanner raises: Python's `except` for a malformed declaration never applies.
    let facts = guidance_facts::scan(&text, &mut documentation);
    let patterns = guidance_patterns::scan(&text);
    for rows in [facts, patterns] {
        for row in rows {
            let code = at(&row, "code")?
                .as_str()
                .ok_or_else(|| Error::raised("TypeError"))?
                .to_string();
            bump(&mut counts, &code, &json!(1))?;
            if results.len() < 200 {
                results.push(row);
            }
        }
    }
    let total = py::sum(counts.values())?;
    let truncated = py::sub(&total, &json!(results.len()))?;
    let summary = json!({
        "documentation": documentation, "advisory": true, "scanned": text.len(),
        "omitted": omitted, "counts": counts, "truncated": truncated,
    });
    Ok(json!({"summary": summary, "findings": results}))
}

/// `shared(c)`: only these platform-owned supplements can be selected. The mandate and repository
/// instructions are outside the lesson lifecycle.
pub fn shared(c: &Store) -> Result<Value, Error> {
    let path = c.root.join("docs/optional-guidance.json");
    let bytes = std::fs::read(&path).map_err(|e| py::value::os_error(&e))?;
    py::json::loads(&bytes).map_err(|e| match e {
        py::json::Loads::Invalid(name) => Error::raised(name),
        py::json::Loads::Unrepresentable => {
            Error::new(FALLBACK, "optional guidance outside Rust's exact range")
        }
    })
}

/// `any(economy_trials.covers(c, s, at) for s in linked)`.
fn any_covers(c: &Store, linked: &[&Value], at: i64) -> Result<bool, Error> {
    for s in linked {
        if py::truthy(&economy_trials::covers(c, s, at)?) {
            return Ok(true);
        }
    }
    Ok(false)
}

/// `sorted(items, key=lambda x: x[key])`: every key first (KeyError), then the comparisons.
fn sorted_by(items: Vec<Value>, key: &str) -> Result<Vec<Value>, Error> {
    let keys: Vec<Value> = items
        .iter()
        .map(|x| at(x, key).cloned())
        .collect::<Result<_, _>>()?;
    for pair in keys.windows(2) {
        py::ordering(&pair[1], &pair[0])?;
    }
    let mut pairs: Vec<(Value, Value)> = keys.into_iter().zip(items).collect();
    py::sort_by_key(&mut pairs, |(k, _)| k.clone());
    Ok(pairs.into_iter().map(|(_, v)| v).collect())
}

pub fn maintenance(c: &Store, project: &Value) -> Result<Value, Error> {
    let mut suites = Vec::new();
    for s in c.all("suite")? {
        if py::eq(at(&s, "project")?, project) && py::eq(at(&s, "kind")?, &json!("guidance")) {
            suites.push(s);
        }
    }
    let at_time = now();
    let mut lessons = Vec::new();
    for l in c.all("lesson")? {
        if py::eq(at(&l, "project")?, project) {
            lessons.push(l);
        }
    }
    let ordered = sorted_by(lessons.clone(), "due")?;
    let mut rows = Vec::new();
    for lesson in ordered.iter().take(128) {
        let mut linked = Vec::new();
        for s in &suites {
            if py::eq(at(s, "lesson")?, at(lesson, "id")?) {
                linked.push(s);
            }
        }
        let covered = any_covers(c, &linked, at_time)?;
        let mut row = Map::new();
        row.insert("id".into(), at(lesson, "id")?.clone());
        row.insert("shared".into(), get(lesson, "shared", Value::Null)?);
        row.insert("active".into(), at(lesson, "active")?.clone());
        row.insert(
            "instruction_sha256".into(),
            json!(text_digest(at(lesson, "instruction")?)?),
        );
        row.insert("due".into(), at(lesson, "due")?.clone());
        row.insert("registered".into(), json!(covered));
        row.insert(
            "last_review".into(),
            get(lesson, "last_review", Value::Null)?,
        );
        row.insert("pending".into(), get(lesson, "review", Value::Null)?);
        row.insert("decision".into(), get(lesson, "decision", Value::Null)?);
        row.insert("deliveries".into(), at(lesson, "deliveries")?.clone());
        row.insert("acknowledged".into(), at(lesson, "acknowledged")?.clone());
        row.insert(
            "review_seconds".into(),
            get(lesson, "review_seconds", json!(0))?,
        );
        row.insert("delivered_bytes".into(), at(lesson, "bytes")?.clone());
        let assessment = get(lesson, "assessment", json!({}))?;
        row.insert(
            "measured_gain".into(),
            get(&assessment, "relative_gain", Value::Null)?,
        );
        rows.push(Value::Object(row));
    }
    let catalog = shared(c)?;
    let Value::Object(catalog) = catalog else {
        return Err(Error::raised("AttributeError"));
    };
    let mut hashes = Map::new();
    for (k, v) in &catalog {
        hashes.insert(k.clone(), json!(text_digest(v)?));
    }
    let mut recurring = Vec::new();
    for s in &suites {
        let r = get(s, "recurring", json!(false))?;
        recurring.push(summable(if py::truthy(&r) {
            economy_trials::covers(c, s, at_time)?
        } else {
            r
        })?);
    }
    Ok(json!({
        "shared": hashes, "lessons": rows, "omitted": lessons.len() - rows.len(),
        "suites": suites.len(), "recurring": py::sum(recurring.iter())?,
    }))
}

/// `observations(c, project)`: count receipts separately from worker acknowledgement and causal
/// evidence.
pub fn observations(c: &Store, project: &Value) -> Result<Value, Error> {
    let mut lessons = Vec::new();
    for x in c.all("lesson")? {
        if py::eq(at(&x, "project")?, project) {
            lessons.push(x);
        }
    }
    let mut reservations = Vec::new();
    for r in c.all("reservation")? {
        if py::eq(at(&r, "project")?, project) {
            reservations.push(r);
        }
    }
    let mut budgets: Vec<Value> = Vec::new();
    let mut selection: Map<String, Value> = Map::new();
    for r in &reservations {
        let attempt = py::context_get(c, "attempt", at(r, "id")?)?.unwrap_or(json!({}));
        let launch = get(&attempt, "launch_budget", Value::Null)?;
        let budget = if py::truthy(&launch) {
            launch
        } else {
            get(&attempt, "transfer_budget", Value::Null)?
        };
        let plan = get(&attempt, "guidance_selection", Value::Null)?;
        if py::truthy(&plan) && py::truthy(&get(&attempt, "launched", Value::Null)?) {
            let mode = at(&plan, "mode")?;
            let Value::String(name) = mode else {
                return Err(Error::raised("TypeError"));
            };
            bump(&mut selection, &format!("{name}_launches"), &json!(1))?;
            let omitted = py::sub(at(&plan, "matched")?, at(&plan, "proposed")?)?;
            let saved = py::sub(at(&plan, "eligible_bytes")?, at(&plan, "proposed_bytes")?)?;
            let shadow = name == "shadow";
            let key = if shadow {
                "shadow_would_omit"
            } else {
                "bounded_omitted"
            };
            bump(&mut selection, key, &omitted)?;
            let key = if shadow {
                "shadow_would_save_bytes"
            } else {
                "bounded_saved_bytes"
            };
            bump(&mut selection, key, &saved)?;
        }
        if py::truthy(&budget) {
            budgets.push(budget);
        }
    }
    let at_time = json!(now());
    let mut shortened = Vec::new();
    for b in &budgets {
        let requested = get(b, "requested", Value::Null)?;
        if !requested.is_object() {
            continue;
        }
        let seconds = get(&requested, "seconds", Value::Null)?;
        if !(seconds.is_number()) {
            continue;
        }
        let lease = py::sub(at(b, "expires")?, at(b, "started_at")?)?;
        shortened.push(json!(py::lt(&lease, at(&requested, "seconds")?)?));
    }
    let mut active_due = Vec::new();
    for x in &lessons {
        let active = at(x, "active")?;
        active_due.push(summable(if py::truthy(active) {
            json!(py::le(at(x, "due")?, &at_time)?)
        } else {
            active.clone()
        })?);
    }
    let total = |key: &str| -> Result<Value, Error> {
        let values: Vec<Value> = lessons
            .iter()
            .map(|x| summable(get(x, key, json!(0))?))
            .collect::<Result<_, _>>()?;
        py::sum(values.iter())
    };
    Ok(json!({
        "selection": selection, "attempts": reservations.len(),
        "attempts_with_budget_signal": budgets.len(),
        "shortened_leases": py::sum(shortened.iter())?,
        "optional_lessons": lessons.len(),
        "active_due": py::sum(active_due.iter())?,
        "deliveries": total("deliveries")?,
        "acknowledged": total("acknowledged")?,
        "delivered_bytes": total("bytes")?,
        "review_seconds": total("review_seconds")?,
    }))
}

// ---- Calls into modules that are not in Rust yet.

/// `delivery.heads(project)`.
fn heads(project: &Value) -> Result<Map<String, Value>, Error> {
    match super::delivery::heads(project)? {
        Value::Object(m) => Ok(m),
        _ => unreachable!("heads returns a dict"),
    }
}

/// `knowledge.mandate(c)`.
fn mandate(c: &Store) -> Result<String, Error> {
    super::knowledge::mandate(c)
}

/// `quality.portfolio(c, project)`.
fn quality_portfolio(_c: &mut Store, _project: &Value) -> Result<Value, Error> {
    Err(crate::pending("quality.portfolio"))
}

/// `bytes.strip()`.
fn strip_bytes(b: &[u8]) -> &[u8] {
    let space = |c: &u8| matches!(c, b' ' | b'\t' | b'\n' | b'\r' | b'\x0b' | b'\x0c');
    let start = b.iter().position(|c| !space(c)).unwrap_or(b.len());
    let end = b.iter().rposition(|c| !space(c)).map_or(start, |i| i + 1);
    &b[start..end]
}

fn engine_digest(c: &Store, name: &str) -> Result<String, Error> {
    let bytes =
        std::fs::read(c.root.join("engine").join(name)).map_err(|e| py::value::os_error(&e))?;
    Ok(sha256_hex(&bytes))
}

/// `audit(c, args)`: re-evaluate fresh mirror heads and current analyzers even after an upgrade.
pub fn audit(c: &mut Store, args: &Value) -> Result<Value, Error> {
    let keys = py::iterate(args)?;
    require(
        keys.len() == 1 && keys[0] == json!("project"),
        "project_required",
        "",
    )?;
    let project = c.need_value("project", at(args, "project")?)?;
    let pins = heads(&project)?;
    let intake = c.need_value("quality_intake", at(&project, "id")?)?;
    let mut repos = Map::new();
    let charter = mandate(c)?.into_bytes();
    for (name, revision) in &pins {
        let mirror = py::value::getitem(at(&project, "mirrors")?, name)?;
        let Value::String(mirror) = mirror else {
            return Err(Error::raised("TypeError"));
        };
        let Value::String(revision) = revision else {
            return Err(Error::raised("TypeError"));
        };
        let assets = get(&project, "preserved_assets", json!({}))?;
        let preserved = get(&assets, name, Value::Null)?;
        let preserved = match &preserved {
            Value::Null => None,
            Value::Object(m) => Some(m),
            _ => return Err(Error::new(FALLBACK, "preserved assets of another type")),
        };
        let (_, files, skipped) = quality_git::snapshot(mirror, revision, None, preserved)?;
        let mut report = match inspect(&files)? {
            Value::Object(m) => m,
            _ => Map::new(),
        };
        report.insert("skipped".into(), json!(skipped.len()));
        let tree: embedded::Files = files.iter().cloned().collect();
        report.insert("embedded".into(), embedded::inspect(&tree, &c.root)?);
        if py::truthy(at(&project, "managed")?) {
            // Compare the bootstrap file only for projects created by this factory.
            // A deliberate local customization can be correct.
            let agents = files
                .iter()
                .find(|(p, _)| p == "AGENTS.md")
                .map_or(&[][..], |(_, b)| b.as_slice());
            report.insert(
                "matches_current_mandate".into(),
                json!(strip_bytes(agents) == charter.as_slice()),
            );
        }
        repos.insert(name.clone(), Value::Object(report));
    }
    let analyzers = vec![
        json!(engine_digest(c, "guidance.py")?),
        json!(engine_digest(c, "guidance_facts.py")?),
        json!(engine_digest(c, "guidance_patterns.py")?),
    ];
    let id = at(&project, "id")?.clone();
    let mut out = Map::new();
    out.insert("schema".into(), json!(1));
    out.insert("project".into(), id.clone());
    out.insert("advisory".into(), json!(true));
    out.insert("pins".into(), Value::Object(pins.clone()));
    out.insert("intake_pins".into(), at(&intake, "pins")?.clone());
    out.insert("gaps".into(), get(&project, "gaps", json!({}))?);
    out.insert("repositories".into(), Value::Object(repos));
    out.insert("analyzer".into(), json!(dig(&Value::Array(analyzers))?));
    out.insert("mandate_sha256".into(), json!(sha256_hex(&charter)));
    out.insert("observed".into(), observations(c, &id)?);
    out.insert("mandate_bytes".into(), json!(charter.len()));
    out.insert("maintenance".into(), maintenance(c, &id)?);
    out.insert("quality".into(), quality_portfolio(c, &project)?);
    let project_id = id
        .as_str()
        .ok_or_else(|| Error::new(FALLBACK, "non-text project id"))?;
    out.insert("friction".into(), friction::report(c, project_id)?);
    out.insert(
        "limits".into(),
        json!(
            "Static leads and recorded usage only. No verdict on necessity, authority or benefit."
        ),
    );
    Ok(Value::Object(out))
}
