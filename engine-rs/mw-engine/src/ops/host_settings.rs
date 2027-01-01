//! `engine/host_settings.py`: what the place that hosts the code enforces, read by the factory with
//! the access it already has.
//!
//! The factory never changes a setting and never asks for wider access. `read` asks GitHub through
//! `github_actions` with the connection that may already read the repository; `tick` calls
//! `schedule`, and `guardrail.look` (still Python's, engine-rs/routed.json) calls `refresh`.

use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, Store, now, require};
use serde_json::{Map, Value, json};
use std::collections::{BTreeMap, BTreeSet};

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

/// `REFUSED`: a refusal is an answer, this connection may not see it. Anything else can be a bad
/// moment, so the last reading stays.
const REFUSED: [&str; 6] = [
    "github_denied",
    "github_permissions",
    "http_401",
    "http_403",
    "http_404",
    "github_target_changed",
];

/// Rules that are no check, so they say nothing about what must pass before a merge.
const NO_CHECK: [&str; 18] = [
    "branch_name_pattern",
    "commit_author_email_pattern",
    "commit_message_pattern",
    "committer_email_pattern",
    "copilot_code_review",
    "creation",
    "deletion",
    "file_extension_restriction",
    "file_path_restriction",
    "max_file_path_length",
    "max_file_size",
    "merge_queue",
    "non_fast_forward",
    "pull_request",
    "required_linear_history",
    "required_signatures",
    "tag_name_pattern",
    "update",
];

fn is(value: Value) -> Value {
    json!({"readable": true, "value": value})
}

/// `_name(text)`: a name somebody gave a check. One that looks like a key would also keep the
/// agent's container from starting.
fn name(text: &Value) -> Result<String, Error> {
    let Value::String(t) = text else {
        return Err(Error::raised("AttributeError")); // `text.encode()`
    };
    if super::delivery_checks::SECRET.is_match(t.as_bytes()) {
        return Ok(format!("[redacted check {}]", &hash(text)?[..12]));
    }
    super::github_actions::reported_name(text)
}

/// `"prefix" + x`: TypeError unless `x` is text.
fn joined(prefix: &str, x: &Value) -> Result<Value, Error> {
    match x {
        Value::String(t) => Ok(json!(format!("{prefix}{t}"))),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `_needed(rule)`: what must pass before a merge because of this rule. `None` when this kind of
/// rule is not known here. The set comes as a list of hashable values.
fn needed(rule: &Value) -> Result<Option<Vec<Value>>, Error> {
    let kind = py::at(rule, "type")?;
    let given = py::get_default(rule, "parameters", &Value::Null)?;
    let empty = json!({});
    let more = if py::truthy(given) { given } else { &empty };
    let each = |field: &str,
                f: &dyn Fn(&Value) -> Result<Value, Error>|
     -> Result<Option<Vec<Value>>, Error> {
        let mut out = Vec::new();
        for x in py::iterate(py::at(more, field)?)? {
            let v = f(&x)?;
            py::hashable(&v)?;
            out.push(v);
        }
        Ok(Some(out))
    };
    let is_kind = |k: &str| py::eq(kind, &json!(k));
    if is_kind("required_status_checks") {
        return each("required_status_checks", &|x| {
            Ok(py::at(x, "context")?.clone())
        });
    }
    if is_kind("workflows") {
        return each("workflows", &|x| joined("workflow ", py::at(x, "path")?));
    }
    if is_kind("code_scanning") {
        return each("code_scanning_tools", &|x| {
            joined("code scanning by ", py::at(x, "tool")?)
        });
    }
    if is_kind("required_deployments") {
        return each("required_deployment_environments", &|x| {
            joined("deployment to ", x)
        });
    }
    if is_kind("code_quality") {
        return Ok(Some(vec![json!("code quality")]));
    }
    py::hashable(kind)?; // `kind in _NO_CHECK`
    Ok(kind
        .as_str()
        .is_some_and(|k| NO_CHECK.contains(&k))
        .then(Vec::new))
}

/// `_github(c, app)`: read one repository's settings from GitHub.
fn github(c: &mut Store, app: &Value) -> Result<Value, Error> {
    let branch = match py::at(app, "branch")? {
        Value::String(b) => super::github_app::quote(b),
        _ => return Err(Error::raised("TypeError")), // `quote(...)`
    };
    let target =
        super::github_actions::get_api(c, app, &format!("/branches/{branch}"), "contents")?;
    let rules = super::github_actions::pages(
        c,
        app,
        &format!("/rules/branches/{branch}"),
        "contents",
        None,
        100,
        false,
    )?;
    github_from(app, &target, &rules)
}

/// What `_github` makes of the branch and its rules as GitHub gave them.
pub fn github_from(app: &Value, target: &Value, rules: &[Value]) -> Result<Value, Error> {
    let same = match target {
        Value::Object(_) => {
            py::eq(
                py::get_default(target, "name", &Value::Null)?,
                py::at(app, "branch")?,
            ) && py::get_default(target, "protected", &Value::Null)?.is_boolean()
        }
        _ => false,
    };
    require(same, "github_target_changed", "")?;
    let empty = json!({});
    let or_empty = |v: &'_ Value| -> bool { py::truthy(v) };
    let given = py::get_default(target, "protection", &Value::Null)?;
    let classic = if or_empty(given) { given } else { &empty };
    let given = py::get_default(classic, "required_status_checks", &Value::Null)?;
    let checks = if or_empty(given) { given } else { &empty };
    let off = json!("off");
    let enforced = !py::eq(py::get_default(checks, "enforcement_level", &off)?, &off);
    let mut old: Vec<Value> = Vec::new();
    if enforced {
        let contexts = py::get_default(checks, "contexts", &Value::Null)?;
        if py::truthy(contexts) {
            for x in py::iterate(contexts)? {
                py::hashable(&x)?;
                old.push(x);
            }
        }
        let listed = py::get_default(checks, "checks", &Value::Null)?;
        if py::truthy(listed) {
            for x in py::iterate(listed)? {
                let context = py::at(&x, "context")?.clone();
                py::hashable(&context)?;
                old.push(context);
            }
        }
    }
    let mut asked = Vec::new();
    for rule in rules {
        asked.push(needed(rule)?);
    }
    let new: Vec<Value> = asked.iter().flatten().flatten().cloned().collect();
    let unknown = asked.iter().any(Option::is_none);
    let mut names = BTreeSet::new();
    for x in old.iter().chain(&new) {
        names.insert(name(x)?);
    }
    let both = !names.is_empty();
    let mut result = Map::new();
    result.insert(
        "merge.checks".into(),
        is(json!(names.into_iter().take(50).collect::<Vec<_>>())),
    );
    if unknown && !both {
        let why = json!("The host has a kind of rule here that the factory does not know");
        result = Map::new();
        result.insert("merge.checks".into(), may_not(why.clone()));
        result.insert("merge.skip".into(), may_not(why));
    } else if !new.is_empty() || unknown || old.is_empty() {
        // The list of those who may go around a rule is shown only to people who can change the rule.
        let skip = if !new.is_empty() || unknown {
            may_not(json!(
                "The host does not show this connection who can skip its rules"
            ))
        } else {
            is(json!("everybody"))
        };
        result.insert("merge.skip".into(), skip);
    } else {
        let admins = py::eq(py::at(checks, "enforcement_level")?, &json!("non_admins"));
        result.insert(
            "merge.skip".into(),
            is(json!(if admins { "administrators" } else { "nobody" })),
        );
    }
    let mut approvals = Vec::new();
    for r in rules {
        if py::eq(py::at(r, "type")?, &json!("pull_request")) {
            let zero = json!(0);
            approvals.push(
                py::get_default(
                    py::at(r, "parameters")?,
                    "required_approving_review_count",
                    &zero,
                )?
                .clone(),
            );
        }
    }
    let protected = py::at(target, "protected")?;
    let open = approvals.iter().any(py::truthy)
        || !py::truthy(protected)
        || !py::truthy(py::get_default(classic, "enabled", protected)?);
    let approvals_seen = if open {
        let mut most = approvals.first().cloned().unwrap_or(json!(0));
        for x in approvals.iter().skip(1) {
            if py::lt(&most, x)? {
                most = x.clone();
            }
        }
        is(most)
    } else {
        may_not(json!(
            "The host does not show this connection the reviews that its branch protection asks for"
        ))
    };
    result.insert("merge.approvals".into(), approvals_seen);
    Ok(Value::Object(result))
}

/// `read(c, p, repo)`: read one repository's settings again and keep what was seen. A failure is
/// kept too and stops nothing.
pub fn read(c: &mut Store, p: &Value, repo: &str) -> Result<Value, Error> {
    let id = py::at(p, "id")?;
    let found = connection(c, id, &json!(repo))?;
    let name = key(id, &json!(repo))?;
    let old = c.get(KIND, &name)?.unwrap_or_else(|| json!({}));
    let Some(app) = found else {
        return Ok(old);
    };
    let mut row = py::merge(
        &old,
        json!({
            "project": id,
            "repo": repo,
            "tried": now(),
            "connection": [py::at(&app, "id")?, py::at(&app, "rev")?],
        }),
    );
    match github(c, &app) {
        Ok(settings) => {
            row = py::merge(
                &row,
                json!({"settings": settings, "read": now(), "problem": null}),
            );
        }
        Err(e)
            if py::is_error(&e)
                || ["KeyError", "TypeError", "ValueError", "AttributeError"]
                    .iter()
                    .any(|cls| py::raised(&e, cls)) =>
        {
            let code = if py::is_error(&e) {
                e.code.clone()
            } else {
                "invalid_response".to_string()
            };
            row = py::merge(&row, json!({"problem": code}));
            if REFUSED.contains(&code.as_str()) {
                row = py::merge(&row, json!({"settings": {}, "read": now()}));
            }
        }
        Err(e) => return Err(e),
    }
    let Value::Object(data) = row else {
        return Err(Error::raised("TypeError"));
    };
    c.put(KIND, &name, &data, None)
}

/// `refresh(c, p)`: before somebody examines the project. When the host has a bad moment, the
/// others would only wait for it too.
pub fn refresh(c: &mut Store, p: &Value) -> Result<(), Error> {
    for repo in repos(p)? {
        if due(c, p, &repo, 0)? {
            let problem = read(c, p, &repo)?;
            let problem = py::at(&problem, "problem")?;
            let bad = match problem {
                Value::Null => false,
                Value::String(code) => {
                    code != "invalid_response" && !REFUSED.contains(&code.as_str())
                }
                _ => true,
            };
            if bad {
                return Ok(());
            }
        }
    }
    Ok(())
}

/// `schedule(c)`: once a day for a project that somebody examines. One repository for each pass.
pub fn schedule(c: &mut Store) -> Result<(), Error> {
    let mut examined = Vec::new();
    for row in c.all("guardrail_look")? {
        let project = py::at(&row, "project")?.clone();
        py::hashable(&project)?;
        examined.push(project);
    }
    let mut chosen = Vec::new();
    for p in c.all("project")? {
        let id = py::at(&p, "id")?;
        py::hashable(id)?;
        if examined.iter().any(|e| py::eq(e, id)) {
            chosen.push(p);
        }
    }
    for p in chosen {
        for repo in repos(&p)? {
            if due(c, &p, &repo, DAY)? {
                read(c, &p, &repo)?;
                return Ok(());
            }
        }
    }
    Ok(())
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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::github_actions::fake;
    use crate::ops::twin::{Twin, show};

    /// A check name shaped like a GitHub token, built so that no source file holds one.
    fn token_like() -> String {
        concat!("gh", "p_").to_string() + &"aB3".repeat(12)
    }

    /// Each case: the branch's reply and its rules' reply, as `{"ok": ...}` or `{"error": code}`.
    fn cases() -> Vec<(&'static str, Value, Value)> {
        let rules = |r: Value| json!({"ok": r});
        let branch = |name: &str, protected: bool, protection: Value| json!({"ok": {"name": name, "protected": protected, "protection": protection}});
        let many: Vec<String> = (0..60).map(|i| format!("check {i:02}")).collect();
        vec![
            ("b0", json!({"error": "http_404"}), rules(json!([]))),
            (
                "b1",
                json!({"error": "github_unreachable"}),
                rules(json!([])),
            ),
            ("b2", branch("other", true, json!({})), rules(json!([]))),
            ("b3", branch("b3", false, Value::Null), rules(json!([]))),
            (
                "b4",
                branch(
                    "b4",
                    true,
                    json!({"enabled": true, "required_status_checks": {
                        "enforcement_level": "non_admins", "contexts": ["ci", "lint"],
                        "checks": [{"context": "ci", "app_id": 1}, {"context": "build"}]}}),
                ),
                rules(json!([])),
            ),
            (
                "b5",
                branch(
                    "b5",
                    true,
                    json!({"required_status_checks": {"enforcement_level": "everyone", "contexts": ["ci"]}}),
                ),
                rules(json!([
                    {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "x"}]}},
                    {"type": "pull_request", "parameters": {"required_approving_review_count": 2}},
                    {"type": "workflows", "parameters": {"workflows": [{"path": ".github/workflows/a.yml"}]}},
                    {"type": "code_scanning", "parameters": {"code_scanning_tools": [{"tool": "CodeQL"}]}},
                    {"type": "required_deployments", "parameters": {"required_deployment_environments": ["prod"]}},
                    {"type": "code_quality"},
                    {"type": "non_fast_forward"},
                    {"type": "deletion", "parameters": null}
                ])),
            ),
            (
                "b6",
                branch("b6", true, json!({})),
                rules(json!([{"type": "weird"}])),
            ),
            (
                "b7",
                branch(
                    "b7",
                    true,
                    json!({"required_status_checks": {"enforcement_level": "everyone", "contexts": ["ci"]}}),
                ),
                rules(json!([{"type": "weird"}])),
            ),
            (
                "b8",
                branch(
                    "b8",
                    true,
                    json!({"required_status_checks": {"enforcement_level": "non_admins",
                           "contexts": [token_like(), "ci"]}}),
                ),
                rules(json!([])),
            ),
            ("b9", branch("b9", true, json!({})), rules(json!(["x"]))),
            (
                "b10",
                branch(
                    "b10",
                    true,
                    json!({"required_status_checks": {"enforcement_level": "everyone", "contexts": [5]}}),
                ),
                rules(json!([])),
            ),
            (
                "b11",
                branch("b11", true, json!({})),
                rules(json!({"not": "a list"})),
            ),
            (
                "b12",
                branch("b12", true, json!({})),
                rules(json!([
                    {"type": "pull_request", "parameters": {"required_approving_review_count": 1}},
                    {"type": "pull_request", "parameters": {"required_approving_review_count": true}},
                    {"type": "pull_request", "parameters": {}}
                ])),
            ),
            (
                "b13",
                branch("b13", true, json!({})),
                rules(json!([{"type": "pull_request"}])),
            ),
            (
                "b14",
                branch(
                    "b14",
                    true,
                    json!({"required_status_checks": {"enforcement_level": "everyone", "contexts": many}}),
                ),
                rules(json!([])),
            ),
            (
                "rel/1.0 x",
                branch("rel/1.0 x", true, json!({"enabled": false})),
                rules(json!([])),
            ),
            (
                "b16",
                branch(
                    "b16",
                    true,
                    json!({"required_status_checks": {"enforcement_level": "off", "contexts": ["ci"]}}),
                ),
                rules(json!([])),
            ),
            (
                "b17",
                branch("b17", true, json!({})),
                rules(json!([{"parameters": {}}])),
            ),
            ("b18", branch("b18", true, json!([1])), rules(json!([]))),
            (
                "b19",
                branch("b19", true, json!({})),
                rules(json!([{"type": "workflows", "parameters": {"workflows": [{"path": 7}]}}])),
            ),
            ("b20", json!({"ok": [1, 2]}), rules(json!([]))),
        ]
    }

    fn replies() -> Map<String, Value> {
        let mut out = Map::new();
        for (branch, target, rules) in cases() {
            let b = super::super::github_app::quote(branch);
            out.insert(format!("GET /branches/{b}"), target);
            out.insert(
                format!("GET /rules/branches/{b}?per_page=100&page=1"),
                rules,
            );
        }
        out
    }

    /// The stored fields that carry a write time, which the two engines read from different clocks.
    fn untimed(v: Value) -> Value {
        match v {
            Value::Object(m) => Value::Object(
                m.into_iter()
                    .filter(|(k, _)| k != "updated")
                    .map(|(k, v)| match (k.as_str(), &v) {
                        ("tried" | "read", Value::Number(_)) => (k, json!("T")),
                        _ => (k, untimed(v)),
                    })
                    .collect(),
            ),
            Value::Array(a) => Value::Array(a.into_iter().map(untimed).collect()),
            other => other,
        }
    }

    const SEED: &str = r#"
import json
c = Context(home, "seed")
cases = json.loads((home / "cases.json").read_text())
repos = {f"r{i}": "/nonexistent/r" for i in range(len(cases))}
c.put("project", "hp", dict(project="hp", branch="main", policy={}, repos={}, mirrors=repos))
for i, (branch, _, _) in enumerate(cases):
    c.put("github_app", f"gh-{i}", dict(project="hp", repo=f"r{i}", branch=branch, enabled=True,
                                          github=dict(permissions={"contents": "read"})))
# A kept reading survives a bad moment.
c.put("host_settings", canonical(["hp", "r1"]), dict(project="hp", repo="r1", tried=5, read=5, problem=None,
      connection=["gh-1", 1], settings={"secrets.scan": dict(readable=True, value=True)}))
# Projects that somebody examines, and one that nobody does.
c.put("project", "sp", dict(project="sp", branch="main", policy={}, repos={}, mirrors={"s1": "/x", "s2": "/x", "s3": "/x", "s4": "/x"}))
c.put("project", "quiet", dict(project="quiet", branch="main", policy={}, repos={}, mirrors={"q1": "/x"}))
c.put("guardrail_look", "sp", dict(project="sp"))
for repo, branch in (("s1", "b3"), ("s2", "b4"), ("s3", "b5"), ("q1", "b3")):
    app = c.put("github_app", "gh-" + repo, dict(project=repo == "q1" and "quiet" or "sp", repo=repo, branch=branch, enabled=True,
                                                 github=dict(permissions={"contents": "read"})))
c.put("github_app", "gh-s4", dict(project="sp", repo="s4", branch="b3", enabled=False, github=dict(permissions={"contents": "read"})))
c.put("host_settings", canonical(["sp", "s1"]), dict(project="sp", repo="s1", tried=4000000000, problem=None, connection=["gh-s1", 1]))
c.put("host_settings", canonical(["sp", "s2"]), dict(project="sp", repo="s2", tried=4000000000, problem=None, connection=["gh-s2", 7]))
c.unlock()
c.close()
"#;

    const PYTHON: &str = r#"
import json
import github_app
import host_settings
replies = json.loads((home / "replies.json").read_text())

def api(c, app, method, path, permissions, body=None):
    r = replies.get(f"{method} {path}")
    if r is None:
        raise Error("github_unreachable")
    if "error" in r:
        raise Error(r["error"])
    return r["ok"]

github_app.api = api
cases = json.loads((home / "cases.json").read_text())
c = Context(home, "r")
p = c.need("project", "hp")
for i in range(len(cases)):
    show(lambda: host_settings.read(c, p, f"r{i}"))
c.close()
c = Context(home, "r")
show(lambda: (host_settings.refresh(c, c.need("project", "hp")), c.all("host_settings"))[1])
c.close()
c = Context(home, "r")
show(lambda: (host_settings.schedule(c), c.all("host_settings"))[1])
show(lambda: (host_settings.schedule(c), c.all("host_settings"))[1])
c.close()
"#;

    #[test]
    fn reading_the_host_matches_python() {
        let twin = Twin::new();
        let cases: Vec<Value> = cases()
            .into_iter()
            .map(|(b, t, r)| json!([b, t, r]))
            .collect();
        let n = cases.len();
        std::fs::write(
            twin.home.join("cases.json"),
            Value::Array(cases).to_string(),
        )
        .expect("cases");
        std::fs::write(
            twin.home.join("replies.json"),
            Value::Object(replies()).to_string(),
        )
        .expect("replies");
        twin.python(SEED);
        fake::REPLIES.with(|r| {
            let mut r = r.borrow_mut();
            r.clear();
            for (k, v) in replies() {
                r.insert(k, vec![v]);
            }
        });
        let mut got = Vec::new();
        {
            let mut c = twin.store();
            let p = c.need("project", "hp").expect("hp");
            for i in 0..n {
                got.push(show(read(&mut c, &p, &format!("r{i}"))));
            }
            c.rollback();
        }
        {
            let mut c = twin.store();
            let p = c.need("project", "hp").expect("hp");
            got.push(show(
                refresh(&mut c, &p).and_then(|()| Ok(json!(c.all(KIND)?))),
            ));
            c.rollback();
        }
        {
            let mut c = twin.store();
            got.push(show(
                schedule(&mut c).and_then(|()| Ok(json!(c.all(KIND)?))),
            ));
            got.push(show(
                schedule(&mut c).and_then(|()| Ok(json!(c.all(KIND)?))),
            ));
            c.rollback();
        }
        let python = twin.python(PYTHON);
        assert_eq!(python.len(), n + 3);
        for (i, (g, w)) in got.iter().zip(&python).enumerate() {
            assert_eq!(untimed(g.clone()), untimed(w.clone()), "case {i}");
        }
        // Each pass reads one repository: s2, whose connection changed, then s3, never read.
        let first = serde_json::to_string(&got[n + 1]).expect("json");
        let second = serde_json::to_string(&got[n + 2]).expect("json");
        assert!(
            first.contains("gh-s2") && !first.contains("\"repo\":\"s3\""),
            "{first}"
        );
        assert!(second.contains("\"repo\":\"s3\""), "{second}");
        // The readings cover every branch of `_github`.
        let text = serde_json::to_string(&got).expect("json");
        for needle in [
            "administrators",
            "everybody",
            "redacted check",
            "invalid_response",
            "github_target_changed",
            "github_page",
            "code scanning by CodeQL",
            "deployment to prod",
            "check 49",
        ] {
            assert!(text.contains(needle), "{needle} not reached");
        }
        assert!(!text.contains("check 50"), "50 names at most");
    }
}
