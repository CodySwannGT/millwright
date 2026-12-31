//! Port of `engine/github_reports.py`: one approved issue or comment per incident, including after
//! controller rollback. Helper of `github_actions` for `github.report` and `github.reports`.

use super::github_actions::{
    self as actions, at, eq, get, get_or, hash, hex, items, sorted, text, truthy, with,
};
use super::{github_app, github_attempt, knowledge, report_writer};
use crate::py;
use crate::pylib::casefold::casefold;
use mw_store::{Error, Store, require};
use serde_json::{Map, Value, json};

/// `type(value) is int and value > 0`.
pub fn positive(value: &Value) -> bool {
    actions::positive(value)
}

pub fn issues(c: &mut Store, app: &Value, state: &str) -> Result<Vec<Value>, Error> {
    let rows = actions::pages(
        c,
        app,
        &format!("/issues?state={state}&sort=created&direction=asc"),
        "issues",
        None,
        100,
        false,
    )?;
    let url = json!(format!(
        "{}/repos/{}",
        github_app::ORIGIN,
        text(at(app, "repository")?)?
    ));
    let mut ok = true;
    for r in &rows {
        let fine = r.is_object()
            && positive(get(r, "id")?)
            && positive(get(r, "number")?)
            && get(r, "repository_url")? == &url
            && get(r, "state")?
                .as_str()
                .is_some_and(|s| s == "open" || s == "closed")
            && (state == "all" || r["state"] == state)
            && get(r, "title")?.is_string()
            && (get(r, "body")?.is_null() || r["body"].is_string());
        if !fine {
            ok = false;
            break;
        }
    }
    if ok {
        let mut ids = actions::Set::default();
        let mut numbers = actions::Set::default();
        for r in &rows {
            ids.add(actions::key(at(r, "id")?)?, Value::Null);
            numbers.add(actions::key(at(r, "number")?)?, Value::Null);
        }
        ok = ids.len() == numbers.len() && numbers.len() == rows.len();
    }
    require(ok, "github_incomplete", "")?;
    Ok(rows
        .into_iter()
        .filter(|r| {
            !r.as_object()
                .is_some_and(|m| m.contains_key("pull_request"))
        })
        .collect())
}

/// `[a-zA-Z0-9][a-zA-Z0-9_ .:-]{0,49}`, matched in full.
fn label_text(value: &str) -> bool {
    let b = value.as_bytes();
    (1..=50).contains(&b.len())
        && b[0].is_ascii_alphanumeric()
        && b[1..]
            .iter()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b' ' | b'.' | b':' | b'-'))
}

pub fn labels(app: &Value, values: &Value) -> Result<Vec<Value>, Error> {
    let list = match values {
        Value::Array(a) if a.len() <= 20 => a,
        _ => return Err(Error::new("github_labels", "")),
    };
    let mut unique: Map<String, Value> = Map::new();
    for value in list {
        actions::public_text(value)?;
        let s = text(value)?;
        let folded = casefold(s);
        require(
            label_text(s) && py::strip(s) == s && !unique.contains_key(&folded),
            "github_labels",
            "",
        )?;
        unique.insert(folded, value.clone());
    }
    if truthy(get(app, "label")?) {
        let label = at(app, "label")?;
        unique.insert(casefold(text(label)?), label.clone());
    }
    let mut names: Vec<&String> = unique.keys().collect();
    names.sort();
    Ok(names
        .into_iter()
        .map(|n| unique[n.as_str()].clone())
        .collect())
}

fn plan(
    c: &mut Store,
    app: &Value,
    scope: &Value,
    payload: &Value,
    marker: &str,
    previous: &Value,
) -> Result<Value, Error> {
    let title = at(payload, "title")?;
    let mut rows = issues(c, app, "open")?;
    let opened: Vec<Value> = rows
        .iter()
        .filter(|r| eq(&r["title"], title))
        .cloned()
        .collect();
    require(opened.len() <= 1, "github_ambiguous", "")?;
    // Ordinary appends need only the active set and the complete target thread. Before
    // creating or changing threads, reconcile closures against the full history.
    let moved = truthy(previous) && !eq(at(previous, "issue")?, at(&opened[0], "id")?);
    if opened.is_empty() || moved {
        rows = issues(c, app, "all")?;
        let mut active = Vec::new();
        for r in &rows {
            if at(r, "state")? == "open" && eq(at(r, "title")?, title) {
                active.push(json!([at(r, "id")?, at(r, "number")?]));
            }
        }
        let mut wanted = Vec::new();
        for r in &opened {
            wanted.push(json!([at(r, "id")?, at(r, "number")?]));
        }
        require(eq(&json!(active), &json!(wanted)), "github_incomplete", "")?;
        if truthy(previous) {
            let mut found = false;
            for r in &rows {
                if eq(at(r, "id")?, at(previous, "issue")?)
                    && eq(at(r, "number")?, at(previous, "number")?)
                    && eq(at(r, "title")?, title)
                    && at(r, "state")? == "closed"
                {
                    found = true;
                    break;
                }
            }
            require(found, "github_uncertain", "")?;
        }
    } else if truthy(previous) {
        require(
            eq(at(previous, "number")?, at(&opened[0], "number")?),
            "github_uncertain",
            "",
        )?;
    }
    for r in &rows {
        let body = get(r, "body")?;
        if truthy(body) && text(body)?.contains(marker) {
            return Err(Error::new("github_existing_report", ""));
        }
    }
    let mut preview = Map::new();
    preview.insert("scope".into(), scope.clone());
    preview.insert("title_sha256".into(), json!(hash(title)?));
    preview.insert("event_sha256".into(), json!(hash(payload)?));
    if opened.is_empty() {
        let wanted = at(payload, "labels")?;
        if truthy(wanted) {
            let known = actions::pages(c, app, "/labels", "issues", None, 100, false)?;
            let ok = known.iter().all(|r| {
                r.is_object()
                    && r.get("id").is_some_and(positive)
                    && r.get("name").is_some_and(Value::is_string)
            });
            require(ok, "github_labels", "")?;
            let mut pins: Map<String, Value> = Map::new();
            for r in &known {
                pins.insert(casefold(text(&r["name"])?), r["id"].clone());
            }
            let mut ids = actions::Set::default();
            for v in pins.values() {
                ids.add(actions::key(v)?, Value::Null);
            }
            let mut ok = pins.len() == ids.len() && ids.len() == known.len();
            if ok {
                for x in py::iterate(wanted)? {
                    if !pins.contains_key(&casefold(text(&x)?)) {
                        ok = false;
                        break;
                    }
                }
            }
            require(ok, "github_labels", "")?;
            let mut label_ids = Vec::new();
            for x in py::iterate(wanted)? {
                label_ids.push(pins[&casefold(text(&x)?)].clone());
            }
            preview.insert("label_ids".into(), json!(label_ids));
        }
        preview.insert("action".into(), json!("create"));
        return Ok(Value::Object(preview));
    }
    let (item, matches) = actions::comment_view(c, app, at(&opened[0], "number")?, marker)?;
    require(matches.is_empty(), "github_existing_report", "")?;
    let ok = eq(at(&item, "id")?, at(&opened[0], "id")?)
        && eq(at(&item, "title")?, title)
        && at(&item, "state")? == "open"
        && get(&item, "locked")? == &json!(false);
    require(ok, "github_changed", "")?;
    preview.insert("action".into(), json!("append"));
    preview.insert("number".into(), at(&item, "number")?.clone());
    preview.insert("issue".into(), at(&item, "id")?.clone());
    preview.insert(
        "before".into(),
        json!(hash(&json!([
            at(&item, "body")?,
            at(&item, "updated_at")?,
            at(&item, "comments")?
        ]))?),
    );
    Ok(Value::Object(preview))
}

fn receipt(
    c: &mut Store,
    app: &Value,
    prior: &Value,
    payload: &Value,
    marker: &str,
) -> Result<Value, Error> {
    let (item, row, result) = if at(prior, "action")? == "create" {
        let mut rows = Vec::new();
        for r in issues(c, app, "all")? {
            let body = get(&r, "body")?;
            if truthy(body) && text(body)?.contains(marker) {
                rows.push(r);
            }
        }
        require(rows.len() == 1, "github_uncertain", "")?;
        let item = actions::issue(c, app, at(&rows[0], "number")?)?;
        let labels = at(payload, "labels")?;
        let ok = eq(at(&item, "id")?, at(&rows[0], "id")?)
            && eq(at(&item, "title")?, at(payload, "title")?)
            && match get(&item, "labels")? {
                Value::Array(list) => {
                    list.len() == py::iterate(labels)?.len()
                        && list.iter().all(|x| {
                            x.is_object()
                                && x.get("id").is_some_and(positive)
                                && x.get("name").is_some_and(Value::is_string)
                        })
                        && {
                            let mut pairs = Vec::new();
                            for x in list {
                                pairs.push(json!([casefold(text(&x["name"])?), x["id"]]));
                            }
                            let pairs = sorted(pairs)?;
                            let ids = py::iterate(at(prior, "label_ids")?)?;
                            let mut zipped = Vec::new();
                            for (x, id) in py::iterate(labels)?.iter().zip(ids) {
                                zipped.push(json!([casefold(text(x)?), id]));
                            }
                            eq(&json!(pairs), &json!(zipped))
                        }
                }
                _ => false,
            };
        require(ok, "github_uncertain", "")?;
        let result = json!({"issue": at(&item, "id")?, "number": at(&item, "number")?});
        (item.clone(), item, result)
    } else {
        let (item, matches) = actions::comment_view(c, app, at(prior, "number")?, marker)?;
        require(
            eq(at(&item, "id")?, at(prior, "issue")?) && matches.len() == 1,
            "github_uncertain",
            "",
        )?;
        let row = matches.into_iter().next().unwrap_or_default();
        let url = json!(format!(
            "{}/issues/{}",
            text(at(&item, "repository_url")?)?,
            py::str(at(&item, "number")?)
        ));
        require(get(&row, "issue_url")? == &url, "github_uncertain", "")?;
        let result = json!({"issue": at(&item, "id")?, "number": at(&item, "number")?,
                            "comment": at(&row, "id")?});
        (item, row, result)
    };
    let actor = get(&row, "performed_via_github_app")?;
    let user = get(&row, "user")?;
    let acknowledged = match prior.get("acknowledged") {
        None => true,
        Some(a) => eq(a, &result),
    };
    let ok = positive(at(&item, "id")?)
        && positive(at(&item, "number")?)
        && eq(at(&row, "body")?, at(payload, "body")?)
        && actor.is_object()
        && actor.get("id").is_some_and(positive)
        && eq(&actor["id"], at(at(app, "github")?, "app_id")?)
        && user.is_object()
        && get(user, "type")? == "Bot"
        && acknowledged;
    require(ok, "github_uncertain", "")?;
    Ok(result)
}

pub fn acknowledgment(reply: &Value, prior: &Value) -> Result<Value, Error> {
    let id = match reply {
        Value::Object(m) => m.get("id").cloned().unwrap_or(Value::Null),
        _ => return Ok(Value::Null),
    };
    if !positive(&id) {
        return Ok(Value::Null);
    }
    if at(prior, "action")? == "create" {
        let number = get(reply, "number")?;
        if positive(number) {
            return Ok(json!({"issue": id, "number": number}));
        }
        return Ok(Value::Null);
    }
    Ok(json!({"issue": at(prior, "issue")?, "number": at(prior, "number")?, "comment": id}))
}

fn authority(c: &mut Store, app: &Value) -> Result<Value, Error> {
    // Restore disables routes even if the snapshot still knows the previous App.
    require(
        eq(&c.need_value("github_app", at(app, "id")?)?, app),
        "github_changed",
        "",
    )?;
    let route = c.need_value("route", at(app, "id")?)?;
    let ok = eq(&github_app::binding(c, &route)?, app)
        && py::within(at(&route, "actions")?, &json!("sync"))?;
    require(ok, "github_disabled", "")?;
    let writer = c.need("report_writer", &py::str(at(app, "repository_id")?))?;
    let owner = at(&writer, "owner")?.clone();
    let (_, expected) = report_writer::location(c, app)?;
    require(owner == expected.as_str(), "report_writer_conflict", "")?;
    Ok(owner)
}

pub fn pending(c: &mut Store, app: &Value, a: &Value) -> Result<Value, Error> {
    let given = items(a)?;
    require(
        given.len() == 1 && given.contains_key("id"),
        "github_arguments",
        "",
    )?;
    authority(c, app)?;
    report_writer::journal(c, app, |_, journal| {
        let mut pending = Vec::new();
        let mut withheld: Option<Vec<Value>> = None;
        let mut confirmed = 0;
        for event in journal.state.values() {
            if at(event, "state")? == "confirmed" {
                confirmed += 1;
                continue;
            }
            let item = json!({"key": at(event, "key")?, "topic": at(event, "topic")?,
                              "action": at(event, "action")?, "number": get(event, "number")?});
            if at(event, "state")? == "withheld" {
                let entry = with(&item, json!({"reason": at(event, "reason")?}))?;
                withheld
                    .get_or_insert_with(Vec::new)
                    .push(Value::Object(entry));
            } else {
                pending.push(item);
            }
        }
        let mut result = json!({"pending": pending, "confirmed": confirmed});
        if let Some(w) = withheld {
            result["withheld"] = json!(w);
        }
        Ok(result)
    })
}

/// Keep job names, workflow paths and provider metadata out of the writer journal.
fn observation(a: &Value) -> Result<Option<Value>, Error> {
    let Some(data) = py::get_opt(a, "observed_attempt")? else {
        return Ok(None);
    };
    let ok = match data {
        Value::Object(m) => {
            m.len() == 2
                && m.contains_key("query")
                && hex(&m["evidence_sha256"], 64)
                && m["query"].is_object()
        }
        _ => false,
    };
    require(ok, "github_arguments", "")?;
    github_attempt::arguments(&data["query"])?;
    knowledge::safe(at(&data["query"], "id")?)?;
    Ok(Some(data.clone()))
}

fn recheck_attempt(c: &mut Store, app: &Value, observed: &Value) -> Result<(), Error> {
    let query = at(observed, "query")?;
    let observer = c.need_value("github_app", at(query, "id")?)?;
    let mut ok = true;
    for k in ["project", "repo", "repository", "repository_id", "branch"] {
        if !(truthy(get(app, k)?) && eq(get(&observer, k)?, at(app, k)?)) {
            ok = false;
            break;
        }
    }
    require(ok, "github_attempt_target", "")?;
    // Use the observer's own grants, including when the writer can only access Issues.
    let facts = crate::call(c, "github.attempt", query)?;
    require(
        eq(
            at(&facts, "evidence_sha256")?,
            at(observed, "evidence_sha256")?,
        ),
        "github_attempt_changed",
        "",
    )
}

pub fn report(c: &mut Store, app: &Value, a: &Value) -> Result<Value, Error> {
    let given = items(a)?;
    let extra = ["approve", "labels", "observed_attempt"];
    let wanted = ["id", "key", "title", "body"];
    let ok = given
        .keys()
        .filter(|k| !extra.contains(&k.as_str()))
        .count()
        == wanted.len()
        && wanted.iter().all(|k| given.contains_key(*k));
    require(ok, "github_arguments", "")?;
    let observed = observation(a)?;
    let key = hash(&json!([
        "github.report",
        at(app, "repository_id")?,
        knowledge::safe(at(a, "key")?)?
    ]))?;
    let (title, body) = (at(a, "title")?, at(a, "body")?);
    let approval = get(a, "approve")?.clone();
    for value in [title, body] {
        actions::public_text(value)?;
        let s = text(value)?;
        require(
            !py::strip(s).is_empty() && !s.contains('\r') && !s.contains("mw-report-"),
            "github_arguments",
            "",
        )?;
    }
    let t = text(title)?;
    require(
        py::len(t) <= 250 && py::strip(t) == t && py::splitlines(t).len() == 1,
        "github_title",
        "",
    )?;
    let marker = format!("mw-report-{key}");
    let none = json!([]);
    let payload = json!({
        "title": title, "body": format!("{}\n\n{marker}", text(body)?),
        "labels": labels(app, get_or(a, "labels", &none)?)?,
    });
    let owner = authority(c, app)?;
    let mut scope = json!({
        "instance": c.instance, "app": at(app, "id")?, "revision": at(app, "rev")?,
        "repository": at(app, "repository")?, "repository_id": at(app, "repository_id")?,
        "operation": "github.report", "key": key,
    });
    let mut intent = hash(&json!([owner, payload]))?;
    if let Some(o) = &observed {
        scope["observed_attempt"] = json!(hash(o)?);
        intent = hash(&json!([intent, at(o, "query")?]))?;
    }
    let topic = hash(title)?;
    report_writer::journal(c, app, |c, journal| {
        let prior = journal.state.get(&key).cloned();
        let local = c.get("github_effect", &key)?;
        let record = |c: &mut Store, journal: &mut report_writer::Journal, row: &Value| {
            journal.append(c, row)?;
            c.put("github_effect", &key, items(row)?, None)
        };
        let retry = prior
            .as_ref()
            .map(|p| at(p, "state").map(|s| s == "withheld"))
            .transpose()?
            .unwrap_or(false);
        let prior = prior.filter(truthy);
        if let Some(p) = &prior {
            require(eq(at(p, "intent")?, &json!(intent)), "effect_conflict", "")?;
        }
        let prior = match prior {
            Some(p) if !retry => {
                require(
                    eq(
                        get(&p, "observed_attempt")?,
                        get(&scope, "observed_attempt")?,
                    ),
                    "effect_conflict",
                    "",
                )?;
                require(
                    approval.is_null() || eq(&approval, at(&p, "approval")?),
                    "github_approval",
                    "",
                )?;
                // Reconciliation can only read the receiver. A disconnected observer must not block it.
                if at(&p, "state")? == "confirmed" || approval.is_null() {
                    return Ok(p);
                }
                p
            }
            p => {
                if retry {
                    require(observed.is_some(), "effect_conflict", "")?;
                    let after = at(p.as_ref().unwrap_or(&Value::Null), "approval")?.clone();
                    scope["retry_after"] = after;
                } else {
                    require(!local.as_ref().is_some_and(truthy), "report_history", "")?;
                }
                let mut previous = Value::Null;
                for event in journal.state.values() {
                    if eq(at(event, "topic")?, &json!(topic)) && at(event, "state")? != "withheld" {
                        require(at(event, "state")? == "confirmed", "github_uncertain", "")?;
                        previous = at(event, "receipt")?.clone();
                    }
                }
                if let Some(o) = &observed {
                    recheck_attempt(c, app, o)?;
                }
                let preview = plan(c, app, &scope, &payload, &marker, &previous)?;
                if approval.is_null() {
                    let sha = hash(&preview)?;
                    return Ok(Value::Object(with(&preview, json!({"plan_sha256": sha}))?));
                }
                require(
                    eq(&approval, &json!(hash(&preview)?)),
                    "github_approval",
                    "",
                )?;
                let mut prior = with(
                    &scope,
                    json!({"intent": intent, "topic": topic, "action": at(&preview, "action")?,
                           "approval": approval, "state": "uncertain"}),
                )?;
                if prior["action"] == "append" {
                    prior.insert("number".into(), at(&preview, "number")?.clone());
                    prior.insert("issue".into(), at(&preview, "issue")?.clone());
                } else {
                    let none = json!([]);
                    prior.insert(
                        "label_ids".into(),
                        get_or(&preview, "label_ids", &none)?.clone(),
                    );
                }
                let mut prior = Value::Object(prior);
                let saved = record(c, journal, &prior)?;
                c.checkpoint()?;
                let ok =
                    eq(&authority(c, app)?, &owner) && eq(&c.need("github_effect", &key)?, &saved);
                require(ok, "github_changed", "")?;
                require(
                    eq(
                        &preview,
                        &plan(c, app, &scope, &payload, &marker, &previous)?,
                    ),
                    "github_changed",
                    "",
                )?;
                if let Some(o) = &observed {
                    // The intent is durable but no write has been attempted. Only a failed
                    // read here can establish that a new preview is safe for the same key.
                    if let Err(exc) = recheck_attempt(c, app, o) {
                        if py::is_error(&exc) {
                            let withheld =
                                with(&prior, json!({"state": "withheld", "reason": exc.code}))?;
                            record(c, journal, &Value::Object(withheld))?;
                            c.checkpoint()?;
                        }
                        return Err(exc);
                    }
                }
                let create = prior["action"] == "create";
                let path = if create {
                    "/issues".to_string()
                } else {
                    format!("/issues/{}/comments", py::str(at(&prior, "number")?))
                };
                let body = if create {
                    payload.clone()
                } else {
                    json!({"body": at(&payload, "body")?})
                };
                let reply = actions::api(
                    c,
                    app,
                    "POST",
                    &path,
                    &json!({"issues": "write"}),
                    Some(&body),
                )?;
                let acknowledged = acknowledgment(&reply, &prior)?;
                prior = Value::Object(with(&prior, json!({"acknowledged": acknowledged}))?);
                record(c, journal, &prior)?;
                c.checkpoint()?;
                require(eq(&authority(c, app)?, &owner), "github_changed", "")?;
                prior
            }
        };
        let proof = receipt(c, app, &prior, &payload, &marker)?;
        let confirmed = Value::Object(with(
            &prior,
            json!({"state": "confirmed", "receipt": proof}),
        )?);
        record(c, journal, &confirmed)?;
        Ok(confirmed)
    })
}
