//! `engine/host_settings.py`: what the place that hosts the code enforces, read by the factory with
//! the access it already has.
//!
//! Rust holds what reads the kept settings: `current`, `leads`, `cite` and `observe`. Reading the
//! host (`read`, `refresh`, `schedule`) is Python's (engine-rs/routed.json). A request that would
//! read it goes to Python before any effect: `guardrail.look` when a repository is due, and `tick`
//! when `schedule` would read one.

use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, Store, now, require};
use serde_json::{Map, Value, json};
use std::collections::{BTreeMap, BTreeSet};

/// The name of this module's routed change.
pub const ROUTE: &str = "host_settings";
pub const KIND: &str = "host_settings";
pub const DAY: i64 = 86400;
const GOOD: i64 = 7 * DAY;

/// `SETTINGS`: each setting with what it says and the question it speaks to.
pub const SETTINGS: [(&str, &str, &str); 6] = [
    (
        "merge.checks",
        "The checks that must pass before a merge to the main branch",
        "shipping.gate",
    ),
    (
        "merge.skip",
        "Who can merge although such a check failed",
        "shipping.gate",
    ),
    (
        "merge.approvals",
        "At least how many others must approve before a merge to the main branch",
        "review.independent",
    ),
    (
        "secrets.scan",
        "Whether the host looks for credentials in the code",
        "secrets.new",
    ),
    (
        "secrets.push",
        "Whether the host refuses a push that holds a credential",
        "secrets.new",
    ),
    (
        "dependencies.alerts",
        "Whether the host reports known holes in dependencies",
        "security.dependencies",
    ),
];

/// `{(repo, name): row}` in insertion order, as `current` builds it.
pub type Settings = Vec<((String, String), Value)>;

/// `settings.get((repo, name))`.
fn find<'a>(settings: &'a Settings, repo: &str, name: &str) -> Option<&'a Value> {
    settings
        .iter()
        .find(|((r, n), _)| r == repo && n == name)
        .map(|(_, row)| row)
}

fn may_not(why: Value) -> Value {
    json!({"readable": false, "why": why})
}

/// `key(project, repo)`.
pub fn key(project: &Value, repo: &Value) -> Result<String, Error> {
    canonical(&json!([project, repo])).map_err(|_| Error::raised("ValueError"))
}

/// `_connection(c, project, repo)`: the connection that may already read this repository.
fn connection(c: &Store, project: &Value, repo: &Value) -> Result<Option<Value>, Error> {
    let mut apps = c.all("github_app")?;
    let mut ids = Vec::new();
    for app in &apps {
        ids.push(py::at(app, "id")?.clone());
    }
    for id in &ids {
        py::hashable(id)?;
    }
    let mut order: Vec<usize> = (0..apps.len()).collect();
    let mut failed = None;
    order.sort_by(|a, b| {
        py::ordering(&ids[*a], &ids[*b]).unwrap_or_else(|e| {
            failed.get_or_insert(e);
            std::cmp::Ordering::Equal
        })
    });
    if let Some(e) = failed {
        return Err(e);
    }
    for i in order {
        let app = std::mem::take(&mut apps[i]);
        if py::eq(py::at(&app, "project")?, project)
            && py::eq(py::at(&app, "repo")?, repo)
            && py::truthy(py::at(&app, "enabled")?)
            && py::within(
                py::at(py::at(&app, "github")?, "permissions")?,
                &json!("contents"),
            )?
        {
            return Ok(Some(app));
        }
    }
    Ok(None)
}

/// `sorted(p["mirrors"])`.
fn repos(p: &Value) -> Result<Vec<String>, Error> {
    let mut out = Vec::new();
    for repo in py::iterate(py::at(p, "mirrors")?)? {
        out.push(
            repo.as_str()
                .ok_or_else(|| {
                    Error::new(mw_store::FALLBACK, "a repository name that is not text")
                })?
                .to_string(),
        );
    }
    out.sort();
    Ok(out)
}

/// `_due(c, p, repo, age)`: whether the repository's settings would be read again.
fn due(c: &Store, p: &Value, repo: &str, age: i64) -> Result<bool, Error> {
    let id = py::at(p, "id")?;
    let Some(found) = connection(c, id, &json!(repo))? else {
        return Ok(false);
    };
    let row = c
        .get(KIND, &key(id, &json!(repo))?)?
        .unwrap_or_else(|| json!({}));
    let same = json!([py::at(&found, "id")?, py::at(&found, "rev")?]);
    if !py::eq(py::get_default(&row, "connection", &Value::Null)?, &same) {
        return Ok(true);
    }
    py::le(py::at(&row, "tried")?, &json!(now() - age))
}

/// Whether `refresh(c, p)` would read the host: some repository is due.
pub fn refreshes(c: &Store, p: &Value) -> Result<bool, Error> {
    for repo in repos(p)? {
        if due(c, p, &repo, 0)? {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Whether `schedule(c)` would read the host: a project that somebody examines has a repository
/// that was read a day ago or longer.
pub fn scheduled(c: &Store) -> Result<bool, Error> {
    let mut examined = Vec::new();
    for row in c.all("guardrail_look")? {
        let project = py::at(&row, "project")?.clone();
        py::hashable(&project)?;
        examined.push(project);
    }
    if examined.is_empty() {
        return Ok(false);
    }
    for p in c.all("project")? {
        let id = py::at(&p, "id")?;
        if !examined.iter().any(|e| py::eq(e, id)) {
            continue;
        }
        for repo in repos(&p)? {
            if due(c, &p, &repo, DAY)? {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

/// `current(c, p)`: every setting of every repository as it was last seen, or why it cannot be
/// seen.
pub fn current(c: &Store, p: &Value) -> Result<Settings, Error> {
    let id = py::at(p, "id")?;
    let mut out = Settings::new();
    for repo in repos(p)? {
        let row = c
            .get(KIND, &key(id, &json!(repo))?)?
            .unwrap_or_else(|| json!({}));
        let connected = connection(c, id, &json!(repo))?.is_some();
        for (name, _, _) in SETTINGS {
            let seen = if !connected {
                may_not(json!(
                    "The factory is not connected to the host of this repository"
                ))
            } else if !py::within(&row, &json!("settings"))? {
                may_not(json!("The host could not be read yet"))
            } else {
                let found = py::get_default(py::at(&row, "settings")?, name, &Value::Null)?;
                if py::truthy(found) {
                    found.clone()
                } else {
                    may_not(json!("The factory's connection may not read this"))
                }
            };
            let Value::Object(mut seen) = seen else {
                return Err(Error::raised("TypeError"));
            };
            let read = py::get_default(&row, "read", &json!(0))?.clone();
            let until = py::add(&read, &json!(GOOD))?;
            seen.insert("at".into(), read);
            seen.insert("until".into(), until);
            out.push(((repo.clone(), name.to_string()), Value::Object(seen)));
        }
    }
    Ok(out)
}

/// `_counts(row)`: readable and read recently enough.
fn counts(row: &Value) -> Result<bool, Error> {
    Ok(py::truthy(py::at(row, "readable")?) && py::lt(&json!(now()), py::at(row, "until")?)?)
}

/// `{question: {setting: repositories}}`.
pub type Leads = BTreeMap<String, BTreeMap<String, BTreeSet<String>>>;

/// `leads(settings)`: a setting that is on can answer a question that nobody could answer before.
pub fn leads(settings: &Settings) -> Result<Leads, Error> {
    let mut found = Leads::new();
    for ((repo, name), row) in settings {
        if counts(row)? && py::truthy(py::at(row, "value")?) && name != "merge.skip" {
            let question = SETTINGS
                .iter()
                .find(|(n, _, _)| n == name)
                .map(|(_, _, q)| *q)
                .ok_or_else(|| Error::raised("KeyError"))?;
            found
                .entry(question.to_string())
                .or_default()
                .entry(name.clone())
                .or_default()
                .insert(repo.clone());
        }
    }
    Ok(found)
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// `cite(settings, item)`: accept a setting as evidence if it still says what was seen.
pub fn cite(settings: &Settings, item: &Value) -> Result<Value, Error> {
    let (repo, setting) = (py::at(item, "repo")?, py::at(item, "setting")?);
    let row = match (repo.as_str(), setting.as_str()) {
        (Some(r), Some(s)) => find(settings, r, s),
        _ => None,
    };
    let row = row.filter(|r| py::truthy(r));
    require(
        row.is_some(),
        "invalid_evidence",
        "repo and setting are those listed under host in questions.json.",
    )?;
    let row = row.unwrap_or(&Value::Null);
    if !counts(row)? {
        let why = py::get_default(row, "why", &Value::Null)?;
        let why = if py::truthy(why) {
            py::str(why)
        } else {
            "It was read too long ago.".into()
        };
        return Err(Error::new("setting_unreadable", why));
    }
    let value = py::at(row, "value")?;
    require(
        hash(py::at(item, "value")?)? == hash(value)?,
        "stale_source",
        "This setting does not say that now. Look at it again.",
    )?;
    // The name is there a second time as `id`, because an older version tells two findings apart
    // by that.
    let Value::Object(m) = item else {
        return Err(Error::raised("AttributeError"));
    };
    let mut out: Map<String, Value> = m
        .iter()
        .filter(|(k, _)| k.as_str() != "value")
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    out.insert("id".into(), setting.clone());
    out.insert("mark".into(), json!(hash(value)?));
    out.insert("at".into(), py::at(row, "at")?.clone());
    out.insert("until".into(), py::at(row, "until")?.clone());
    out.insert("caught".into(), json!("nothing"));
    Ok(Value::Object(out))
}

/// `observe(settings, item)`: what a cited setting says now, its status and what the report
/// shows.
pub fn observe(settings: &Settings, item: &Value) -> Result<(&'static str, Value), Error> {
    let (repo, setting) = (py::at(item, "repo")?, py::at(item, "setting")?);
    py::hashable(repo)?;
    py::hashable(setting)?;
    let unknown = may_not(Value::Null);
    let row = match (repo.as_str(), setting.as_str()) {
        (Some(r), Some(s)) => find(settings, r, s).unwrap_or(&unknown),
        _ => &unknown,
    };
    let mut public = Map::new();
    for k in ["kind", "repo", "setting", "runs"] {
        if let Some(v) = item.get(k) {
            public.insert(k.into(), v.clone());
        }
    }
    if !py::truthy(py::at(row, "readable")?) {
        let why = py::at(row, "why")?;
        if py::truthy(why) {
            public.insert("detail".into(), why.clone());
        }
        return Ok(("unavailable", Value::Object(public)));
    }
    public.insert("value".into(), py::at(row, "value")?.clone());
    public.insert("at".into(), py::at(row, "at")?.clone());
    let status = if py::le(py::at(row, "until")?, &json!(now()))? {
        "expired"
    } else if py::eq(&json!(hash(py::at(row, "value")?)?), py::at(item, "mark")?) {
        "holds"
    } else {
        "changed"
    };
    Ok((status, Value::Object(public)))
}
