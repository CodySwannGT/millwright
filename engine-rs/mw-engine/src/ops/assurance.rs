//! Port of `engine/assurance.py`: the client quality policy (which checks block a release), the
//! debt ledger of deferred checks, and periodic verification against deployed releases.
//!
//! Calls that are not in Rust yet are `pending(...)` where they occur; requests that would reach
//! one after a measurement or a check go to Python before their first write.
//! `check.periodic` commits between steps, so a request whose traces would run a check goes to
//! Python before its first write (`measures`), never after a commit.

use super::Owner;
use crate::py::{self, fnmatch, value};
use crate::pylib::{printable::isprintable, text};
use mw_store::{Error, FALLBACK, Store, now, require, uid};
use serde_json::{Map, Value, json};
use std::cmp::Ordering;

pub const OWNER: Owner = Owner {
    module: "assurance",
    ops: &[
        "check.predict",
        "check.calibration",
        "assurance.plan",
        "assurance.configure",
        "check.debt",
        "check.periodic",
    ],
    calls: &[],
    handle,
};

pub const SEVERITY: [&str; 4] = ["none", "low", "medium", "high"];
pub const MODES: [&str; 3] = ["blocking", "periodic", "post_deploy"];
pub const PENALTY: f64 = 0.3;
pub const FLOOR: f64 = 0.5;
pub const MAX_RUNS: usize = 12;
pub const DEFAULT_CADENCE: i64 = 86400;

/// Hard-to-undo changes always block. Lowercase globs match lowercased "repo/path".
pub const CLASSES: &[(&str, &[&str])] = &[
    (
        "migration",
        &[
            "*migrat*",
            "*alembic*",
            "*.sql",
            "*/db/schema*",
            "*schema.prisma",
            "*/schema.rb",
            "*/db/changelog*",
            "*changelog*.xml",
            "*changelog*.yaml",
            "*changelog*.yml",
        ],
    ),
    (
        "auth",
        &[
            "*auth*",
            "*permission*",
            "*/rbac/*",
            "*/acl/*",
            "*/roles/*",
            "*login*",
            "*session*",
            "*sso*",
            "*password*",
            "*passwd*",
            "*token*",
            "*jwt*",
            "*mfa*",
            "*otp*",
            "*2fa*",
        ],
    ),
    (
        "payments",
        &[
            "*payment*",
            "*billing*",
            "*checkout*",
            "*stripe*",
            "*invoice*",
            "*refund*",
            "*subscription*",
        ],
    ),
    (
        "secrets",
        &[
            "*secret*",
            "*credential*",
            "*.env",
            "*.env.*",
            "*/.env*",
            "*.pem",
            "*.key",
            "*.p12",
            "*.pfx",
            "*vault*",
            "*/keys/*",
        ],
    ),
    (
        "customer_sends",
        &[
            "*email*",
            "*mailer*",
            "*/mail/*",
            "*notif*",
            "*sms*",
            "*newsletter*",
            "*webhook*",
        ],
    ),
    (
        "deletion",
        &[
            "*delete*",
            "*remove*",
            "*drop*",
            "*purge*",
            "*retention*",
            "*erase*",
            "*destroy*",
            "*gdpr*",
        ],
    ),
];

const FIELDS: [&str; 8] = [
    "tier",
    "max_unverified_severity",
    "rollback_objective_seconds",
    "first_exposure_percent",
    "obligations",
    "deferral",
    "placement",
    "classes",
];
const EXPOSING: [&str; 4] = ["canary", "paused", "active", "retired"];
pub const KEYED: [&str; 3] = ["settings", "deferred", "blocking"];
pub const PENDING: [&str; 4] = ["installing", "canary", "paused", "withdrawing"];

/// `PRESETS[tier]`, in Python's key order.
fn preset(tier: &str) -> Option<Value> {
    Some(match tier {
        "prototype" => {
            json!({"max_unverified_severity": "medium", "rollback_objective_seconds": 3600,
            "first_exposure_percent": 100, "obligations": [], "deferral": {"days": 14, "deploys": 50}})
        }
        "standard" => json!({"max_unverified_severity": "low", "rollback_objective_seconds": 900,
            "first_exposure_percent": 25, "obligations": [], "deferral": {"days": 7, "deploys": 20}}),
        "regulated" => json!({"max_unverified_severity": "none", "rollback_objective_seconds": 300,
            "first_exposure_percent": 5, "obligations": [], "deferral": {"days": 0, "deploys": 0}}),
        _ => return None,
    })
}

// ---- Python value helpers ---------------------------------------------------------------------

fn raised(name: &str) -> Error {
    Error::raised(name)
}

fn invalid(message: &str) -> Error {
    Error::new("invalid_assurance", message)
}

fn dig(v: &Value) -> Result<String, Error> {
    mw_core::digest(v).map_err(|_| raised("ValueError"))
}

/// `d[key]`.
fn at<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    value::getitem(d, key)
}

/// `d.get(key)`.
fn get<'a>(d: &'a Value, key: &str) -> Result<Option<&'a Value>, Error> {
    match d {
        Value::Object(m) => Ok(m.get(key)),
        _ => Err(raised("AttributeError")),
    }
}

/// `d.get(key, default)`.
fn get_or(d: &Value, key: &str, default: Value) -> Result<Value, Error> {
    Ok(get(d, key)?.cloned().unwrap_or(default))
}

/// `d.get(key)` as a value, `None` when missing.
fn get_none(d: &Value, key: &str) -> Result<Value, Error> {
    get_or(d, key, Value::Null)
}

/// `x or {}`.
fn or_empty(v: &Value) -> Value {
    if py::truthy(v) { v.clone() } else { json!({}) }
}

/// `type(v) is int`.
fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

/// `list(v)` for iteration.
fn iterate(v: &Value) -> Result<Vec<Value>, Error> {
    match v {
        Value::Array(a) => Ok(a.clone()),
        Value::Object(m) => Ok(m.keys().map(|k| json!(k)).collect()),
        Value::String(s) => Ok(s.chars().map(|c| json!(c.to_string())).collect()),
        _ => Err(raised("TypeError")),
    }
}

/// `item in container` for a list, dict or string, raising as Python does.
fn within(container: &Value, item: &Value) -> Result<bool, Error> {
    match container {
        Value::Object(m) => {
            value::hashable(item)?;
            Ok(item.as_str().is_some_and(|k| m.contains_key(k)))
        }
        Value::Array(a) => Ok(a.iter().any(|x| py::eq(x, item))),
        Value::String(s) => match item {
            Value::String(sub) => Ok(s.contains(sub.as_str())),
            _ => Err(raised("TypeError")),
        },
        _ => Err(raised("TypeError")),
    }
}

/// `x in d` for a dict with string keys.
fn has_key(m: &Map<String, Value>, x: &Value) -> Result<bool, Error> {
    value::hashable(x)?;
    Ok(x.as_str().is_some_and(|k| m.contains_key(k)))
}

/// `x in ("a", "b")`.
fn one_of(x: &Value, names: &[&str]) -> bool {
    x.as_str().is_some_and(|s| names.contains(&s))
}

/// Distinct values of hashable items, as a Python set (first occurrence kept).
fn set_of(items: impl IntoIterator<Item = Value>) -> Result<Vec<Value>, Error> {
    let mut out: Vec<Value> = Vec::new();
    for x in items {
        if !value::member(&out, &x)? {
            out.push(x);
        }
    }
    Ok(out)
}

/// `sorted(strings)`; values Rust cannot order like Python go to Python.
fn sorted_strings(items: &[Value]) -> Result<Vec<Value>, Error> {
    if !items.iter().all(Value::is_string) {
        return Err(Error::new(FALLBACK, "non-text keys to sort"));
    }
    let mut out = items.to_vec();
    out.sort_by(|a, b| a.as_str().cmp(&b.as_str()));
    Ok(out)
}

/// `sorted(items, key=...)` with keys computed first.
fn sorted_by(
    items: Vec<Value>,
    key: impl Fn(&Value) -> Result<Value, Error>,
) -> Result<Vec<Value>, Error> {
    let mut keyed = Vec::with_capacity(items.len());
    for x in items {
        keyed.push((key(&x)?, x));
    }
    for w in keyed.windows(2) {
        py::cmp(&w[0].0, &w[1].0).ok_or_else(|| raised("TypeError"))?;
    }
    keyed.sort_by(|a, b| py::cmp(&a.0, &b.0).unwrap_or(Ordering::Equal));
    Ok(keyed.into_iter().map(|(_, x)| x).collect())
}

/// `a < b`, raising TypeError where Python cannot order the values.
fn less(a: &Value, b: &Value) -> Result<bool, Error> {
    Ok(py::cmp(a, b).ok_or_else(|| raised("TypeError"))? == Ordering::Less)
}

/// `seq[i]` for a list.
fn index(seq: &Value, i: &Value) -> Result<Value, Error> {
    let Value::Array(items) = seq else {
        return match seq {
            Value::Object(_) => Err(raised("KeyError")),
            Value::String(_) => Err(Error::new(FALLBACK, "string subscript")),
            _ => Err(raised("TypeError")),
        };
    };
    let n = match i {
        Value::Bool(b) => i64::from(*b),
        Value::Number(n) => n.as_i64().ok_or_else(|| raised("TypeError"))?,
        _ => return Err(raised("TypeError")),
    };
    let len = items.len() as i64;
    let k = if n < 0 { n + len } else { n };
    if k < 0 || k >= len {
        return Err(raised("IndexError"));
    }
    Ok(items[k as usize].clone())
}

/// An error a Python `except (...)` with these classes would catch. Fallbacks never are.
fn caught(e: &Error, core: bool, names: &[&str]) -> bool {
    if e.code == FALLBACK {
        return false;
    }
    match &e.exception {
        None => core,
        Some(name) => names.contains(&name.as_str()),
    }
}

const OS_ERRORS: &[&str] = &[
    "OSError",
    "FileNotFoundError",
    "PermissionError",
    "FileExistsError",
    "NotADirectoryError",
    "IsADirectoryError",
    "BlockingIOError",
    "InterruptedError",
    "TimeoutError",
];

fn put(
    c: &Store,
    kind: &str,
    id: &Value,
    data: &Value,
    expected: Option<&Value>,
) -> Result<Value, Error> {
    let id = mw_store::id_text(id)?.ok_or_else(|| Error::new(FALLBACK, "null record key"))?;
    let Value::Object(m) = data else {
        return Err(raised("TypeError"));
    };
    let expected = match expected {
        None => None,
        Some(v) => Some(
            v.as_i64()
                .ok_or_else(|| Error::new(FALLBACK, "non-integer revision"))?,
        ),
    };
    c.put(kind, &id, m, expected)
}

fn get_record(c: &Store, kind: &str, id: &Value) -> Result<Option<Value>, Error> {
    c.get_value(kind, id)
}

/// `c.get(kind, id, {})`.
fn get_record_or_empty(c: &Store, kind: &str, id: &Value) -> Result<Value, Error> {
    Ok(c.get_value(kind, id)?.unwrap_or_else(|| json!({})))
}

// ---- Calls into modules that are not in Rust yet -------------------------------------------------

/// `delivery_rollout.enabled(policy)`.
fn rollout_enabled(policy: &Value) -> Result<bool, Error> {
    super::delivery_rollout::enabled(policy)
}

/// `delivery_rollout.CONTROL`.
const CONTROL: &str = super::delivery_rollout::CONTROL;

/// `delivery_baseline.run_at(c, p, pins, checks)`: runs checks in containers.
fn run_at(c: &mut Store, p: &Value, pins: &Value, checks: &[Value]) -> Result<Vec<Value>, Error> {
    super::delivery_baseline::run_at(c, p, pins, checks)
}

/// `work.submit(c, a, incident=...)`.
fn work_submit(c: &mut Store, a: &Value, incident: &Value) -> Result<Value, Error> {
    super::work::submit(
        c,
        a,
        &super::work::Submit {
            incident: incident.clone(),
            ..Default::default()
        },
    )
}

// ---- Policy -----------------------------------------------------------------------------------

/// `implementation()`: the digest of this module's Python source, as `Path(__file__).read_bytes()`.
pub fn implementation(c: &Store) -> Result<String, Error> {
    let bytes =
        std::fs::read(c.root.join("engine/assurance.py")).map_err(|e| value::os_error(&e))?;
    Ok(mw_core::sha256_hex(&bytes))
}

/// `local_checks(policy)`: registered checks by id, plus the built-in product check.
pub fn local_checks(policy: &Value) -> Result<Map<String, Value>, Error> {
    let checks = get_or(policy, "checks", json!([]))?;
    let mut found = Map::new();
    for x in iterate(&checks)? {
        if let Value::Object(m) = &x
            && let Some(id) = m.get("id")
        {
            match id {
                Value::String(s) => {
                    found.insert(s.clone(), x.clone());
                }
                Value::Array(_) | Value::Object(_) => return Err(raised("TypeError")),
                _ => return Err(Error::new(FALLBACK, "non-text check id")),
            }
        }
    }
    if py::truthy(&get_none(policy, "product")?) && !found.contains_key("product") {
        found.insert("product".into(), json!({"id": "product", "builtin": true}));
    }
    Ok(found)
}

/// `_text(value, limit)`.
fn text_ok(v: &Value, limit: usize) -> bool {
    match v {
        Value::String(s) => !text::strip(s).is_empty() && isprintable(s) && py::len(s) <= limit,
        _ => false,
    }
}

/// `effective(settings)`: preset defaults overridden by explicit fields.
pub fn effective(settings: &Value) -> Result<Value, Error> {
    shape(settings)?;
    let tier = get_or(settings, "tier", json!("standard"))?;
    let tier = tier.as_str().unwrap_or("standard").to_string();
    let mut out = preset(&tier).ok_or_else(|| raised("KeyError"))?;
    out["tier"] = json!(tier);
    for key in [
        "max_unverified_severity",
        "rollback_objective_seconds",
        "first_exposure_percent",
        "obligations",
    ] {
        if let Some(v) = settings.get(key) {
            out[key] = v.clone();
        }
    }
    let deferral = get_or(settings, "deferral", json!({}))?;
    out["deferral"] = py::merge(&out["deferral"], deferral);
    out["placement"] = get_or(settings, "placement", json!({}))?;
    let mut classes = Map::new();
    for (name, globs) in CLASSES {
        classes.insert((*name).into(), json!(globs));
    }
    if let Some(Value::Object(extra)) = settings.get("classes") {
        for (name, globs) in extra {
            let mut all: Vec<String> = classes
                .get(name)
                .and_then(Value::as_array)
                .map(|a| {
                    a.iter()
                        .filter_map(|g| g.as_str().map(String::from))
                        .collect()
                })
                .unwrap_or_default();
            for g in globs.as_array().into_iter().flatten() {
                all.push(text::lower(g.as_str().unwrap_or_default()));
            }
            all.sort();
            all.dedup();
            classes.insert(name.clone(), json!(all));
        }
    }
    out["classes"] = Value::Object(classes);
    Ok(out)
}

/// `_shape(settings)`.
fn shape(settings: &Value) -> Result<(), Error> {
    let m = match settings {
        Value::Object(m) if m.keys().all(|k| FIELDS.contains(&k.as_str())) => m,
        _ => return Err(invalid("unknown field")),
    };
    let tier = m.get("tier").cloned().unwrap_or(json!("standard"));
    value::hashable(&tier)?;
    require(
        tier.as_str().is_some_and(|t| preset(t).is_some()),
        "invalid_assurance",
        "tier",
    )?;
    let severity = m
        .get("max_unverified_severity")
        .cloned()
        .unwrap_or(json!("none"));
    require(
        one_of(&severity, &SEVERITY),
        "invalid_assurance",
        "max_unverified_severity",
    )?;
    for (key, low, high) in [
        ("rollback_objective_seconds", 1, 7 * 86400),
        ("first_exposure_percent", 1, 100),
    ] {
        if let Some(v) = m.get(key) {
            let ok = is_int(v) && v.as_i64().is_some_and(|n| low <= n && n <= high);
            require(ok, "invalid_assurance", key)?;
        }
    }
    let ok = match m.get("obligations") {
        None => true,
        Some(Value::Array(items)) => {
            items.len() <= 32 && items.iter().all(|x| text_ok(x, 200)) && {
                let mut seen: Vec<&str> = items.iter().filter_map(Value::as_str).collect();
                seen.sort();
                seen.dedup();
                seen.len() == items.len()
            }
        }
        Some(_) => false,
    };
    require(ok, "invalid_assurance", "obligations")?;
    let ok = match m.get("deferral") {
        None => true,
        Some(Value::Object(d)) => {
            d.keys().all(|k| k == "days" || k == "deploys")
                && d.values().all(is_int)
                && in_range(d.get("days"), 90)
                && in_range(d.get("deploys"), 1000)
        }
        Some(_) => false,
    };
    require(ok, "invalid_assurance", "deferral")?;
    let empty = Map::new();
    let placement = match m.get("placement") {
        None => &empty,
        Some(Value::Object(p)) if p.len() <= 256 => p,
        Some(_) => return Err(invalid("placement")),
    };
    for (check, item) in placement {
        let ok = text_ok(&json!(check), 100)
            && match item {
                Value::Object(i) => {
                    one_of(i.get("mode").unwrap_or(&Value::Null), &MODES)
                        && i.keys()
                            .all(|k| matches!(k.as_str(), "mode" | "cadence_seconds" | "severity"))
                        && one_of(i.get("severity").unwrap_or(&json!("high")), &SEVERITY[1..])
                }
                _ => false,
            };
        require(
            ok,
            "invalid_assurance",
            &format!("placement {}", py::slice(check, None, Some(100))),
        )?;
        if let Some(cadence) = item.get("cadence_seconds") {
            let ok = item.get("mode") == Some(&json!("periodic"))
                && is_int(cadence)
                && cadence
                    .as_i64()
                    .is_some_and(|n| (300..=30 * 86400).contains(&n));
            require(ok, "invalid_assurance", "cadence_seconds")?;
        }
    }
    let ok = match m.get("classes") {
        None => true,
        Some(Value::Object(classes)) => {
            classes.len() <= 32
                && classes.iter().all(|(name, globs)| {
                    class_name(name)
                        && match globs {
                            Value::Array(g) => {
                                !g.is_empty() && g.len() <= 64 && g.iter().all(|x| text_ok(x, 200))
                            }
                            _ => false,
                        }
                })
        }
        Some(_) => false,
    };
    require(ok, "invalid_assurance", "classes")
}

/// `0 <= d.get(key, 0) <= high` for an integer.
fn in_range(v: Option<&Value>, high: i64) -> bool {
    match v {
        None => true,
        Some(v) => v.as_i64().is_some_and(|n| (0..=high).contains(&n)),
    }
}

/// `re.fullmatch(r"[a-z][a-z0-9_]{0,39}", name)`.
fn class_name(name: &str) -> bool {
    let b = name.as_bytes();
    !b.is_empty()
        && b.len() <= 40
        && b[0].is_ascii_lowercase()
        && b[1..]
            .iter()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'_')
}

/// `named(obligation, check)`: the obligation names the check as a whole token, ignoring case.
pub fn named(obligation: &str, check: &str) -> bool {
    let hay = text::lower(obligation);
    let needle = text::lower(check);
    let mut starts: Vec<usize> = hay.char_indices().map(|(i, _)| i).collect();
    starts.push(hay.len());
    starts.into_iter().any(|i| {
        hay[i..].starts_with(needle.as_str())
            && !hay[..i].chars().next_back().is_some_and(text::is_word)
            && !hay[i + needle.len()..]
                .chars()
                .next()
                .is_some_and(text::is_word)
    })
}

/// `constraints(policy, eff, check, item)`: why a non-blocking placement is not allowed.
pub fn constraints(
    policy: &Value,
    eff: &Value,
    check: &str,
    item: &Value,
) -> Result<Vec<String>, Error> {
    let mut reasons = Vec::new();
    let key = json!(check);
    if !local_checks(policy)?.contains_key(check) {
        reasons.push("unknown_check".to_string());
    }
    if within(&get_or(policy, "required", json!([]))?, &key)? {
        reasons.push("required_check".to_string());
    }
    let review = match get_none(policy, "review")? {
        r @ Value::Object(_) => r,
        _ => json!({}),
    };
    let mut bound = Vec::new();
    let bindings = get_or(&review, "bindings", json!({}))?;
    let Value::Object(bindings) = bindings else {
        return Err(raised("AttributeError"));
    };
    for rules in bindings.values() {
        if let Value::Array(rules) = rules {
            for rule in rules {
                value::hashable(rule)?;
                bound.push(rule.clone());
            }
        }
    }
    let contracts = match get_none(policy, "note_contracts")? {
        Value::Object(m) => m,
        _ => Map::new(),
    };
    let mut noted = Vec::new();
    for contract in contracts.values() {
        if let Value::Object(m) = contract
            && let Some(Value::Array(rules)) = m.get("checks")
        {
            for rule in rules {
                value::hashable(rule)?;
                noted.push(rule.clone());
            }
        }
    }
    if bound.iter().chain(&noted).any(|r| py::eq(r, &key)) {
        reasons.push("bound_check".to_string());
    }
    let obligations = at(eff, "obligations")?;
    if iterate(obligations)?
        .iter()
        .any(|t| t.as_str().is_some_and(|t| named(t, check)))
    {
        reasons.push("obligation_check".to_string());
    }
    let severity = get_or(item, "severity", json!("high"))?;
    let rank = |v: &Value| {
        v.as_str()
            .and_then(|s| SEVERITY.iter().position(|x| *x == s))
            .ok_or_else(|| raised("ValueError"))
    };
    if rank(&severity)? > rank(at(eff, "max_unverified_severity")?)? {
        reasons.push("unverified_severity".to_string());
    }
    Ok(reasons)
}

/// Placement entries sorted by check.
fn placement_items(eff: &Value) -> Vec<(String, Value)> {
    let mut items: Vec<(String, Value)> = eff["placement"]
        .as_object()
        .map(|m| m.iter().map(|(k, v)| (k.clone(), v.clone())).collect())
        .unwrap_or_default();
    items.sort_by(|a, b| a.0.cmp(&b.0));
    items
}

/// `validate(settings, policy)`.
pub fn validate(settings: &Value, policy: &Value) -> Result<Value, Error> {
    let eff = effective(settings)?;
    for (check, item) in placement_items(&eff) {
        let mode = item["mode"].as_str().unwrap_or_default().to_string();
        if mode == "blocking" {
            require(
                local_checks(policy)?.contains_key(&check),
                "unknown_check",
                &check,
            )?;
            continue;
        }
        let reasons = constraints(policy, &eff, &check, &item)?;
        if let Some(first) = reasons.first() {
            return Err(Error::new(
                first,
                format!("{check}: a {mode} placement is not allowed"),
            ));
        }
    }
    Ok(eff)
}

/// `placed(policy, settings)`.
pub fn placed(policy: &Value, settings: &Value) -> Result<Value, Error> {
    let checks = local_checks(policy)?;
    let names = sorted_strings(&iterate(&get_or(settings, "placement", json!({}))?)?)?;
    let mut out = Map::new();
    for name in names {
        let k = name.as_str().unwrap_or_default();
        out.insert(k.into(), checks.get(k).cloned().unwrap_or(Value::Null));
    }
    Ok(Value::Object(out))
}

/// `stored(c, p)`: the project's assurance record.
pub fn stored(c: &Store, p: &Value) -> Result<Option<Value>, Error> {
    get_record(c, "assurance", at(p, "id")?)
}

/// `settings_of(c, p)`: effective settings, or None when unset or unreadable.
pub fn settings_of(c: &Store, p: &Value) -> Result<Option<Value>, Error> {
    let entry = stored(c, p)?.unwrap_or(Value::Null);
    match at(&entry, "settings").and_then(effective) {
        Ok(v) => Ok(Some(v)),
        Err(e) if caught(&e, true, &["KeyError", "TypeError", "AttributeError"]) => Ok(None),
        Err(e) => Err(e),
    }
}

/// `approval_valid(p, entry)`.
pub fn approval_valid(p: &Value, entry: &Value) -> Result<bool, Error> {
    let check = || -> Result<bool, Error> {
        let approval = at(entry, "approval")?;
        let settings = at(approval, "settings")?;
        if !py::eq(settings, &json!(dig(at(entry, "settings")?)?)) {
            return Ok(false);
        }
        let policy = at(p, "policy")?;
        if rollout_enabled(policy)? {
            let rollout = get_none(approval, "rollout")?;
            if !py::eq(&rollout, &json!(dig(at(p, "policy")?)?)) {
                return Ok(false);
            }
        }
        let recorded = at(approval, "placed")?;
        let now_placed = placed(at(p, "policy")?, at(entry, "settings")?)?;
        Ok(py::eq(recorded, &json!(dig(&now_placed)?)))
    };
    match check() {
        Err(e) if caught(&e, false, &["KeyError", "TypeError", "AttributeError"]) => Ok(false),
        other => other,
    }
}

/// `changed(candidate)`: changed paths as repo/path, or None when the impact is unknown.
pub fn changed(candidate: &Value) -> Result<Option<Vec<String>>, Error> {
    let names = get_none(&or_empty(candidate), "changed")?;
    let Value::Object(names) = names else {
        return Ok(None);
    };
    if !names.values().any(py::truthy) {
        return Ok(None);
    }
    let mut out = Vec::new();
    for (repo, paths) in &names {
        for path in iterate(paths)? {
            match path {
                Value::String(p) => out.push(format!("{repo}/{p}")),
                _ => return Err(raised("TypeError")),
            }
        }
    }
    out.sort();
    Ok(Some(out))
}

/// `migrations(c, p)`.
pub fn migrations(c: &Store, p: &Value) -> Result<Vec<Value>, Error> {
    let mut out = Vec::new();
    for m in c.all("schema")? {
        if py::eq(at(&m, "project")?, at(p, "id")?) {
            out.push(json!({"id": at(&m, "id")?, "phase": at(&m, "phase")?,
                            "revision": at(&m, "rev")?, "read": at(&m, "read")?}));
        }
    }
    Ok(out)
}

/// `RISK_TERMS`: spellings of the same policy terms in a ticket. These only add blocking
/// requirements.
pub const RISK_TERMS: &[(&str, &[&str])] = &[
    ("migration", &["migrations"]),
    (
        "auth",
        &[
            "authentication",
            "authorization",
            "permission",
            "permissions",
        ],
    ),
    ("payments", &["payment"]),
    ("secrets", &["secret"]),
    (
        "customer_sends",
        &[
            "customer send",
            "customer facing send",
            "customer facing sends",
        ],
    ),
    ("deletion", &["deletions"]),
];

/// `re.sub(r"[\W_]+", " ", text)`: every run of non-word characters or underscores becomes a space.
fn risk_label(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut gap = false;
    for ch in text.chars() {
        if !text::is_word(ch) || ch == '_' {
            if !gap {
                out.push(' ');
            }
            gap = true;
        } else {
            out.push(ch);
            gap = false;
        }
    }
    out
}

/// `re.sub("_+", " ", name).rstrip()`.
fn class_term(name: &str) -> String {
    let mut out = String::with_capacity(name.len());
    let mut gap = false;
    for ch in name.chars() {
        if ch == '_' {
            if !gap {
                out.push(' ');
            }
            gap = true;
        } else {
            out.push(ch);
            gap = false;
        }
    }
    text::rstrip(&out).to_string()
}

/// `classify(c, p, eff, paths, risks)`: hard-to-undo classes the paths match. A named ticket risk
/// adds to the path and schema evidence, even in a shared source file.
pub fn classify(
    c: &Store,
    p: &Value,
    eff: &Value,
    paths: &[String],
    risks: &[Value],
) -> Result<Vec<String>, Error> {
    let mut found: Vec<String> = Vec::new();
    let lowered: Vec<String> = paths.iter().map(|x| text::lower(x)).collect();
    let labels: Vec<String> = risks
        .iter()
        .filter_map(Value::as_str)
        .map(risk_label)
        .collect();
    if let Some(classes) = at(eff, "classes")?.as_object() {
        for (name, globs) in classes {
            let mut terms = vec![class_term(name)];
            if let Some((_, more)) = RISK_TERMS.iter().find(|(k, _)| k == name) {
                terms.extend(more.iter().map(|t| t.to_string()));
            }
            if labels
                .iter()
                .any(|label| terms.iter().any(|term| named(label, term)))
                && !found.contains(name)
            {
                found.push(name.clone());
            }
            let globs = iterate(globs)?;
            let mut hit = false;
            'outer: for path in &lowered {
                for glob in &globs {
                    let Value::String(g) = glob else {
                        return Err(raised("TypeError"));
                    };
                    if fnmatch::fnmatchcase(path, g)? {
                        hit = true;
                        break 'outer;
                    }
                }
            }
            if hit && !found.contains(name) {
                found.push(name.clone());
            }
        }
    }
    let deployment = get_record_or_empty(c, "deployment", at(p, "id")?)?;
    let active = get_none(&deployment, "active")?;
    let previous = if py::truthy(&active) {
        let release = c.need_value("release", &active)?;
        get_or(at(&release, "manifest")?, "migrations", json!([]))?
    } else {
        json!([])
    };
    if !py::eq(&Value::Array(migrations(c, p)?), &previous)
        && !found.iter().any(|x| x == "migration")
    {
        found.push("migration".into());
    }
    found.sort();
    Ok(found)
}

/// `ratchets(c, project, state)`.
pub fn ratchets(c: &Store, project: &Value, state: Option<&str>) -> Result<Vec<Value>, Error> {
    let mut rows = Vec::new();
    for r in c.all("assurance_ratchet")? {
        if py::eq(at(&r, "project")?, project)
            && match state {
                None => true,
                Some(s) => at(&r, "state")? == s,
            }
        {
            rows.push(r);
        }
    }
    sorted_by(rows, |r| Ok(json!([at(r, "created")?, at(r, "id")?])))
}

/// `escapes(c, project, state)`.
pub fn escapes(c: &Store, project: &Value, state: Option<&str>) -> Result<Vec<Value>, Error> {
    let mut rows = Vec::new();
    for e in c.all("escape")? {
        if py::eq(at(&e, "project")?, project)
            && state.is_none_or(|s| get_or(&e, "state", json!("open")).is_ok_and(|v| v == s))
        {
            rows.push(e);
        }
    }
    sorted_by(rows, |e| Ok(json!([at(e, "recorded")?, at(e, "id")?])))
}

/// `calibration(c, project)`.
pub fn calibration(c: &Store, project: &Value) -> Result<Value, Error> {
    let unresolved = escapes(c, project, Some("open"))?.len();
    let raw = 1.0 - PENALTY * unresolved as f64;
    let score = py::round(if raw > 0.0 { raw } else { 0.0 }, 2);
    Ok(
        json!({"score": score, "floor": FLOOR, "penalty": PENALTY, "unresolved_escapes": unresolved,
              "below_floor": score < FLOOR}),
    )
}

/// `position(release)`.
pub fn position(release: &Value) -> Result<Value, Error> {
    Ok(json!([
        get_or(at(release, "manifest")?, "deployment", json!(0))?,
        at(release, "created")?,
        at(release, "id")?
    ]))
}

/// `exposed(release)`: users saw it, including a release later withdrawn by rollback.
pub fn exposed(release: &Value) -> Result<bool, Error> {
    let state = at(release, "state")?;
    Ok(one_of(state, &EXPOSING)
        || (one_of(state, &["withdrawing", "withdrawn"])
            && py::truthy(&get_none(release, "receipt")?)))
}

/// `ran(c, release)`: checks that passed in the release's own verification run.
pub fn ran(c: &Store, release: &Value) -> Result<Vec<Value>, Error> {
    let id = get_none(at(release, "manifest")?, "run")?;
    let id = if py::truthy(&id) { id } else { json!("") };
    let Some(run) = get_record(c, "verification", &id)? else {
        return Ok(Vec::new());
    };
    let mut out = Vec::new();
    for t in iterate(&get_or(&run, "tests", json!([]))?)? {
        if get_none(&t, "state")? == "passed" {
            out.push(at(&t, "rule")?.clone());
        }
    }
    set_of(out)
}

/// `ledger(c, p)`: every deferral with its effective status.
pub fn ledger(c: &Store, p: &Value) -> Result<Vec<Value>, Error> {
    let pid = at(p, "id")?;
    let mut stored_rows = Vec::new();
    for row in c.all("deferral")? {
        if py::eq(at(&row, "project")?, pid) {
            stored_rows.push(row);
        }
    }
    if stored_rows.is_empty() {
        return Ok(Vec::new());
    }
    let mut releases = Map::new();
    for r in c.all("release")? {
        if py::eq(at(&r, "project")?, pid) {
            let id = at(&r, "id")?.as_str().unwrap_or_default().to_string();
            releases.insert(id, r);
        }
    }
    let mut active = Vec::new();
    for r in releases.values() {
        if one_of(at(r, "state")?, &["active", "retired"]) {
            active.push(r.clone());
        }
    }
    let later = sorted_by(active, position)?;
    let mut passed: Map<String, Value> = Map::new();
    let mut rows = Vec::new();
    for row in stored_rows {
        let key = at(&row, "release")?;
        value::hashable(key)?;
        let release = key.as_str().and_then(|k| releases.get(k)).cloned();
        let mut status = at(&row, "state")?.clone();
        let visible = match &release {
            Some(r) => exposed(r)?,
            None => false,
        };
        if !visible {
            let installing = match &release {
                Some(r) => one_of(at(r, "state")?, &["installing", "withdrawing"]),
                None => false,
            };
            status = json!(if installing { "pending" } else { "unexposed" });
        } else if status == "escaped" && {
            let escape = get_record_or_empty(c, "escape", &get_or(&row, "escape", json!(""))?)?;
            get_none(&escape, "state")? == "cleared"
        } {
            status = json!("cleared");
        } else if status == "outstanding" {
            let release = release.as_ref().expect("visible release");
            let here = position(release)?;
            for newer in &later {
                if py::cmp(&position(newer)?, &here).ok_or_else(|| raised("TypeError"))?
                    == Ordering::Greater
                    && py::eq(at(at(newer, "manifest")?, "pins")?, at(&row, "pins")?)
                {
                    let nid = at(newer, "id")?.as_str().unwrap_or_default().to_string();
                    if !passed.contains_key(&nid) {
                        passed.insert(nid.clone(), Value::Array(ran(c, newer)?));
                    }
                    let check = at(&row, "check")?;
                    let found = passed[&nid].as_array().cloned().unwrap_or_default();
                    if value::member(&found, check)? {
                        status = json!("verified");
                        break;
                    }
                }
            }
        }
        let pos = match &release {
            Some(r) => position(r)?,
            None => Value::Null,
        };
        rows.push(py::merge(&row, json!({"status": status, "position": pos})));
    }
    sorted_by(rows, |r| {
        let pos = if py::truthy(&r["position"]) {
            r["position"].clone()
        } else {
            json!([0, 0, ""])
        };
        Ok(json!([pos, at(r, "check")?]))
    })
}

/// `debt(rows, check)`: outstanding or escaped deferrals.
pub fn debt(rows: &[Value], check: Option<&Value>) -> Result<Vec<Value>, Error> {
    let mut out = Vec::new();
    for r in rows {
        if one_of(at(r, "status")?, &["outstanding", "escaped"])
            && match check {
                None => true,
                Some(ch) => py::eq(at(r, "check")?, ch),
            }
        {
            out.push(r.clone());
        }
    }
    Ok(out)
}

/// `budget(eff, rows, at)`: whether one more deferral fits.
pub fn budget(eff: &Value, rows: &[Value], at_: i64) -> Result<Value, Error> {
    let limits = at(eff, "deferral")?;
    let releases = set_of(
        rows.iter()
            .map(|r| at(r, "release").cloned())
            .collect::<Result<Vec<_>, _>>()?,
    )?;
    let mut oldest = json!(at_);
    let mut first = true;
    for r in rows {
        let recorded = at(r, "recorded")?;
        if first || less(recorded, &oldest)? {
            oldest = recorded.clone();
        }
        first = false;
    }
    let mut reasons = Vec::new();
    let next = json!(releases.len() + 1);
    if py::cmp(&next, at(limits, "deploys")?).ok_or_else(|| raised("TypeError"))?
        == Ordering::Greater
    {
        reasons.push("deferral_budget_deploys");
    }
    let days = at(limits, "days")?;
    if py::eq(days, &json!(0))
        || py::cmp(
            &py::sub(&json!(at_), &oldest)?,
            &py::mul(days, &json!(86400))?,
        )
        .ok_or_else(|| raised("TypeError"))?
            != Ordering::Less
    {
        reasons.push("deferral_budget_days");
    }
    Ok(json!({"outstanding_releases": releases.len(),
              "oldest": if rows.is_empty() { Value::Null } else { oldest },
              "limits": limits, "exceeded": reasons}))
}

/// `decide(c, p, t, candidate, paths, ids, required)`: place each check. Anything uncertain blocks.
#[allow(clippy::too_many_arguments)]
pub fn decide(
    c: &Store,
    p: &Value,
    t: &Value,
    candidate: &Value,
    paths: Option<&[String]>,
    ids: &[Value],
    required: &[Value],
    companions: &Value,
) -> Result<Value, Error> {
    let entry = stored(c, p)?.unwrap_or(Value::Null);
    let mut reasons: Map<String, Value> = Map::new();
    for check in ids {
        let Value::String(k) = check else {
            return Err(Error::new(FALLBACK, "non-text check id"));
        };
        reasons.insert(k.clone(), json!([]));
    }
    let mut common: Vec<&str> = Vec::new();
    let eff = settings_of(c, p)?;
    match &eff {
        None => common.push("invalid_settings"),
        Some(_) if !approval_valid(p, &entry)? => common.push("approval_stale"),
        _ => {}
    }
    let pid = at(p, "id")?;
    let mut classes: Vec<String> = Vec::new();
    match (paths, &eff) {
        (None, _) => common.push("unknown_impact"),
        (Some(paths), Some(eff)) => {
            // `[(t or {}).get("risk"), *(c.need("ticket", tid).get("risk") for tid in companions)]`
            let mut risks = vec![get_none(&or_empty(t), "risk")?];
            for tid in iterate(companions)? {
                risks.push(get_none(&c.need_value("ticket", &tid)?, "risk")?);
            }
            classes = classify(c, p, eff, paths, &risks)?;
            if !classes.is_empty() {
                common.push("hard_to_undo");
            }
            let mut hit = false;
            for r in ratchets(c, pid, Some("active"))? {
                let rp = iterate(at(&r, "paths")?)?;
                let rc = iterate(at(&r, "classes")?)?;
                for x in rp.iter().chain(&rc) {
                    value::hashable(x)?;
                }
                if rp
                    .iter()
                    .any(|x| x.as_str().is_some_and(|x| paths.iter().any(|p| p == x)))
                    || rc
                        .iter()
                        .any(|x| x.as_str().is_some_and(|x| classes.iter().any(|k| k == x)))
                {
                    hit = true;
                    break;
                }
            }
            if hit {
                common.push("ratchet");
            }
        }
        _ => {}
    }
    let changed_map = or_empty(&get_none(&or_empty(candidate), "changed")?);
    let Value::Object(changed_map) = changed_map else {
        return Err(raised("AttributeError"));
    };
    if changed_map.values().filter(|x| py::truthy(x)).count() > 1 {
        common.push("multi_landing");
    }
    if calibration(c, pid)?["below_floor"] == true {
        common.push("calibration");
    }
    let unresolved = set_of(
        escapes(c, pid, Some("open"))?
            .iter()
            .map(|e| at(e, "check").cloned())
            .collect::<Result<Vec<_>, _>>()?,
    )?;
    let rows = if eff.is_some() {
        ledger(c, p)?
    } else {
        Vec::new()
    };
    let at_ = now();
    let mut deferred: Vec<Value> = Vec::new();
    let policy = at(p, "policy")?;
    for check in ids {
        let k = check.as_str().unwrap_or_default();
        let item = match &eff {
            Some(e) => get_or(
                &get_or(e, "placement", json!({}))?,
                k,
                json!({"mode": "blocking"}),
            )?,
            None => json!({"mode": "blocking"}),
        };
        let mut why: Vec<Value> = reasons[k].as_array().cloned().unwrap_or_default();
        let mode = at(&item, "mode")?.clone();
        if mode == "blocking" {
            why.push(json!("placement"));
        } else {
            let eff = eff.as_ref().expect("placed checks have settings");
            if rollout_enabled(policy)? {
                let deployment = get_record_or_empty(c, "deployment", pid)?;
                if !py::truthy(&get_none(&deployment, "active")?) {
                    why.push(json!("initial_baseline"));
                }
            } else if mode == "post_deploy" {
                why.push(json!("post_deploy_unavailable"));
            }
            if mode == "post_deploy" {
                let command = local_checks(policy)?.get(k).cloned().unwrap_or(json!({}));
                let builtin = py::truthy(&get_none(&command, "builtin")?);
                let inputs = command.as_object().is_some_and(|m| {
                    m.contains_key("components") || m.contains_key("compare_paths")
                });
                if builtin || inputs {
                    why.push(json!("requires_pre_deploy_input"));
                }
            }
            why.extend(common.iter().map(|x| json!(x)));
            why.extend(
                constraints(policy, eff, k, &item)?
                    .into_iter()
                    .map(Value::String),
            );
            if value::member(required, check)? {
                why.push(json!("acceptance"));
            }
            if value::member(&unresolved, check)? {
                why.push(json!("open_escape"));
            }
            let mine = debt(&rows, Some(check))?;
            let b = budget(eff, &mine, at_)?;
            why.extend(b["exceeded"].as_array().cloned().unwrap_or_default());
        }
        let empty = why.is_empty();
        reasons[k] = Value::Array(why);
        if empty {
            deferred.push(check.clone());
        }
    }
    if !ids.is_empty() && deferred.len() == ids.len() {
        // Never release with no executed check. Keep the first registered one blocking.
        if let Some(i) = deferred.iter().position(|x| py::eq(x, &ids[0])) {
            deferred.remove(i);
        }
        let k = ids[0].as_str().unwrap_or_default();
        if let Some(Value::Array(why)) = reasons.get_mut(k) {
            why.push(json!("last_blocking_check"));
        }
    }
    let blocking: Vec<Value> = ids
        .iter()
        .filter(|x| !deferred.iter().any(|d| py::eq(d, x)))
        .cloned()
        .collect();
    let mut sorted_reasons = Map::new();
    for (k, v) in reasons {
        let mut items: Vec<String> = v
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|x| x.as_str().map(String::from))
            .collect();
        items.sort();
        items.dedup();
        sorted_reasons.insert(k, json!(items));
    }
    let tier = match &eff {
        Some(e) => get_none(e, "tier")?,
        None => Value::Null,
    };
    Ok(
        json!({"tier": tier, "approved": eff.is_some() && !common.contains(&"approval_stale"),
              "impact": if paths.is_none() { "unknown" } else { "known" }, "classes": classes,
              "deferred": deferred, "blocking": blocking, "reasons": sorted_reasons}),
    )
}

/// `acceptance_checks(spec)`.
pub fn acceptance_checks(spec: &Value) -> Result<Vec<Value>, Error> {
    let acceptance = get_or(spec, "acceptance", json!({}))?;
    let mut found = iterate(&get_or(&acceptance, "policy_checks", json!([]))?)?;
    for row in iterate(&get_or(&acceptance, "criteria", json!([]))?)? {
        found.extend(iterate(&get_or(&row, "checks", json!([]))?)?);
    }
    set_of(found)
}

/// `keyed(spec)`: the proof key covers the placement and the settings, never the reasons.
pub fn keyed(spec: &Value) -> Result<Value, Error> {
    if !within(spec, &json!("assurance"))? {
        return Ok(spec.clone());
    }
    let summary = at(spec, "assurance")?;
    let mut kept = Map::new();
    for k in KEYED {
        kept.insert(k.into(), at(summary, k)?.clone());
    }
    Ok(py::merge(spec, json!({"assurance": kept})))
}

/// `recorded(c, candidate)`: the release already created for this candidate, if still resuming.
pub fn recorded(c: &Store, candidate: &Value) -> Result<Option<Value>, Error> {
    let cid = get_none(&or_empty(candidate), "id")?;
    if !py::truthy(&cid) {
        return Ok(None);
    }
    for r in c.all("release")? {
        if py::eq(&get_none(at(&r, "manifest")?, "candidate")?, &cid)
            && one_of(at(&r, "state")?, &PENDING)
        {
            return Ok(Some(r));
        }
    }
    Ok(None)
}

fn command_ids(commands: &[Value]) -> Result<Vec<Value>, Error> {
    commands.iter().map(|x| at(x, "id").cloned()).collect()
}

fn split(commands: &[Value], deferred: &Value) -> Result<(Vec<Value>, Vec<Value>), Error> {
    let (mut keep, mut moved) = (Vec::new(), Vec::new());
    for x in commands {
        if within(deferred, at(x, "id")?)? {
            moved.push(x.clone());
        } else {
            keep.push(x.clone());
        }
    }
    Ok((keep, moved))
}

/// `apply(c, p, t, candidate, spec)`: split resolved commands, in place.
pub fn apply(
    c: &Store,
    p: &Value,
    t: &Value,
    candidate: &Value,
    spec: &mut Value,
) -> Result<(), Error> {
    let commands = iterate(at(spec, "commands")?)?;
    if let Some(release) = recorded(c, candidate)? {
        // Resuming a release reuses the placement it was created with, so the proof key is stable.
        let summary = get_none(at(&release, "manifest")?, "assurance")?;
        if summary.is_null() {
            return Ok(());
        }
        let deferred = at(&summary, "deferred")?;
        let (keep, moved) = split(&commands, deferred)?;
        spec["commands"] = json!(keep);
        spec["deferred"] = json!(moved);
        let mut reasons = Map::new();
        for x in &commands {
            let id = at(x, "id")?;
            value::hashable(id)?;
            let Value::String(id) = id else {
                return Err(Error::new(FALLBACK, "non-text command id"));
            };
            reasons.insert(id.clone(), json!(["recorded"]));
        }
        spec["assurance"] = json!({"settings": at(&summary, "settings")?, "deferred": deferred,
            "blocking": at(&summary, "blocking")?, "tier": get_none(&summary, "tier")?,
            "reasons": reasons, "pinned": at(&release, "id")?});
        return Ok(());
    }
    let Some(entry) = stored(c, p)? else {
        return Ok(());
    };
    let paths = changed(candidate)?;
    let ids = command_ids(&commands)?;
    let required = acceptance_checks(spec)?;
    let decision = decide(
        c,
        p,
        t,
        candidate,
        paths.as_deref(),
        &ids,
        &required,
        &json!([]),
    )?;
    let (keep, moved) = split(&commands, &decision["deferred"])?;
    spec["commands"] = json!(keep);
    spec["deferred"] = json!(moved);
    let mut summary = Map::new();
    for k in [
        "tier", "approved", "impact", "classes", "deferred", "blocking", "reasons",
    ] {
        summary.insert(k.into(), decision[k].clone());
    }
    summary.insert(
        "settings".into(),
        json!(dig(&get_none(&entry, "settings")?)?),
    );
    summary.insert(
        "approval".into(),
        get_none(&or_empty(&get_none(&entry, "approval")?), "digest")?,
    );
    summary.insert("risk".into(), get_none(&or_empty(t), "risk")?);
    spec["assurance"] = Value::Object(summary);
    Ok(())
}

/// `widen(c, p, t, candidate, spec, reconciliation)`: only ever moves checks back to blocking.
pub fn widen(
    c: &Store,
    p: &Value,
    t: &Value,
    candidate: &Value,
    spec: &mut Value,
    reconciliation: &Value,
) -> Result<(), Error> {
    let summary = at(spec, "assurance")?.clone();
    if py::truthy(&get_none(&summary, "pinned")?) {
        return Ok(());
    }
    let mut paths = changed(candidate)?;
    if let Some(found) = &mut paths {
        for m in iterate(&get_or(reconciliation, "material", json!([]))?)? {
            match m {
                Value::String(s) => found.push(s),
                Value::Array(_) | Value::Object(_) => return Err(raised("TypeError")),
                _ => return Err(Error::new(FALLBACK, "non-text material path")),
            }
        }
        found.sort();
        found.dedup();
    }
    let mut required = acceptance_checks(spec)?;
    let companions = get_or(spec, "companions", json!({}))?;
    if let Value::Object(companions) = &companions {
        for binding in companions.values() {
            required.extend(acceptance_checks(&json!({"acceptance": binding}))?);
        }
    } else {
        return Err(raised("AttributeError"));
    }
    let required = set_of(required)?;
    let commands = iterate(at(spec, "commands")?)?;
    let deferred = iterate(at(spec, "deferred")?)?;
    let mut ids = command_ids(&commands)?;
    ids.extend(command_ids(&deferred)?);
    let decision = decide(
        c,
        p,
        t,
        candidate,
        paths.as_deref(),
        &ids,
        &required,
        &companions,
    )?;
    let (stay, back) = {
        let (mut stay, mut back) = (Vec::new(), Vec::new());
        for x in &deferred {
            if within(&decision["deferred"], at(x, "id")?)? {
                stay.push(x.clone());
            } else {
                back.push(x.clone());
            }
        }
        (stay, back)
    };
    for x in &back {
        let id = at(x, "id")?.as_str().unwrap_or_default().to_string();
        let why = at(&decision["reasons"], &id)?.clone();
        match spec["assurance"].get_mut("reasons") {
            Some(Value::Object(reasons)) => {
                reasons.insert(id, why);
            }
            Some(_) => return Err(raised("TypeError")),
            None => return Err(raised("KeyError")),
        }
    }
    let mut all = commands;
    all.extend(back);
    let mut classes: Vec<String> = iterate(at(&summary, "classes")?)?
        .into_iter()
        .chain(iterate(&decision["classes"])?)
        .map(|x| {
            x.as_str()
                .map(String::from)
                .ok_or_else(|| Error::new(FALLBACK, "class"))
        })
        .collect::<Result<_, _>>()?;
    classes.sort();
    classes.dedup();
    let deferred_ids = command_ids(&stay)?;
    let blocking_ids = command_ids(&all)?;
    spec["deferred"] = json!(stay);
    spec["commands"] = json!(all);
    let s = &mut spec["assurance"];
    s["deferred"] = json!(deferred_ids);
    s["blocking"] = json!(blocking_ids);
    s["classes"] = json!(classes);
    Ok(())
}

/// `record(c, release)`: debt starts when a release is created, before any exposure.
pub fn record(c: &Store, release: &Value) -> Result<(), Error> {
    let manifest = at(release, "manifest")?;
    let summary = get_none(manifest, "assurance")?;
    if !py::truthy(&summary) || !py::truthy(at(&summary, "deferred")?) {
        return Ok(());
    }
    let candidate = c.need_value("candidate", at(manifest, "candidate")?)?;
    let ticket = c.need_value("ticket", at(manifest, "ticket")?)?;
    let mut shipped: Vec<String> = changed(&candidate)?.unwrap_or_default();
    let reconciliation = get_or(manifest, "reconciliation", json!({}))?;
    for m in iterate(&get_or(&reconciliation, "material", json!([]))?)? {
        match m {
            Value::String(s) => shipped.push(s),
            Value::Array(_) | Value::Object(_) => return Err(raised("TypeError")),
            _ => return Err(Error::new(FALLBACK, "non-text material path")),
        }
    }
    shipped.sort();
    shipped.dedup();
    let p = c.need_value("project", at(release, "project")?)?;
    let eff = settings_of(c, &p)?;
    let mut classes = get_none(&summary, "classes")?;
    if classes.is_null() {
        classes = match &eff {
            Some(e) if !shipped.is_empty() => {
                json!(classify(c, &p, e, &shipped, &[get_none(&ticket, "risk")?])?)
            }
            _ => json!([]),
        };
    }
    for check in iterate(at(&summary, "deferred")?)? {
        let key = py::slice(&dig(&json!([at(release, "id")?, check]))?, None, Some(32));
        if get_record(c, "deferral", &json!(key))?.is_some_and(|r| py::truthy(&r)) {
            continue;
        }
        let rollout = get_or(manifest, "rollout", json!({}))?;
        let post = within(&get_or(&rollout, "post_deploy", json!([]))?, &check)?;
        let data = json!({"project": at(release, "project")?, "release": at(release, "id")?,
            "check": check, "pins": at(manifest, "pins")?, "version": at(manifest, "version")?,
            "recorded": now(), "ticket": at(&ticket, "id")?, "risk": get_none(&ticket, "risk")?,
            "classes": classes, "paths": shipped, "state": "outstanding",
            "mode": if post { "post_deploy" } else { "periodic" }});
        put(c, "deferral", &json!(key), &data, None)?;
    }
    Ok(())
}

// ---- Owner configuration ----------------------------------------------------------------------

/// `scope_of(c, p, entry, settings, clear)`: what an approval binds, and what the owner reviews.
fn scope_of(
    c: &Store,
    p: &Value,
    entry: &Value,
    settings: &Value,
    clear: &[Value],
) -> Result<(Value, Value), Error> {
    let policy = at(p, "policy")?;
    let eff = if settings.is_null() {
        Value::Null
    } else {
        validate(settings, policy)?
    };
    let pid = at(p, "id")?;
    let history = escapes(c, pid, None)?;
    let placed_digest = if settings.is_null() {
        Value::Null
    } else {
        json!(dig(&placed(policy, settings)?)?)
    };
    let ids: Vec<Value> = history
        .iter()
        .map(|e| at(e, "id").cloned())
        .collect::<Result<_, _>>()?;
    let mut scope = json!({"project": pid, "expected": get_or(&or_empty(entry), "rev", json!(0))?,
        "project_revision": at(p, "rev")?, "settings": settings, "effective": eff,
        "placed": placed_digest, "current": entry, "implementation": implementation(c)?,
        "clears": sorted_strings(clear)?, "ledger": dig(&json!(ids))?});
    if rollout_enabled(policy)? {
        scope["rollout"] = json!(dig(policy)?);
    }
    let rows = ledger(c, p)?;
    let mut shown = Vec::new();
    for e in &history {
        shown.push(
            json!({"id": at(e, "id")?, "check": at(e, "check")?, "release": at(e, "release")?,
            "version": get_none(e, "version")?, "state": get_or(e, "state", json!("open"))?,
            "ticket": get_none(e, "ticket")?, "incident": get_none(e, "incident")?,
            "risk": get_none(e, "risk")?, "classes": get_or(e, "classes", json!([]))?}),
        );
    }
    let mut kept = Vec::new();
    for r in ratchets(c, pid, Some("active"))? {
        kept.push(
            json!({"id": at(&r, "id")?, "check": at(&r, "check")?, "release": at(&r, "release")?,
            "paths": at(&r, "paths")?, "classes": at(&r, "classes")?}),
        );
    }
    let owed = debt(&rows, None)?;
    let releases = set_of(
        owed.iter()
            .map(|r| at(r, "release").cloned())
            .collect::<Result<Vec<_>, _>>()?,
    )?;
    let checks = set_of(
        owed.iter()
            .map(|r| at(r, "check").cloned())
            .collect::<Result<Vec<_>, _>>()?,
    )?;
    let review = json!({"escapes": shown, "ratchets": kept, "calibration": calibration(c, pid)?,
        "debt": {"records": owed.len(), "releases": releases.len(), "checks": sorted_strings(&checks)?}});
    Ok((scope, review))
}

/// `configure(c, a)`: preview or approve the client quality policy.
fn configure(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let keys_ok = a.as_object().is_some_and(|m| {
        m.keys().all(|k| {
            matches!(
                k.as_str(),
                "project" | "expected" | "settings" | "approve" | "clear"
            )
        }) && m.contains_key("settings")
    });
    require(keys_ok, "invalid_assurance", "")?;
    let p = c.need_value("project", at(a, "project")?)?;
    let entry = stored(c, &p)?.unwrap_or(Value::Null);
    let rev = get_or(&or_empty(&entry), "rev", json!(0))?;
    let expected = a.get("expected").cloned().unwrap_or(Value::Null);
    require(
        is_int(&expected) && py::eq(&expected, &rev),
        "stale_revision",
        "",
    )?;
    let settings = at(a, "settings")?.clone();
    let policy = at(&p, "policy")?.clone();
    if !settings.is_null() {
        validate(&settings, &policy)?;
        let placement = get_or(&settings, "placement", json!({}))?;
        let post = placement
            .as_object()
            .is_some_and(|m| m.values().any(|item| item["mode"] == "post_deploy"));
        if post {
            require(
                rollout_enabled(&policy)?,
                "post_deploy_requires_progressive_delivery",
                CONTROL,
            )?;
        }
    }
    let clear = a.get("clear").cloned().unwrap_or(json!([]));
    let pid = at(&p, "id")?.clone();
    let open: Vec<Value> = escapes(c, &pid, Some("open"))?
        .iter()
        .map(|e| at(e, "id").cloned())
        .collect::<Result<_, _>>()?;
    let ok = match &clear {
        Value::Array(items) => {
            let distinct = set_of(items.iter().cloned())?;
            distinct.len() == items.len()
                && distinct.iter().all(|x| open.iter().any(|o| py::eq(o, x)))
        }
        _ => false,
    };
    require(ok, "invalid_clear", "")?;
    let clear = clear.as_array().cloned().unwrap_or_default();
    // A release being installed or exposed as a canary resumes with the settings it was created under.
    let mut pending = false;
    for r in c.all("release")? {
        if py::eq(at(&r, "project")?, &pid) && one_of(at(&r, "state")?, &PENDING) {
            pending = true;
            break;
        }
    }
    require(
        !pending,
        "pending_release",
        "wait for the installing or canary release to finish",
    )?;
    let (scope, review) = scope_of(c, &p, &entry, &settings, &clear)?;
    let Some(approve) = a.get("approve").cloned() else {
        return Ok(
            json!({"scope": scope, "review": review, "approve": dig(&scope)?, "applied": false}),
        );
    };
    if !py::eq(&approve, &json!(dig(&scope)?)) {
        let history: Vec<Value> = escapes(c, &pid, None)?
            .iter()
            .map(|e| at(e, "id").cloned())
            .collect::<Result<_, _>>()?;
        let mut earlier = Vec::new();
        for k in 0..history.len() {
            let older = py::merge(&scope, json!({"ledger": dig(&json!(history[..k]))?}));
            earlier.push(json!(dig(&older)?));
        }
        // Escapes are append-only. An approval of an earlier ledger missed a newer escape.
        require(
            !value::member(&earlier, &approve)?,
            "superseded",
            "an escape was recorded after the preview",
        )?;
        return Err(Error::new("approval_changed", ""));
    }
    for eid in &clear {
        let item = c.need_value("escape", eid)?;
        put(
            c,
            "escape",
            eid,
            &py::merge(
                &item,
                json!({"state": "cleared", "cleared_by": approve, "cleared_at": now()}),
            ),
            None,
        )?;
        // Acknowledging this specific escape retires its debt without inventing a passing run.
        let key = py::slice(
            &dig(&json!([at(&item, "release")?, at(&item, "check")?]))?,
            None,
            Some(32),
        );
        if let Some(row) = get_record(c, "deferral", &json!(key))?
            && py::truthy(&row)
            && py::eq(&get_none(&row, "escape")?, eid)
            && at(&row, "state")? == "escaped"
        {
            put(
                c,
                "deferral",
                at(&row, "id")?,
                &py::merge(&row, json!({"state": "cleared", "cleared_at": now()})),
                None,
            )?;
        }
        if let Some(ratchet) = get_record(c, "assurance_ratchet", eid)?
            && py::truthy(&ratchet)
        {
            put(
                c,
                "assurance_ratchet",
                eid,
                &py::merge(
                    &ratchet,
                    json!({"state": "cleared",
                "cleared_by": approve, "cleared_at": now()}),
                ),
                None,
            )?;
        }
    }
    let result = if settings.is_null() {
        if py::truthy(&entry) {
            c.delete("assurance", pid.as_str().unwrap_or_default())?;
        }
        Value::Null
    } else {
        let mut approval = json!({"digest": approve, "settings": dig(&settings)?, "placed": scope["placed"],
            "project_revision": at(&p, "rev")?, "actor": c.actor, "at": now()});
        if let Some(r) = scope.get("rollout") {
            approval["rollout"] = r.clone();
        }
        let data = json!({"project": pid, "settings": settings, "approval": approval});
        put(c, "assurance", &pid, &data, Some(&rev))?
    };
    Ok(json!({"assurance": result, "applied": true, "cleared": sorted_strings(&clear)?}))
}

// ---- Read-only views --------------------------------------------------------------------------

/// `view(c, a)`: the client quality policy, placements, debt and ratchets.
fn view(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let keys_ok = a
        .as_object()
        .is_some_and(|m| m.keys().all(|k| k == "project" || k == "ticket"));
    require(keys_ok, "invalid_assurance", "")?;
    let t = match a.get("ticket") {
        Some(id) => Some(c.need_value("ticket", id)?),
        None => None,
    };
    let project = get_none(a, "project")?;
    let project = if py::truthy(&project) {
        project
    } else {
        match &t {
            Some(t) => at(t, "project")?.clone(),
            None => return Err(raised("TypeError")),
        }
    };
    let p = c.need_value("project", &project)?;
    let pid = at(&p, "id")?.clone();
    let wrong = match &t {
        Some(t) => py::truthy(t) && !py::eq(at(t, "project")?, &pid),
        None => false,
    };
    require(!wrong, "wrong_project", "")?;
    let entry = stored(c, &p)?;
    let rows = ledger(c, &p)?;
    let owed = debt(&rows, None)?;
    let releases = set_of(
        owed.iter()
            .map(|r| at(r, "release").cloned())
            .collect::<Result<Vec<_>, _>>()?,
    )?;
    let mut out = json!({"project": pid, "configured": entry.is_some(),
        "revision": match &entry { Some(e) => get_or(e, "rev", json!(0))?, None => json!(0) },
        "calibration": calibration(c, &pid)?, "ratchets": ratchets(c, &pid, Some("active"))?,
        "escapes": escapes(c, &pid, None)?,
        "debt": {"releases": releases.len(), "records": owed.len()},
        "trace": running(c, &pid)?});
    let Some(entry) = entry else {
        return Ok(py::merge(
            &out,
            json!({"tier": null, "effective": null, "placement": {},
            "note": "No client quality policy. Every registered check blocks release."}),
        ));
    };
    let Some(eff) = settings_of(c, &p)? else {
        return Ok(py::merge(
            &out,
            json!({"tier": null, "effective": null, "placement": {}, "invalid": true}),
        ));
    };
    let at_ = now();
    let policy = at(&p, "policy")?.clone();
    let mut placement = Map::new();
    for check in local_checks(&policy)?.keys() {
        let item = get_or(at(&eff, "placement")?, check, json!({"mode": "blocking"}))?;
        let blocking = at(&item, "mode")? == "blocking";
        let severity = if blocking {
            Value::Null
        } else {
            get_or(&item, "severity", json!("high"))?
        };
        let mut shown = py::merge(&item, json!({"severity": severity}));
        if at(&item, "mode")? == "periodic" {
            shown["cadence_seconds"] = get_or(&item, "cadence_seconds", json!(DEFAULT_CADENCE))?;
            shown["constraints"] = json!(constraints(&policy, &eff, check, &item)?);
        }
        let key = json!(check);
        shown["debt"] = json!(debt(&rows, Some(&key))?.len());
        shown["budget"] = budget(&eff, &debt(&rows, Some(&key))?, at_)?;
        placement.insert(check.clone(), shown);
    }
    let approved = approval_valid(&p, &entry)?;
    let approval = get_none(&entry, "approval")?;
    let progressive = rollout_enabled(&policy)?;
    let o = out.as_object_mut().expect("dict");
    o.insert("tier".into(), eff["tier"].clone());
    o.insert("effective".into(), eff.clone());
    o.insert("approved".into(), json!(approved));
    o.insert("approval".into(), approval);
    o.insert("placement".into(), Value::Object(placement));
    o.insert("progressive".into(), json!(progressive));
    o.insert("agent_placement".into(), json!("shadow"));
    if let Some(t) = &t
        && py::truthy(t)
    {
        let attempt = get_none(t, "attempt")?;
        let attempt = if py::truthy(&attempt) {
            attempt
        } else {
            json!("")
        };
        let workspace = get_record_or_empty(c, "workspace", &attempt)?;
        let cid = get_none(&workspace, "candidate")?;
        let cid = if py::truthy(&cid) {
            cid
        } else {
            get_none(t, "candidate")?
        };
        let candidate = if py::truthy(&cid) {
            get_record(c, "candidate", &cid)?
        } else {
            None
        };
        let spec = super::delivery::resolved_plan(c, &p, t, candidate.as_ref())?;
        let paths = changed(candidate.as_ref().unwrap_or(&Value::Null))?;
        let mut ticket = Map::new();
        ticket.insert("id".into(), at(t, "id")?.clone());
        ticket.insert("candidate".into(), cid);
        ticket.insert("paths".into(), paths.map_or(Value::Null, |p| json!(p)));
        let Value::Object(extra) = at(&spec, "assurance")? else {
            return Err(Error::raised("TypeError"));
        };
        for (k, v) in extra {
            if ticket.contains_key(k) {
                return Err(Error::raised("TypeError"));
            }
            ticket.insert(k.clone(), v.clone());
        }
        out["ticket"] = Value::Object(ticket);
    }
    Ok(out)
}

/// `debt_view(c, a)`: deferred checks per deployed release.
fn debt_view(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let keys_ok = a
        .as_object()
        .is_some_and(|m| m.len() == 1 && m.contains_key("project"));
    require(keys_ok, "invalid_assurance", "")?;
    let p = c.need_value("project", at(a, "project")?)?;
    let pid = at(&p, "id")?.clone();
    let rows = ledger(c, &p)?;
    let owed = debt(&rows, None)?.len();
    let mut result = json!({"project": pid, "records": rows, "outstanding": owed,
                            "trace": running(c, &pid)?});
    if let Some(eff) = settings_of(c, &p)? {
        let checks = set_of(
            rows.iter()
                .map(|r| at(r, "check").cloned())
                .collect::<Result<Vec<_>, _>>()?,
        )?;
        let mut budgets = Map::new();
        for check in sorted_strings(&checks)? {
            let b = budget(&eff, &debt(&rows, Some(&check))?, now())?;
            budgets.insert(check.as_str().unwrap_or_default().into(), b);
        }
        result["budget"] = Value::Object(budgets);
    }
    Ok(result)
}

// ---- Periodic verification against deployed releases ------------------------------------------

/// `unfinished(c, project)`: running traces, read without scanning finished ones.
pub fn unfinished(c: &Store, project: Option<&Value>) -> Result<Vec<Value>, Error> {
    let mut stmt = c
        .db()
        .prepare(
            "select data from records where kind='assurance_trace' \
             and json_extract(data, '$.state')='running'",
        )
        .map_err(|e| Error::new("storage", e.to_string()))?;
    let rows = stmt
        .query_map([], |r| r.get::<_, String>(0))
        .map_err(|e| Error::new("storage", e.to_string()))?;
    let mut traces = Vec::new();
    for r in rows {
        traces.push(mw_store::stored(
            &r.map_err(|e| Error::new("storage", e.to_string()))?,
        )?);
    }
    let traces = sorted_by(traces, |x| Ok(json!([at(x, "started")?, at(x, "id")?])))?;
    let mut out = Vec::new();
    for x in traces {
        if match project {
            None => true,
            Some(p) => py::eq(at(&x, "project")?, p),
        } {
            out.push(x);
        }
    }
    Ok(out)
}

/// `trace_revision(trace)`: the project revision of a structured or legacy trace revision.
pub fn trace_revision(trace: &Value) -> Result<Value, Error> {
    let revision = at(trace, "revision")?;
    if let Value::Object(m) = revision {
        let format = m.get("format").unwrap_or(&Value::Null);
        if py::eq(format, &json!(2)) {
            return Ok(m.get("project").cloned().unwrap_or(Value::Null));
        }
        if py::eq(format, &json!(3))
            && one_of(
                &get_none(trace, "phase")?,
                &["baseline", "bisect", "history", "predecessor"],
            )
        {
            return Ok(m.get("project").cloned().unwrap_or(Value::Null));
        }
    }
    Ok(revision.clone())
}

fn with_revision(trace: &Value) -> Result<Value, Error> {
    Ok(py::merge(
        trace,
        json!({"revision": trace_revision(trace)?}),
    ))
}

/// `running(c, project)`.
pub fn running(c: &Store, project: &Value) -> Result<Value, Error> {
    match unfinished(c, Some(project))?.first() {
        Some(trace) => with_revision(trace),
        None => Ok(Value::Null),
    }
}

/// `owes(c)`: projects with outstanding or escaped deferrals, read without scanning the ledger.
pub fn owes(c: &Store) -> Result<Vec<Value>, Error> {
    let sql = "select distinct json_extract(data, '$.project') from records where kind='deferral' \
               and json_extract(data, '$.state') in ('outstanding','escaped') \
               and json_extract(data, '$.mode') is not 'post_deploy'";
    let mut stmt = c
        .db()
        .prepare(sql)
        .map_err(|e| Error::new("storage", e.to_string()))?;
    let rows = stmt
        .query_map([], |r| {
            Ok(match r.get_ref(0)? {
                rusqlite::types::ValueRef::Null => Value::Null,
                rusqlite::types::ValueRef::Integer(i) => json!(i),
                rusqlite::types::ValueRef::Real(f) => json!(f),
                rusqlite::types::ValueRef::Text(t) => json!(String::from_utf8_lossy(t)),
                rusqlite::types::ValueRef::Blob(_) => Value::Null,
            })
        })
        .map_err(|e| Error::new("storage", e.to_string()))?;
    let mut found = Vec::new();
    for r in rows {
        found.push(r.map_err(|e| Error::new("storage", e.to_string()))?);
    }
    set_of(found)
}

/// `lease_seconds(p)`: longer than one run.
pub fn lease_seconds(p: &Value) -> Result<i64, Error> {
    let timeout = get_or(at(p, "policy")?, "timeout", json!(90))?;
    let t = match &timeout {
        Value::Bool(true) => 1,
        Value::Number(n) if n.as_f64().is_some_and(|f| f > 0.0) => match n.as_i64() {
            Some(i) => i.min(300),
            None => {
                let f = n.as_f64().unwrap_or(300.0);
                if f < 300.0 { f as i64 } else { 300 }
            }
        },
        _ => 300,
    };
    Ok(t + 600)
}

/// `leased(trace, holder)`: another holder's lease has not expired.
pub fn leased(trace: &Value, holder: &str) -> Result<bool, Error> {
    let lease = or_empty(&get_none(trace, "lease")?);
    let who = get_none(&lease, "holder")?;
    if who.is_null() || who == holder {
        return Ok(false);
    }
    let expires = get_or(&lease, "expires", json!(0))?;
    Ok(py::cmp(&expires, &json!(now())).ok_or_else(|| raised("TypeError"))? == Ordering::Greater)
}

/// The holder a trace's lease names, with `default` when it names none.
fn lease_holder(trace: &Value, default: &str) -> Result<Value, Error> {
    get_or(
        &or_empty(&get_none(trace, "lease")?),
        "holder",
        json!(default),
    )
}

/// `take(c, trace, holder, p)`.
pub fn take(c: &Store, trace: &Value, holder: &str, p: &Value) -> Result<Value, Error> {
    require(
        !leased(trace, holder)?,
        "busy",
        "another holder is tracing this project",
    )?;
    let lease = json!({"holder": holder, "expires": now() + lease_seconds(p)?});
    put(
        c,
        "assurance_trace",
        at(trace, "id")?,
        &py::merge(trace, json!({"lease": lease})),
        Some(at(trace, "rev")?),
    )
}

/// `start(c, p, check, holder)`: trace the active release first.
pub fn start(c: &Store, p: &Value, check: &Value, holder: &str) -> Result<Value, Error> {
    let pid = at(p, "id")?;
    for x in unfinished(c, Some(pid))? {
        if py::eq(at(&x, "check")?, check) {
            return Ok(x);
        }
    }
    let deployment = c.need_value("deployment", pid)?;
    let active = c.need_value("release", at(&deployment, "active")?)?;
    let mut rows = Vec::new();
    for r in debt(&ledger(c, p)?, Some(check))? {
        if get_none(&r, "mode")? != "post_deploy" {
            rows.push(r);
        }
    }
    let here = position(&active)?;
    let (mut before, mut after) = (Vec::new(), Vec::new());
    for r in &rows {
        if py::cmp(at(r, "position")?, &here).ok_or_else(|| raised("TypeError"))?
            != Ordering::Greater
        {
            before.push(r.clone());
        }
    }
    for r in &rows {
        if py::cmp(at(r, "position")?, &here).ok_or_else(|| raised("TypeError"))?
            == Ordering::Greater
        {
            after.push(r.clone());
        }
    }
    let mut chain: Vec<Value> = Vec::new();
    for row in &before {
        let release = at(row, "release")?;
        if !chain.iter().any(|x| py::eq(x, release)) {
            chain.push(release.clone());
        }
    }
    let active_id = at(&active, "id")?.clone();
    if chain.last().is_none_or(|x| !py::eq(x, &active_id)) {
        chain.push(active_id.clone());
    }
    // Test the actual predecessor rather than assuming this baseline still passes.
    let baseline = if before.is_empty() {
        Value::Null
    } else {
        get_none(
            at(&c.need_value("release", &chain[0])?, "manifest")?,
            "previous",
        )?
    };
    let watch = c
        .get_value("assurance_watch", pid)?
        .unwrap_or_else(|| json!({"checks": {}}));
    let checks = at(&watch, "checks")?;
    let mark = get_none(checks, check.as_str().unwrap_or_default())?;
    let ids = |rows: &[Value]| -> Result<Vec<Value>, Error> {
        rows.iter().map(|r| at(r, "id").cloned()).collect()
    };
    let trace = json!({"project": pid, "check": check, "state": "running", "active": active_id,
        "revision": {"project": at(p, "rev")?, "format": 2}, "deferrals": ids(&before)?, "chain": chain,
        "baseline": baseline, "phase": "active", "rolled_back": ids(&after)?, "lo": 0,
        "hi": chain.len() as i64 - 1, "runs": [], "started": now(), "cadence_mark": mark,
        "lease": {"holder": holder, "expires": now() + lease_seconds(p)?}});
    let Value::String(name) = check else {
        return Err(raised("TypeError"));
    };
    let marks = py::merge(checks, json!({name.as_str(): now()}));
    put(
        c,
        "assurance_watch",
        pid,
        &py::merge(&watch, json!({"checks": marks})),
        None,
    )?;
    put(c, "assurance_trace", &json!(uid()), &trace, None)
}

/// `measure(c, p, release_id, check)`: one check against one release's deployed source pins.
pub fn measure(
    c: &mut Store,
    p: &Value,
    release_id: &Value,
    check: &Value,
) -> Result<Value, Error> {
    let release = c.need_value("release", release_id)?;
    let pins = at(at(&release, "manifest")?, "pins")?.clone();
    let tests = match run_at(c, p, &pins, std::slice::from_ref(check)) {
        Ok(tests) => tests,
        Err(e) if e.code != FALLBACK && e.exception.is_none() => {
            if e.code == "superseded" {
                return Err(e);
            }
            return Ok(
                json!({"release": release_id, "state": "unavailable", "reason": e.code, "at": now()}),
            );
        }
        Err(e) => return Err(e),
    };
    let [test] = tests.as_slice() else {
        return Err(raised("ValueError"));
    };
    let state = at(test, "state")?;
    let mut evidence = Map::new();
    for k in ["observed", "missing", "elapsed"] {
        if let Some(v) = test.as_object().and_then(|m| m.get(k)) {
            evidence.insert(k.into(), v.clone());
        }
    }
    // Only an observed failure is evidence of a defect.
    Ok(json!({"release": release_id, "pins": pins, "at": now(),
        "state": if one_of(state, &["passed", "failed"]) { state.clone() } else { json!("unavailable") },
        "observed": state, "log_ref": get_none(test, "log_ref")?, "rc": get_none(test, "rc")?,
        "evidence": evidence}))
}

/// `target_of(trace)`: the release the next measurement runs against.
pub fn target_of(trace: &Value) -> Result<Value, Error> {
    let phase = at(trace, "phase")?;
    match phase.as_str() {
        Some("active") => Ok(at(trace, "active")?.clone()),
        Some("baseline") => Ok(at(trace, "baseline")?.clone()),
        Some("history") => index(at(trace, "remaining")?, &json!(0)),
        Some("predecessor") => Ok(at(trace, "previous")?.clone()),
        Some("rolled_back") => index(at(trace, "rolled_back_releases")?, &json!(0)),
        _ => {
            let mid = middle(trace)?;
            index(at(trace, "chain")?, &mid)
        }
    }
}

/// `(trace["lo"] + trace["hi"]) // 2`.
fn middle(trace: &Value) -> Result<Value, Error> {
    let sum = py::add(at(trace, "lo")?, at(trace, "hi")?)?;
    match py::Num::of(&sum)? {
        py::Num::Int(i) => Ok(json!(py::floordiv(i, 2))),
        py::Num::Float(_) => Err(Error::new(FALLBACK, "float bisection bounds")),
    }
}

/// `current_trace(c, trace)`.
pub fn current_trace(c: &Store, trace: &Value) -> Result<bool, Error> {
    let project = at(trace, "project")?;
    let p = c.need_value("project", project)?;
    if !py::eq(at(&p, "rev")?, &trace_revision(trace)?) {
        return Ok(false);
    }
    let deployment = get_record_or_empty(c, "deployment", project)?;
    Ok(py::eq(
        &get_none(&deployment, "active")?,
        at(trace, "active")?,
    ))
}

/// Whether `step` would run a check for this trace, read without writing: it is current and its
/// check is still registered.
pub fn would_measure(c: &Store, trace: &Value) -> Result<bool, Error> {
    if !current_trace(c, trace)? {
        return Ok(false);
    }
    let p = c.need_value("project", at(trace, "project")?)?;
    has_key(&local_checks(at(&p, "policy")?)?, at(trace, "check")?)
}

/// `audit_order(c, trace, cursor)`: visit outstanding releases before open incidents. Rotate past
/// a previous failed comparison.
pub fn audit_order(c: &Store, trace: &Value, cursor: &Value) -> Result<Vec<Value>, Error> {
    let mut keys = iterate(at(trace, "deferrals")?)?;
    keys.extend(iterate(at(trace, "rolled_back")?)?);
    let mut rows = Vec::new();
    for key in keys {
        rows.push(c.need_value("deferral", &key)?);
    }
    let mut ids = Vec::new();
    for r in &rows {
        ids.push(at(r, "release")?.clone());
    }
    let after = get_none(cursor, "after")?;
    if let Some(found) = ids.iter().position(|x| py::eq(x, &after)) {
        let offset = found + 1;
        rows.rotate_left(offset);
    }
    let retry = get_none(cursor, "retry")?;
    let rows = sorted_by(rows, |r| {
        Ok(json!([
            !py::eq(at(r, "release")?, &retry),
            at(r, "state")? == "escaped"
        ]))
    })?;
    let first = index(at(trace, "runs")?, &json!(0))?;
    let failed = at(&first, "state")? == "failed";
    let mut out = Vec::new();
    for r in rows {
        let release = at(&r, "release")?;
        if failed || !py::eq(release, at(trace, "active")?) {
            out.push(release.clone());
        }
    }
    Ok(out)
}

/// A measurement: `measure(c, p, target, check)`.
pub type Measure<'a> =
    &'a mut dyn FnMut(&mut Store, &Value, &Value, &Value) -> Result<Value, Error>;

/// `step(c, trace_id, holder)`: run at most one measurement and persist the result.
pub fn step(c: &mut Store, trace_id: &Value, holder: &str) -> Result<Value, Error> {
    step_with(c, trace_id, holder, &mut measure)
}

/// `step` with the measurement supplied, so comparison tests can replace `measure` on both sides
/// (Python by assigning `assurance.measure`) and follow every phase without running a check.
#[doc(hidden)]
pub fn step_with(
    c: &mut Store,
    trace_id: &Value,
    holder: &str,
    measure: Measure<'_>,
) -> Result<Value, Error> {
    let trace = c.need_value("assurance_trace", trace_id)?;
    if at(&trace, "state")? != "running" {
        return Ok(trace);
    }
    require(
        !leased(&trace, holder)?,
        "busy",
        "another holder is tracing this project",
    )?;
    let p = c.need_value("project", at(&trace, "project")?)?;
    if !current_trace(c, &trace)?
        || !has_key(&local_checks(at(&p, "policy")?)?, at(&trace, "check")?)?
    {
        return finish(c, &trace, "superseded", None);
    }
    let target = target_of(&trace)?;
    // Renew the lease immediately before the run and keep it durable while the writer is released.
    let trace = take(c, &trace, holder, &p)?;
    c.checkpoint()?;
    let check = at(&trace, "check")?.clone();
    let result = measure(c, &p, &target, &check)?;
    let trace = c.need_value("assurance_trace", trace_id)?;
    if !py::eq(
        &get_none(&or_empty(&get_none(&trace, "lease")?), "holder")?,
        &json!(holder),
    ) || at(&trace, "state")? != "running"
    {
        return Ok(trace); // Another holder took over after the lease expired. Its result stands.
    }
    let mut runs = iterate(at(&trace, "runs")?)?;
    runs.push(result.clone());
    let mut trace = py::merge(&trace, json!({"runs": runs}));
    if !current_trace(c, &trace)? {
        return finish(c, &trace, "superseded", None);
    }
    let state = at(&result, "state")?.clone();
    let phase = at(&trace, "phase")?.clone();
    match phase.as_str() {
        Some("active") => {
            let watch = get_record_or_empty(c, "assurance_watch", at(&p, "id")?)?;
            let audit = get_or(&watch, "audit", json!({}))?;
            let check = at(&trace, "check")?;
            value::hashable(check)?;
            let cursor = match check {
                Value::String(name) => get_or(&audit, name, json!({}))?,
                // A hashable non-text key is never among the stored names.
                _ => {
                    get(&audit, "")?;
                    json!({})
                }
            };
            // Localize the first active failure promptly. Bisecting the same failure on every
            // invocation could leave a different regression between two passing releases unseen.
            if state != "failed" || py::eq(&get_none(&cursor, "failed")?, &target) {
                let remaining = audit_order(c, &trace, &cursor)?;
                if remaining.is_empty() && state == "unavailable" {
                    return finish(c, &trace, "unavailable", None);
                }
                return history(c, &trace, remaining);
            }
            if !py::truthy(at(&trace, "deferrals")?) {
                return finish(c, &trace, "no_debt", None);
            }
            if py::truthy(at(&trace, "baseline")?) {
                if iterate(at(&trace, "runs")?)?.len() >= MAX_RUNS {
                    return finish(c, &trace, "inconclusive", None);
                }
                return save(c, &py::merge(&trace, json!({"phase": "baseline"})));
            }
            trace = py::merge(&trace, json!({"phase": "bisect"}));
        }
        Some("baseline") => {
            if state == "failed" {
                return finish(c, &trace, "baseline_failing", None);
            }
            if state != "passed" {
                return finish(c, &trace, "inconclusive", None);
            }
            trace = py::merge(&trace, json!({"phase": "bisect"}));
        }
        Some("predecessor") => {
            let failed = at(&trace, "failed")?.clone();
            return attribute(c, &trace, &failed);
        }
        Some("history") | Some("rolled_back") => {
            if state != "passed" {
                trace = py::merge(&trace, json!({"after": target}));
            }
            if state == "failed" {
                return attribute(c, &trace, &target);
            }
            let remaining = match trace.get("remaining") {
                Some(r) => r.clone(),
                None => get_none(&trace, "rolled_back_releases")?,
            };
            let rest = match &remaining {
                Value::Array(items) => items.iter().skip(1).cloned().collect(),
                Value::String(_) => return Err(Error::new(FALLBACK, "string slice")),
                // Slices are hashable since Python 3.12: a dict raises KeyError.
                Value::Object(_) => return Err(raised("KeyError")),
                _ => return Err(raised("TypeError")),
            };
            return history(c, &trace, rest);
        }
        _ => {
            let mid = middle(&trace)?;
            if state == "passed" {
                trace = py::merge(&trace, json!({"lo": py::add(&mid, &json!(1))?}));
            } else if state == "failed" {
                trace = py::merge(&trace, json!({"hi": mid}));
            } else {
                return finish(c, &trace, "inconclusive", None);
            }
        }
    }
    if py::cmp(at(&trace, "lo")?, at(&trace, "hi")?).ok_or_else(|| raised("TypeError"))?
        != Ordering::Less
    {
        let lo = at(&trace, "lo")?.clone();
        let failed = index(at(&trace, "chain")?, &lo)?;
        return attribute(c, &trace, &failed);
    }
    if iterate(at(&trace, "runs")?)?.len() >= MAX_RUNS {
        return finish(c, &trace, "inconclusive", None);
    }
    save(c, &py::merge(&trace, json!({"phase": "bisect"})))
}

/// `history(c, trace, remaining)`: audit earlier and rolled-back exposures.
pub fn history(c: &mut Store, trace: &Value, remaining: Vec<Value>) -> Result<Value, Error> {
    let runs = iterate(at(trace, "runs")?)?;
    if !remaining.is_empty() && runs.len() < MAX_RUNS {
        let active = at(trace, "active")?;
        if py::eq(&remaining[0], active) {
            // Already measured at the beginning of this trace. Check its own predecessor.
            let active = active.clone();
            return attribute(c, &py::merge(trace, json!({"after": active})), &active);
        }
        return save(
            c,
            &py::merge(trace, json!({"phase": "history", "remaining": remaining})),
        );
    }
    for run in &runs {
        if at(run, "state")? == "unavailable" {
            return finish(c, trace, "inconclusive", None);
        }
    }
    if remaining.is_empty() && at(&index(at(trace, "runs")?, &json!(0))?, "state")? == "failed" {
        return finish(c, trace, "no_debt", None);
    }
    finish(
        c,
        trace,
        if remaining.is_empty() {
            "passed"
        } else {
            "partial"
        },
        None,
    )
}

/// `attribute(c, trace, failed)`: confirm the predecessor before naming a responsible release.
pub fn attribute(c: &mut Store, trace: &Value, failed: &Value) -> Result<Value, Error> {
    let release = c.need_value("release", failed)?;
    let previous = get_none(at(&release, "manifest")?, "previous")?;
    if !py::truthy(&previous) {
        return finish(c, trace, "inconclusive", None);
    }
    let runs = iterate(at(trace, "runs")?)?;
    let mut observed: Vec<(Value, Value)> = Vec::new();
    for run in &runs {
        let key = at(run, "release")?.clone();
        value::hashable(&key)?;
        let state = at(run, "state")?.clone();
        match observed.iter_mut().find(|(k, _)| py::eq(k, &key)) {
            Some(slot) => slot.1 = state,
            None => observed.push((key, state)),
        }
    }
    value::hashable(&previous)?;
    let seen = observed
        .iter()
        .find(|(k, _)| py::eq(k, &previous))
        .map(|(_, v)| v.clone());
    if seen.is_none() && runs.len() < MAX_RUNS {
        return save(
            c,
            &py::merge(
                trace,
                json!({"phase": "predecessor", "previous": previous, "failed": failed}),
            ),
        );
    }
    let mut trace = trace.clone();
    if seen.is_none() {
        // MAX_RUNS >= 3. The failed target used the last available measurement. Recheck it first
        // next time so its own predecessor fits in the same trace, even after a restart.
        trace = py::merge(&trace, json!({"retry": failed}));
    }
    let seen = seen.unwrap_or(Value::Null);
    if seen == "failed" {
        return finish(c, &trace, "baseline_failing", None);
    }
    if seen != "passed" {
        return finish(c, &trace, "inconclusive", None);
    }
    finish(c, &trace, "escape", Some(failed))
}

/// `save(c, trace)`: an older controller must supersede a sweep that began with a failing active
/// release.
pub fn save(c: &mut Store, trace: &Value) -> Result<Value, Error> {
    let revision = json!({"project": trace_revision(trace)?, "format": 3});
    put(
        c,
        "assurance_trace",
        at(trace, "id")?,
        &py::merge(trace, json!({"revision": revision})),
        None,
    )
}

/// `finish(c, trace, outcome, responsible)`.
pub fn finish(
    c: &mut Store,
    trace: &Value,
    outcome: &str,
    responsible: Option<&Value>,
) -> Result<Value, Error> {
    let p = c.need_value("project", at(trace, "project")?)?;
    let check = at(trace, "check")?.clone();
    let responsible = responsible.cloned().unwrap_or(Value::Null);
    let mut rows: Map<String, Value> = Map::new();
    for r in debt(&ledger(c, &p)?, Some(&check))? {
        let id = at(&r, "id")?;
        let mine = within(at(trace, "deferrals")?, id)?
            || within(&get_or(trace, "rolled_back", json!([]))?, id)?;
        if mine {
            let Value::String(k) = id else {
                return Err(Error::new(FALLBACK, "non-text deferral id"));
            };
            rows.insert(k.clone(), r.clone());
        }
    }
    let mut row = Value::Null;
    for r in rows.values() {
        if py::eq(at(r, "release")?, &responsible) {
            row = r.clone();
            break;
        }
    }
    let mut outcome = outcome.to_string();
    if outcome == "escape" && !py::truthy(&row) {
        outcome = "no_debt".into();
    }
    let mut report =
        json!({"outcome": outcome, "finished": now(), "revision": trace_revision(trace)?});
    if outcome != "superseded" {
        let runs = iterate(at(trace, "runs")?)?;
        let mut passed: Map<String, Value> = Map::new();
        for run in &runs {
            if at(run, "state")? == "passed" {
                let key = at(run, "release")?;
                value::hashable(key)?;
                let Value::String(k) = key else {
                    return Err(Error::new(FALLBACK, "non-text release id"));
                };
                passed.insert(k.clone(), at(run, "pins")?.clone());
            }
        }
        let mut verified = Vec::new();
        for r in rows.values() {
            if at(r, "status")? == "outstanding" {
                let key = at(r, "release")?;
                value::hashable(key)?;
                let got = key
                    .as_str()
                    .and_then(|k| passed.get(k))
                    .cloned()
                    .unwrap_or(Value::Null);
                if py::eq(&got, at(r, "pins")?) {
                    verified.push(r.clone());
                }
            }
        }
        let first = index(&Value::Array(runs), &json!(0))?;
        let how = if at(&first, "state")? == "failed" && get(trace, "remaining")?.is_none() {
            "bisection"
        } else {
            "periodic"
        };
        report["verified"] = json!(clear(c, &verified, how)?);
    }
    if outcome == "escape" {
        report["responsible"] = responsible.clone();
        let release = c.need_value("release", &responsible)?;
        report["escape"] = escape(c, &p, &check, &release, &row, trace)?;
    } else if matches!(
        outcome.as_str(),
        "no_debt" | "baseline_failing" | "inconclusive"
    ) {
        // No ratchet and no escape: the evidence cannot name a deferred change.
        report["incident"] = incident(c, &p, &check, trace, &outcome)?;
    }
    let pid = at(&p, "id")?;
    let watch = c
        .get_value("assurance_watch", pid)?
        .unwrap_or_else(|| json!({"checks": {}}));
    let Value::Object(mut marks) = at(&watch, "checks")?.clone() else {
        return Err(Error::new(FALLBACK, "watch marks"));
    };
    let Value::Object(mut audit) = get_or(&watch, "audit", json!({}))? else {
        return Err(Error::new(FALLBACK, "watch audit"));
    };
    value::hashable(&check)?;
    let Value::String(name) = check.clone() else {
        return Err(Error::new(FALLBACK, "non-text check"));
    };
    if outcome != "superseded" {
        // This cursor can only change measurement order. Every result still needs fresh evidence.
        let mut cursor = Map::new();
        for k in ["after", "retry"] {
            if let Some(v) = get(trace, k)? {
                cursor.insert(k.into(), v.clone());
            }
        }
        let first = index(at(trace, "runs")?, &json!(0))?;
        if at(&first, "state")? == "failed" {
            cursor.insert("failed".into(), at(trace, "active")?.clone());
        }
        if !cursor.is_empty() {
            audit.insert(name.clone(), Value::Object(cursor));
        } else {
            audit.shift_remove(&name);
        }
    } else if !get_none(trace, "cadence_mark")?.is_null() {
        marks.insert(name.clone(), trace["cadence_mark"].clone());
    } else {
        marks.shift_remove(&name);
    }
    if outcome == "partial" {
        marks.insert(name, json!(0));
        c.wake_by(now());
    }
    put(
        c,
        "assurance_watch",
        pid,
        &py::merge(&watch, json!({"checks": marks, "audit": audit})),
        None,
    )?;
    let state = if outcome == "superseded" {
        "superseded"
    } else {
        "finished"
    };
    let mut data = py::merge(trace, report);
    data = py::merge(&data, json!({"state": state, "lease": null}));
    put(c, "assurance_trace", at(trace, "id")?, &data, None)
}

/// `clear(c, rows, how)`: mark deferrals verified.
pub fn clear(c: &Store, rows: &[Value], how: &str) -> Result<Vec<Value>, Error> {
    let mut verified = Vec::new();
    for row in rows {
        let id = at(row, "id")?;
        let current = c.need_value("deferral", id)?;
        if at(&current, "state")? != "verified" {
            put(
                c,
                "deferral",
                id,
                &py::merge(
                    &current,
                    json!({"state": "verified", "verified_by": how,
                "verified_at": now()}),
                ),
                None,
            )?;
            verified.push(id.clone());
        }
    }
    Ok(verified)
}

/// `incident(c, p, check, trace, kind)`: a ticket for a failure no deferred change explains.
pub fn incident(
    c: &mut Store,
    p: &Value,
    check: &Value,
    trace: &Value,
    kind: &str,
) -> Result<Value, Error> {
    let active = at(trace, "active")?;
    let release = c.need_value("release", active)?;
    let key = dig(&json!([at(p, "id")?, check, kind, active]))?;
    let version = py::str(at(at(&release, "manifest")?, "version")?);
    let name = py::str(check);
    let request = json!({"project": at(p, "id")?, "source": "assurance", "kind": "incident", "dedup": key,
        "title": format!("Periodic check {name} {} on release {version}", kind.replace('_', " ")),
        "value": format!("Restore the outcome checked by {name} in production")});
    let detail = json!({"id": key, "provider": "assurance", "release": active, "state": kind, "at": now(),
                        "metric": check});
    let ticket = work_submit(c, &request, &detail)?;
    Ok(at(&ticket, "id")?.clone())
}

/// `escape(c, p, check, release, row, trace)`: one incident per check and release. A later
/// independent regression has its own evidence.
pub fn escape(
    c: &mut Store,
    p: &Value,
    check: &Value,
    release: &Value,
    row: &Value,
    trace: &Value,
) -> Result<Value, Error> {
    let pid = at(p, "id")?.clone();
    let key = json!(dig(&json!([pid, check, at(release, "id")?]))?);
    if let Some(existing) = get_record(c, "escape", &key)?
        && py::truthy(&existing)
    {
        return Ok(existing);
    }
    let eff = settings_of(c, p)?;
    let placement = match &eff {
        Some(e) => get_or(e, "placement", json!({}))?,
        None => json!({}),
    };
    let item = get_or(&placement, check.as_str().unwrap_or_default(), json!({}))?;
    let manifest = at(release, "manifest")?;
    let version = py::str(at(manifest, "version")?);
    let name = py::str(check);
    let Value::Object(pins) = at(manifest, "pins")? else {
        return Err(raised("AttributeError"));
    };
    let mut commits: Vec<String> = Vec::new();
    for v in pins.values() {
        match v {
            Value::String(s) => commits.push(s.clone()),
            _ => return Err(raised("TypeError")),
        }
    }
    commits.sort();
    let request = json!({"project": pid, "source": "assurance", "kind": "incident", "dedup": key,
        "title": format!("Deferred check {name} failed from release {version}"),
        "value": format!("Restore the outcome checked by {name} in production")});
    let detail = json!({"id": key, "provider": "assurance", "release": at(release, "id")?, "state": "escape",
        "at": now(), "metric": check, "severity": get_or(&item, "severity", json!("high"))?,
        "commit": commits.join(",")});
    let ticket = work_submit(c, &request, &detail)?;
    let row_or = or_empty(row);
    let paths = get_or(&row_or, "paths", json!([]))?;
    let classes_now = match &eff {
        Some(e) if py::truthy(&paths) => {
            let path_list: Vec<String> = iterate(&paths)?
                .into_iter()
                .map(|x| {
                    x.as_str()
                        .map(String::from)
                        .ok_or_else(|| raised("AttributeError"))
                })
                .collect::<Result<_, _>>()?;
            json!(classify(
                c,
                p,
                e,
                &path_list,
                &[get_none(&row_or, "risk")?]
            )?)
        }
        _ => json!([]),
    };
    // Record the judgment as it was made; the classes it matches under today's globs are recorded too.
    let entry = put(
        c,
        "escape",
        &key,
        &json!({"project": pid, "check": check, "release": at(release, "id")?,
        "version": at(manifest, "version")?, "pins": at(manifest, "pins")?,
        "ticket": get_none(&row_or, "ticket")?, "risk": get_none(&row_or, "risk")?,
        "classes": get_or(&row_or, "classes", json!([]))?, "classes_now": classes_now, "paths": paths,
        "incident": at(&ticket, "id")?, "runs": at(trace, "runs")?, "trace": at(trace, "id")?,
        "recorded": now(), "state": "open"}),
        None,
    )?;
    if py::truthy(row) {
        let current = c.need_value("deferral", at(row, "id")?)?;
        put(
            c,
            "deferral",
            at(row, "id")?,
            &py::merge(&current, json!({"state": "escaped", "escape": key})),
            None,
        )?;
    }
    let mut classes: Vec<String> = iterate(at(&entry, "classes")?)?
        .into_iter()
        .chain(iterate(at(&entry, "classes_now")?)?)
        .map(|x| {
            x.as_str()
                .map(String::from)
                .ok_or_else(|| Error::new(FALLBACK, "class"))
        })
        .collect::<Result<_, _>>()?;
    classes.sort();
    classes.dedup();
    put(
        c,
        "assurance_ratchet",
        &key,
        &json!({"project": pid, "escape": key, "check": check,
        "release": at(release, "id")?, "paths": paths, "classes": classes, "state": "active",
        "created": now()}),
        None,
    )?;
    Ok(entry)
}

/// `periodic(c, a)`: owner RPC that resumes or starts traces and runs them to completion.
fn periodic(c: &mut Store, a: &Value) -> Result<Value, Error> {
    require(c.role == c.actor && c.actor == "owner", "denied", "")?;
    let keys_ok = a
        .as_object()
        .is_some_and(|m| m.keys().all(|k| k == "project" || k == "check"));
    require(keys_ok, "invalid_assurance", "")?;
    let p = c.need_value("project", at(a, "project")?)?;
    let pid = at(&p, "id")?.clone();
    let deployment = get_record_or_empty(c, "deployment", &pid)?;
    require(
        py::truthy(&get_none(&deployment, "active")?),
        "no_active_release",
        "",
    )?;
    let holder = format!(
        "rpc:{}",
        if c.request.is_empty() {
            uid()
        } else {
            c.request.clone()
        }
    );
    let policy = at(&p, "policy")?.clone();
    let mut selected: Vec<Value> = match a.get("check") {
        Some(check) => {
            require(
                has_key(&local_checks(&policy)?, check)?,
                "unknown_check",
                "",
            )?;
            vec![check.clone()]
        }
        None => {
            let mut owed = Vec::new();
            for r in debt(&ledger(c, &p)?, None)? {
                if get_none(&r, "mode")? != "post_deploy" {
                    owed.push(at(&r, "check")?.clone());
                }
            }
            let owed = set_of(owed)?;
            let known = local_checks(&policy)?;
            let both: Vec<Value> = owed
                .into_iter()
                .filter(|x| x.as_str().is_some_and(|k| known.contains_key(k)))
                .collect();
            sorted_strings(&both)?
        }
    };
    measures(c, &pid, &holder, &selected)?;
    let mut results = Vec::new();
    for current in unfinished(c, Some(&pid))? {
        require(
            !leased(&current, &holder)?,
            "busy",
            "another holder is tracing this project",
        )?;
        results.push(complete(c, at(&current, "id")?, &holder)?);
        let check = at(&current, "check")?.clone();
        selected.retain(|x| !py::eq(x, &check));
    }
    for check in selected {
        let trace = start(c, &p, &check, &holder)?;
        results.push(complete(c, at(&trace, "id")?, &holder)?);
    }
    let active = at(&c.need_value("deployment", &pid)?, "active")?.clone();
    let results: Vec<Value> = results
        .iter()
        .map(with_revision)
        .collect::<Result<_, _>>()?;
    Ok(json!({"project": pid, "release": active, "results": results}))
}

/// `delivery_baseline.run_at` is called in Rust (`run_at`), but its own chain (`delivery_baseline`'s
/// calls into `delivery`) and the incident `work.submit` may open still hold `pending` calls. Until
/// they are gone, a request in which `periodic` would run a check goes to Python before its first
/// write: `complete` commits after every step, and a request must never reach Python after a
/// commit. This follows `periodic`, `complete` and `step` up to the measurement.
fn measures(c: &Store, pid: &Value, holder: &str, selected: &[Value]) -> Result<(), Error> {
    let mut selected = selected.to_vec();
    for current in unfinished(c, Some(pid))? {
        if leased(&current, holder)? {
            return Ok(()); // `periodic` stops here with busy, after the earlier traces.
        }
        let stepped = py::eq(&lease_holder(&current, holder)?, &json!(holder));
        if stepped && would_measure(c, &current)? {
            // A measurement may open an incident through `work.submit` after a commit.
            super::work::submit_ported()?;
            return Err(crate::pending("delivery_baseline.run_at"));
        }
        let check = at(&current, "check")?.clone();
        selected.retain(|x| !py::eq(x, &check));
    }
    if !selected.is_empty() {
        // A new trace is current and its check registered, so its first step measures.
        super::work::submit_ported()?;
        return Err(crate::pending("delivery_baseline.run_at"));
    }
    Ok(())
}

/// `complete(c, trace_id, holder)`: step until finished or another holder owns the lease.
pub fn complete(c: &mut Store, trace_id: &Value, holder: &str) -> Result<Value, Error> {
    let mut trace = c.need_value("assurance_trace", trace_id)?;
    let outcome = (|| -> Result<Value, Error> {
        // The first step may take over an expired lease. If the writer changed hands
        // during our measurement, return its state without trying to acquire it again.
        while at(&trace, "state")? == "running" {
            trace = step(c, trace_id, holder)?;
            c.checkpoint()?;
            let lease = or_empty(&get_none(&trace, "lease")?);
            if !py::eq(&get_none(&lease, "holder")?, &json!(holder)) {
                break;
            }
        }
        Ok(trace.clone())
    })();
    match outcome {
        Err(e) if e.code != FALLBACK => {
            release(c, trace_id, holder)?;
            Err(e)
        }
        other => other,
    }
}

/// `release(c, trace_id, holder)`: drop an interrupted step and hand the lease back.
pub fn release(c: &mut Store, trace_id: &Value, holder: &str) -> Result<(), Error> {
    c.rollback();
    c.lock()?;
    if let Some(trace) = get_record(c, "assurance_trace", trace_id)?
        && py::truthy(&trace)
        && py::eq(
            &get_none(&or_empty(&get_none(&trace, "lease")?), "holder")?,
            &json!(holder),
        )
    {
        put(
            c,
            "assurance_trace",
            trace_id,
            &py::merge(&trace, json!({"lease": null})),
            None,
        )?;
    }
    c.checkpoint()
}

/// `due(c, p)`: the most overdue check with debt, by cadence.
pub fn due(c: &Store, p: &Value) -> Result<Option<(Value, Value)>, Error> {
    let eff = settings_of(c, p)?;
    let pid = at(p, "id")?;
    let watch = get_or(
        &get_record_or_empty(c, "assurance_watch", pid)?,
        "checks",
        json!({}),
    )?;
    let mut rows = Vec::new();
    for r in debt(&ledger(c, p)?, None)? {
        if get_none(&r, "mode")? != "post_deploy" {
            rows.push(r);
        }
    }
    let owed = set_of(
        rows.iter()
            .map(|r| at(r, "check").cloned())
            .collect::<Result<Vec<_>, _>>()?,
    )?;
    let known = local_checks(at(p, "policy")?)?;
    let both: Vec<Value> = owed
        .into_iter()
        .filter(|x| x.as_str().is_some_and(|k| known.contains_key(k)))
        .collect();
    let mut best: Option<(Value, Value)> = None;
    for check in sorted_strings(&both)? {
        let k = check.as_str().unwrap_or_default();
        let placement = match &eff {
            Some(e) => get_or(e, "placement", json!({}))?,
            None => json!({}),
        };
        let cadence = get_or(
            &get_or(&placement, k, json!({}))?,
            "cadence_seconds",
            json!(DEFAULT_CADENCE),
        )?;
        let mut since = get_none(&watch, k)?;
        if since.is_null() {
            let mut first = true;
            for r in &rows {
                if py::eq(at(r, "check")?, &check) {
                    let recorded = at(r, "recorded")?;
                    if first || less(recorded, &since)? {
                        since = recorded.clone();
                    }
                    first = false;
                }
            }
        }
        let when = if py::eq(&since, &json!(0)) {
            json!(now())
        } else {
            py::add(&since, &cadence)?
        };
        if best.as_ref().map_or(Ok(true), |b| less(&when, &b.0))? {
            best = Some((when, check.clone()));
        }
    }
    Ok(best)
}

/// The exceptions `schedule` catches: core errors, OSError, ValueError, TypeError and KeyError.
fn scheduling_error(e: &Error) -> bool {
    let mut names = vec![
        "ValueError",
        "TypeError",
        "KeyError",
        "JSONDecodeError",
        "UnicodeDecodeError",
    ];
    names.extend_from_slice(OS_ERRORS);
    caught(e, true, &names)
}

fn reason_of(e: &Error) -> String {
    match &e.exception {
        None => e.code.clone(),
        Some(name) => name.clone(),
    }
}

/// `schedule(c)`: one measurement per tick, for at most one project. A failure never holds up
/// dispatch. Ticks stay with Python for now; a step that would run a check falls back before the
/// commit that precedes it.
pub fn schedule(c: &mut Store) -> Result<(), Error> {
    if py::truthy(at(&c.need("system", "instance")?, "paused")?) {
        return Ok(()); // Dispatch may have released the writer.
    }
    let traces = unfinished(c, None)?;
    let indebted = owes(c)?;
    if traces.is_empty() && indebted.is_empty() {
        return Ok(()); // No debt and nothing to resume: no ledger scan.
    }
    let holder = format!("tick:{}", uid());
    savepoint(c, "SAVEPOINT assurance_watch")?;
    let chosen = match choose(c, &traces, &indebted, &holder) {
        Ok(x) => x,
        Err(e) if scheduling_error(&e) => {
            savepoint(c, "ROLLBACK TO assurance_watch")?;
            let logged = c.event(
                "assurance.deferred",
                "schedule",
                &json!({"reason": reason_of(&e)}),
            );
            savepoint(c, "RELEASE assurance_watch")?;
            logged?;
            None
        }
        Err(e) => {
            savepoint(c, "RELEASE assurance_watch")?;
            return Err(e);
        }
    };
    if chosen.is_some() {
        savepoint(c, "RELEASE assurance_watch")?;
    }
    let Some((_, project, trace_id)) = chosen else {
        return Ok(());
    };
    // Running a check releases the writer, so the lease is committed first. Until
    // delivery_baseline.run_at's chain holds no `pending` (see `measures`), a step that would run
    // one goes to Python before that.
    let trace = c.need_value("assurance_trace", &trace_id)?;
    if at(&trace, "state")? == "running" && !leased(&trace, &holder)? && would_measure(c, &trace)? {
        return Err(crate::pending("delivery_baseline.run_at"));
    }
    c.checkpoint()?;
    let stepped = (|| -> Result<(), Error> {
        let trace = step(c, &trace_id, &holder)?;
        if at(&trace, "state")? == "running"
            && py::eq(
                &get_none(&or_empty(&get_none(&trace, "lease")?), "holder")?,
                &json!(holder),
            )
        {
            // The tick holds the lease for one step only. The next tick continues at once.
            put(
                c,
                "assurance_trace",
                &trace_id,
                &py::merge(&trace, json!({"lease": null})),
                None,
            )?;
            c.wake_by(now());
        }
        Ok(())
    })();
    match stepped {
        Err(e) if scheduling_error(&e) => {
            release(c, &trace_id, &holder)?;
            c.event(
                "assurance.deferred",
                &py::str(&project),
                &json!({"trace": trace_id, "reason": reason_of(&e)}),
            )
        }
        other => other,
    }
}

fn savepoint(c: &Store, q: &str) -> Result<(), Error> {
    c.db()
        .execute_batch(q)
        .map_err(|e| Error::new("storage", e.to_string()))
}

/// The guarded part of `schedule`: pick the trace to resume or the check to start.
fn choose(
    c: &mut Store,
    traces: &[Value],
    indebted: &[Value],
    holder: &str,
) -> Result<Option<(Value, Value, Value)>, Error> {
    let mut projects = indebted.to_vec();
    for x in traces {
        projects.push(at(x, "project")?.clone());
    }
    let projects = sorted_strings(&set_of(projects)?)?;
    // (when, project, trace, check)
    let mut items: Vec<(Value, Value, Value, Value)> = Vec::new();
    for project in projects {
        let deployment = get_record_or_empty(c, "deployment", &project)?;
        if !py::truthy(&get_none(&deployment, "active")?) {
            continue;
        }
        let mut open = Vec::new();
        for x in traces {
            if py::eq(at(x, "project")?, &project) {
                open.push(x.clone());
            }
        }
        if !open.is_empty() {
            // Resume before starting anything new for this project.
            let mut free = None;
            for x in &open {
                if !leased(x, holder)? {
                    free = Some(x.clone());
                    break;
                }
            }
            match free {
                Some(x) => items.push((
                    json!(0),
                    project.clone(),
                    at(&x, "id")?.clone(),
                    Value::Null,
                )),
                None => {
                    let mut soonest: Option<Value> = None;
                    for x in &open {
                        let e = at(at(x, "lease")?, "expires")?.clone();
                        if soonest.as_ref().map_or(Ok(true), |s| less(&e, s))? {
                            soonest = Some(e);
                        }
                    }
                    let when = soonest
                        .and_then(|v| v.as_i64())
                        .ok_or_else(|| Error::new(FALLBACK, "non-integer lease expiry"))?;
                    c.wake_by(when);
                }
            }
        } else {
            let p = c.need_value("project", &project)?;
            if let Some((when, check)) = due(c, &p)? {
                items.push((when, project.clone(), Value::Null, check));
            }
        }
    }
    let mut chosen = None;
    if let Some(first) = items.first() {
        let mut best = first.clone();
        for x in &items[1..] {
            if less(&json!([x.0, x.1]), &json!([best.0, best.1]))? {
                best = x.clone();
            }
        }
        let when = best
            .0
            .as_i64()
            .ok_or_else(|| Error::new(FALLBACK, "non-integer schedule"))?;
        c.wake_by(when);
        chosen = if when > now() { None } else { Some(best) };
    }
    if chosen.is_some() {
        let mut busy = false;
        for x in c.all("proof")? {
            if at(&x, "state")? == "running"
                && py::cmp(&py::add(at(&x, "updated")?, &json!(600))?, &json!(now()))
                    .ok_or_else(|| raised("TypeError"))?
                    == Ordering::Greater
            {
                busy = true;
                break;
            }
        }
        if busy {
            // Candidate verification has the verifier first.
            c.wake_by(now() + 300);
            chosen = None;
        }
    }
    let Some((_, project, trace, check)) = chosen else {
        return Ok(None);
    };
    if trace.is_null() {
        let p = c.need_value("project", &project)?;
        let started = start(c, &p, &check, holder)?;
        return Ok(Some((json!(0), project, at(&started, "id")?.clone())));
    }
    Ok(Some((json!(0), project, trace)))
}

pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    match op {
        "check.predict" => super::check_placement::predict(c, a),
        "check.calibration" => super::check_placement::calibration(c, a),
        "assurance.plan" => view(c, a),
        "check.debt" => debt_view(c, a),
        "assurance.configure" => {
            require(c.role == c.actor && c.actor == "owner", "denied", "")?;
            configure(c, a)
        }
        "check.periodic" => periodic(c, a),
        _ => Err(Error::new("unknown_operation", "")),
    }
}
