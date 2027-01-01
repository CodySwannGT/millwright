//! `engine/outside.py`: a key for each place outside the factory where people plan with agents.
//! The key says what that place may do.
//!
//! It lists projects and allows to read, or to read and open tickets. Text from documents and code
//! is part of it only when the owner says so. Whoever looks after the place decides who is in it,
//! and everybody there has the rights of the key. No key approves anything, answers for a person
//! or changes a setting. Keys are kept with the inspection keys, as digests.
//!
//! `authorize` and `used` guard the controller's path for an `outside:` token (`lib.rs`), as in
//! `controller.py`. The place a request comes from is `c.attrs["place"]` (Python's `c.place`).

use super::{
    credential_text, known, ops_writer, signals, ticket_notice, ticket_start, trackers, work,
};
use crate::py;
use crate::pylib::{category, printable, re::Regex, text as pytext};
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store, now, require, safe};
use serde_json::{Map, Value, json};
use std::path::Path;
use std::sync::LazyLock;

pub const OWNER: super::Owner = super::Owner {
    module: "outside",
    ops: &[
        "outside.allow",
        "outside.list",
        "outside.revoke",
        "outside.projects",
        "outside.ask",
        "outside.tickets",
        "outside.open",
    ],
    calls: &[],
    handle,
};

const SOURCE: &str = "outside";
const USED: &str = "outside_used";
pub const PREFIX: &str = "outside:";
const READ: [&str; 3] = ["outside.projects", "outside.ask", "outside.tickets"];
const TICKETS: [&str; 4] = [
    "outside.projects",
    "outside.ask",
    "outside.tickets",
    "outside.open",
];
const TITLE: usize = 200;
const TEXT: usize = 20_000;
const LINK: usize = 1000;
const DAY: usize = 50;
const PAGE: i64 = 50;
/// They take room or change a letter, and nobody sees them. The rest is known by its kind.
static UNSEEN: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        "[\u{34f}\u{115f}\u{1160}\u{17b4}\u{17b5}\u{180b}-\u{180f}\u{2800}\u{3164}\u{fe00}-\u{fe0d}\u{ffa0}\u{e0100}-\u{e01ef}]",
    )
});

/// `MAY[may]`: what a key with these rights may ask.
fn may(rights: &Value) -> Result<&'static [&'static str], Error> {
    py::hashable(rights)?;
    match rights.as_str() {
        Some("read") => Ok(&READ),
        Some("tickets") => Ok(&TICKETS),
        _ => Err(Error::raised("KeyError")),
    }
}

/// Python's ordering, or the TypeError it raises for values it cannot compare.
fn order(a: &Value, b: &Value) -> Result<std::cmp::Ordering, Error> {
    py::cmp(a, b).ok_or_else(|| Error::raised("TypeError"))
}

fn hash(v: &Value) -> Result<String, Error> {
    digest(v).map_err(|_| Error::raised("ValueError"))
}

fn text(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

fn place(c: &Store) -> Result<&Value, Error> {
    c.attrs
        .get("place")
        .ok_or_else(|| Error::raised("AttributeError"))
}

/// `handle(c, op, a)`.
pub fn handle(c: &mut Store, op: &str, a: &Value) -> Result<Value, Error> {
    if TICKETS.contains(&op) {
        let allowed = c.role == "outside" && may(py::item(place(c)?, "may")?)?.contains(&op);
        require(allowed, "denied", "")?;
        return match op {
            "outside.projects" => projects(c, a),
            "outside.ask" => ask(c, a),
            "outside.tickets" => tickets(c, a),
            _ => open(c, a),
        };
    }
    require(c.role == c.actor && c.actor == "owner", "denied", "")?;
    if op == "outside.list" {
        require(!py::truthy(a), "unexpected_arguments", "")?;
        let mut out = Vec::new();
        for g in keys(c)? {
            let used = match c.get(USED, text(py::item(&g, "outside")?)?)? {
                Some(u) => py::get(&u, "at", &Value::Null)?.clone(),
                None => Value::Null,
            };
            out.push(shown(&g, &used)?);
        }
        return Ok(Value::Array(out));
    }
    let id = safe_text(py::item(a, "id")?)?;
    let old = named(c, &id)?;
    if op == "outside.allow" {
        return allow(c, a, old.as_ref());
    }
    let Some(g) = old else {
        return Err(Error::new("missing_place", ""));
    };
    require(
        py::eq(py::get(a, "expected", &Value::Null)?, py::item(&g, "rev")?),
        "stale_revision",
        "",
    )?;
    c.delete("access", text(py::item(&g, "id")?)?)?;
    let mut out = shown(&g, &Value::Null)?;
    out["revoked"] = json!(true);
    Ok(out)
}

/// `core.safe(value)`.
fn safe_text(v: &Value) -> Result<String, Error> {
    let s = v.as_str().ok_or_else(|| Error::new("invalid_id", ""))?;
    safe(s)?;
    Ok(s.to_string())
}

/// `_keys(c)`: the places, by name.
fn keys(c: &Store) -> Result<Vec<Value>, Error> {
    let mut found = Vec::new();
    for g in c.all("access")? {
        if py::truthy(py::get(&g, "outside", &Value::Null)?) {
            found.push(g);
        }
    }
    let mut failed = None;
    found.sort_by(|x, y| match order(&x["outside"], &y["outside"]) {
        Ok(o) => o,
        Err(e) => {
            failed.get_or_insert(e);
            std::cmp::Ordering::Equal
        }
    });
    match failed {
        Some(e) => Err(e),
        None => Ok(found),
    }
}

/// `_ended(g)`: for good. Somebody may also have switched it off with access.revoke.
fn ended(g: &Value) -> Result<bool, Error> {
    if !py::truthy(py::item(g, "enabled")?) {
        return Ok(true);
    }
    match py::get_opt(g, "expires")? {
        Some(until) => py::le(until, &json!(now())),
        None => Ok(false),
    }
}

fn named(c: &Store, name: &str) -> Result<Option<Value>, Error> {
    for g in keys(c)? {
        if py::eq(py::item(&g, "outside")?, &json!(name)) {
            return Ok(Some(g));
        }
    }
    Ok(None)
}

/// `_shown(g, used=None)`.
fn shown(g: &Value, used: &Value) -> Result<Value, Error> {
    let mut out = Map::new();
    out.insert("id".into(), py::item(g, "outside")?.clone());
    out.insert("revision".into(), py::item(g, "rev")?.clone());
    out.insert("expired".into(), json!(ended(g)?));
    if py::truthy(used) {
        out.insert("used".into(), used.clone());
    }
    for k in ["projects", "may", "source", "made", "expires"] {
        if let Some(v) = py::get_opt(g, k)?.filter(|v| py::truthy(v)) {
            out.insert(k.into(), v.clone());
        }
    }
    Ok(Value::Object(out))
}

/// `_allow(c, a, old)`: show first, then do exactly that. An existing place keeps its key unless a
/// file for a new one is named.
fn allow(c: &mut Store, a: &Value, old: Option<&Value>) -> Result<Value, Error> {
    let known_keys = [
        "id", "projects", "may", "source", "expires", "expected", "output", "approve",
    ];
    let args = a.as_object().ok_or_else(|| Error::raised("TypeError"))?;
    require(
        args.keys().all(|k| known_keys.contains(&k.as_str())),
        "invalid_place",
        "",
    )?;
    let listed = match args.get("projects") {
        Some(Value::Array(l)) if !l.is_empty() && l.iter().all(Value::is_string) => l,
        _ => {
            return Err(Error::new(
                "invalid_projects",
                "projects lists what this place may ask about.",
            ));
        }
    };
    let mut projects: Vec<String> = Vec::new();
    for p in listed {
        let found = c.need("project", &safe_text(p)?)?;
        let id = text(py::item(&found, "id")?)?.to_string();
        if !projects.contains(&id) {
            projects.push(id);
        }
    }
    projects.sort();
    let none = json!({});
    let old_v = old.unwrap_or(&none);
    let zero = json!(0);
    require(
        py::eq(
            py::get(a, "expected", &zero)?,
            py::get(old_v, "rev", &zero)?,
        ),
        "stale_revision",
        "",
    )?;
    // What is not named stays as it is. Only a null takes the end away.
    let rights = match args.get("may") {
        Some(v) => v.clone(),
        None => py::get(old_v, "may", &json!("read"))?.clone(),
    };
    let until = match args.get("expires") {
        Some(v) => v.clone(),
        None => py::get(old_v, "expires", &Value::Null)?.clone(),
    };
    let source = match args.get("source") {
        Some(v) => v.clone(),
        None => json!(py::truthy(py::get(old_v, "source", &Value::Null)?)),
    };
    py::hashable(&rights)?;
    require(
        matches!(rights.as_str(), Some("read" | "tickets")),
        "invalid_rights",
        "may is read or tickets.",
    )?;
    require(
        source.is_boolean(),
        "invalid_rights",
        "source is true when this place may also read text from the documents and the code.",
    )?;
    let future = match &until {
        Value::Null => true,
        Value::Number(n) if !n.is_f64() => py::lt(&json!(now()), &until)?,
        _ => false,
    };
    require(
        future,
        "invalid_expiry",
        "expires is when the key ends, in seconds and still ahead. null means that it does not end by itself.",
    )?;
    let output = py::get(a, "output", &Value::Null)?;
    let current = match old {
        Some(g) => !ended(g)?,
        None => false,
    };
    require(
        py::truthy(output) || current,
        "output_required",
        "Name a new private file for the key with output.",
    )?;
    let mut wanted = Map::new();
    wanted.insert("outside".into(), py::item(a, "id")?.clone());
    wanted.insert("projects".into(), json!(projects));
    wanted.insert("may".into(), rights.clone());
    if source == json!(true) {
        wanted.insert("source".into(), json!(true));
    }
    if py::truthy(&until) {
        wanted.insert("expires".into(), until.clone());
    }
    let mut plan = wanted.clone();
    plan.insert("new_key".into(), json!(py::truthy(output)));
    plan.insert("revision".into(), py::get(old_v, "rev", &zero)?.clone());
    plan.insert("instance".into(), json!(c.instance));
    let approve = hash(&Value::Object(plan.clone()))?;
    let Some(given) = args.get("approve") else {
        let mut out = plan;
        out.insert("applied".into(), json!(false));
        out.insert("approve".into(), json!(approve));
        out.insert("meaning".into(), json!(meaning(&wanted)?));
        return Ok(Value::Object(out));
    };
    require(py::eq(given, &json!(approve)), "approval_changed", "")?;
    let made = match py::get(old_v, "made", &Value::Null)? {
        v if py::truthy(v) => v.clone(),
        _ => json!(now()),
    };
    let mut kept = wanted;
    kept.insert("enabled".into(), json!(true));
    kept.insert("made".into(), made);
    if !py::truthy(output) {
        let g = old.ok_or_else(|| Error::raised("TypeError"))?;
        let saved = c.put(
            "access",
            text(py::item(g, "id")?)?,
            &kept,
            py::item(g, "rev")?.as_i64(),
        )?;
        let mut out = shown(&saved, &Value::Null)?;
        out["applied"] = json!(true);
        return Ok(out);
    }
    // `Path(output)`: anything but text fails before the key exists, in both engines.
    let path = output.as_str().ok_or_else(|| Error::raised("TypeError"))?;
    let secret = format!("{PREFIX}{}", mw_store::key_hex32()?);
    ops_writer::write(
        Path::new(&ops_writer::pathlib_str(path)),
        format!("{secret}\n").as_bytes(),
        true,
    )?;
    if let Some(g) = old {
        c.delete("access", text(py::item(g, "id")?)?)?;
    }
    kept.insert("made".into(), json!(now()));
    let saved = c.put("access", &hash(&json!(secret))?, &kept, Some(0))?;
    let mut out = shown(&saved, &Value::Null)?;
    out["applied"] = json!(true);
    Ok(out)
}

/// `time.strftime('%Y-%m-%d %H:%M', time.gmtime(at))` for a time ahead of now.
fn gmtime(at: &Value) -> Result<String, Error> {
    // Years beyond 9999 print differently on some platforms: Python's.
    let at = at
        .as_i64()
        .filter(|at| (0..=253_402_300_799).contains(at))
        .ok_or_else(|| Error::new(FALLBACK, "an end beyond the year 9999"))?;
    let (y, m, d) = signals::civil(at.div_euclid(86_400));
    let rest = at.rem_euclid(86_400);
    Ok(format!(
        "{y:04}-{m:02}-{d:02} {:02}:{:02}",
        rest / 3600,
        rest % 3600 / 60
    ))
}

/// `_meaning(g)`.
fn meaning(g: &Map<String, Value>) -> Result<String, Error> {
    let tickets = g.get("may").and_then(Value::as_str) == Some("tickets");
    let does = format!(
        "read what is known about them and see their tickets{}",
        if tickets { ", and open tickets" } else { "" }
    );
    let projects: Vec<&str> = g["projects"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .collect();
    let mut out = format!(
        "Everybody in this place may {does}: {}. ",
        projects.join(", ")
    );
    out.push_str(if g.get("source").is_some_and(py::truthy) {
        "That includes paragraphs of their documents and lines of their code. "
    } else {
        "Text from their documents and code stays out. With source true it is included. "
    });
    out.push_str("What they read leaves the factory. ");
    if tickets {
        out.push_str(
            "Their tickets start within the limits of each project, like any other from the team. ",
        );
    }
    out.push_str("The key approves nothing, answers for nobody and changes no setting. ");
    match g.get("expires").filter(|v| py::truthy(v)) {
        Some(until) => out.push_str(&format!("It ends on {} UTC.", gmtime(until)?)),
        None => out.push_str("It does not end by itself."),
    }
    Ok(out)
}

/// `authorize(c, token, op)`: everything a request with such a key may do is decided here, before
/// anything is read.
pub fn authorize(c: &mut Store, token: &str, op: &str) -> Result<(), Error> {
    let g = c.get("access", &hash(&json!(token))?)?;
    let open = match &g {
        Some(g) => py::truthy(py::get(g, "outside", &Value::Null)?) && !ended(g)?,
        None => false,
    };
    require(open, "UNAUTHENTICATED", "")?;
    let g = g.ok_or_else(|| Error::new("UNAUTHENTICATED", ""))?;
    c.actor = format!("outside.{}", text(py::item(&g, "outside")?)?);
    c.role = "outside".into();
    let allowed = may(py::item(&g, "may")?)?.contains(&op);
    c.attrs.insert("place".into(), g);
    require(allowed, "denied", "")
}

/// `used(c)`: once an hour is enough to see which keys are in use. It is kept apart, so that it
/// does not change the key itself. It comes after the answer and gives up when somebody else
/// writes. A question never holds up the factory's own work.
pub fn used(c: &mut Store) -> Result<(), Error> {
    let name = text(py::item(place(c)?, "outside")?)?.to_string();
    let last = match c.get(USED, &name)? {
        Some(u) => py::get(&u, "at", &json!(0))?.clone(),
        None => json!(0),
    };
    if py::le(&json!(now() - 3600), &last)? {
        return Ok(());
    }
    let result = (|| -> Result<(), Error> {
        if c.snapshot {
            c.unlock()?;
            c.db()
                .execute_batch("PRAGMA query_only=OFF")
                .map_err(|e| Error::new("storage", e.to_string()))?;
            c.db()
                .busy_timeout(std::time::Duration::from_millis(200))
                .map_err(|e| Error::new("storage", e.to_string()))?;
            c.lock()?;
        }
        let mut row = Map::new();
        row.insert("at".into(), json!(now()));
        c.put(USED, &name, &row, None)?;
        if c.snapshot {
            c.unlock()?;
        }
        Ok(())
    })();
    match result {
        // Another controller may have taken over in the meantime. The answer is still good.
        Err(e) if py::is_error(&e) => Ok(()),
        other => other,
    }
}

/// `_project(c, a)`: the project that is meant. Another one looks the same as one that does not
/// exist.
fn project(c: &Store, a: &Value) -> Result<Value, Error> {
    let mine = py::item(place(c)?, "projects")?
        .as_array()
        .ok_or_else(|| Error::raised("TypeError"))?
        .clone();
    let names = mine
        .iter()
        .map(|p| text(p).map(str::to_string))
        .collect::<Result<Vec<_>, _>>()?
        .join(", ");
    let given = py::get_opt(a, "project")?;
    require(
        given.is_some() || mine.len() == 1,
        "choose_project",
        &format!("This key covers several projects: {names}"),
    )?;
    let first = || {
        mine.first()
            .cloned()
            .ok_or_else(|| Error::raised("IndexError"))
    };
    let wanted = match given {
        Some(v) => v.clone(),
        None => first()?,
    };
    if given.is_some() {
        // `a.get("project", mine[0])` reads `mine[0]` either way.
        first()?;
    }
    require(
        mine.iter().any(|p| py::eq(p, &wanted)),
        "unknown_project",
        &format!("This key covers: {names}"),
    )?;
    c.need_value("project", &wanted)
}

/// `_projects(c, a)`.
fn projects(c: &Store, a: &Value) -> Result<Value, Error> {
    require(!py::truthy(a), "unexpected_arguments", "")?;
    let g = place(c)?;
    let mut out = Vec::new();
    for key in py::iterate(py::item(g, "projects")?)? {
        let Some(p) = c.get_value("project", &key)?.filter(py::truthy) else {
            continue;
        };
        let Value::Object(mirrors) = py::item(&p, "mirrors")? else {
            return Err(Error::raised("TypeError"));
        };
        let mut repos: Vec<&String> = mirrors.keys().collect();
        repos.sort();
        out.push(json!({"project": py::item(&p, "id")?, "repositories": repos}));
    }
    Ok(json!({
        "projects": out,
        "may_open_tickets": py::eq(py::item(g, "may")?, &json!("tickets")),
        "may_read_source": py::truthy(py::get(g, "source", &Value::Null)?),
    }))
}

/// `_ask(c, a)`.
fn ask(c: &Store, a: &Value) -> Result<Value, Error> {
    let args = a.as_object().ok_or_else(|| Error::raised("TypeError"))?;
    require(
        args.keys()
            .all(|k| matches!(k.as_str(), "project" | "query" | "limit")),
        "invalid_query",
        "",
    )?;
    let p = project(c, a)?;
    let mut asked = args.clone();
    asked.insert("project".into(), py::item(&p, "id")?.clone());
    let found = known::ask(c, &Value::Object(asked))?;
    if py::truthy(py::get(place(c)?, "source", &Value::Null)?) {
        return Ok(found);
    }
    // Who may know what was decided may not for that reason read the source.
    let mut out = Map::new();
    for key in ["project", "facts", "authority", "authorized"] {
        out.insert(key.into(), py::item(&found, key)?.clone());
    }
    out.insert(
        "not_included".into(),
        json!("This key does not cover the text of documents and code. Its owner can add that with source in outside.allow."),
    );
    Ok(Value::Object(out))
}

/// `_state(t)`.
fn state(t: &Value) -> Result<&'static str, Error> {
    if py::truthy(py::get(t, "external_closed", &Value::Null)?)
        && !py::eq(py::item(t, "state")?, &json!("completed"))
    {
        return Ok("closed");
    }
    if py::truthy(py::get(t, "attempt", &Value::Null)?) {
        return Ok("being worked on");
    }
    let now_state = py::item(t, "state")?;
    py::hashable(now_state)?;
    Ok(match now_state.as_str() {
        Some("completed") => "done",
        Some("cancelled" | "rejected" | "superseded") => "closed",
        Some("suspended") => "stopped",
        Some("planning" | "implementing") => "being worked on",
        Some(
            "verifying" | "integrating" | "integrated" | "staging" | "observing" | "sync_pending",
        ) => "being checked",
        _ => "waiting",
    })
}

/// `_waits(c, p, t)`: whether somebody has to do something before this goes on. What exactly
/// stays in the factory.
fn waits(c: &Store, p: &Value, t: &Value) -> Result<bool, Error> {
    let described = py::truthy(py::item(t, "scope")?) && py::truthy(py::item(t, "acceptance")?);
    let gaps = !described && {
        let rule = ticket_start::active(c, py::item(p, "id")?)?;
        let agent = match rule.filter(py::truthy) {
            Some(r) => py::get(&r, "agent", &Value::Null)?.clone(),
            None => Value::Null,
        };
        !py::truthy(&agent)
    };
    let now_state = state(t)?;
    if now_state == "stopped" {
        return Ok(true);
    }
    if now_state != "waiting" {
        return Ok(false);
    }
    if py::truthy(py::get(t, "hold", &Value::Null)?) || gaps {
        return Ok(true);
    }
    Ok(!py::truthy(py::get(t, "authorized", &Value::Null)?)
        && !ticket_start::reasons(c, p, t, false, None, None)?.is_empty())
}

/// `t.get("opened_by", {}).get("place")`.
fn opened_by(t: &Value) -> Result<Value, Error> {
    match py::get_opt(t, "opened_by")? {
        None => Ok(Value::Null),
        Some(Value::Object(m)) => Ok(m.get("place").cloned().unwrap_or(Value::Null)),
        Some(_) => Err(Error::raised("AttributeError")),
    }
}

/// `_ticket(c, p, t, usual)`.
fn ticket(
    c: &Store,
    p: &Value,
    t: &Value,
    usual: &credential_text::Ordinary,
) -> Result<Value, Error> {
    let told = py::item(t, "title")?;
    let told_text = told
        .as_str()
        .ok_or_else(|| Error::new(FALLBACK, "a title that is not text"))?;
    let title = if credential_text::near(told_text) {
        json!(usual.hide(told_text, &[], true, false))
    } else {
        told.clone()
    };
    let mut row = Map::new();
    row.insert("ticket".into(), py::item(t, "id")?.clone());
    row.insert("title".into(), title);
    row.insert("state".into(), json!(state(t)?));
    row.insert("waits_for_a_person".into(), json!(waits(c, p, t)?));
    row.insert("changed".into(), py::item(t, "updated")?.clone());
    let link = trackers::link(c, t)?;
    let ident = py::get(&link, "route", &Value::Null)?.clone();
    if py::truthy(&ident) {
        let external = text(py::item(t, "external")?)?;
        let number = external
            .split_once('/')
            .map(|x| x.1)
            .ok_or_else(|| Error::raised("IndexError"))?;
        let mut issue = Map::new();
        issue.insert("list".into(), ident.clone());
        issue.insert("number".into(), json!(number));
        let repository = trackers::repository(c, p, &ident)?;
        if py::truthy(&repository) {
            issue.insert("repository".into(), repository);
        }
        row.insert("issue".into(), Value::Object(issue));
    }
    if py::eq(&opened_by(t)?, py::item(place(c)?, "outside")?) {
        row.insert("opened_here".into(), json!(true));
    }
    Ok(Value::Object(row))
}

/// `_tickets(c, a)`.
fn tickets(c: &Store, a: &Value) -> Result<Value, Error> {
    let args = a.as_object().ok_or_else(|| Error::raised("TypeError"))?;
    require(
        args.keys()
            .all(|k| matches!(k.as_str(), "project" | "state" | "offset")),
        "invalid_list",
        "",
    )?;
    let p = project(c, a)?;
    let open_only = json!("open");
    let wanted = py::get(a, "state", &open_only)?;
    let zero = json!(0);
    let start = py::get(a, "offset", &zero)?;
    let ok = (py::eq(wanted, &open_only) || py::eq(wanted, &json!("all")))
        && matches!(start, Value::Number(n) if !n.is_f64())
        && py::le(&json!(0), start)?;
    require(ok, "invalid_list", "state is open or all.")?;
    let start = start
        .as_i64()
        .ok_or_else(|| Error::new(FALLBACK, "an offset beyond 64 bits"))?;
    let all = py::eq(wanted, &json!("all"));
    let id = py::item(&p, "id")?;
    let mut found = Vec::new();
    for t in c.all("ticket")? {
        if !py::eq(py::item(&t, "project")?, id)
            || py::truthy(py::get(&t, "instrument", &Value::Null)?)
            || !py::eq(py::item(&t, "role")?, &json!("implementation"))
        {
            continue;
        }
        if all || !matches!(state(&t)?, "done" | "closed") {
            found.push(t);
        }
    }
    let mut failed = None;
    found.sort_by(|x, y| {
        let key = |t: &Value| -> Result<Value, Error> {
            Ok(json!([
                py::sub(&json!(0), py::item(t, "updated")?)?,
                py::item(t, "id")?
            ]))
        };
        match key(x).and_then(|kx| key(y).and_then(|ky| order(&kx, &ky))) {
            Ok(o) => o,
            Err(e) => {
                failed.get_or_insert(e);
                std::cmp::Ordering::Equal
            }
        }
    });
    if let Some(e) = failed {
        return Err(e);
    }
    let usual = known::ordinary(c, id)?;
    let end = start
        .checked_add(PAGE)
        .ok_or_else(|| Error::new(FALLBACK, "an offset beyond 64 bits"))?;
    let shown: Vec<Value> = found
        .iter()
        .skip(usize::try_from(start).unwrap_or(usize::MAX))
        .take(PAGE as usize)
        .map(|t| ticket(c, &p, t, &usual))
        .collect::<Result<_, _>>()?;
    let next = if (found.len() as i64) > end {
        json!(end)
    } else {
        Value::Null
    };
    Ok(json!({"project": id, "tickets": shown, "next": next, "authorized": false}))
}

/// `_address(link)`: the https address of a conversation.
fn address(link: &Value) -> Result<bool, Error> {
    let Some(link) = link.as_str() else {
        return Ok(false);
    };
    if link.chars().count() > LINK || !printable::isprintable(link) || link.contains(' ') {
        return Ok(false);
    }
    let u = match signals::urlsplit(link, false) {
        Ok(u) => u,
        Err(e) if py::raised(&e, "ValueError") => return Ok(false),
        Err(e) => return Err(e),
    };
    if u.scheme != "https" || u.hostname().is_none() {
        return Ok(false);
    }
    match u.port() {
        Ok(Some(0)) => return Ok(false),
        Ok(_) => {}
        Err(e) if py::raised(&e, "ValueError") => return Ok(false),
        Err(e) => return Err(e),
    }
    if u.username().is_some_and(|s| !s.is_empty()) || u.password().is_some_and(|s| !s.is_empty()) {
        return Ok(false);
    }
    Ok(ticket_notice::hidden(link)? == link)
}

/// `_visible(text)`: whoever approves a ticket must see all that an agent will read. Emoji and
/// scripts that need joining signs stay whole.
fn visible(s: &str) -> String {
    let text = UNSEEN.remove(&s.replace("\r\n", "\n"));
    let chars: Vec<char> = text.chars().collect();
    let mut kept: Vec<char> = Vec::with_capacity(chars.len());
    for (i, &ch) in chars.iter().enumerate() {
        let after = chars.get(i + 1).copied().unwrap_or(' ');
        let before = kept.last().copied().unwrap_or(' ');
        let good = if ch == '\u{fe0e}' || ch == '\u{fe0f}' {
            // Says how a symbol looks.
            category::symbol(before) || "\u{203c}\u{2049}".contains(before) || after == '\u{20e3}'
        } else if ch == '\u{200c}' || ch == '\u{200d}' {
            // Joins or parts two letters, or two emoji.
            [before, after]
                .iter()
                .all(|&x| !x.is_ascii() && category::lms(x))
        } else {
            ch == '\n' || ch == '\t' || !category::other(ch)
        };
        if good {
            kept.push(ch);
        }
    }
    kept.into_iter().collect()
}

/// `_open(c, a)`: an ordinary ticket of the team. The project's own limits decide whether it
/// starts.
fn open(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let args = a.as_object().ok_or_else(|| Error::raised("TypeError"))?;
    let sized = |k: &str, most: usize| match args.get(k) {
        Some(Value::String(s)) => {
            let n = pytext::strip(s).chars().count();
            n > 0 && n <= most
        }
        _ => false,
    };
    require(
        args.keys()
            .all(|k| matches!(k.as_str(), "project" | "title" | "text" | "link"))
            && sized("title", TITLE)
            && sized("text", TEXT),
        "invalid_ticket",
        &format!("title has up to {TITLE} signs and text up to {TEXT}."),
    )?;
    let p = project(c, a)?;
    let link = py::get(a, "link", &Value::Null)?.clone();
    require(
        link.is_null() || address(&link)?,
        "invalid_link",
        "link is the https address of the conversation.",
    )?;
    let given_title = text(&args["title"])?;
    let given_text = text(&args["text"])?;
    let seen_title = pytext::strip(&visible(given_title)).to_string();
    let seen_text = pytext::strip(&visible(given_text)).to_string();
    let title = ticket_notice::hidden(&seen_title)?;
    let body = ticket_notice::hidden(&seen_text)?;
    let title = py::split(&title).join(" ");
    require(
        !title.is_empty() && !body.is_empty(),
        "invalid_ticket",
        "title and text need something that a person can read.",
    )?;
    let id = py::item(&p, "id")?.clone();
    let rule = ticket_start::active(c, &id)?;
    // A project that works from its issue lists takes nothing beside them, unless every ticket may
    // start.
    let lists = trackers::of(&p)?;
    // The message is built first, as Python's argument is.
    let names = lists
        .iter()
        .map(|x| text(x).map(str::to_string))
        .collect::<Result<Vec<_>, _>>()?
        .join(", ");
    let everything = || -> Result<bool, Error> {
        match rule.as_ref().filter(|r| py::truthy(r)) {
            Some(r) => Ok(py::eq(py::item(r, "tickets")?, &json!("everything"))),
            None => Ok(false),
        }
    };
    if !(lists.is_empty() || everything()?) {
        return Err(Error::new(
            "issue_required",
            format!(
                "This project takes its work from its issue lists. Open an issue there: {names}"
            ),
        ));
    }
    let here = py::item(place(c)?, "outside")?.clone();
    let mut same = Vec::new();
    for t in c.all("ticket")? {
        if py::eq(&opened_by(&t)?, &here) {
            same.push(t);
        }
    }
    // What was done once and is wanted again deserves another ticket. What somebody said no to
    // stays closed.
    let mut done = Vec::new();
    for t in &same {
        if py::eq(py::item(t, "title")?, &json!(title)) && state(t)? == "done" {
            done.push(py::item(t, "id")?.clone());
        }
    }
    let mut failed = None;
    done.sort_by(|x, y| {
        order(x, y).unwrap_or_else(|e| {
            failed.get_or_insert(e);
            std::cmp::Ordering::Equal
        })
    });
    if let Some(e) = failed {
        return Err(e);
    }
    let ident = hash(&json!([SOURCE, id, here, title, body, done]))?;
    let mut repeated = false;
    for t in &same {
        if py::eq(py::item(t, "dedup")?, &json!(ident)) {
            repeated = true;
            break;
        }
    }
    if !repeated {
        let since = json!(now() - 86_400);
        let mut recent = 0;
        for t in &same {
            if py::lt(&since, py::item(t, "created")?)? {
                recent += 1;
            }
        }
        require(
            recent < DAY,
            "too_many_tickets",
            &format!("This place opened {DAY} tickets within a day."),
        )?;
    }
    let value: String = body.chars().take(500).collect();
    let mut by = Map::new();
    by.insert("place".into(), here.clone());
    if py::truthy(&link) {
        by.insert("link".into(), link.clone());
    }
    let submitted = json!({"project": id, "title": title, "value": value, "instructions": body,
                           "source": SOURCE, "dedup": ident});
    let o = work::Submit {
        opened_by: Value::Object(by),
        ..Default::default()
    };
    let t = work::submit(c, &submitted, &o)?;
    let mut gone = Vec::new();
    if title != py::split(&seen_title).join(" ") || body != seen_text {
        gone.push("Something that looked like a password or a key");
    }
    if visible(given_title) != given_title.replace("\r\n", "\n")
        || visible(given_text) != given_text.replace("\r\n", "\n")
    {
        gone.push("Signs that nobody can see");
    }
    let usual = known::ordinary(c, &id)?;
    let mut out = ticket(c, &p, &t, &usual)?;
    out["project"] = id;
    out["authorized"] = json!(false);
    if !gone.is_empty() {
        out["left_out"] = json!(gone);
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::twin::{Twin, show};

    fn compare(
        twin: &Twin,
        name: &str,
        inputs: &[Value],
        rust: impl Fn(&Value) -> Result<Value, Error>,
    ) {
        std::fs::write(
            twin.home.join(format!("{name}.json")),
            serde_json::to_string(inputs).expect("json"),
        )
        .expect("write");
        let want = twin.python(&format!(
            "import outside, json\nfor x in json.loads((home / '{name}.json').read_text()):\n    show(outside.{name}, x)\n"
        ));
        let got: Vec<Value> = inputs.iter().map(|x| show(rust(x))).collect();
        assert_eq!(want, got, "{name}");
    }

    #[test]
    fn visible_and_address_match_python() {
        let twin = Twin::new();
        let texts: Vec<Value> = [
            "plain",
            "a\r\nb\rc\n\td",
            "\u{200b}zero \u{ad}soft \u{202e}bidi \u{2800}braille \u{3164}filler",
            "\u{1f44d}\u{1f3fd} \u{2764}\u{fe0f} A\u{fe0f} \u{203c}\u{fe0f} 1\u{fe0f}\u{20e3} \u{fe0f}",
            "\u{1f468}\u{200d}\u{1f469}\u{200d}\u{1f467} a\u{200d}b \u{915}\u{94d}\u{200d}\u{937} x\u{200c}\u{628}",
            "\u{e0100}\u{180e}\u{180b}\u{fe00}\u{34f}\u{115f}\u{e0001}\u{f8ff}\u{378}\u{7}",
            "\u{628}\u{200c}\u{628} \u{200d}\u{200d} \u{1f600}\u{200d}",
            "",
        ]
        .iter()
        .map(|s| json!(s))
        .collect();
        compare(&twin, "_visible", &texts, |x| {
            Ok(json!(visible(x.as_str().expect("text"))))
        });
        let mut links: Vec<Value> = [
            "https://chat.example/t/1",
            "http://chat.example/t/1",
            "https://user@chat.example/",
            "https://:pw@chat.example/",
            "https://@chat.example/",
            "https://chat.example:0/",
            "https://chat.example:00/",
            "https://chat.example:443/x",
            "https://chat.example:99999/",
            "https://chat.example:x/",
            "https://chat.example:/",
            "https://chat.example/a b",
            "https:///path",
            "https://chat.example/\u{7}",
            "HTTPS://Chat.Example/T",
            "https://chat.example/?q=1#f",
            "https://chat.example/\u{200b}",
            "https://x/\u{41}KIAIOSFODNN7EXAMPLE",
            " https://chat.example/",
        ]
        .iter()
        .map(|s| json!(s))
        .collect();
        links.push(json!(5));
        links.push(Value::Null);
        links.push(json!(format!("https://chat.example/{}", "a".repeat(1000))));
        compare(&twin, "_address", &links, |x| address(x).map(|b| json!(b)));
        // A host Rust cannot check declines before any effect.
        for link in ["https://ch\u{e2}t.example/", "https://[::1]/"] {
            assert_eq!(address(&json!(link)).expect_err("declines").code, FALLBACK);
        }
    }
}
