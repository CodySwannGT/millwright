//! `engine/publisher_recovery.py`: read existing publication outcomes after a restore. No provider
//! writes or new approvals. Helper only (`effects.reconcile` in signals.py calls `readback`);
//! `github_actions.confirm_comment` and `github_actions.reconcile` are not in Rust yet.

use crate::py;
use crate::py::value::{getitem, hashable};
use mw_core::digest;
use mw_store::{Error, Store, id_text, require, safe, stored};
use serde_json::{Map, Value, json};

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

/// `key in v` for a dict, list or string; TypeError otherwise.
fn has(v: &Value, key: &str) -> Result<bool, Error> {
    match v {
        Value::Object(_) | Value::Array(_) | Value::String(_) => Ok(py::contains(v, &json!(key))),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `set(v)` for a dict's keys, a list's items or a string's characters.
fn keys(v: &Value) -> Result<Vec<Value>, Error> {
    match v {
        Value::Object(m) => Ok(m.keys().map(|k| json!(k)).collect()),
        Value::Array(a) => {
            for x in a {
                hashable(x)?;
            }
            Ok(a.clone())
        }
        Value::String(s) => Ok(s.chars().map(|c| json!(c.to_string())).collect()),
        _ => Err(Error::raised("TypeError")),
    }
}

fn same_set(items: &[Value], want: &[&str]) -> bool {
    let has_all = want
        .iter()
        .all(|w| items.iter().any(|i| py::eq(i, &json!(w))));
    let only = items
        .iter()
        .all(|i| want.iter().any(|w| py::eq(i, &json!(w))));
    has_all && only
}

fn get(v: &Value, k: &str) -> Value {
    v.get(k).cloned().unwrap_or(Value::Null)
}

/// `historical(c, kind, ident, matches)`: the one recorded revision of a binding that `matches`.
pub fn historical(
    c: &Store,
    kind: &str,
    ident: &Value,
    matches: &dyn Fn(&Value) -> Result<bool, Error>,
) -> Result<Value, Error> {
    // Older snapshots identify the binding by revision or by a digest that
    // includes it. A reconnected binding need not have the original revision.
    let Some(ident) = id_text(ident)? else {
        return Err(Error::new("publication_history", ""));
    };
    let rows: Vec<String> = {
        let mut stmt = c
            .db()
            .prepare("select data from events where kind=? and id=? order by seq")
            .map_err(|e| Error::new("storage", e.to_string()))?;
        let rows = stmt
            .query_map((kind, ident.as_str()), |r| r.get::<_, String>(0))
            .map_err(|e| Error::new("storage", e.to_string()))?;
        rows.collect::<Result<_, _>>()
            .map_err(|e| Error::new("storage", e.to_string()))?
    };
    let mut selected = Vec::new();
    for data in rows {
        let record = getitem(&stored(&data)?, "body")?.clone();
        if has(&record, "rev")? && matches(getitem(&record, "rev")?)? {
            selected.push(record);
        }
    }
    require(selected.len() == 1, "publication_history", "")?;
    Ok(selected.swap_remove(0))
}

/// `git(c, effect, args)`.
pub fn git(c: &mut Store, effect: &Value, args: &Map<String, Value>) -> Result<Value, Error> {
    require(args.is_empty(), "publication_arguments", "")?;
    let (remote, reference, sha) = (
        getitem(effect, "remote")?,
        getitem(effect, "ref")?,
        getitem(effect, "sha")?,
    );
    let current = c.need_value("git_remote", remote)?;
    let enabled = py::truthy(py::get_or(&current, "enabled", &json!(true)));
    require(
        enabled && has(getitem(&current, "actions")?, "fetch")?,
        "publication_disabled",
        "",
    )?;
    let instance = c.instance.clone();
    let id = getitem(effect, "id")?.clone();
    let matches = |rev: &Value| -> Result<bool, Error> {
        Ok(py::eq(
            &json!(hash(&json!([instance, remote, rev, reference, sha]))?),
            &id,
        ))
    };
    let prior = historical(c, "git_remote", remote, &matches)?;
    let same = ["project", "repo", "url", "github_app"]
        .iter()
        .all(|k| py::eq(&get(&current, k), &get(&prior, k)));
    require(
        has(getitem(&prior, "actions")?, "publish")? && same,
        "publication_target",
        "",
    )?;
    if py::eq(getitem(effect, "state")?, &json!("confirmed")) {
        return Ok(effect.clone());
    }
    let pending = py::eq(getitem(effect, "state")?, &json!("pending"));
    let target = pending && {
        let ticket = match getitem(effect, "ticket")? {
            Value::String(s) => {
                safe(s)?;
                s.clone()
            }
            _ => return Err(Error::new("invalid_id", "")),
        };
        py::eq(reference, &json!(format!("refs/heads/agent/{ticket}")))
    };
    require(target, "publication_target", "")?;
    let observed = super::publication::head(c, &current, reference)?;
    require(py::eq(&json!(observed), sha), "remote_reconciliation", "")?;
    let ident = super::publication::key(getitem(effect, "id")?)?;
    let confirmed = py::merge(effect, json!({"state": "confirmed", "receipt": sha}));
    super::publication::put(c, "git_effect", &ident, &confirmed, getitem(effect, "rev")?)
}

/// `github(c, effect, args)`.
pub fn github(c: &mut Store, effect: &Value, args: &Map<String, Value>) -> Result<Value, Error> {
    let operation = getitem(effect, "operation")?.clone();
    let op = |s: &str| py::eq(&operation, &json!(s));
    require(
        op("github.issue") || op("github.comment") || op("github.merge"),
        "publication_operation",
        "",
    )?;
    let app = c.need_value("github_app", getitem(effect, "app")?)?;
    let action = if op("github.merge") {
        "merge"
    } else {
        "issues"
    };
    let reader = if op("github.merge") { "checks" } else { "sync" };
    require(
        py::truthy(getitem(&app, "enabled")?) && has(getitem(&app, "actions")?, reader)?,
        "publication_disabled",
        "",
    )?;
    let matches =
        |rev: &Value| -> Result<bool, Error> { Ok(py::eq(rev, getitem(effect, "revision")?)) };
    let prior = historical(c, "github_app", getitem(effect, "app")?, &matches)?;
    let is_int = |v: Option<&Value>| v.is_some_and(|v| v.is_i64() || v.is_u64());
    let github_ids = |v: &Value, k: &str| -> Result<Option<Value>, Error> {
        let empty = json!({});
        let g = py::get_or(v, "github", &empty);
        if !g.is_object() {
            return Err(Error::raised("AttributeError"));
        }
        Ok(g.get(k).cloned())
    };
    let target = py::eq(getitem(effect, "instance")?, &json!(c.instance))
        && is_int(Some(getitem(&app, "repository_id")?))
        && py::eq(
            getitem(effect, "repository_id")?,
            getitem(&app, "repository_id")?,
        )
        && py::eq(getitem(effect, "repository")?, getitem(&app, "repository")?)
        && has(getitem(&prior, "actions")?, action)?
        && {
            let mut all = true;
            for k in ["project", "repo", "branch", "repository", "repository_id"] {
                if !py::eq(getitem(&app, k)?, getitem(&prior, k)?) {
                    all = false;
                    break;
                }
            }
            all
        }
        && {
            let mut all = true;
            for k in ["app_id", "installation_id"] {
                let ok = is_int(github_ids(&app, k)?.as_ref())
                    && is_int(github_ids(&prior, k)?.as_ref())
                    && py::eq(
                        getitem(getitem(&app, "github")?, k)?,
                        getitem(getitem(&prior, "github")?, k)?,
                    );
                if !ok {
                    all = false;
                    break;
                }
            }
            all
        };
    require(target, "publication_target", "")?;
    let state = getitem(effect, "state")?.clone();
    require(
        py::eq(&state, &json!("confirmed")) || py::eq(&state, &json!("uncertain")),
        "publication_operation",
        "",
    )?;
    let mut scope = Map::new();
    for k in [
        "instance",
        "app",
        "revision",
        "repository",
        "repository_id",
        "operation",
        "number",
        "baseline",
    ] {
        if let Some(v) = effect.get(k) {
            scope.insert(k.to_string(), v.clone());
        }
    }
    let scope = Value::Object(scope);
    let given = keys(&Value::Object(args.clone()))?;
    if op("github.comment") {
        let ok = same_set(&given, &["body"]) && args["body"].is_string();
        require(ok, "publication_arguments", "")?;
        let id = match getitem(effect, "id")? {
            Value::String(s) => s.clone(),
            _ => return Err(Error::raised("TypeError")),
        };
        let body = format!(
            "{}\n\nmw-comment-{id}",
            args["body"].as_str().unwrap_or_default()
        );
        let payload = json!({"body": body});
        require(
            py::eq(
                &json!(hash(&json!([scope, payload]))?),
                getitem(effect, "intent")?,
            ),
            "effect_conflict",
            "",
        )?;
        if py::eq(getitem(effect, "state")?, &json!("confirmed")) {
            return Ok(effect.clone());
        }
        return Err(crate::pending("github_actions.confirm_comment"));
    }
    let arguments = (op("github.issue") && same_set(&given, &["changes"]))
        || (op("github.merge") && given.iter().all(|g| py::eq(g, &json!("method"))));
    require(arguments, "publication_arguments", "")?;
    let changes = get(&Value::Object(args.clone()), "changes");
    let method = args.get("method").cloned().unwrap_or(json!("merge"));
    require(
        py::eq(
            &json!(hash(&json!([scope, changes, method]))?),
            getitem(effect, "intent")?,
        ),
        "effect_conflict",
        "",
    )?;
    if py::eq(getitem(effect, "state")?, &json!("confirmed")) {
        return Ok(effect.clone());
    }
    Err(crate::pending("github_actions.reconcile"))
}

/// `readback(c, a)`: read back an uncertain publication effect.
pub fn readback(c: &mut Store, a: &Value) -> Result<Value, Error> {
    require(c.role == c.actor && c.actor == "owner", "denied", "")?;
    let kind = getitem(a, "kind")?.clone();
    let kind = match kind.as_str() {
        Some(k @ ("git_effect" | "github_effect")) => k.to_string(),
        _ => return Err(Error::new("publication_operation", "")),
    };
    let ident = match getitem(a, "effect")? {
        Value::String(s) => {
            safe(s)?;
            s.clone()
        }
        _ => return Err(Error::new("invalid_id", "")),
    };
    let effect = c.need(&kind, &ident)?;
    let mut arguments = Map::new();
    for (k, v) in a.as_object().into_iter().flatten() {
        if k != "kind" && k != "effect" {
            arguments.insert(k.clone(), v.clone());
        }
    }
    if kind == "git_effect" {
        git(c, &effect, &arguments)
    } else {
        github(c, &effect, &arguments)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{case_store, check, vectors};

    #[test]
    fn matches_python_vectors() {
        for case in vectors("publisher_recovery") {
            let (_home, mut store) = case_store(&case);
            check(&case, readback(&mut store, &case["args"][0]));
        }
    }
}
